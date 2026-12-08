#!/usr/bin/env python3
"""Keep the cars and the devlog in the PRIVATE git repo dotGiff/car-diag-devlog, so another Claude session
(phone app, claude.ai, another computer) can pick a car up while the Pi or laptop is off. #104, #105.

  ./diag <vehicle> cloud status       repo, last push, queue, and the files new or changed since the last push
  ./diag <vehicle> cloud sync         push every car + devlog/ now (queued for later if the network is down)
  ./diag run cloud sync [--if-queued] [--background]
                                      the same from anywhere; --if-queued only when a push is waiting (boot);
                                      --background returns at once (drive stop), log in <clone>.log
  ./diag <vehicle> cloud pending [--json]
  ./diag run cloud pending --all      files not in the repo yet; exit 3 if any, 4 if the only ones left are
                                      too big (over max_mb, never pushed: copy by hand), 0 if none, 1 if it
                                      can't check (not set up, a broken clone, no git). pi/power.sh off uses it.
  ./diag run cloud setup --key ~/.ssh/car_diag_devlog [--remote URL] [--clone DIR] [--max-mb N]
                                      save the settings in .car-diag.json (git-ignored); creates no key

What goes where, on branch main (files are overwritten in place, git keeps the history; nothing is ever
deleted from the repo):
  devlog/<file>              ← devlog/ of this checkout (dated logs, todo.md, product-insights.md, ...)
  profiles/<slug>/<file>     ← vehicles/<slug>/ for every car with a profile.md (prospects are not synced)
Skipped: dot-files and dot-dirs (.cloud.json, logs/.drive.json, ...), .gitkeep, .DS_Store, and files over
max_mb (default 50 MB: GitHub warns at 50 MB and refuses 100 MB; long cabin recordings, phone video).

Settings (env wins over .car-diag.json "sync"): CAR_DIAG_SYNC_REMOTE / "remote" (default
git@github.com:dotGiff/car-diag-devlog.git once set up), CAR_DIAG_SYNC_KEY / "key" (the deploy key: ssh -i
<key> -o IdentitiesOnly=yes), CAR_DIAG_SYNC_CLONE / "clone" (local clone, default <repo>/.devlog-repo, git-
ignored), "max_mb". CAR_DIAG_VEHICLES / CAR_DIAG_DEVLOG move the source folders (tests).

Safety: the remote's repo name must be car-diag-devlog (checked on the setting and on the clone's origin
fetch and push URLs before every push), and the clone must be its own git repo, never this public checkout.
Network down (or another sync running): a queue marker <clone>.queue.json is written and the next sync
(drive stop, boot via pi/autostart.sh, or a manual `cloud sync`) pushes everything. Every network step has
a timeout; drive stop runs the sync in the background, so logging is never blocked.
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

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
import platform_util as pu  # noqa: E402

DEFAULT_REMOTE = "git@github.com:dotGiff/car-diag-devlog.git"
REPO_NAME = "car-diag-devlog"
BRANCH = "main"
MAX_MB = 50          # GitHub warns at 50 MB and refuses files over 100 MB
NET_TIMEOUT = 60     # seconds per network step (clone, fetch, push)
LOCK_STALE_S = 15 * 60
PENDING_EXIT = 3     # `cloud pending`: files are waiting (1 stays "the check itself failed")
OVERSIZE_EXIT = 4    # only files too big to push are left: shown, but they can't block a shutdown
SKIP_NAMES = {".gitkeep", ".DS_Store"}
IS_WIN = os.name == "nt"


class StateError(Exception):
    """Can't check or can't sync safely: not set up, a clone that isn't its own repo, a wrong remote, no git.
    Never reported as "up to date"."""


class NetError(Exception):
    """A network step failed or timed out: the sync is queued."""


class Rejected(NetError):
    """The push was refused as not a fast-forward (another machine pushed in between): fetch and try again."""


# ------------------------------------------------------------------------------------------ settings
def is_devlog_remote(url):
    """True only for a remote whose repo name is car-diag-devlog (any host, path or file URL)."""
    u = (url or "").strip().rstrip("/\\")
    if u.endswith(".git"):
        u = u[:-4]
    return bool(u) and re.split(r"[/:\\]", u)[-1] == REPO_NAME


def settings():
    """{"remote", "key", "clone", "max_mb", "setup"}. "setup" is False when no remote is configured."""
    cfg = pu.load_config().get("sync")
    cfg = cfg if isinstance(cfg, dict) else {}
    remote = os.environ.get("CAR_DIAG_SYNC_REMOTE") or cfg.get("remote")
    key = os.environ.get("CAR_DIAG_SYNC_KEY") or cfg.get("key")
    clone = os.environ.get("CAR_DIAG_SYNC_CLONE") or cfg.get("clone") or str(ROOT / ".devlog-repo")
    clone = Path(os.path.expanduser(clone))
    if not clone.is_absolute():
        clone = ROOT / clone
    try:
        max_mb = float(cfg.get("max_mb", MAX_MB))
    except (TypeError, ValueError):
        max_mb = MAX_MB
    return {"remote": remote, "key": os.path.expanduser(key) if key else None, "clone": clone,
            "max_mb": max_mb, "setup": bool(remote)}


def require(s):
    """Raise StateError unless the settings can be used for the repo sync."""
    if not s["setup"]:
        raise StateError("repo sync is not set up (one-time steps: docs/raspberry-pi.md, \"Back up to the private repo\"; "
                         "then `./diag run cloud setup --key <deploy key>`)")
    if not is_devlog_remote(s["remote"]):
        raise StateError(f"refusing to sync to {s['remote']!r}: the remote must be the private {REPO_NAME} repo")
    if s["key"] and not Path(s["key"]).is_file():
        raise StateError(f"deploy key not found: {s['key']}")
    if not shutil.which("git"):
        raise StateError("git is not installed")


def state_paths(s):
    c = s["clone"]
    return {"queue": c.with_name(c.name + ".queue.json"), "lock": c.with_name(c.name + ".lock"),
            "log": c.with_name(c.name + ".log")}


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


def files(src):
    src = Path(src)
    for p in sorted(src.rglob("*")):
        rel = p.relative_to(src)
        if p.is_file() and p.name not in SKIP_NAMES and not any(x.startswith(".") for x in rel.parts):
            yield p


def blob_sha(p):
    """git's object id for the file's bytes (what `git hash-object` prints with no filters)."""
    h = hashlib.sha1()
    h.update(b"blob %d\0" % p.stat().st_size)
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# ------------------------------------------------------------------------------------------ git
def git_env(s):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    if s.get("key"):
        env["GIT_SSH_COMMAND"] = (f'ssh -i "{s["key"]}" -o IdentitiesOnly=yes -o BatchMode=yes '
                                  "-o ConnectTimeout=15 -o StrictHostKeyChecking=accept-new")
    return env


GIT_C = ["-c", "core.autocrlf=false", "-c", "core.safecrlf=false", "-c", "core.quotepath=false"]


def git(s, *args, net=False, check=True, cwd=None):
    """Run git in the clone. net=True: a network step with a timeout; failure raises NetError."""
    argv = ["git", *GIT_C, *args]
    try:
        r = subprocess.run(argv, cwd=str(cwd or s["clone"]), env=git_env(s), capture_output=True, text=True,
                           timeout=NET_TIMEOUT if net else 120)
    except subprocess.TimeoutExpired as ex:
        raise NetError(f"git {args[0]} timed out after {ex.timeout:.0f} s") from ex
    if check and r.returncode != 0:
        msg = (r.stderr or r.stdout).strip().splitlines()
        msg = msg[-1] if msg else f"exit {r.returncode}"
        if net:
            text = (r.stderr or "") + (r.stdout or "")
            if args[0] == "push" and re.search(r"rejected|non-fast-forward|fetch first", text):
                raise Rejected(f"git push: {msg}")
            raise NetError(f"git {args[0]}: {msg}")
        raise StateError(f"git {args[0]} in {s['clone']}: {msg}")
    return r


def check_clone(s):
    """The clone must be its own repo (never the public checkout it may sit in) with a devlog origin."""
    c = s["clone"]
    r = git(s, "rev-parse", "--show-toplevel", check=False)
    if r.returncode != 0 or os.path.realpath(r.stdout.strip()) != os.path.realpath(c):
        raise StateError(f"{c} is not its own git clone (refusing to touch "
                         f"{r.stdout.strip() or 'it'}); move it away and sync again")
    for flag in ([], ["--push"]):
        url = git(s, "remote", "get-url", *flag, "origin", check=False).stdout.strip()
        if not is_devlog_remote(url):
            raise StateError(f"the clone's origin{' push' if flag else ''} URL {url!r} is not the {REPO_NAME} repo")


def remote_tree(s):
    """{repo path: blob id} at origin/main as last fetched or pushed (no network). {} = nothing pushed yet."""
    if not s["clone"].exists():
        return {}
    check_clone(s)
    if git(s, "rev-parse", "-q", "--verify", f"refs/remotes/origin/{BRANCH}", check=False).returncode != 0:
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


# ------------------------------------------------------------------------------------------ check
def check(s, extra=None):
    """Per target: what the repo doesn't have as it is now (no network).
      [{"label", "prefix", "pending": [{"rel", "reason": "new"|"changed", "path"}],
        "oversize": [{"rel", "size", "path"}], "synced": int}]"""
    require(s)
    tree = remote_tree(s)
    out = []
    for label, src, prefix in targets(extra):
        pend, over, synced = [], [], 0
        for p in files(src):
            rel = p.relative_to(src).as_posix()
            have = tree.get(f"{prefix}/{rel}")
            size = p.stat().st_size
            if have and have == blob_sha(p):
                synced += 1
                continue
            if size > s["max_mb"] * 1e6:
                over.append({"rel": rel, "size": size, "path": p})
                continue
            pend.append({"rel": rel, "reason": "changed" if have else "new", "path": p})
        out.append({"label": label, "prefix": prefix, "pending": pend, "oversize": over, "synced": synced})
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
            f.unlink(missing_ok=True)   # stale: its process is gone or it's too old
    return False


def read_queue(paths):
    try:
        q = json.loads(paths["queue"].read_text(encoding="utf-8"))
        return q if isinstance(q, dict) else {"since": "?"}
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {"since": "?", "error": "unreadable queue file"}


def write_queue(paths, error, message=None):
    q = read_queue(paths) or {}
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    q.setdefault("since", now)
    q.update(last_try=now, error=error, requested_at=time.time())
    if message:
        q["message"] = message
    paths["queue"].parent.mkdir(parents=True, exist_ok=True)
    paths["queue"].write_text(json.dumps(q, indent=2) + "\n", encoding="utf-8")


def default_message(drive=None, now=None):
    now = now or datetime.now()
    return f"devlog: {now:%Y-%m-%d} " + (f"drive {drive}" if drive else f"{now:%H%M}")


def _ensure_clone(s):
    c = s["clone"]
    if not c.exists() or (c.is_dir() and not any(c.iterdir())):
        c.parent.mkdir(parents=True, exist_ok=True)
        git(s, "clone", "-q", "--no-checkout", s["remote"], str(c), net=True, cwd=c.parent)
        git(s, "config", "core.autocrlf", "false")
    check_clone(s)
    if git(s, "remote", "get-url", "origin").stdout.strip() != s["remote"]:
        git(s, "remote", "set-url", "origin", s["remote"])   # setting changed; already checked by require()
        check_clone(s)


def _push_once(s, extra, message):
    """fetch → reset to origin/main → copy files in → commit → push. Returns the number of files changed."""
    git(s, "fetch", "-q", "origin", net=True)
    if git(s, "rev-parse", "-q", "--verify", f"refs/remotes/origin/{BRANCH}", check=False).returncode == 0:
        git(s, "checkout", "-q", "-f", "-B", BRANCH, f"origin/{BRANCH}")
    else:   # empty repo: start main
        git(s, "symbolic-ref", "HEAD", f"refs/heads/{BRANCH}")
    git(s, "clean", "-fdq")
    written = 0
    for item in check(s, extra):
        for x in item["pending"]:
            dst = s["clone"] / item["prefix"] / x["rel"]
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(x["path"], dst)
            written += 1
    paths = [t[2] for t in targets(extra) if (s["clone"] / t[2]).exists()]
    if paths:
        git(s, "add", "-A", "--", *paths)
    if git(s, "diff", "--cached", "--quiet", check=False).returncode != 0:
        ident = []
        if not git(s, "config", "user.email", check=False).stdout.strip():
            ident = ["-c", "user.name=car-diag", "-c", "user.email=car-diag@localhost"]
        git(s, *ident, "commit", "-q", "-m", message)
    ahead = git(s, "rev-list", "--count", f"origin/{BRANCH}..{BRANCH}", check=False)
    unborn_remote = git(s, "rev-parse", "-q", "--verify", f"refs/remotes/origin/{BRANCH}", check=False).returncode
    has_local = git(s, "rev-parse", "-q", "--verify", f"refs/heads/{BRANCH}", check=False).returncode == 0
    if has_local and (unborn_remote != 0 or (ahead.returncode == 0 and ahead.stdout.strip() != "0")):
        check_clone(s)   # once more, right before anything leaves this machine
        git(s, "push", "-q", "origin", f"{BRANCH}:{BRANCH}", net=True)
    return written


def sync(s, extra=None, message=None, if_queued=False, log=print):
    """Push devlog/ and every car to the repo. Returns "pushed" / "up to date" / "queued" / "busy" / "idle"
    (if_queued and nothing queued). Raises StateError when it can't run safely (nothing queued then)."""
    require(s)
    paths = state_paths(s)
    q = read_queue(paths)
    if if_queued and not q:
        return "idle"
    message = message or (q or {}).get("message") or default_message()
    if not _lock(paths):
        write_queue(paths, "another sync was running", message)
        log("Repo sync: another sync is running; queued, it pushes this too.")
        return "busy"
    try:
        for _ in range(3):
            t0 = time.time()
            try:
                _ensure_clone(s)
                try:
                    n = _push_once(s, extra, message)
                except Rejected:
                    n = _push_once(s, extra, message)   # another machine pushed in between: refetch once
            except NetError as ex:
                write_queue(paths, str(ex), message)
                log(f"Repo sync: no connection ({ex}); queued, retried at the next drive stop, boot or `cloud sync`.")
                return "queued"
            q2 = read_queue(paths)
            if q2 and q2.get("requested_at", 0) > t0:   # someone asked while we ran: go again
                message = q2.get("message") or message
                continue
            paths["queue"].unlink(missing_ok=True)
            log(f"Repo sync: {'pushed ' + str(n) + ' file' + ('' if n == 1 else 's') if n else 'up to date'} "
                f"({REPO_NAME}, {message!r})")
            return "pushed" if n else "up to date"
        return "pushed"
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
    return f"{size / 1e6:.0f} MB"


def list_items(item, indent="  ", limit=20):
    for x in item["pending"][:limit]:
        print(f"{indent}{x['rel']} ({x['reason']})")
    if len(item["pending"]) > limit:
        print(f"{indent}... and {len(item['pending']) - limit} more")
    if item["oversize"]:
        print(f"{indent}too big to push ({len(item['oversize'])}): "
              + ", ".join(f"{x['rel']} ({_mb(x['size'])})" for x in item["oversize"]) + "; copy by hand")


def drive_stop_line(vdir, message=None):
    """For the end of `drive stop`: start the background push and say so. None for a prospect (no profile.md)."""
    vdir = Path(vdir)
    if not (vdir / "profile.md").exists():
        return None
    s = settings()
    try:
        c = check(s, vdir)
    except StateError as ex:
        return f"Repo sync: not pushed: {ex}"
    n = sum(len(x["pending"]) for x in c)
    big = sum(len(x["oversize"]) for x in c)
    try:
        spawn_background(s, message or default_message(), vdir)
    except OSError as ex:
        return f"Repo sync: couldn't start the push ({ex}); run `cloud sync`"
    return (f"Repo sync: pushing {_n(n)} new or changed to {REPO_NAME} in the background "
            f"(`cloud status` shows the result)"
            + (f" · {_n(big, 'file')} too big to push, copy by hand" if big else ""))


def status(s, extra):
    print(f"Repo sync: {s['remote'] or 'not set up'}" + (f" (key {s['key']})" if s["key"] else ""))
    c = check(s, extra)
    paths = state_paths(s)
    if s["clone"].exists() and remote_tree(s):
        last = git(s, "log", "-1", "--format=%ci %s", f"origin/{BRANCH}", check=False).stdout.strip()
        print(f"Last push:  {last or '?'}")
    else:
        print("Last push:  nothing pushed from this machine yet")
    q = read_queue(paths)
    if q:
        print(f"Queued:     since {q.get('since', '?')} ({q.get('error', '?')}); `cloud sync` retries now")
    for item in c:
        print(f"{item['label']:<11} {item['synced']} in the repo, {len(item['pending'])} new or changed"
              + (f", {len(item['oversize'])} over {s['max_mb']:g} MB (not pushed)" if item["oversize"] else ""))
        list_items(item, indent="    ")


def pending_cmd(a, s, extra):
    """Exit PENDING_EXIT if anything can be pushed, OVERSIZE_EXIT if only too-big files are left, else 0."""
    c = check(s, None if a.all else extra)
    if not a.all and extra is not None:   # this car and devlog
        c = [x for x in c if x["label"] in ("devlog", Path(extra).name)]
    total = sum(len(x["pending"]) for x in c)
    big = sum(len(x["oversize"]) for x in c)
    if a.json:
        for x in c:
            for p in x["pending"]:
                print(json.dumps({"target": x["label"], "rel": p["rel"], "reason": p["reason"]}))
            for p in x["oversize"]:
                print(json.dumps({"target": x["label"], "rel": p["rel"], "reason": "oversize", "size": p["size"]}))
        print(json.dumps({"done": True, "pending": total, "oversize": big, "max_mb": s["max_mb"]}))
    else:
        for x in c:
            if x["pending"] or x["oversize"]:
                print(f"{x['label']}: {_n(len(x['pending']))} not in {REPO_NAME} yet")
                list_items(x, indent="    ")
        if not total and not big and not a.quiet:
            print(f"Repo sync: everything is in {REPO_NAME}")
    return PENDING_EXIT if total else OVERSIZE_EXIT if big else 0


def setup_cmd(a):
    remote = a.remote or DEFAULT_REMOTE
    if not is_devlog_remote(remote):
        sys.exit(f"cloud setup: refusing {remote!r}: the remote must be the private {REPO_NAME} repo")
    key = os.path.expanduser(a.key) if a.key else None
    if key and not Path(key).is_file():
        sys.exit(f"cloud setup: no such key file: {key} (create it first: docs/raspberry-pi.md)")
    cfg = pu.load_config().get("sync")
    cfg = dict(cfg) if isinstance(cfg, dict) else {}
    cfg["remote"] = remote
    if key:
        cfg["key"] = key
    if a.clone:
        cfg["clone"] = a.clone
    if a.max_mb:
        cfg["max_mb"] = a.max_mb
    pu.save_config(sync=cfg)
    print(f"Saved in .car-diag.json: sync to {remote}" + (f" with key {key}" if key else "")
          + ". Next: ./diag run cloud sync")


def main():
    ap = argparse.ArgumentParser(prog="diag <vehicle> cloud", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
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
    pu_.add_argument("--remote", help=f"default {DEFAULT_REMOTE}")
    pu_.add_argument("--clone", help="where to keep the local clone (default <repo>/.devlog-repo)")
    pu_.add_argument("--max-mb", type=float)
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
        elif a.background:
            require(s)
            pid = spawn_background(s, a.message, extra)
            print(f"Repo sync: started in the background (PID {pid}); log {state_paths(s)['log']}")
        else:
            r = sync(s, extra, a.message, a.if_queued)
            sys.exit(2 if r in ("queued", "busy") else 0)
    except StateError as ex:   # never "up to date" from a check that couldn't run
        sys.exit(f"cloud {a.cmd}: {ex}")


if __name__ == "__main__":
    main()
