#!/usr/bin/env python3
"""Keep the cars and the devlog in a PRIVATE git repo named car-diag-devlog, so another Claude session (phone
app, claude.ai, another computer) can pick a car up while the Pi or laptop is off. #104, #105.

  ./diag <vehicle> cloud status       repo, last push, queue / last error, and per file: new or changed here
                                      (to push), changed elsewhere (to pull), conflicts, too big / audio-video
  ./diag <vehicle> cloud sync         push devlog/ and every car now (queued for later if it can't)
  ./diag run cloud sync [--if-queued] [--background] [--max-seconds S]
                                      the same from anywhere; --if-queued only when a push is waiting (boot);
                                      --background returns at once (drive stop), output in <clone>.log;
                                      --max-seconds: never start a push that can't finish in time, rest queued
  ./diag <vehicle> cloud pull         bring in files changed elsewhere (a phone session's car-file.md, a car
                                      only in the repo → vehicles/<slug>/) and merge text changed on both sides
  ./diag <vehicle> cloud resolve <file> --keep-local | --take-remote
                                      settle a conflict the merge couldn't: keep this copy (pushed next sync)
                                      or take the repo's copy (also in <file>.remote until resolved)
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
Only vehicles/<slug> and devlog/: never the folder a command runs in (examples/<slug> is tracked in the public
repo and may share a real car's slug). Nothing is ever written to a path this public checkout tracks or doesn't
git-ignore, and tracked files (devlog/README.md) are never synced.
Skipped: dot-files and dot-dirs (.cloud.json, logs/.drive.json, ...), .gitkeep, .DS_Store; audio/video
(.mka, .m4a, .wav, .mp4, .mov, ...) unless "include_media" is on; files over max_mb (default 10 MB). Those are
listed as "copy by hand". Text files (.md, .csv, .json, ...) go in their own commit and push first, so a slow
photo never holds up the devlog; then other files in commits of at most 20 MB, each push with its own time
limit (60 s + size at 20 kB/s). A git step that times out is killed with its whole process group.

Who wins: this machine remembers the blob it last pushed (or pulled) per file (<clone>.state.json). A file
changed here and not elsewhere is pushed; changed elsewhere and not here is pulled by `cloud pull`; changed on
both sides is merged by `sync` / `pull` against that blob: when both sides only added lines at the end (todo.md,
repair-log.csv, a dated log), the result is that blob + the repo's additions + this machine's, for any text
file; otherwise `git merge-file`, devlog/*.md with --union (both machines' lines kept; a line edited on both
machines is kept twice, so todo.md gets a normal merge), other text normally. With no blob yet (a second
machine's first sync, lost state) the oldest version in the path's history is tried as the base, if this copy
still has most of its lines; failing that it merges only when one side is the other plus lines at the start or
end. A clean merge is written here and pushed. Otherwise (overlapping edits, binary files) it's a
conflict: the repo's copy goes to <file>.remote (git-ignored, never synced), nothing is overwritten either way,
`sync` exits 3 and `cloud resolve` settles it (`--keep-local` only on a real conflict, so it can't push an old
copy over a newer one in the repo). Blobs being pushed are recorded first ("inflight"), so a push that
reached GitHub but timed out here (or a power cut) is recognised next time instead of becoming a conflict, also
when the repo has moved on since (the in-flight blob in the path's history is then the base).

Settings (env wins over .car-diag.json "sync"): CAR_DIAG_SYNC_REMOTE / "remote" (set by `cloud setup`; its
default git@github.com:<owner>/car-diag-devlog.git), CAR_DIAG_SYNC_OWNER / "owner" (the GitHub account that
owns the private repo; default dotGiff, the maintainer's: set your own), CAR_DIAG_SYNC_KEY / "key" (the deploy
key, required for github.com), CAR_DIAG_SYNC_CLONE / "clone" (default <repo>/.devlog-repo, must be git-ignored
if inside this checkout), "max_mb", "include_media".
CAR_DIAG_VEHICLES / CAR_DIAG_DEVLOG move the source folders (tests).

Safety: the remote must be git@github.com:<owner>/car-diag-devlog.git or ssh://git@github.com/<owner>/
car-diag-devlog.git (exactly github.com, over SSH: no HTTPS, no other host, no ssh-config alias), or a local
path / file:// URL ending in car-diag-devlog (tests, a USB disk). Checked on the setting, on every fetch URL and
the one push URL of the clone (more than one push URL is refused), and the push goes to that validated URL
explicitly. The clone must be its own git repo, never this public checkout. SSH runs as
`ssh -F <null> -i <key> -o IdentitiesOnly=yes -o BatchMode=yes` with GitHub's pinned host keys
(tools/github_known_hosts): ~/.ssh/config can't add another key or host. Before a push (and in setup) an
anonymous `git ls-remote https://github.com/<owner>/car-diag-devlog` must FAIL: if it works the repo is public
and nothing is pushed. The answer is cached for 20 h in the state file; offline, the last "private" is used.
A sync writes a queue marker <clone>.queue.json (atomically) when it starts and deletes it only when it
finishes, so a sync that was cut off (no network, power cut, error, time limit) is retried by the next drive
stop, boot (pi/autostart.sh: --if-queued --max-seconds 1500) or `cloud sync`; one asked for while pull or
resolve held the lock runs when they finish, and one asked for while a sync was finishing is never lost (the
queue is claimed by an atomic rename before it's cleared). The lock <clone>.lock is stale only when its process
is gone or it's from before the last boot (Windows: its heartbeat stopped 30 min ago); SIGTERM (the boot
retry's `timeout`) kills git's process group like Ctrl-C. git runs without the global/system git config and
without inherited GIT_* variables (GIT_DIR, GIT_INDEX_FILE, ...). <clone>.log rotates to .log.1 at about 1 MB.
"""
import argparse
import hashlib
import tempfile
import threading
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote, urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
import platform_util as pu  # noqa: E402

REPO_NAME = "car-diag-devlog"
DEFAULT_OWNER = "dotGiff"   # the maintainer's account; set "owner" (or --owner) to your own
BRANCH = "main"
MAX_MB = 10
NET_TIMEOUT = 60            # seconds for a fetch / small push; pushes get more per byte (slow hotspot)
BYTES_PER_S = 20_000        # worst-case upload rate assumed when scaling a push's time limit
LOCK_STALE_S = 30 * 60      # Windows only (no PID check): a lock whose heartbeat stopped this long ago is stale
HEARTBEAT_S = 60            # the lock holder touches the lock this often
GIT_LOCK_STALE_S = 10 * 60  # a .git/*.lock this old (or from before the boot) is from a sync that was cut off
GROUP_BYTES = 20_000_000    # at most this much per commit/push, so one push's limit stays well under MAX_SECONDS
MAX_SECONDS = 1500          # `sync --max-seconds` default for the boot retry (pi/autostart.sh backstop: 1800 s)
PRIVATE_TTL = 20 * 3600     # re-check that the repo is private about once a day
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
def parse_remote(url):
    """("github", owner, repo) for the SSH forms on exactly github.com, ("local", None, name) for a local path
    or file:// URL, None for anything else (HTTPS, other hosts, ssh-config aliases, ...)."""
    u = (url or "").strip()
    if not u:
        return None
    m = (re.fullmatch(r"git@github\.com:([\w.-]+)/([\w.-]+?)(?:\.git)?/?", u, re.I)
         or re.fullmatch(r"ssh://git@github\.com(?::22)?/([\w.-]+)/([\w.-]+?)(?:\.git)?/?", u, re.I))
    if m:
        return ("github", m.group(1), m.group(2))
    if re.match(r"^[a-z][a-z0-9+.-]*://", u, re.I):
        pr = urlparse(u)
        if pr.scheme.lower() != "file" or pr.netloc not in ("", "localhost"):
            return None
        path = unquote(pr.path)
    elif re.match(r"^[A-Za-z]:[\\/]", u) or not re.match(r"^[^/\\]*:", u):
        path = u                 # a Windows drive path, or no "host:" before the first slash: a local path
    else:
        return None              # scp-style on another host or an ssh-config alias
    name = re.split(r"[/\\]", path.rstrip("/\\"))[-1]
    return ("local", None, name.removesuffix(".git"))


def is_github(url):
    p = parse_remote(url)
    return bool(p) and p[0] == "github"


def is_devlog_remote(url, owner=DEFAULT_OWNER):
    """True only for a repo named car-diag-devlog: over SSH on exactly github.com and owned by `owner`, or a
    local path / file:// URL (tests, a USB disk)."""
    p = parse_remote(url)
    if not p or p[2] != REPO_NAME:
        return False
    return p[0] == "local" or p[1].lower() == (owner or "").lower()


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


def clean_env(**kv):
    """os.environ without inherited GIT_* variables (GIT_DIR, GIT_WORK_TREE, GIT_INDEX_FILE, ... from a hook or
    a shell would point git at another repo), without the global/system git config, no prompts; plus kv."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    env.update(kv)
    return env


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
                           capture_output=True, env=clean_env())
        if r.returncode != 0:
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


def vehicle_dirs(root):
    """Owned cars: dirs right under vehicles/ with a profile.md (symlinks followed; prospects/ skipped). Never
    the folder a command runs in: examples/<slug> is tracked in the public repo and may share a real car's slug."""
    out = {}
    root = Path(root)
    if root.is_dir():
        for d in sorted(root.iterdir()):
            if d.name.startswith(".") or d.name == "prospects" or not d.is_dir():
                continue
            if (d / "profile.md").is_file():
                out[d.name] = d
    return out


def targets(tree=None):
    """[(label, source dir, repo prefix)]: devlog/ first, then each car under vehicles/, then each car only in
    the repo (`tree`: profiles/<slug>/ with no vehicles/<slug>/profile.md here; `cloud pull` creates it)."""
    t = [("devlog", devlog_root(), "devlog")] if devlog_root().is_dir() or any(
        k.startswith("devlog/") for k in (tree or {})) else []
    cars = vehicle_dirs(vehicles_root())
    for slug, d in cars.items():
        t.append((slug, d, f"profiles/{slug}"))
    for slug in sorted({k.split("/")[1] for k in (tree or {}) if k.startswith("profiles/") and k.count("/") >= 2}):
        if slug not in cars and not slug.startswith(".") and slug != "prospects":
            t.append((slug, vehicles_root() / slug, f"profiles/{slug}"))
    return t


_TRACKED = []


def _public_tracked():
    """Real paths of the files this public checkout tracks (`git ls-files`), cached per process."""
    if not _TRACKED:
        names = set()
        if (ROOT / ".git").exists():
            r = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z"], capture_output=True, env=clean_env())
            if r.returncode != 0:
                raise StateError("can't list the public checkout's tracked files (git ls-files failed)")
            names = {os.path.realpath(ROOT / n) for n in r.stdout.decode("utf-8", "replace").split("\0") if n}
        _TRACKED.append(names)
    return _TRACKED[0]


def writable(path):
    """May sync write this path? Outside this checkout: yes. Inside: only if git doesn't track it and
    .gitignore keeps it out (vehicles/*, devlog/*), so a pull can never put private files in the public repo."""
    rp = os.path.realpath(path)
    try:
        rel = Path(rp).relative_to(os.path.realpath(ROOT))
    except ValueError:
        return True
    if not (ROOT / ".git").exists():
        return True
    if rp in _public_tracked():
        return False
    r = subprocess.run(["git", "-C", str(ROOT), "check-ignore", "-q", "--no-index", rel.as_posix()],
                       capture_output=True, env=clean_env())
    return r.returncode == 0


def _skipped(rel_parts, name):
    return name in SKIP_NAMES or name.endswith(".remote") or any(x.startswith(".") for x in rel_parts)


def files(src):
    """Files to sync under src: no dot-files, no .remote side files, nothing the public checkout tracks
    (devlog/README.md)."""
    src = Path(src)
    tracked = _public_tracked()
    for p in sorted(src.rglob("*")):
        if p.is_file() and not _skipped(p.relative_to(src).parts, p.name) and os.path.realpath(p) not in tracked:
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
    # No global or system git config: an insteadOf / pushInsteadOf, hooksPath or credential helper there can't
    # redirect or run anything for the clone (its own .git/config is checked by check_clone). No inherited GIT_*
    # variables: a GIT_DIR from a hook or shell would point every step at another repo (the public checkout).
    env = clean_env()
    ssh = ["ssh", "-F", f'"{os.devnull}"']   # no ~/.ssh/config: it can't add a personal key or remap the host
    if s.get("key"):
        ssh += ["-i", f'"{s["key"]}"', "-o", "IdentitiesOnly=yes"]
    ssh += ["-o", "BatchMode=yes", "-o", "ConnectTimeout=15"]
    if is_github(s.get("remote")):
        ssh += ["-o", "StrictHostKeyChecking=yes", "-o", f'UserKnownHostsFile="{KNOWN_HOSTS}"']
    env["GIT_SSH_COMMAND"] = " ".join(ssh)
    return env


GIT_C = ["-c", "core.autocrlf=false", "-c", "core.safecrlf=false", "-c", "core.quotepath=false"]


def _kill_tree(proc):
    try:
        if IS_WIN:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, timeout=30)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, subprocess.TimeoutExpired):
        pass
    try:
        proc.kill()
    except OSError:
        pass


def _run(argv, cwd=None, env=None, input=None, timeout=None, text=True):
    """subprocess.run in its own process group: on a timeout (or Ctrl-C) the whole group is killed, so git's
    children (ssh, git-remote-https, pack-objects) never outlive it. Raises TimeoutExpired."""
    kw = dict(cwd=cwd, env=env, stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=text)
    if IS_WIN:
        kw["creationflags"] = 0x00000200 | 0x08000000   # CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
    else:
        kw["start_new_session"] = True
    proc = subprocess.Popen(argv, **kw)
    try:
        out, err = proc.communicate(input, timeout=timeout)
    except BaseException:
        _kill_tree(proc)
        try:
            proc.communicate(timeout=10)
        except (subprocess.TimeoutExpired, ValueError, OSError):
            pass
        raise
    return subprocess.CompletedProcess(argv, proc.returncode, out, err)


def git(s, *args, net=False, check=True, cwd=None, timeout=None, env=None, stdin=None):
    """Run git in the clone. net=True: a network step with a time limit; failure raises NetError."""
    e = git_env(s)
    e.update(env or {})
    try:
        r = _run(["git", *GIT_C, *args], cwd=str(cwd or s["clone"]), env=e, input=stdin,
                 timeout=timeout or (NET_TIMEOUT if net else 120))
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


def _blob(s, sha):
    """A blob's bytes (fetched on demand in the partial clone: a network step)."""
    try:
        r = _run(["git", *GIT_C, "cat-file", "blob", sha], cwd=str(s["clone"]), env=git_env(s),
                 timeout=NET_TIMEOUT * 5, text=False)
    except subprocess.TimeoutExpired as ex:
        raise NetError(f"git cat-file timed out after {ex.timeout:.0f} s") from ex
    except OSError as ex:
        raise StateError(f"git cat-file: {ex}") from ex
    if r.returncode != 0:
        raise NetError(f"git cat-file {sha[:10]}: {r.stderr.decode(errors='replace').strip()}")
    return r.stdout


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


def anon_ls_remote(owner):
    """Ask GitHub anonymously over HTTPS whether <owner>/car-diag-devlog can be read without credentials.
    Returns ("public" | "private" | "offline", detail). No config, credential helper, askpass or prompt can
    lend it credentials (HOME and the global/system config are emptied)."""
    url = f"https://github.com/{owner}/{REPO_NAME}"
    with tempfile.TemporaryDirectory() as home:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "SSH_ASKPASS"))}
        env.update(HOME=home, XDG_CONFIG_HOME=home, USERPROFILE=home, GIT_CONFIG_NOSYSTEM="1",
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="", SSH_ASKPASS="",
                   GCM_INTERACTIVE="never")
        try:
            r = _run(["git", "-c", "credential.helper=", "-c", "core.askPass=", "ls-remote", url],
                     cwd=home, env=env, timeout=20)
        except subprocess.TimeoutExpired:
            return "offline", "timed out"
        except OSError as ex:
            return "offline", str(ex)
    if r.returncode == 0:
        return "public", url
    err = (r.stderr or "").strip()
    # Only GitHub's clear answers count as private: "Repository not found" or a request for credentials. Anything
    # else (DNS, TLS, proxy, 5xx, rate limit) is "offline": not cached, the push stays queued.
    if re.search(r"Repository not found|could not read Username|Authentication failed|"
                 r"requested URL returned error: 401", err, re.I):
        return "private", ""
    return "offline", (err.splitlines() or ["no answer"])[-1]


def check_private(s, st, paths, log=print):
    """Refuse (StateError) when the github.com repo answers an anonymous ls-remote, i.e. it's public. Cached in
    the state file for PRIVATE_TTL; offline, the last "private" answer stands; never checked: NetError (queued)."""
    p = parse_remote(s["remote"])
    if not p or p[0] != "github":
        return
    owner = p[1]
    c = st.get("private_check") if isinstance(st.get("private_check"), dict) else {}
    same = str(c.get("owner", "")).lower() == owner.lower()
    if same and c.get("result") == "private" and time.time() - float(c.get("at", 0)) < PRIVATE_TTL:
        return
    res, why = anon_ls_remote(owner)
    if res in ("public", "private"):
        st["private_check"] = {"owner": owner, "result": res, "at": time.time()}
        save_state(paths, st)
    if res == "public":
        raise StateError(f"{why} can be read by anyone (it's PUBLIC): refusing to push. Make it private on "
                         "GitHub (Settings → General → Danger Zone → Change visibility), then sync again")
    if res == "offline":
        if same and c.get("result") == "private":
            log(f"Repo sync: couldn't re-check that {owner}/{REPO_NAME} is private ({why}); last check said private")
            return
        raise NetError(f"couldn't check that {owner}/{REPO_NAME} is private ({why})")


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


def path_history(s, repo):
    """The blobs origin/main has had at `repo`, oldest first (from tree history: no blob is fetched)."""
    out = git(s, "log", "--format=", "--raw", "--no-abbrev", "--no-renames", "--reverse", f"origin/{BRANCH}",
              "--", repo, check=False).stdout
    blobs = []
    for line in out.splitlines():
        if line.startswith(":"):
            parts = line.split("\t", 1)[0].split()
            if len(parts) >= 4 and set(parts[3]) != {"0"} and parts[3] not in blobs:
                blobs.append(parts[3])
    return blobs


def path_blobs(s, repo):
    """Every blob origin/main has had at `repo`."""
    return set(path_history(s, repo))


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
    tmp = paths["queue"].with_name(f"{paths['queue'].name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(q, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, paths["queue"])


def _read_json(path):
    try:
        q = json.loads(Path(path).read_text(encoding="utf-8"))
        return q if isinstance(q, dict) else {}
    except (OSError, ValueError):
        return {}


def finish_queue(paths, t0):
    """At the end of a sync round: clear the queue marker unless someone asked for a sync after `t0`. The marker
    is first claimed by an atomic rename, so a request written meanwhile (write_queue from a "busy" sync) lands in
    a fresh marker and is never deleted. True = cleared, done; False = asked again: run another round."""
    claim = paths["queue"].with_name(f"{paths['queue'].name}.claimed.{os.getpid()}")
    try:
        os.replace(paths["queue"], claim)
    except FileNotFoundError:
        return not paths["queue"].exists()
    q = _read_json(claim)
    if float(q.get("requested_at", 0) or 0) > t0:
        if not paths["queue"].exists():
            os.replace(claim, paths["queue"])   # put it back: the next round's write_queue keeps the request
        else:
            claim.unlink(missing_ok=True)
        return False
    claim.unlink(missing_ok=True)
    return not paths["queue"].exists()   # one written while we held the claim: go again


TMP_STALE_S = 10 * 60


def clean_tmp(s):
    """Remove what a cut-off sync left behind: .<file>.sync-tmp in the synced folders (only lock holders write
    those, and we hold the lock) and <clone>.*.tmp / .claimed.* older than 10 min (write_queue's run outside
    the lock)."""
    dirs = [src for _l, src, _p in targets()]
    for d in dirs:
        d = Path(d)
        if d.is_dir():
            for q in d.rglob(".*.sync-tmp"):
                if writable(q):
                    q.unlink(missing_ok=True)
    c = s["clone"]
    if c.parent.is_dir():
        for q in c.parent.glob(c.name + ".*"):
            if (q.name.endswith(".tmp") or ".claimed." in q.name) and q.is_file():
                try:
                    if time.time() - q.stat().st_mtime > TMP_STALE_S:
                        q.unlink()
                except OSError:
                    pass


# ------------------------------------------------------------------------------------------ check
def classify(s, tree=None):
    """Per target, what differs between here and origin/main as last fetched (no network):
      pending   [{"rel", "reason": "new"|"changed", "path", "repo", "blob", "size"}]  changed here: push
      remote    [{"rel", "reason": "changed elsewhere"|"new elsewhere", "path", "repo", "blob"}]  pull
      conflicts [{"rel", "path", "repo", "local", "base", "remote_blob"}]  changed here and elsewhere since
                our last push or pull: merged by sync / pull when it can be, else left for `cloud resolve`
      oversize  [{"rel", "size", "path", "why": "too big"|"audio/video"}]  never pushed: copy by hand
      synced    [(repo path, blob)]  the same on both sides"""
    require(s)
    tree = remote_tree(s) if tree is None else tree
    st = load_state(state_paths(s))
    base, inflight = st["base"], st.get("inflight") or {}
    out = []
    for label, src, prefix in targets(tree):
        it = {"label": label, "prefix": prefix, "src": src, "pending": [], "remote": [], "conflicts": [],
              "oversize": [], "synced": []}
        seen = set()
        for p in files(src):
            rel = p.relative_to(src).as_posix()
            repo = f"{prefix}/{rel}"
            seen.add(repo)
            size = p.stat().st_size
            r, b = tree.get(repo), base.get(repo)
            f = inflight.get(repo)
            if r is not None and f == r:
                b = r   # our own push that got there though we never heard back (timeout, power cut)
            elif r is not None and f and b != r and f != b and f in path_blobs(s, repo):
                b = f   # it got there and the repo has moved on since: ours is the base, not a conflict
            media = p.suffix.lower() in MEDIA and not s["include_media"]
            if media or size > s["max_mb"] * 1e6:
                if not (r and r == blob_sha(p)):
                    it["oversize"].append({"rel": rel, "size": size, "path": p,
                                           "why": "audio/video" if media else "too big"})
                continue
            loc = blob_sha(p)
            x = {"rel": rel, "path": p, "repo": repo, "blob": loc, "size": size, "local": loc}
            if r == loc:
                it["synced"].append((repo, loc))
            elif r is None:
                it["pending"].append({**x, "reason": "new"})
            elif b == r:
                it["pending"].append({**x, "reason": "changed"})
            elif b == loc:
                it["remote"].append({**x, "blob": r, "reason": "changed elsewhere"})
            else:
                it["conflicts"].append({**x, "base": b, "remote_blob": r})
        for repo, r in tree.items():   # only in the repo: made elsewhere (or deleted here after a push)
            if repo.startswith(prefix + "/") and repo not in seen:
                rel = repo[len(prefix) + 1:]
                parts = rel.split("/")
                if _skipped(parts, parts[-1]) or base.get(repo) == r:
                    continue   # we pushed or pulled it and it's gone here since: leave it, never delete
                it["remote"].append({"rel": rel, "path": Path(src) / rel, "repo": repo, "blob": r,
                                     "local": None, "reason": "new elsewhere"})
        out.append(it)
    return out


# ------------------------------------------------------------------------------------------ sync
_BOOT = []


def _boot_time():
    """When this computer last booted (epoch seconds), or None if unknown. A lock older than that is stale even
    if its PID now belongs to another process."""
    if _BOOT:
        return _BOOT[0]
    t = None
    try:
        with open("/proc/stat") as f:
            for line in f:
                if line.startswith("btime "):
                    t = float(line.split()[1])
    except OSError:
        pass
    if t is None and sys.platform == "darwin":
        try:
            m = re.search(r"sec = (\d+)", subprocess.run(["sysctl", "-n", "kern.boottime"], capture_output=True,
                                                         text=True, timeout=5).stdout)
            t = float(m.group(1)) if m else None
        except (OSError, subprocess.TimeoutExpired):
            pass
    if t is None and IS_WIN:
        try:
            import ctypes
            k = ctypes.windll.kernel32
            k.GetTickCount64.restype = ctypes.c_uint64
            t = time.time() - k.GetTickCount64() / 1000
        except (OSError, AttributeError):
            pass
    _BOOT.append(t)
    return t


def _lock_stale(text, mtime):
    try:
        pid, t = text.split()[:2]
        pid, t = int(pid), float(t)
    except ValueError:
        return time.time() - mtime > 60   # half-written by a process that just made it: leave it a minute
    boot = _boot_time()
    if boot is not None and t < boot - 5:
        return True                       # from before the last boot: its PID may be someone else's now
    if IS_WIN:                            # no PID check here: a holder touches the lock every HEARTBEAT_S
        return time.time() - mtime > LOCK_STALE_S
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True                       # its process is gone (killed, crashed)
    except OSError:
        pass                              # alive, someone else's
    return False                          # alive: never stale by age alone (a slow push is still a push)


_BEAT = {}


def _heartbeat(f):
    stop = threading.Event()

    def beat():
        while not stop.wait(HEARTBEAT_S):
            try:
                os.utime(f)
            except OSError:
                pass
    threading.Thread(target=beat, daemon=True).start()
    _BEAT[str(f)] = stop


def _unlock(paths):
    stop = _BEAT.pop(str(paths["lock"]), None)
    if stop:
        stop.set()
    paths["lock"].unlink(missing_ok=True)


def _lock(paths):
    """Take <clone>.lock (O_CREAT|O_EXCL). A stale one is taken over by an atomic rename to a name only this
    process uses, then checked: if it isn't the lock we judged stale (another process took it over in between),
    it's put back and we report busy."""
    f = paths["lock"]
    f.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(3):
        try:
            fd = os.open(f, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, f"{os.getpid()} {time.time():.0f}\n".encode())
            os.close(fd)
            _heartbeat(f)
            return True
        except FileExistsError:
            pass
        try:
            text, mtime = f.read_text(), f.stat().st_mtime
        except FileNotFoundError:
            continue
        except OSError:
            return False
        if not _lock_stale(text, mtime):
            return False
        grab = f.with_name(f"{f.name}.stale.{os.getpid()}")
        try:
            os.replace(f, grab)
        except FileNotFoundError:
            continue                      # someone else took it over first: try again
        except OSError:
            return False
        try:
            got = grab.read_text()
        except OSError:
            got = None
        if got != text:                   # we moved a fresh lock, not the stale one: give it back
            try:
                fd = os.open(f, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, (got or "").encode())
                os.close(fd)
            except OSError:
                pass
            grab.unlink(missing_ok=True)
            return False
        grab.unlink(missing_ok=True)
    return False


def _clear_git_locks(s):
    """A .git/*.lock from a sync that was cut off (power cut, kill -9) would block every later one. Removed only
    when it's from before the last boot or older than GIT_LOCK_STALE_S (our git steps take seconds; a push has
    no lock file that lasts), never a live one."""
    g = s["clone"] / ".git"
    if not g.is_dir():
        return
    boot = _boot_time()
    for p in g.rglob("*.lock"):
        try:
            m = p.stat().st_mtime
            if (boot is not None and m < boot - 5) or time.time() - m > GIT_LOCK_STALE_S:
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


def _side(path):
    return path.with_name(path.name + ".remote")


def _replace(path, data, expect):
    """Write `data` to `path` atomically, but only if the file is still what we read (`expect` = its blob id,
    None = it must not exist): re-hashed right before the rename. Returns False if it changed meanwhile.
    Refuses (StateError) a path the public checkout tracks or doesn't ignore."""
    if not writable(path):
        raise StateError(f"refusing to write {path}: it's in the public car-diag checkout (tracked or not git-ignored)")
    if (blob_sha(path) if path.is_file() else None) != expect:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name("." + path.name + ".sync-tmp")
    tmp.write_bytes(data)
    if (blob_sha(path) if path.is_file() else None) != expect:
        tmp.unlink(missing_ok=True)
        return False
    os.replace(tmp, path)
    return True


def merge_file(local, base, remote, union=False):
    """3-way merge with `git merge-file -p`. Returns (merged bytes, clean)."""
    with tempfile.TemporaryDirectory() as t:
        names = []
        for name, data in (("here", local), ("base", base), ("repo", remote)):
            q = Path(t) / name
            q.write_bytes(data)
            names.append(str(q))
        r = subprocess.run(["git", "merge-file", "-p", *(["--union"] if union else []),
                            "-L", "here", "-L", "last synced", "-L", "repo", *names],
                           capture_output=True, timeout=60, env=clean_env())
    if r.returncode < 0 or r.returncode > 127:
        raise StateError(f"git merge-file: {r.stderr.decode(errors='replace').strip()}")
    return r.stdout, r.returncode == 0


HISTORY_TRIES = 3      # no base: at most this many old versions are fetched and tried as one
HISTORY_KEEP = 0.6     # ... and one is used only if this copy still has this share of its lines


def _history_base(s, repo, local, r):
    """No base blob (a second machine's first sync, lost state): the oldest version in the path's history that
    this copy plausibly grew from (it still has most of that version's lines), else None. Never the repo's
    current blob: that would make this copy win outright."""
    have = set(local.splitlines())
    for h in [b for b in path_history(s, repo) if b != r][:HISTORY_TRIES]:
        old = _blob(s, h)
        lines = [ln for ln in old.splitlines() if ln.strip()]
        if b"\0" in old or not lines:
            continue
        if sum(ln in have for ln in lines) >= HISTORY_KEEP * len(lines):
            return old
    return None


def merge_text(local, base, remote, union=False):
    """Merge one text file changed on both sides. base None = no common version known. Returns (merged bytes,
    how) or (None, None) when it can't be merged safely.
      both appended:  base is a prefix of both sides → base + the repo's additions + this machine's
      no base:        one side is the other plus lines at the start or end → the longer side; else no merge
      otherwise:      git merge-file (--union for devlog logs), clean only"""
    if base is None:
        for a, b in ((local, remote), (remote, local)):
            if a.startswith(b) or a.endswith(b):
                return a, "one side had everything the other had"
        return None, None
    if (not base or base.endswith(b"\n")) and local.startswith(base) and remote.startswith(base):
        add_r, add_l = remote[len(base):], local[len(base):]
        if add_r and add_l and not add_r.endswith(b"\n"):
            add_r += b"\n"
        return base + add_r + add_l, "both added lines at the end, both kept"
    merged, clean = merge_file(local, base, remote, union)
    return (merged, "both kept" if union else "edits in different places") if clean else (None, None)


def _union_ok(it, x):
    """devlog/*.md are append-style logs: --union keeps both machines' lines. A line edited on both machines
    is kept twice (both versions), so todo.md (check-offs) gets a normal merge instead."""
    return it["prefix"] == "devlog" and x["path"].suffix.lower() == ".md" and x["path"].name != "todo.md"


def merge_conflicts(s, items, st, paths, log=print):
    """Try to merge every conflict (see the module doc). Clean: written here, base = the repo's blob (so the
    result is pushed next). Not clean: the repo's copy goes to <file>.remote. Returns the number merged."""
    n = 0
    for it in items:
        for x in it["conflicts"]:
            path, b, r = x["path"], x["base"], x["remote_blob"]
            if not (writable(path) and writable(_side(path))):
                log(f"  left {it['label']}/{x['rel']} alone: it's in the public checkout")
                continue
            remote = _blob(s, r)
            merged = None
            if path.suffix.lower() in TEXT:
                local = path.read_bytes()
                if blob_sha(path) != x["local"]:
                    continue                                   # changed while we looked: next time
                base = _blob(s, b) if b else _history_base(s, x["repo"], local, r)
                if b"\0" not in local + (base or b"") + remote:
                    merged, how = merge_text(local, base, remote, _union_ok(it, x))
            if merged is not None and _replace(path, merged, x["local"]):
                st["base"][x["repo"]] = r
                (st.get("inflight") or {}).pop(x["repo"], None)
                save_state(paths, st)
                _side(path).unlink(missing_ok=True)
                n += 1
                log(f"  merged {it['label']}/{x['rel']} (changed here and in the repo: {how})")
                continue
            side = _side(path)
            if not side.is_file() or blob_sha(side) != r:
                tmp = side.with_name("." + side.name + ".sync-tmp")
                tmp.write_bytes(remote)
                os.replace(tmp, side)
    return n


class OutOfTime(Exception):
    """`--max-seconds` would be passed by the next push: stop before it, leave the rest queued."""


def push_groups(pend):
    """[(is_text, [items])]: text first, then other files, each cut into groups of at most GROUP_BYTES (a file
    is at most max_mb, so every group's push limit stays well under MAX_SECONDS)."""
    out = []
    for is_text in (True, False):
        cur, size = [], 0
        for x in pend:
            if (x["path"].suffix.lower() in TEXT) != is_text:
                continue
            if cur and size + x["size"] > GROUP_BYTES:
                out.append((is_text, cur))
                cur, size = [], 0
            cur.append(x)
            size += x["size"]
        if cur:
            out.append((is_text, cur))
    return out


def _push_round(s, url, message, st, paths, log, deadline=None):
    """fetch → classify → merge → push text, then the rest, in groups, each its own commit. Returns files pushed
    and conflicts. Raises OutOfTime before a push that wouldn't finish by `deadline`."""
    git(s, "fetch", "-q", "origin", net=True)
    items = classify(s)
    if any(it["conflicts"] for it in items) and merge_conflicts(s, items, st, paths, log):
        items = classify(s)
    pend = [x for it in items for x in it["pending"]]
    n = 0
    for i, (is_text, group) in enumerate(push_groups(pend)):
        limit = NET_TIMEOUT + sum(x["size"] for x in group) / BYTES_PER_S
        if deadline and time.time() + limit > deadline:
            raise OutOfTime(f"{_n(len(pend) - n)} left")
        commit, blobs = _commit(s, group, message if i == 0 else
                                f"{message} ({'more text' if is_text else 'other files'})")
        check_clone(s)   # once more, right before anything leaves this machine
        inflight = st.setdefault("inflight", {})
        inflight.update({x["repo"]: b for b, x in zip(blobs, group)})
        save_state(paths, st)   # before the push: if it lands but we never hear back, next time knows it's ours
        git(s, "push", "-q", url, f"{commit}:refs/heads/{BRANCH}", net=True, timeout=limit)
        git(s, "update-ref", f"refs/remotes/origin/{BRANCH}", commit)
        for b, x in zip(blobs, group):
            st["base"][x["repo"]] = b
            inflight.pop(x["repo"], None)
        save_state(paths, st)
        n += len(group)
        log(f"Repo sync: pushed {len(group)} {'text ' if is_text else ''}file{'' if len(group) == 1 else 's'}")
    for it in items:
        for repo, b in it["synced"]:
            st["base"][repo] = b
            (st.get("inflight") or {}).pop(repo, None)
    save_state(paths, st)
    return n, [f"{it['label']}/{x['rel']}" for it in items for x in it["conflicts"]]


def sync(s, message=None, if_queued=False, log=print, max_seconds=None):
    """Push devlog/ and every car. Returns "pushed" / "up to date" / "conflicts" (pushed what it could, some
    files need `cloud resolve`) / "queued" (network) / "failed" (local error, also queued) / "busy" / "idle"
    (if_queued and nothing queued). max_seconds: never start a push that wouldn't finish in time (the boot
    retry); what's left stays queued. Raises StateError when the settings are unsafe (nothing is touched then)."""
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
    deadline = time.time() + max_seconds if max_seconds else None
    t0, done = time.time(), False
    try:
        for _ in range(3):
            t0 = time.time()
            write_queue(paths, message, started_at=t0)   # stays until this sync finishes: a cut-off one is retried
            _clear_git_locks(s)
            clean_tmp(s)
            try:
                st = load_state(paths)
                check_private(s, st, paths, log)
                url = _ensure_clone(s)
                try:
                    n, conflicts = _push_round(s, url, message, st, paths, log, deadline)
                except Rejected:   # pushed elsewhere meanwhile
                    n, conflicts = _push_round(s, url, message, st, paths, log, deadline)
            except OutOfTime as ex:
                write_queue(paths, message, error=f"stopped at the time limit ({ex})")
                log(f"Repo sync: stopped at the time limit, {ex}; queued for the next drive stop, boot or `cloud sync`.")
                return "queued"
            except NetError as ex:
                write_queue(paths, message, error=str(ex))
                log(f"Repo sync: no connection ({ex}); queued, retried at the next drive stop, boot or `cloud sync`.")
                return "queued"
            except StateError as ex:
                write_queue(paths, message, error=str(ex))
                log(f"Repo sync: failed ({ex}); queued, retried at the next drive stop, boot or `cloud sync`.")
                return "failed"
            if not finish_queue(paths, t0):   # someone asked while we ran: go again
                message = (read_queue(paths) or {}).get("message") or message
                continue
            done = True
            if conflicts:
                log(f"Repo sync: pushed {n}; {len(conflicts)} conflict(s) left alone (changed here and in the repo, "
                    "couldn't merge): " + ", ".join(conflicts[:10]) + ". The repo's copy is next to each as "
                    "<file>.remote: merge by hand, then `cloud resolve <file> --keep-local` (or --take-remote)")
                return "conflicts"
            log(f"Repo sync: {'done, ' + str(n) + ' pushed' if n else 'up to date'} ({REPO_NAME}, {message!r})")
            return "pushed" if n else "up to date"
        log("Repo sync: more was asked for while it ran, three times over; still queued (`cloud sync` again).")
        return "queued"
    finally:
        _unlock(paths)
        if done:
            _after_lock(s, paths, t0)   # asked for after our last check, before the unlock: run it now


def _after_lock(s, paths, t0):
    """A sync asked for while pull / resolve held the lock went "busy" and queued: run it now."""
    q = read_queue(paths)
    if q and float(q.get("requested_at", 0) or 0) >= t0:
        try:
            spawn_background(s, q.get("message"), if_queued=True)
        except OSError:
            pass


def pull(s, log=print):
    """Bring in files changed elsewhere where the local copy is unchanged since our last push or pull (cars only
    in the repo included), and merge text changed on both sides. Returns (pulled, conflicts). Raises NetError /
    StateError."""
    require(s)
    paths = state_paths(s)
    t0 = time.time()
    if not _lock(paths):
        raise StateError("a sync is running; try again in a minute")
    try:
        _clear_git_locks(s)
        clean_tmp(s)
        st = load_state(paths)
        _ensure_clone(s)
        git(s, "fetch", "-q", "origin", net=True)
        items = classify(s)
        merged = merge_conflicts(s, items, st, paths, log) if any(it["conflicts"] for it in items) else 0
        if merged:
            items = classify(s)
        pulled = 0
        for it in items:
            for x in it["remote"]:
                if not writable(x["path"]):
                    log(f"  refused {it['label']}/{x['rel']}: {x['path']} is in the public checkout")
                    continue
                try:
                    done = _replace(x["path"], _blob(s, x["blob"]), x["local"])
                except subprocess.TimeoutExpired as ex:
                    raise NetError(f"timed out reading {x['repo']}") from ex
                if not done:
                    log(f"  skipped {it['label']}/{x['rel']}: changed here while pulling (next pull or sync merges it)")
                    continue
                st["base"][x["repo"]] = x["blob"]
                (st.get("inflight") or {}).pop(x["repo"], None)
                pulled += 1
                log(f"  pulled {it['label']}/{x['rel']} ({x['reason']})")
            for repo, b in it["synced"]:
                st["base"][repo] = b
        save_state(paths, st)
        conflicts = [f"{it['label']}/{x['rel']}" for it in items for x in it["conflicts"]]
        if merged:
            log(f"  {_n(merged)} merged here: `cloud sync` pushes the result")
        return pulled, conflicts
    finally:
        _unlock(paths)
        _after_lock(s, paths, t0)


def resolve(s, file, keep_local, log=print):
    """Settle one file changed here and in the repo. keep_local: this copy wins (base = the repo's blob, so the
    next sync pushes it over the repo's). Else the repo's copy (as last fetched) replaces this one. Either way
    <file>.remote goes."""
    require(s)
    paths = state_paths(s)
    p = Path(file)
    if p.name.endswith(".remote"):
        p = p.with_name(p.name[:-len(".remote")])
    p = Path(os.path.abspath(p))
    t0 = time.time()
    if not _lock(paths):
        raise StateError("a sync is running; try again in a minute")
    try:
        tree = remote_tree(s)
        repo = None
        for _label, src, prefix in targets(tree):
            try:
                rel = Path(os.path.realpath(p)).relative_to(os.path.realpath(src)).as_posix()
            except ValueError:
                continue
            repo = f"{prefix}/{rel}"
            break
        if repo is None:
            raise StateError(f"{file} isn't in devlog/ or a car folder under vehicles/ that syncs")
        r = tree.get(repo)
        if r is None:
            raise StateError(f"{repo} isn't in the repo (as last fetched): nothing to resolve; `cloud sync` pushes it")
        st = load_state(paths)
        if keep_local:
            if not p.is_file():
                raise StateError(f"{p} doesn't exist here: use --take-remote")
            b, loc = st["base"].get(repo), blob_sha(p)
            if loc == r:
                raise StateError(f"{repo} is the same here and in the repo: nothing to resolve")
            if not _side(p).is_file() and not (b != r and loc != b):
                why = ("only the repo's copy changed since the last sync: `cloud pull` takes it" if loc == b else
                       "only this copy changed: `cloud sync` pushes it")
                raise StateError(f"{repo} isn't a conflict ({why}); --keep-local would push this copy over "
                                 "the repo's")
            st["base"][repo] = r
            msg = "kept this copy: the next `cloud sync` pushes it"
        else:
            if not _replace(p, _blob(s, r), blob_sha(p) if p.is_file() else None):
                raise StateError(f"{p} changed while resolving; run it again")
            st["base"][repo] = r
            msg = "took the repo's copy"
        (st.get("inflight") or {}).pop(repo, None)
        save_state(paths, st)
        _side(p).unlink(missing_ok=True)
        log(f"Repo sync: {repo}: {msg}")
    finally:
        _unlock(paths)
        _after_lock(s, paths, t0)


LOG_MAX = 1_000_000   # <clone>.log rotates to <clone>.log.1 past this


def spawn_background(s, message=None, if_queued=False, max_seconds=None):
    """Run `cloud sync` detached (survives drive stop and SSH drops); output appended to <clone>.log."""
    paths = state_paths(s)
    paths["log"].parent.mkdir(parents=True, exist_ok=True)
    try:
        if paths["log"].stat().st_size > LOG_MAX:
            os.replace(paths["log"], paths["log"].with_name(paths["log"].name + ".1"))
    except OSError:
        pass
    argv = ([sys.executable, str(Path(__file__).resolve()), "sync"] + (["--message", message] if message else [])
            + (["--if-queued"] if if_queued else []) + (["--max-seconds", str(max_seconds)] if max_seconds else []))
    with open(paths["log"], "ab") as out:
        out.write(f"--- {datetime.now():%Y-%m-%d %H:%M:%S} sync\n".encode())
        kw = dict(stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                  cwd=str(ROOT), env=dict(os.environ, PYTHONUNBUFFERED="1"))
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
        print(f"{indent}{x['rel']} (CONFLICT: changed here and in the repo; `cloud sync` merges it if it can, "
              f"else the repo's copy is in {x['path'].name}.remote: `cloud resolve`)")
    for x in it["remote"][:limit]:
        print(f"{indent}{x['rel']} ({x['reason']}: `cloud pull`)")
    if it["oversize"]:
        print(f"{indent}not pushed ({len(it['oversize'])}): "
              + ", ".join(f"{x['rel']} ({_mb(x['size'])}, {x['why']})" for x in it["oversize"]) + "; copy by hand")


def drive_stop_line(message=None):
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
        spawn_background(s, message or default_message())
    except OSError as ex:
        return f"Repo sync: couldn't start the push ({ex}); run `cloud sync`"
    return f"Repo sync: pushing devlog/ and the cars to {REPO_NAME} in the background (`cloud status` shows the result)"


def status(s):
    if not s["setup"]:
        print(f"Repo sync: {NOT_SET_UP}")
        return
    print(f"Repo sync: {s['remote']}" + (f" (key {s['key']})" if s["key"] else ""))
    paths = state_paths(s)
    q = read_queue(paths)
    if q:
        print(f"Queued:     since {q.get('since', '?')}"
              + (f", last error: {q['error']}" if q.get("error") else "") + "; `cloud sync` retries now")
    c = classify(s)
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


def pending_cmd(a, s, focus=None):
    """Exit PENDING_EXIT if anything is to push (or conflicts), OVERSIZE_EXIT if only never-pushed files are
    left, else 0. Not set up: a note, exit 0 (nothing is configured to check)."""
    if not s["setup"]:
        if a.json:
            print(json.dumps({"done": True, "setup": False, "note": NOT_SET_UP}))
        else:
            print(f"Repo sync: {NOT_SET_UP}")
        return 0
    c = classify(s)
    if not a.all and focus:   # run in vehicles/<slug>: this car and devlog
        c = [x for x in c if x["label"] in ("devlog", focus)]
    total = sum(len(x["pending"]) + len(x["conflicts"]) for x in c)
    big = sum(len(x["oversize"]) for x in c)
    if a.json:
        for x in c:
            for p in x["pending"]:
                print(json.dumps({"target": x["label"], "rel": p["rel"], "reason": p["reason"]}))
            for p in x["conflicts"]:
                print(json.dumps({"target": x["label"], "rel": p["rel"], "reason": "conflict"}))
            for p in x["remote"]:   # newer in the repo: not pending here (`cloud pull`)
                print(json.dumps({"target": x["label"], "rel": p["rel"], "reason": p["reason"]}))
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
    if a.remote:
        remote = a.remote
    elif a.owner or not cfg.get("remote"):
        remote = f"git@github.com:{owner}/{REPO_NAME}.git"
    else:
        remote = cfg["remote"]   # e.g. `setup --key` again later keeps an earlier custom --remote
    if not is_devlog_remote(remote, owner):
        sys.exit(f"cloud setup: refusing {remote!r}: the remote must be {owner}'s private {REPO_NAME} repo")
    key = os.path.expanduser(a.key) if a.key else cfg.get("key")
    if key and not Path(key).is_file():
        sys.exit(f"cloud setup: no such key file: {key} (create it first: docs/raspberry-pi.md)")
    if key and Path(key).name.startswith("id_"):
        sys.exit(f"cloud setup: refusing {key}: that looks like your personal SSH key, which can push to your "
                 "other repos. Create a dedicated deploy key for car-diag-devlog only (docs/raspberry-pi.md)")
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
        paths = state_paths(s)
        check_private(s, load_state(paths), paths)
    except StateError as ex:
        sys.exit(f"cloud setup: {ex}")
    except NetError as ex:
        print(f"cloud setup: {ex}; it's checked again before each push")
    pu.save_config(sync=cfg)
    print(f"Saved in .car-diag.json: sync to {remote}" + (f" with key {key}" if key else "")
          + ". Next: ./diag run cloud sync")


def _on_term(signum, _frame):
    """SIGTERM (the boot retry's `timeout`, systemd) raises like Ctrl-C, so _run kills git's process group and
    the lock is released instead of git, ssh or pack-objects outliving us."""
    raise SystemExit(128 + signum)


def main():
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _on_term)
    ap = argparse.ArgumentParser(prog="diag <vehicle> cloud", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    sub.add_parser("pull")
    pr = sub.add_parser("resolve", help="settle a conflict: --keep-local or --take-remote")
    pr.add_argument("file")
    g = pr.add_mutually_exclusive_group(required=True)
    g.add_argument("--keep-local", action="store_true")
    g.add_argument("--take-remote", action="store_true")
    ps = sub.add_parser("sync")
    ps.add_argument("--message", help="commit message (default: devlog: <date> <HHMM>)")
    ps.add_argument("--if-queued", action="store_true", help="only when an earlier push is waiting (boot)")
    ps.add_argument("--background", action="store_true", help="start it detached and return at once")
    ps.add_argument("--max-seconds", type=float, help=f"don't start a push that wouldn't finish in time (boot: "
                    f"{MAX_SECONDS}); the rest stays queued")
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
    cwd = Path.cwd()
    focus = (cwd.name if (cwd / "profile.md").is_file()
             and os.path.realpath(cwd.parent) == os.path.realpath(vehicles_root()) else None)
    s = settings()
    try:
        if a.cmd == "status":
            status(s)
        elif a.cmd == "pending":
            sys.exit(pending_cmd(a, s, focus))
        elif a.cmd == "pull":
            try:
                n, conflicts = pull(s)
            except NetError as ex:
                sys.exit(f"cloud pull: no connection ({ex})")
            print(f"Repo sync: pulled {_n(n)}" + (f"; {len(conflicts)} CONFLICT (changed here and in the repo, "
                                                    "couldn't merge; the repo's copy is in <file>.remote): "
                                                    + ", ".join(conflicts) + ". Merge by hand, then `cloud resolve "
                                                    "<file> --keep-local` (or --take-remote)" if conflicts else ""))
            sys.exit(PENDING_EXIT if conflicts else 0)
        elif a.cmd == "resolve":
            try:
                resolve(s, a.file, a.keep_local)
            except NetError as ex:
                sys.exit(f"cloud resolve: no connection ({ex})")
        elif a.background:
            require(s)
            pid = spawn_background(s, a.message, a.if_queued, a.max_seconds)
            print(f"Repo sync: started in the background (PID {pid}); log {state_paths(s)['log']}")
        else:
            r = sync(s, a.message, a.if_queued, max_seconds=a.max_seconds)
            sys.exit({"queued": 2, "busy": 2, "failed": 1, "conflicts": PENDING_EXIT}.get(r, 0))
    except StateError as ex:   # never "up to date" from a check that couldn't run
        sys.exit(f"cloud {a.cmd}: {ex}")


if __name__ == "__main__":
    main()
