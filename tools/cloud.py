#!/usr/bin/env python3
"""Keep a vehicle's files in Google Drive with Claude's Google Drive connector, so another Claude session
(phone app, claude.ai) can pick the car up while the Pi or laptop is off. No rclone, no keys.

  ./diag <vehicle> cloud plan          what to upload: one JSON line per action, ready for the connector
  ./diag <vehicle> cloud mark <rel> <drive_id> --sha256 <hex>   record a file upload: the plan line's sha256
  ./diag <vehicle> cloud mark <rel> <drive_id> [--url URL]      record a folder (rel "", "logs", ...)
  ./diag <vehicle> cloud status        folder link, car file, how many files are up to date / pending (and which)
  ./diag <vehicle> cloud pending       files not in Drive yet (new or changed); exit 3 if any, 4 if the only
                                       ones left are too big to upload (over 10 MB: copy by hand), 0 if none,
                                       1 if it can't check (unreadable .cloud.json, no vehicles dir)
  ./diag run cloud pending --all       the same for every vehicle under vehicles/ that has a Drive folder
                                       (env CAR_DIAG_VEHICLES or --vehicles DIR overrides; pi/power.sh off uses it)

Claude does the uploads (create_file / update_file). The bytes never pass through the conversation:
  base64Content = the line's "ref" (sha256:<hex>:<absolute path>); the app fills in the file.
State lives in <vehicle>/.cloud.json (Drive ids per file and folder, plus the sha256 that was uploaded).

Plan actions, in order:
  {"action":"mkdir","rel":"logs","title":"logs","parent_rel":""}            create_file mimeType folder
  {"action":"create","rel":"logs/x.csv","title":"x.csv","parent_rel":"logs","mime":"text/csv","ref":...}
  {"action":"update","rel":"profile.md","id":"<drive id>","mime":"text/markdown","ref":...}
A "create" whose parent folder has no id yet comes after that folder's "mkdir": mark the folder first.
Marking a file records the sha256 from its plan line (what was uploaded), never the file as it is now: a log
that grew between plan and mark must show up again in the next plan.
The vehicle's top folder (rel "") is "car-diag · <vehicle>" in My Drive; files over --max-mb are skipped.
"""
import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path

STATE = ".cloud.json"
MAX_MB = 10   # Claude's Google Drive connector refuses uploads over 10 MB (seen on the Pi, 2026-12-04)
PENDING_EXIT = 3    # `cloud pending`: files are waiting (1 stays "the check itself failed")
OVERSIZE_EXIT = 4   # only files too big for the connector are left: shown, but they can't block a shutdown


class StateError(Exception):
    """.cloud.json exists but can't be read or parsed: never treat it as "nothing uploaded yet"."""
SKIP_NAMES = {STATE, ".drive.json", ".gitkeep", ".DS_Store"}
MIME = {".csv": "text/csv", ".md": "text/markdown", ".json": "application/json", ".txt": "text/plain",
        ".html": "text/html", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
        ".heic": "image/heic", ".mka": "audio/x-matroska", ".m4a": "audio/mp4", ".wav": "audio/wav",
        ".pdf": "application/pdf", ".mov": "video/quicktime", ".mp4": "video/mp4"}


def load(vdir):
    """The vehicle's upload state. No file = nothing uploaded yet; a file that can't be read or parsed (or
    has the wrong shape) raises StateError, so nothing reports "up to date" or overwrites it."""
    f = Path(vdir) / STATE
    if not f.exists():
        return {"folders": {}, "files": {}}
    try:
        st = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError) as ex:
        raise StateError(f"can't read {f}: {ex}") from ex
    if not isinstance(st, dict) or not all(isinstance(st.get(k, {}), dict) for k in ("folders", "files")) \
            or not all(isinstance(v, dict) for k in ("folders", "files") for v in st.get(k, {}).values()):
        raise StateError(f"can't read {f}: not a cloud state file")
    return st


def save(vdir, st):
    (vdir / STATE).write_text(json.dumps(st, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def sha256(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def files(vdir):
    for p in sorted(vdir.rglob("*")):
        if p.is_file() and p.name not in SKIP_NAMES and not any(part.startswith(".") for part in p.relative_to(vdir).parts):
            yield p


def has_folder(vdir):
    """True when the vehicle's top Drive folder exists (marked in .cloud.json). A state file that records
    uploads or folders but no top folder raises StateError: it can't be checked, and must never be skipped."""
    st = load(vdir)
    if "" in st.get("folders", {}):
        return True
    if st.get("files") or st.get("folders"):
        raise StateError(f"{Path(vdir) / STATE} has uploads but no top Drive folder")
    return False


def state_dirs(root):
    """Dirs under root (any depth, e.g. prospects/<dir>) holding a .cloud.json, sorted. Follows symlinked
    dirs (a car kept on a USB stick); each real dir is visited once, so a symlink loop can't hang it."""
    root = Path(root)
    if not root.is_dir():
        raise StateError(f"no vehicles folder: {root}")
    seen, found = set(), []
    for d, subdirs, names in os.walk(root, followlinks=True):
        real = os.path.realpath(d)
        if real in seen:
            subdirs[:] = []
            continue
        seen.add(real)
        subdirs[:] = sorted(x for x in subdirs if not x.startswith("."))
        if STATE in names:
            found.append(Path(d))
    return sorted(found, key=lambda v: v.relative_to(root).as_posix())


def drive_vehicles(root, no_folder=None):
    """Vehicle dirs under root that have a Drive folder, sorted. Those whose state file exists but has no
    Drive folder yet (e.g. "{}") go in `no_folder`; one with uploads but no top folder raises StateError."""
    out = []
    for v in state_dirs(root):
        if has_folder(v):
            out.append(v)
        elif no_folder is not None:
            no_folder.append(v)
    return out


def check(vdir, max_mb=MAX_MB):
    """What Drive doesn't have as it is now:
      pending  [{"rel", "reason": "new"|"changed", "sha256", "path"}]: the set `cloud plan` uploads
      oversize [{"rel", "size", "path"}]: over max_mb, never uploaded by the connector (copy by hand); a file
               uploaded earlier that has since grown past max_mb is here too, not "up to date"."""
    done = load(vdir).get("files", {})
    pend, over = [], []
    for p in files(vdir):
        rel = p.relative_to(vdir).as_posix()
        prev = done.get(rel)
        size = p.stat().st_size
        if size > max_mb * 1e6:
            if not (prev and prev.get("sha256") == sha256(p)):
                over.append({"rel": rel, "size": size, "path": p})
            continue
        digest = sha256(p)
        if prev and prev.get("sha256") == digest:
            continue
        pend.append({"rel": rel, "reason": "changed" if prev else "new", "sha256": digest, "path": p})
    return {"pending": pend, "oversize": over}


def pending(vdir, max_mb=MAX_MB):
    """check()'s pending list: files `cloud plan` would upload."""
    return check(vdir, max_mb)["pending"]


def _n(k, word="file"):
    return f"{k} {word}{'' if k == 1 else 's'}"


def _mb(size):
    return f"{size / 1e6:.0f} MB"


def pending_line(vdir):
    """One line for the end of `drive stop`: how many files still have to go to Drive. None for a car that
    has no Drive folder and no profile.md (a prospect: the Drive copy is for owned cars). Raises StateError."""
    vdir = Path(vdir)
    if not has_folder(vdir):
        if not (vdir / "profile.md").exists():
            return None
        return "Drive upload: no Drive folder for this car yet (`cloud plan` makes one; see the car file in CLAUDE.md)"
    c = check(vdir)
    parts = []
    if c["pending"]:
        parts.append(f"{_n(len(c['pending']))} new or changed, not in Google Drive yet (`cloud plan`, then upload and mark)")
    if c["oversize"]:
        audio = all(MIME.get(x["path"].suffix.lower(), "").startswith("audio/") for x in c["oversize"])
        parts.append(f"{_n(len(c['oversize']), 'recording' if audio else 'file')} too big to upload, copy "
                     + ("it" if len(c["oversize"]) == 1 else "them") + " by hand")
    return "Drive upload: " + (" · ".join(parts) if parts else "everything is up to date")


def plan(vdir, max_mb):
    st = load(vdir)
    folders = st.get("folders", {})
    out, need_dirs, skipped = [], [], []
    if "" not in folders:
        need_dirs.append({"action": "mkdir", "rel": "", "title": f"car-diag · {vdir.name}", "parent_rel": None,
                          "note": "top folder in My Drive"})
    done = st.get("files", {})
    c = check(vdir, max_mb)
    skipped = [x["rel"] for x in c["oversize"]]
    for item in c["pending"]:
        p, rel, digest = item["path"], item["rel"], item["sha256"]
        prev = done.get(rel)
        parent = p.parent.relative_to(vdir).as_posix()
        parent = "" if parent == "." else parent
        parts = parent.split("/") if parent else []
        for i in range(len(parts)):
            d = "/".join(parts[:i + 1])
            if d not in folders and not any(x["rel"] == d for x in need_dirs):
                need_dirs.append({"action": "mkdir", "rel": d, "title": parts[i], "parent_rel": "/".join(parts[:i])})
        line = {"rel": rel, "mime": MIME.get(p.suffix.lower(), "application/octet-stream"),
                "ref": f"sha256:{digest}:{p.resolve().as_posix()}", "sha256": digest,
                "disableConversionToGoogleType": True}
        if prev and prev.get("id"):
            line = {"action": "update", "id": prev["id"], **line}
        else:
            line = {"action": "create", "title": p.name, "parent_rel": parent, **line}
        out.append(line)
    for x in need_dirs + out:
        if x.get("parent_rel") is not None and x["parent_rel"] in folders:
            x["parent_id"] = folders[x["parent_rel"]]["id"]
        print(json.dumps(x, ensure_ascii=False))
    if skipped:
        print(json.dumps({"action": "skip", "rel": skipped, "note": f"over {max_mb} MB"}))
    if not need_dirs and not out:
        print(json.dumps({"action": "none", "note": "everything is up to date"}))


def planned_sha(value):
    """The uploaded content's sha256 from --sha256: the plan line's "sha256" (hex) or its "ref"."""
    m = re.fullmatch(r"(?:sha256:)?([0-9a-fA-F]{64})(?::.*)?", (value or "").strip(), re.S)
    return m.group(1).lower() if m else None


def mark(vdir, rel, drive_id, url, sha=None):
    st = load(vdir)
    st.setdefault("folders", {})
    st.setdefault("files", {})
    p = vdir / rel if rel else vdir
    if rel == "" or p.is_dir():
        st["folders"][rel] = {"id": drive_id, **({"url": url} if url else {})}
        if rel == "":
            st["folder_url"] = url or f"https://drive.google.com/drive/folders/{drive_id}"
    elif p.is_file():
        uploaded = planned_sha(sha)
        if not uploaded:
            # Hashing the file now would mark content that may never have been uploaded as up to date.
            sys.exit(f"cloud mark {rel}: pass --sha256 with the plan line's sha256 (what was uploaded)"
                     + (f"; {sha!r} is not a sha256" if sha else ""))
        st["files"][rel] = {"id": drive_id, "sha256": uploaded}
        if uploaded != sha256(p):
            print(f"note: {rel} changed since the plan; the next plan will upload it again")
    else:
        sys.exit(f"no such file or folder in {vdir.name}: {rel!r}")
    save(vdir, st)
    print(f"marked {rel or '(top folder)'} -> {drive_id}")


def list_pending(items, limit=20, indent="  "):
    for x in items[:limit]:
        print(f"{indent}{x['rel']} ({x['reason']})")
    if len(items) > limit:
        print(f"{indent}... and {len(items) - limit} more")


def list_oversize(items, indent="  "):
    if items:
        print(f"{indent}too big to upload ({len(items)}): "
              + ", ".join(f"{x['rel']} ({_mb(x['size'])})" for x in items) + "; copy by hand")


def status(vdir):
    st = load(vdir)
    c = check(vdir)
    print(f"Drive folder: {st.get('folder_url') or 'not created yet'}")
    print(f"Car file:     {st.get('car_file_url') or 'not created yet'}")
    print(f"Files:        {len(st.get('files', {}))} uploaded, {len(c['pending'])} new or changed"
          + (f", {len(c['oversize'])} over {MAX_MB} MB (not uploaded)" if c["oversize"] else ""))
    list_pending(c["pending"])
    list_oversize(c["oversize"])


def pending_cmd(a):
    """`cloud pending`: print what's waiting. Exit PENDING_EXIT if anything can be uploaded, OVERSIZE_EXIT if
    only too-big files are left, 0 if nothing (--quiet: and print nothing when everything is up to date)."""
    if a.all:
        root = Path(a.vehicles or os.environ.get("CAR_DIAG_VEHICLES") or Path(__file__).resolve().parent.parent / "vehicles")
        no_folder = []
        vdirs = drive_vehicles(root, no_folder)
        label = lambda v: v.relative_to(root).as_posix()  # noqa: E731
        for v in no_folder:  # named, never dropped: its files aren't checked because nothing was ever uploaded
            print(f"{label(v)}: no Drive folder yet (its .cloud.json is empty), nothing uploaded")
    else:
        vdirs = [Path.cwd()]
        label = lambda v: v.name  # noqa: E731
    total = big = 0
    for v in vdirs:
        c = check(v)
        if c["pending"] or c["oversize"]:
            total += len(c["pending"])
            big += len(c["oversize"])
            print(f"{label(v)}: {_n(len(c['pending']))} not in Google Drive yet")
            list_pending(c["pending"], indent="    ")
            list_oversize(c["oversize"], indent="    ")
    if total:
        return PENDING_EXIT
    if big:
        return OVERSIZE_EXIT
    if not vdirs:
        print("Drive upload: no vehicle has a Drive folder")
    elif not a.quiet:
        print("Drive upload: everything is up to date")
    return 0


def main():
    ap = argparse.ArgumentParser(prog="diag <vehicle> cloud", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    pp = sub.add_parser("plan")
    pp.add_argument("--max-mb", type=float, default=MAX_MB)
    pm = sub.add_parser("mark")
    pm.add_argument("rel")
    pm.add_argument("drive_id")
    pm.add_argument("--url")
    pm.add_argument("--sha256", help="for a file: the plan line's sha256 (or its ref)")
    pc = sub.add_parser("car-file", help="record the car file doc: car-file <drive_id> <url>")
    pc.add_argument("drive_id")
    pc.add_argument("url")
    sub.add_parser("status")
    pq = sub.add_parser("pending", help="files not in Drive yet; exit 3 if any")
    pq.add_argument("--all", action="store_true", help="every vehicle under vehicles/ with a Drive folder")
    pq.add_argument("--quiet", action="store_true", help="print nothing when everything is up to date")
    pq.add_argument("--vehicles", help="with --all: the vehicles dir (default: env CAR_DIAG_VEHICLES, else ./vehicles of the repo)")
    a = ap.parse_args()
    try:
        run(a)
    except StateError as ex:  # never overwrite, or report "up to date" from, a state file we can't read
        sys.exit(f"cloud {a.cmd}: {ex}")


def run(a):
    vdir = Path.cwd()
    if a.cmd == "pending" and a.all:
        sys.exit(pending_cmd(a))
    if not (vdir / "profile.md").exists():
        sys.exit("run as ./diag <vehicle> cloud ... (no profile.md here)")
    if a.cmd == "plan":
        plan(vdir, a.max_mb)
    elif a.cmd == "mark":
        mark(vdir, a.rel, a.drive_id, a.url, a.sha256)
    elif a.cmd == "pending":
        sys.exit(pending_cmd(a))
    elif a.cmd == "car-file":
        st = load(vdir)
        st.update(car_file_id=a.drive_id, car_file_url=a.url)
        save(vdir, st)
        print(f"car file -> {a.url}")
    else:
        status(vdir)


if __name__ == "__main__":
    main()
