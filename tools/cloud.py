#!/usr/bin/env python3
"""Keep a vehicle's files in Google Drive with Claude's Google Drive connector, so another Claude session
(phone app, claude.ai) can pick the car up while the Pi or laptop is off. No rclone, no keys.

  ./diag <vehicle> cloud plan          what to upload: one JSON line per action, ready for the connector
  ./diag <vehicle> cloud mark <rel> <drive_id> --sha256 <hex>   record a file upload: the plan line's sha256
  ./diag <vehicle> cloud mark <rel> <drive_id> [--url URL]      record a folder (rel "", "logs", ...)
  ./diag <vehicle> cloud status        folder link, car file, how many files are up to date / pending (and which)
  ./diag <vehicle> cloud pending       files not in Drive yet (new or changed); exit 3 if any, 0 if none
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
MAX_MB = 100
PENDING_EXIT = 3   # `cloud pending`: files are waiting (1 stays "the check itself failed")
SKIP_NAMES = {STATE, ".drive.json", ".gitkeep", ".DS_Store"}
MIME = {".csv": "text/csv", ".md": "text/markdown", ".json": "application/json", ".txt": "text/plain",
        ".html": "text/html", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
        ".heic": "image/heic", ".mka": "audio/x-matroska", ".m4a": "audio/mp4", ".wav": "audio/wav",
        ".pdf": "application/pdf"}


def load(vdir):
    try:
        return json.loads((vdir / STATE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"folders": {}, "files": {}}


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
    """True when the vehicle's top Drive folder exists (marked in .cloud.json)."""
    return "" in load(vdir).get("folders", {})


def drive_vehicles(root):
    """Vehicle dirs under root (any depth, e.g. prospects/<dir>) that have a Drive folder, sorted."""
    root = Path(root)
    found = [p.parent for p in root.rglob(STATE) if p.is_file()] if root.is_dir() else []
    return sorted((v for v in found if (v / "profile.md").exists() and has_folder(v)),
                  key=lambda v: v.relative_to(root).as_posix())


def pending(vdir, max_mb=MAX_MB, skipped=None):
    """Files Drive doesn't have as they are now: [{"rel", "reason": "new"|"changed", "sha256", "path"}].
    The same set `cloud plan` would upload. Files over max_mb are never uploaded; they go in `skipped`."""
    done = load(vdir).get("files", {})
    out = []
    for p in files(vdir):
        rel = p.relative_to(vdir).as_posix()
        if p.stat().st_size > max_mb * 1e6:
            if skipped is not None:
                skipped.append(rel)
            continue
        digest = sha256(p)
        prev = done.get(rel)
        if prev and prev.get("sha256") == digest:
            continue
        out.append({"rel": rel, "reason": "changed" if prev else "new", "sha256": digest, "path": p})
    return out


def _n(k):
    return f"{k} file{'' if k == 1 else 's'}"


def pending_line(vdir):
    """One line for the end of `drive stop` and similar: how many files still have to go to Drive."""
    if not has_folder(vdir):
        return "Drive upload: no Drive folder for this car yet (`cloud plan` makes one; see the car file in CLAUDE.md)"
    n = len(pending(vdir))
    if not n:
        return "Drive upload: everything is up to date"
    return f"Drive upload: {_n(n)} new or changed, not in Google Drive yet (`cloud plan`, then upload and mark)"


def plan(vdir, max_mb):
    st = load(vdir)
    folders = st.get("folders", {})
    out, need_dirs, skipped = [], [], []
    if "" not in folders:
        need_dirs.append({"action": "mkdir", "rel": "", "title": f"car-diag · {vdir.name}", "parent_rel": None,
                          "note": "top folder in My Drive"})
    done = st.get("files", {})
    for item in pending(vdir, max_mb, skipped):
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


def status(vdir):
    st = load(vdir)
    skipped = []
    todo = pending(vdir, skipped=skipped)
    print(f"Drive folder: {st.get('folder_url') or 'not created yet'}")
    print(f"Car file:     {st.get('car_file_url') or 'not created yet'}")
    print(f"Files:        {len(st.get('files', {}))} uploaded, {len(todo)} new or changed"
          + (f", {len(skipped)} over {MAX_MB} MB (not uploaded)" if skipped else ""))
    list_pending(todo)


def pending_cmd(a):
    """`cloud pending`: print what's waiting; exit PENDING_EXIT if anything is, 0 if nothing."""
    if a.all:
        root = Path(a.vehicles or os.environ.get("CAR_DIAG_VEHICLES") or Path(__file__).resolve().parent.parent / "vehicles")
        vdirs = drive_vehicles(root)
        label = lambda v: v.relative_to(root).as_posix()  # noqa: E731
    else:
        vdirs = [Path.cwd()]
        label = lambda v: v.name  # noqa: E731
    total = 0
    for v in vdirs:
        todo = pending(v)
        if todo:
            total += len(todo)
            print(f"{label(v)}: {_n(len(todo))} not in Google Drive yet")
            list_pending(todo, indent="    ")
    if not total:
        print("Drive upload: everything is up to date" if vdirs else "Drive upload: no vehicle has a Drive folder")
        return 0
    return PENDING_EXIT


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
    pq.add_argument("--vehicles", help="with --all: the vehicles dir (default: env CAR_DIAG_VEHICLES, else ./vehicles of the repo)")
    a = ap.parse_args()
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
