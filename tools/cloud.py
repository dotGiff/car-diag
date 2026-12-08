#!/usr/bin/env python3
"""Keep the cars and the devlog in a PRIVATE git repo named car-diag-devlog, so another Claude session (phone
app, claude.ai, another computer) can pick a car up while the Pi or laptop is off. #104, #105.

  ./diag <vehicle> cloud status       repo, last push, queue / last error, and per file: new or changed here
                                      (to push), changed elsewhere (to pull), conflicts, too big / audio-video
  ./diag <vehicle> cloud sync         push devlog/ and every car now (queued for later if it can't)
  ./diag run cloud sync [--if-queued] [--background]
                                      the same from anywhere; --if-queued only when a push is waiting (boot);
                                      --background returns at once (drive stop), output in <clone>.log
  ./diag <vehicle> cloud pull         bring in files changed elsewhere (a phone session's car-file.md, ...)
                                      where the local copy is unchanged since this machine's last push;
                                      conflicts are listed, never overwritten
  ./diag <vehicle> cloud pending [--json]
  ./diag run cloud pending --all      files to push; exit 3 if any (conflicts count), 4 if the only ones left are
                                      too big or audio/video (copy by hand), 0 if none or sync isn't set up
                                      (with a note), 1 if it's set up but can't check. pi/power.sh off uses it.
  ./diag run cloud setup --key ~/.ssh/car_diag_devlog [--owner NAME | --remote URL] [--clone DIR]
                         [--max-mb N] [--include-media]
                                      save the settings in .car-diag.json (git-ignored); creates no key

What goes where, on branch main (nothing is ever deleted from the repo; git keeps the history):
  devlog/<file>              ← devlog/ of this checkout (dated logs, todo.md, product-insights.md, ...)
  profiles/<slug>/<file>     ← vehicles/<slug>/ for every car with a profile.md (prospects are not synced)
Skipped: dot-files and dot-dirs (.cloud.json, logs/.drive.json, ...), .gitkeep, .DS_Store; audio/video
(.mka, .m4a, .wav, .mp4, .mov, ...) unless "include_media" is on; files over max_mb (default 10 MB). Those are
listed as "copy by hand". Text files (.md, .csv, .json, ...) go in their own commit and push first, so a slow
photo never holds up the devlog.

Who wins: this machine remembers the blob it last pushed (or pulled) per file (<clone>.state.json). A file
changed here and not elsewhere is pushed; changed elsewhere and not here is pulled by `cloud pull`; changed on
both sides is a conflict: listed by status / pending / sync / pull, never overwritten either way.

Settings (env wins over .car-diag.json "sync"): CAR_DIAG_SYNC_REMOTE / "remote" (set by `cloud setup`; its
default git@github.com:<owner>/car-diag-devlog.git), CAR_DIAG_SYNC_OWNER / "owner" (the GitHub account that
owns the private repo; default dotGiff, the maintainer's: set your own), CAR_DIAG_SYNC_KEY / "key" (the deploy
key: ssh -i <key> -o IdentitiesOnly=yes, required for github.com), CAR_DIAG_SYNC_CLONE / "clone" (default
<repo>/.devlog-repo, must be git-ignored if inside this checkout), "max_mb", "include_media".
CAR_DIAG_VEHICLES / CAR_DIAG_DEVLOG move the source folders (tests).

Safety: the remote must be a repo named car-diag-devlog, and on github.com owned by "owner"; checked on the
setting, on every fetch URL and the one push URL of the clone (more than one push URL is refused), and the push
goes to that validated URL explicitly. The clone must be its own git repo, never this public checkout. SSH
always runs with BatchMode=yes and GitHub's pinned host keys (tools/github_known_hosts).
A sync writes a queue marker <clone>.queue.json when it starts and deletes it only when it finishes, so a
sync that was cut off (no network, power cut, error) is retried by the next drive stop, boot (pi/autostart.sh)
or `cloud sync`. Network steps have time limits; drive stop runs the sync in the background.
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
import platform_util as pu  # noqa: E402

REPO_NAME = "car-diag-devlog"
DEFAULT_OWNER = "dotGiff"   # the maintainer's account; set "owner" (or --owner) to your own
BRANCH = "main"
MAX_MB = 10
NET_TIMEOUT = 60            # seconds for a fetch / small push; pushes get more per byte (slow hotspot)
BYTES_PER_S = 20_000        # worst-case upload rate assumed when scaling a push's time limit
LOCK_STALE_S = 30 * 60
PENDING_EXIT = 3            # `cloud pending`: files are waiting (1 stays "the check itself failed")
OVERSIZE_EXIT = 4           # only files never pushed (too big, audio/video) are left: shown, but don't block
SKIP_NAMES = {".gitkeep", ".DS_Store"}
MEDIA = {".mka", ".m4a", ".wav", ".mp3", ".aac", ".ogg", ".opus", ".flac", ".mp4", ".mov", ".m4v", ".avi",
         ".mkv", ".webm", ".3gp"}
TEXT = {".md", ".csv", ".json", ".txt", ".html", ".tsv", ".log", ".yaml", ".yml", ".svg"}
KNOWN_HOSTS = Path(__file__).resolve().parent / "github_known_hosts"
IS_WIN = os.name == "nt"


class StateError(Exception):
    """Can't check or can't sync safely: a wrong remote, a clone that isn't its own repo, no key, no git, a
    local git failure. Never reported as "up to date"."""


class NetError(Exception):
    """A network step failed or timed out: the sync stays queued."""


class Rejected(NetError):
    """The push was refused as not a fast-forward (another machine pushed in between): fetch and try again."""


# ------------------------------------------------------------------------------------------ settings
def _github_path(url):
    """The owner/repo path of a github.com URL (scp-style or URL), else None."""
    u = (url or "").strip()
    m = re.match(r"^(?:[\w.+-]+@)?github\.com:(.+)$", u, re.I)
    if m:
        return m.group(1)
    pr = urlparse(u)
    if pr.scheme in ("ssh", "https", "http", "git") and (pr.hostname or "").lower() == "github.com":
        return pr.path
    return None


def is_github(url):
    return _github_path(url) is not None


def is_devlog_remote(url, owner=DEFAULT_OWNER):
    """True only for a repo named car-diag-devlog; on github.com it must also belong to `owner`. Other hosts
    and local paths (tests, a home server) are checked by repo name only."""
    u = (url or "").strip().rstrip("/\\")
    if not u:
        return False
    gp = _github_path(u)
    if gp is not None:
        parts = gp.strip("/").removesuffix(".git").split("/")
        return len(parts) == 2 and parts[0].lower() == (owner or "").lower() and parts[1] == REPO_NAME
    u = u.removesuffix(".git")
    return re.split(r"[/:\\]", u)[-1] == REPO_NAME


def settings():
    cfg = pu.load_config().get("sync")
    cfg = cfg if isinstance(cfg, dict) else {}
    remote = os.environ.get("CAR_DIAG_SYNC_REMOTE", cfg.get("remote")) or None
    owner = os.environ.get("CAR_DIAG_SYNC_OWNER") or cfg.get("owner") or DEFAULT_OWNER
    key = os.environ.get("CAR_DIAG_SYNC_KEY", cfg.get("key")) or None
    clone = os.environ.get("CAR_DIAG_SYNC_CLONE") or cfg.get("clone") or str(ROOT / ".devlog-repo")
    clone = Path(os.path.expanduser(clone))
    if not clone.is_absolute():
        clone = ROOT / clone
    try:
        max_mb = float(cfg.get("max_mb", MAX_MB))
    except (TypeError, ValueError):
        max_mb = MAX_MB
    return {"remote": remote, "owner": owner, "key": os.path.expanduser(key) if key else None, "clone": clone,
            "max_mb": max_mb, "include_media": bool(cfg.get("include_media", False)), "setup": bool(remote)}


NOT_SET_UP = ("not set up, so nothing here is backed up (one-time steps: docs/raspberry-pi.md, "
              "\"Back up to the private repo\")")


def require(s):
    """Raise StateError unless the settings can be used safely."""
    if not s["setup"]:
        raise StateError(NOT_SET_UP)
    if not is_devlog_remote(s["remote"], s["owner"]):
        raise StateError(f"refusing to sync to {s['remote']!r}: the remote must be the private {REPO_NAME} repo"
                         + (f" of {s['owner']}" if is_github(s["remote"]) else ""))
    if is_github(s["remote"]) and not s["key"]:
        raise StateError("no deploy key set: refusing to push with your own SSH identity "
                         "(`./diag run cloud setup --key <deploy key>`)")
    if s["key"] and not Path(s["key"]).is_file():
        raise StateError(f"deploy key not found: {s['key']}")
    if not shutil.which("git"):
        raise StateError("git is not installed")
    try:
        rel = Path(os.path.realpath(s["clone"])).relative_to(os.path.realpath(ROOT))
    except ValueError:
        rel = None
    if rel is not None:   # inside this public checkout: only where .gitignore keeps it out of commits
        r = subprocess.run(["git", "-C", str(ROOT), "check-ignore", "-q", "--no-index", rel.as_posix()],
                           capture_output=True)
        if r.returncode == 1:
            raise StateError(f"the clone {s['clone']} is inside this repo but not git-ignored: move it or ignore it")


def state_paths(s):
    c = s["clone"]
    return {k: c.with_name(f"{c.name}.{k}" + (".json" if k in ("queue", "state") else ""))
            for k in ("queue", "lock", "log", "state")}


# ------------------------------------------------------------------------------------------ sources
def vehicles_root():
    return Path(os.environ.get("CAR_DIAG_VEHICLES") or ROOT / "vehicles")


def devlog_root():
    return Path(os.environ.get("CAR_DIAG_DEVLOG") or ROOT / "devlog")


def vehicle_dirs(root, extra=None):
    """Owned cars: dirs right under root with a profile.md (symlinks followed; prospects/ skipped), plus
    `extra` (the vehicle dir we run in, e.g. examples/...) when it has a profile.md and its name is new."""
    out = {}
    root = Path(root)
    if root.is_dir():
        for d in sorted(root.iterdir()):
            if d.name.startswith(".") or d.name == "prospects" or not d.is_dir():
                continue
            if (d / "profile.md").is_file():
                out[d.name] = d
    if extra is not None and (Path(extra) / "profile.md").is_file():
        out.setdefault(Path(extra).name, Path(extra))
    return out


def targets(extra=None):
    """[(label, source dir, repo prefix)]: devlog first, then each car."""
    t = []
    if devlog_root().is_dir():
        t.append(("devlog", devlog_root(), "devlog"))
    for slug, d in vehicle_dirs(vehicles_root(), extra).items():
        t.append((slug, d, f"profiles/{slug}"))
    return t


def _skipped(rel_parts, name):
    return name in SKIP_NAMES or any(x.startswith(".") for x in rel_parts)


def files(src):
    src = Path(src)
    for p in sorted(src.rglob("*")):
        if p.is_file() and not _skipped(p.relative_to(src).parts, p.name):
            yield p


def blob_sha(p):
    """git's object id for the file's bytes (`git hash-object --no-filters`)."""
    h = hashlib.sha1()
    h.update(b"blob %d\0" % p.stat().st_size)
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# ------------------------------------------------------------------------------------------ git
def git_env(s):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    ssh = ["ssh"]
    if s.get("key"):
        ssh += ["-i", f'"{s["key"]}"', "-o", "IdentitiesOnly=yes"]
    ssh += ["-o", "BatchMode=yes", "-o", "ConnectTimeout=15"]
    if is_github(s.get("remote")):
        ssh += ["-o", "StrictHostKeyChecking=yes", "-o", f'UserKnownHostsFile="{KNOWN_HOSTS}"']
    env["GIT_SSH_COMMAND"] = " ".join(ssh)
    return env


GIT_C = ["-c", "core.autocrlf=false", "-c", "core.safecrlf=false", "-c", "core.quotepath=false"]


def git(s, *args, net=False, check=True, cwd=None, timeout=None, env=None, stdin=None):
    """Run git in the clone. net=True: a network step with a time limit; failure raises NetError."""
    e = git_env(s)
    e.update(env or {})
    try:
        r = subprocess.run(["git", *GIT_C, *args], cwd=str(cwd or s["clone"]), env=e, capture_output=True,
                           text=True, input=stdin, timeout=timeout or (NET_TIMEOUT if net else 120))
    except subprocess.TimeoutExpired as ex:
        raise NetError(f"git {args[0]} timed out after {ex.timeout:.0f} s") from ex
    except OSError as ex:
        raise StateError(f"git {args[0]}: {ex}") from ex
    if check and r.returncode != 0:
        lines = (r.stderr or r.stdout).strip().splitlines()
        msg = lines[-1] if lines else f"exit {r.returncode}"
        if net:
            text = (r.stderr or "") + (r.stdout or "")
            if args[0] == "push" and re.search(r"rejected|non-fast-forward|fetch first", text):
                raise Rejected(f"git push: {msg}")
            raise NetError(f"git {args[0]}: {msg}")
        raise StateError(f"git {args[0]} in {s['clone']}: {msg}")
    return r


def check_clone(s):
    """The clone must be its own repo (never the public checkout it may sit in), every fetch URL a devlog
    repo, and exactly one push URL, also a devlog repo. Returns that push URL."""
    c = s["clone"]
    r = git(s, "rev-parse", "--show-toplevel", check=False)
    if r.returncode != 0 or os.path.realpath(r.stdout.strip()) != os.path.realpath(c):
        raise StateError(f"{c} is not its own git clone (refusing to touch "
                         f"{r.stdout.strip() or 'it'}); move it away and sync again")
    fetch = git(s, "remote", "get-url", "--all", "origin", check=False).stdout.split()
    push = git(s, "remote", "get-url", "--all", "--push", "origin", check=False).stdout.split()
    for url in fetch + push:
        if not is_devlog_remote(url, s["owner"]):
            raise StateError(f"the clone's origin has URL {url!r}, not the {REPO_NAME} repo")
    if not fetch or len(push) != 1:
        raise StateError(f"the clone's origin must have one push URL, not {len(push)}")
    return push[0]


def has_ref(s, ref):
    return git(s, "rev-parse", "-q", "--verify", ref, check=False).returncode == 0


def remote_tree(s):
    """{repo path: blob id} at origin/main as last fetched or pushed (no network). {} = nothing there yet."""
    if not s["clone"].exists():
        return {}
    check_clone(s)
    if not has_ref(s, f"refs/remotes/origin/{BRANCH}"):
        return {}
    out = git(s, "ls-tree", "-r", "-z", "--full-tree", f"origin/{BRANCH}").stdout
    tree = {}
    for entry in out.split("\0"):
        if "\t" in entry:
            meta, path = entry.split("\t", 1)
            parts = meta.split()
            if len(parts) == 3 and parts[1] == "blob":
                tree[path] = parts[2]
    return tree


# ------------------------------------------------------------------------------------------ state
def load_state(paths):
    try:
        st = json.loads(paths["state"].read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"base": {}}
    except (OSError, ValueError) as ex:
        raise StateError(f"can't read {paths['state']}: {ex}") from ex
    if not isinstance(st, dict) or not isinstance(st.get("base", {}), dict):
        raise StateError(f"can't read {paths['state']}: not a sync state file")
    st.setdefault("base", {})
    return st


def save_state(paths, st):
    paths["state"].parent.mkdir(parents=True, exist_ok=True)
    tmp = paths["state"].with_name(paths["state"].name + ".tmp")
    tmp.write_text(json.dumps(st, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, paths["state"])


def read_queue(paths):
    try:
        q = json.loads(paths["queue"].read_text(encoding="utf-8"))
        return q if isinstance(q, dict) else {"since": "?"}
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {"since": "?", "error": "unreadable queue file"}


def write_queue(paths, message=None, **kv):
    q = read_queue(paths) or {}
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    q.setdefault("since", now)
    q["last_try"] = now
    q.update(kv)
    if message:
        q["message"] = message
    paths["queue"].parent.mkdir(parents=True, exist_ok=True)
    paths["queue"].write_text(json.dumps(q, indent=2) + "\n", encoding="utf-8")


# ------------------------------------------------------------------------------------------ check
def classify(s, extra=None, tree=None):
    """Per target, what differs between here and origin/main as last fetched (no network):
      pending   [{"rel", "reason": "new"|"changed", "path", "repo", "blob", "size"}]  changed here: push
      remote    [{"rel", "reason": "changed elsewhere"|"new elsewhere", "path", "repo", "blob"}]  pull
      conflicts [{"rel", "path", "repo"}]   changed here and elsewhere since our last push or pull
      oversize  [{"rel", "size", "path", "why": "too big"|"audio/video"}]  never pushed: copy by hand
      synced    [(repo path, blob)]  the same on both sides"""
    require(s)
    tree = remote_tree(s) if tree is None else tree
    base = load_state(state_paths(s))["base"]
    out = []
    for label, src, prefix in targets(extra):
        it = {"label": label, "prefix": prefix, "src": src, "pending": [], "remote": [], "conflicts": [],
              "oversize": [], "synced": []}
        seen = set()
        for p in files(src):
            rel = p.relative_to(src).as_posix()
            repo = f"{prefix}/{rel}"
            seen.add(repo)
            size = p.stat().st_size
            r, b = tree.get(repo), base.get(repo)
            media = p.suffix.lower() in MEDIA and not s["include_media"]
            if media or size > s["max_mb"] * 1e6:
                if not (r and r == blob_sha(p)):
                    it["oversize"].append({"rel": rel, "size": size, "path": p,
                                           "why": "audio/video" if media else "too big"})
                continue
            loc = blob_sha(p)
            x = {"rel": rel, "path": p, "repo": repo, "blob": loc, "size": size}
            if r == loc:
                it["synced"].append((repo, loc))
            elif r is None:
                it["pending"].append({**x, "reason": "new"})
            elif b == r:
                it["pending"].append({**x, "reason": "changed"})
            elif b == loc:
                it["remote"].append({**x, "blob": r, "reason": "changed elsewhere"})
            else:
                it["conflicts"].append(x)
        for repo, r in tree.items():   # only in the repo: made elsewhere (or deleted here after a push)
            if repo.startswith(prefix + "/") and repo not in seen:
                rel = repo[len(prefix) + 1:]
                parts = rel.split("/")
                if _skipped(parts, parts[-1]) or base.get(repo) == r:
                    continue   # we pushed or pulled it and it's gone here since: leave it, never delete
                it["remote"].append({"rel": rel, "path": Path(src) / rel, "repo": repo, "blob": r,
                                     "reason": "new elsewhere"})
        out.append(it)
    return out


# ------------------------------------------------------------------------------------------ sync
def _lock(paths):
    f = paths["lock"]
    f.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        try:
            fd = os.open(f, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, f"{os.getpid()} {time.time():.0f}\n".encode())
            os.close(fd)
            return True
        except FileExistsError:
            try:
                pid, t = f.read_text().split()[:2]
                alive = True
                if not IS_WIN:
                    try:
                        os.kill(int(pid), 0)
                    except ProcessLookupError:
                        alive = False
                    except (PermissionError, ValueError):
                        pass
                if alive and time.time() - float(t) < LOCK_STALE_S:
                    return False
            except (OSError, ValueError):
                pass
            f.unlink(missing_ok=True)   # stale: its process is gone (killed, power cut) or it's too old
    return False


def _clear_git_locks(s):
    """With our own lock held nothing else uses the clone: a *.lock left in .git is from a sync that was cut off."""
    g = s["clone"] / ".git"
    if g.is_dir():
        for p in g.rglob("*.lock"):
            try:
                p.unlink()
            except OSError:
                pass


def default_message(drive=None, now=None):
    now = now or datetime.now()
    return f"devlog: {now:%Y-%m-%d} " + (f"drive {drive}" if drive else f"{now:%H%M}")


def _ensure_clone(s):
    c = s["clone"]
    if not c.exists() or (c.is_dir() and not any(c.iterdir())):
        c.parent.mkdir(parents=True, exist_ok=True)
        git(s, "clone", "-q", "--no-checkout", "--filter=blob:none", s["remote"], str(c), net=True, cwd=c.parent)
    url = check_clone(s)
    if url != s["remote"]:   # the setting changed (already checked by require()): point the clone at it
        git(s, "remote", "set-url", "origin", s["remote"])
        git(s, "config", "--unset-all", "remote.origin.pushurl", check=False)
        url = check_clone(s)
    return url


def _ident(s):
    if git(s, "config", "user.email", check=False).stdout.strip():
        return {}
    return {"GIT_AUTHOR_NAME": "car-diag", "GIT_AUTHOR_EMAIL": "car-diag@localhost",
            "GIT_COMMITTER_NAME": "car-diag", "GIT_COMMITTER_EMAIL": "car-diag@localhost"}


def _commit(s, items, message):
    """A commit on origin/main with these files changed, built in a private index (no checkout)."""
    parent = git(s, "rev-parse", "-q", "--verify", f"refs/remotes/origin/{BRANCH}", check=False).stdout.strip()
    idx = git(s, "rev-parse", "--git-path", "car-diag-index").stdout.strip()
    idx = str((s["clone"] / idx).resolve()) if not os.path.isabs(idx) else idx
    env = {"GIT_INDEX_FILE": idx}
    try:
        git(s, "read-tree", *([parent] if parent else ["--empty"]), env=env)
        blobs = git(s, "hash-object", "-w", "--no-filters", "--stdin-paths",
                    stdin="".join(str(x["path"]) + "\n" for x in items)).stdout.split()
        if len(blobs) != len(items):
            raise StateError("git hash-object returned the wrong number of ids")
        git(s, "update-index", "--index-info", env=env,
            stdin="".join(f"100644 {b}\t{x['repo']}\n" for b, x in zip(blobs, items)))
        tree = git(s, "write-tree", env=env).stdout.strip()
    finally:
        Path(idx).unlink(missing_ok=True)
    args = ["commit-tree", tree, "-m", message] + (["-p", parent] if parent else [])
    return git(s, *args, env=_ident(s)).stdout.strip(), blobs


def _push_round(s, url, extra, message, st, paths, log):
    """fetch → classify → push text, then the rest, each its own commit. Returns files pushed and conflicts."""
    git(s, "fetch", "-q", "origin", net=True)
    items = classify(s, extra)
    pend = [x for it in items for x in it["pending"]]
    groups = [[x for x in pend if x["path"].suffix.lower() in TEXT],
              [x for x in pend if x["path"].suffix.lower() not in TEXT]]
    n = 0
    for i, group in enumerate(groups):
        if not group:
            continue
        commit, blobs = _commit(s, group, message if i == 0 else f"{message} (other files)")
        limit = NET_TIMEOUT + sum(x["size"] for x in group) / BYTES_PER_S
        check_clone(s)   # once more, right before anything leaves this machine
        git(s, "push", "-q", url, f"{commit}:refs/heads/{BRANCH}", net=True, timeout=limit)
        git(s, "update-ref", f"refs/remotes/origin/{BRANCH}", commit)
        for b, x in zip(blobs, group):
            st["base"][x["repo"]] = b
        save_state(paths, st)
        n += len(group)
        log(f"Repo sync: pushed {len(group)} {'text ' if i == 0 else ''}file{'' if len(group) == 1 else 's'}")
    for it in items:
        for repo, b in it["synced"]:
            st["base"][repo] = b
    save_state(paths, st)
    return n, [f"{it['label']}/{x['rel']}" for it in items for x in it["conflicts"]]


def sync(s, extra=None, message=None, if_queued=False, log=print):
    """Push devlog/ and every car. Returns "pushed" / "up to date" / "queued" (network) / "failed" (local
    error, also queued) / "busy" / "idle" (if_queued and nothing queued). Raises StateError when the settings
    are unsafe (nothing is touched then)."""
    require(s)
    paths = state_paths(s)
    q = read_queue(paths)
    if if_queued and not q:
        return "idle"
    message = message or (q or {}).get("message") or default_message()
    if not _lock(paths):
        write_queue(paths, message, requested_at=time.time())
        log("Repo sync: another sync is running; queued, it pushes this too.")
        return "busy"
    try:
        for _ in range(3):
            t0 = time.time()
            write_queue(paths, message, started_at=t0)   # stays until this sync finishes: a cut-off one is retried
            _clear_git_locks(s)
            try:
                st = load_state(paths)
                url = _ensure_clone(s)
                try:
                    n, conflicts = _push_round(s, url, extra, message, st, paths, log)
                except Rejected:
                    n, conflicts = _push_round(s, url, extra, message, st, paths, log)   # pushed elsewhere meanwhile
            except NetError as ex:
                write_queue(paths, message, error=str(ex))
                log(f"Repo sync: no connection ({ex}); queued, retried at the next drive stop, boot or `cloud sync`.")
                return "queued"
            except StateError as ex:
                write_queue(paths, message, error=str(ex))
                log(f"Repo sync: failed ({ex}); queued, retried at the next drive stop, boot or `cloud sync`.")
                return "failed"
            q2 = read_queue(paths) or {}
            if q2.get("requested_at", 0) > t0:   # someone asked while we ran: go again
                message = q2.get("message") or message
                continue
            paths["queue"].unlink(missing_ok=True)
            if conflicts:
                log(f"Repo sync: {len(conflicts)} conflict(s) left alone (changed here and elsewhere): "
                    + ", ".join(conflicts[:10]) + "; merge by hand, see `cloud status`")
            log(f"Repo sync: {'done, ' + str(n) + ' pushed' if n else 'up to date'} ({REPO_NAME}, {message!r})")
            return "pushed" if n else "up to date"
        return "pushed"
    finally:
        paths["lock"].unlink(missing_ok=True)


def pull(s, extra=None, log=print):
    """Bring in files changed elsewhere where the local copy is unchanged since our last push or pull.
    Returns (pulled, conflicts). Raises NetError / StateError."""
    require(s)
    paths = state_paths(s)
    if not _lock(paths):
        raise StateError("a sync is running; try again in a minute")
    try:
        _clear_git_locks(s)
        st = load_state(paths)
        _ensure_clone(s)
        git(s, "fetch", "-q", "origin", net=True)
        items = classify(s, extra)
        pulled = 0
        for it in items:
            for x in it["remote"]:
                data = subprocess.run(["git", "cat-file", "blob", x["blob"]], cwd=str(s["clone"]), env=git_env(s),
                                      capture_output=True, timeout=NET_TIMEOUT * 5)
                if data.returncode != 0:
                    raise NetError(f"git cat-file {x['repo']}: {data.stderr.decode(errors='replace').strip()}")
                x["path"].parent.mkdir(parents=True, exist_ok=True)
                tmp = x["path"].with_name("." + x["path"].name + ".pull")
                tmp.write_bytes(data.stdout)
                os.replace(tmp, x["path"])
                st["base"][x["repo"]] = x["blob"]
                pulled += 1
                log(f"  pulled {it['label']}/{x['rel']} ({x['reason']})")
            for repo, b in it["synced"]:
                st["base"][repo] = b
        save_state(paths, st)
        conflicts = [f"{it['label']}/{x['rel']}" for it in items for x in it["conflicts"]]
        return pulled, conflicts
    finally:
        paths["lock"].unlink(missing_ok=True)


def spawn_background(s, message=None, extra=None):
    """Run `cloud sync` detached (survives drive stop and SSH drops); output appended to <clone>.log."""
    paths = state_paths(s)
    paths["log"].parent.mkdir(parents=True, exist_ok=True)
    argv = [sys.executable, str(Path(__file__).resolve()), "sync"] + (["--message", message] if message else [])
    with open(paths["log"], "ab") as out:
        out.write(f"--- {datetime.now():%Y-%m-%d %H:%M:%S} sync\n".encode())
        kw = dict(stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                  cwd=str(extra or os.getcwd()), env=dict(os.environ, PYTHONUNBUFFERED="1"))
        if not IS_WIN:
            return subprocess.Popen(argv, start_new_session=True, **kw).pid
        base = 0x00000200 | 0x08000000  # CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
        try:
            return subprocess.Popen(argv, creationflags=base | 0x01000000, **kw).pid  # break away from diag's job
        except OSError:
            return subprocess.Popen(argv, creationflags=base, **kw).pid


# ------------------------------------------------------------------------------------------ output
def _n(k, word="file"):
    return f"{k} {word}{'' if k == 1 else 's'}"


def _mb(size):
    return f"{size / 1e6:.0f} MB" if size >= 1e6 else f"{size / 1e3:.0f} kB"


def list_items(it, indent="  ", limit=20):
    for x in it["pending"][:limit]:
        print(f"{indent}{x['rel']} ({x['reason']})")
    if len(it["pending"]) > limit:
        print(f"{indent}... and {len(it['pending']) - limit} more")
    for x in it["conflicts"]:
        print(f"{indent}{x['rel']} (CONFLICT: changed here and elsewhere; merge by hand)")
    for x in it["remote"][:limit]:
        print(f"{indent}{x['rel']} ({x['reason']}: `cloud pull`)")
    if it["oversize"]:
        print(f"{indent}not pushed ({len(it['oversize'])}): "
              + ", ".join(f"{x['rel']} ({_mb(x['size'])}, {x['why']})" for x in it["oversize"]) + "; copy by hand")


def drive_stop_line(vdir, message=None):
    """For the end of `drive stop`: start the background push of devlog/ and the cars and say so. Called for
    prospects too (devlog/ still goes); hashing and the network all happen in the background."""
    s = settings()
    if not s["setup"]:
        return "Repo sync: not set up, nothing is backed up (docs/raspberry-pi.md, \"Back up to the private repo\")"
    try:
        require(s)
    except StateError as ex:
        return f"Repo sync: not pushed: {ex}"
    try:
        spawn_background(s, message or default_message(), vdir)
    except OSError as ex:
        return f"Repo sync: couldn't start the push ({ex}); run `cloud sync`"
    return f"Repo sync: pushing devlog/ and the cars to {REPO_NAME} in the background (`cloud status` shows the result)"


def status(s, extra):
    if not s["setup"]:
        print(f"Repo sync: {NOT_SET_UP}")
        return
    print(f"Repo sync: {s['remote']}" + (f" (key {s['key']})" if s["key"] else ""))
    paths = state_paths(s)
    q = read_queue(paths)
    if q:
        print(f"Queued:     since {q.get('since', '?')}"
              + (f", last error: {q['error']}" if q.get("error") else "") + "; `cloud sync` retries now")
    c = classify(s, extra)
    if has_ref(s, f"refs/remotes/origin/{BRANCH}") if s["clone"].exists() else False:
        print("Last seen:  " + git(s, "log", "-1", "--format=%ci %s", f"origin/{BRANCH}").stdout.strip())
    else:
        print("Last seen:  nothing pushed or fetched here yet")
    for it in c:
        print(f"{it['label']:<11} {len(it['synced'])} in the repo, {len(it['pending'])} to push"
              + (f", {len(it['conflicts'])} CONFLICT" if it["conflicts"] else "")
              + (f", {len(it['remote'])} to pull" if it["remote"] else "")
              + (f", {len(it['oversize'])} not pushed (copy by hand)" if it["oversize"] else ""))
        list_items(it, indent="    ")


def pending_cmd(a, s, extra):
    """Exit PENDING_EXIT if anything is to push (or conflicts), OVERSIZE_EXIT if only never-pushed files are
    left, else 0. Not set up: a note, exit 0 (nothing is configured to check)."""
    if not s["setup"]:
        if a.json:
            print(json.dumps({"done": True, "setup": False, "note": NOT_SET_UP}))
        else:
            print(f"Repo sync: {NOT_SET_UP}")
        return 0
    c = classify(s, None if a.all else extra)
    if not a.all and extra is not None:   # this car and devlog
        c = [x for x in c if x["label"] in ("devlog", Path(extra).name)]
    total = sum(len(x["pending"]) + len(x["conflicts"]) for x in c)
    big = sum(len(x["oversize"]) for x in c)
    if a.json:
        for x in c:
            for p in x["pending"]:
                print(json.dumps({"target": x["label"], "rel": p["rel"], "reason": p["reason"]}))
            for p in x["conflicts"]:
                print(json.dumps({"target": x["label"], "rel": p["rel"], "reason": "conflict"}))
            for p in x["oversize"]:
                print(json.dumps({"target": x["label"], "rel": p["rel"], "reason": "oversize", "why": p["why"],
                                  "size": p["size"]}))
        print(json.dumps({"done": True, "setup": True, "pending": total, "oversize": big, "max_mb": s["max_mb"]}))
    else:
        for x in c:
            if x["pending"] or x["oversize"] or x["conflicts"]:
                print(f"{x['label']}: {_n(len(x['pending']) + len(x['conflicts']))} not in {REPO_NAME} yet")
                list_items({**x, "remote": []}, indent="    ")
        if not total and not big and not a.quiet:
            print(f"Repo sync: everything is in {REPO_NAME}")
    return PENDING_EXIT if total else OVERSIZE_EXIT if big else 0


def setup_cmd(a):
    cfg = pu.load_config().get("sync")
    cfg = dict(cfg) if isinstance(cfg, dict) else {}
    owner = a.owner or cfg.get("owner") or DEFAULT_OWNER
    remote = a.remote or f"git@github.com:{owner}/{REPO_NAME}.git"
    if not is_devlog_remote(remote, owner):
        sys.exit(f"cloud setup: refusing {remote!r}: the remote must be {owner}'s private {REPO_NAME} repo")
    key = os.path.expanduser(a.key) if a.key else cfg.get("key")
    if key and not Path(key).is_file():
        sys.exit(f"cloud setup: no such key file: {key} (create it first: docs/raspberry-pi.md)")
    if is_github(remote) and not key:
        sys.exit("cloud setup: a github.com remote needs --key (a deploy key for that repo only)")
    cfg.update(remote=remote, owner=owner)
    if key:
        cfg["key"] = key
    if a.clone:
        cfg["clone"] = a.clone
    if a.max_mb:
        cfg["max_mb"] = a.max_mb
    if a.include_media:
        cfg["include_media"] = True
    s = settings()
    s.update(remote=remote, owner=owner, key=key, setup=True,
             clone=Path(os.path.expanduser(a.clone)) if a.clone else s["clone"])
    if not s["clone"].is_absolute():
        s["clone"] = ROOT / s["clone"]
    try:
        require(s)
    except StateError as ex:
        sys.exit(f"cloud setup: {ex}")
    pu.save_config(sync=cfg)
    print(f"Saved in .car-diag.json: sync to {remote}" + (f" with key {key}" if key else "")
          + ". Next: ./diag run cloud sync")


def main():
    ap = argparse.ArgumentParser(prog="diag <vehicle> cloud", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    sub.add_parser("pull")
    ps = sub.add_parser("sync")
    ps.add_argument("--message", help="commit message (default: devlog: <date> <HHMM>)")
    ps.add_argument("--if-queued", action="store_true", help="only when an earlier push is waiting (boot)")
    ps.add_argument("--background", action="store_true", help="start it detached and return at once")
    pq = sub.add_parser("pending", help="files not in the repo yet; exit 3 if any")
    pq.add_argument("--all", action="store_true", help="every car under vehicles/ and devlog/")
    pq.add_argument("--quiet", action="store_true", help="print nothing when everything is pushed")
    pq.add_argument("--json", action="store_true", help="one JSON line per file, then a summary line")
    pu_ = sub.add_parser("setup")
    pu_.add_argument("--key", help="the deploy key's private key file")
    pu_.add_argument("--owner", help=f"GitHub account owning the private repo (default {DEFAULT_OWNER}, the maintainer's)")
    pu_.add_argument("--remote", help="full remote URL instead (repo must be named car-diag-devlog)")
    pu_.add_argument("--clone", help="where to keep the local clone (default <repo>/.devlog-repo)")
    pu_.add_argument("--max-mb", type=float)
    pu_.add_argument("--include-media", action="store_true", help="also push audio/video under max_mb")
    a = ap.parse_args()
    if a.cmd == "setup":
        return setup_cmd(a)
    extra = Path.cwd() if (Path.cwd() / "profile.md").exists() else None
    s = settings()
    try:
        if a.cmd == "status":
            status(s, extra)
        elif a.cmd == "pending":
            sys.exit(pending_cmd(a, s, extra))
        elif a.cmd == "pull":
            try:
                n, conflicts = pull(s, extra)
            except NetError as ex:
                sys.exit(f"cloud pull: no connection ({ex})")
            print(f"Repo sync: pulled {_n(n)}" + (f"; {len(conflicts)} CONFLICT (changed here and elsewhere, "
                                                    "merge by hand): " + ", ".join(conflicts) if conflicts else ""))
            sys.exit(PENDING_EXIT if conflicts else 0)
        elif a.background:
            require(s)
            pid = spawn_background(s, a.message, extra)
            print(f"Repo sync: started in the background (PID {pid}); log {state_paths(s)['log']}")
        else:
            r = sync(s, extra, a.message, a.if_queued)
            sys.exit({"queued": 2, "busy": 2, "failed": 1}.get(r, 0))
    except StateError as ex:   # never "up to date" from a check that couldn't run
        sys.exit(f"cloud {a.cmd}: {ex}")


if __name__ == "__main__":
    main()
