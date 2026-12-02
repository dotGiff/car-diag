#!/usr/bin/env python3
"""Keep a vehicle's files in Google Drive with Claude's Google Drive connector, so another Claude session
(phone app, claude.ai) can pick the car up while the Pi or laptop is off. No rclone, no keys.

  ./diag <vehicle> cloud plan          what to upload: one JSON line per action, ready for the connector
  ./diag <vehicle> cloud mark <rel> <drive_id> --sha256 <hex>   record a file upload: the plan line's sha256
  ./diag <vehicle> cloud mark <rel> <drive_id> [--url URL]      record a folder (rel "", "logs", ...)
  ./diag <vehicle> cloud status        folder link, car file, how many files are up to date / pending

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
import re
import sys
from pathlib import Path

STATE = ".cloud.json"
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


def plan(vdir, max_mb):
    st = load(vdir)
    folders, done = st.get("folders", {}), st.get("files", {})
    out, need_dirs, skipped = [], [], []
    if "" not in folders:
        need_dirs.append({"action": "mkdir", "rel": "", "title": f"car-diag · {vdir.name}", "parent_rel": None,
                          "note": "top folder in My Drive"})
    for p in files(vdir):
        rel = p.relative_to(vdir).as_posix()
        if p.stat().st_size > max_mb * 1e6:
            skipped.append(rel)
            continue
        digest = sha256(p)
        prev = done.get(rel)
        if prev and prev.get("sha256") == digest:
            continue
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


def status(vdir):
    st = load(vdir)
    pending = 0
    for p in files(vdir):
        rel = p.relative_to(vdir).as_posix()
        if st.get("files", {}).get(rel, {}).get("sha256") != sha256(p):
            pending += 1
    print(f"Drive folder: {st.get('folder_url') or 'not created yet'}")
    print(f"Car file:     {st.get('car_file_url') or 'not created yet'}")
    print(f"Files:        {len(st.get('files', {}))} uploaded, {pending} new or changed")


def main():
    ap = argparse.ArgumentParser(prog="diag <vehicle> cloud", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    pp = sub.add_parser("plan")
    pp.add_argument("--max-mb", type=float, default=100)
    pm = sub.add_parser("mark")
    pm.add_argument("rel")
    pm.add_argument("drive_id")
    pm.add_argument("--url")
    pm.add_argument("--sha256", help="for a file: the plan line's sha256 (or its ref)")
    pc = sub.add_parser("car-file", help="record the car file doc: car-file <drive_id> <url>")
    pc.add_argument("drive_id")
    pc.add_argument("url")
    sub.add_parser("status")
    a = ap.parse_args()
    vdir = Path.cwd()
    if not (vdir / "profile.md").exists():
        sys.exit("run as ./diag <vehicle> cloud ... (no profile.md here)")
    if a.cmd == "plan":
        plan(vdir, a.max_mb)
    elif a.cmd == "mark":
        mark(vdir, a.rel, a.drive_id, a.url, a.sha256)
    elif a.cmd == "car-file":
        st = load(vdir)
        st.update(car_file_id=a.drive_id, car_file_url=a.url)
        save(vdir, st)
        print(f"car file -> {a.url}")
    else:
        status(vdir)


if __name__ == "__main__":
    main()
