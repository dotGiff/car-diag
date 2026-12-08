#!/usr/bin/env python3
"""Spoken cues for hands-on steps: "Spray the purge hose now", "Hold 2,500", "Let go".

  ./diag <vehicle> cue "TEXT" [options]      (globs are relative to the vehicle dir)
  ./diag run cue "TEXT" [options]            (globs relative to the current dir)

Wait first (all optional, in this order):
  --when GLOB          wait until a file matching GLOB exists (newest wins, never *_annotated.csv)
  --active             ...and was written in the last 15 s (a logger is running)
  --until COND         ...and its last row meets COND, e.g. 't_s>=120', 'event!=fan-cycle'
                       (repeatable; word form t_s:ge:120 for Windows cmd)
  --timeout S          give up after S seconds (exit 1, says nothing)
  --delay S            then wait S more seconds
Then say TEXT, and optionally:
  --for S              count down S seconds out loud (30, 10, 5..1), then say --then (default "Done")
  --confirm COND       repeat TEXT every --repeat S (default 10) until the newest --when file's last row
                       meets COND, then say --then if given (e.g. confirm 'rpm>=2300' after "Raise to 2,500")

Or, instead of TEXT:
  --stats              say a short summary of the newest scan, or of that day's newest key-on scan (RPM 0):
                       light, stored/pending/permanent codes, monitors not ready, battery volts. Files only, no adapter.

Prints `CUE HH:MM:SS <text>` for every cue, before speaking (also when voice is off or speech fails), so the
session can write the same words in chat: the owner may be out of earshot.
Speech follows `./diag voice on|off` (or CAR_DIAG_VOICE=0/1); when off, cues are printed only.
"""
import argparse
import datetime as dt
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import diag  # noqa: E402  (file helpers: matches, last_row, parse_cond, cond_ok)
import platform_util as pu  # noqa: E402

COUNT_MARKS = (60, 30, 20, 10, 5, 4, 3, 2, 1)


def cue(text):
    """Print `CUE HH:MM:SS text` (always, first, so the session can write it in chat), then speak it."""
    pu.say_cue(text, wait=True, stamp=f"{dt.datetime.now():%H:%M:%S}")  # when voice is off, the CUE line is all


def _n(n, word):
    return f"{n} {word}" + ("" if n == 1 else "s")


def stats_text(vdir):
    """Short spoken summary of a saved scan (scans/scan_*): the newest key-on scan (pids read, RPM exactly 0) from
    the same day as the newest scan, else the newest scan. Says which: "Key-on scan <date time>" or "Scan <date
    time>". Check engine light, codes, monitors not ready, battery volts. Read-only: files only, never the adapter.
    None when there's no scan."""
    import scan_data as sd
    files = sd.scan_files(vdir)
    if not files:
        return None

    def key_on(r):
        if "pids" in sd.not_read(r):
            return False
        rpm = ((r.get("pids") or {}).get("RPM") or {}).get("value")
        return isinstance(rpm, (int, float)) and not isinstance(rpm, bool) and rpm == 0

    newest = sd.load_scan(files[-1]) or {}
    day = str(newest.get("taken_at") or "")[:10]
    rec = newest
    for p in reversed(files):
        r = newest if p == files[-1] else (sd.load_scan(p) or {})
        if str(r.get("taken_at") or "")[:10] != day:
            break   # older days: fall back to the newest scan
        if key_on(r):
            rec = r
            break
    taken = str(rec.get("taken_at") or "")
    label = "Key-on scan" if key_on(rec) else "Scan"
    parts = [f"{label} {taken[5:10].replace('-', '/')} at {taken[11:16]}." if len(taken) >= 16 else f"{label}."]
    nr, bad = sd.not_read(rec), sd.unreadable(rec)
    mil = rec.get("mil")
    parts.append("Check engine light unknown." if mil is None or "readiness" in nr else
                 f"Check engine light {'on' if mil else 'off'}.")
    codes = rec.get("codes") or {}
    for kind in ("stored", "pending", "permanent"):
        got = codes.get(kind) or []
        if kind in bad:
            parts.append(f"{kind.capitalize()} codes unreadable.")
        elif got:
            parts.append(f"{_n(len(got), kind + ' code')}: {', '.join(got[:3])}"
                         + (" and more." if len(got) > 3 else "."))
        else:
            parts.append(f"No {kind} codes.")
    ready = rec.get("readiness") or {}
    if "readiness" in nr or not ready:
        parts.append("Monitors not read.")
    else:
        inc = sum(1 for v in ready.values() if v == "incomplete")
        parts.append("All monitors ready." if not inc else f"{_n(inc, 'monitor')} not ready.")
    v = rec.get("battery_v")
    if isinstance(v, (int, float)):
        parts.append(f"Battery {v:.1f} volts.")
    return " ".join(parts)


def newest_ok(glob, conds, active=False):
    """Path of the newest match whose last row meets all conds (and is fresh if active), else None."""
    hits = diag.matches(Path.cwd(), glob)
    if not hits:
        return None
    p = hits[0]
    if active and time.time() - p.stat().st_mtime > 15:
        return None
    if conds:
        header, row = diag.last_row(p)
        if not all(diag.cond_ok(header, row, c) for c in conds):
            return None
    return p


def wait_for(glob, conds, active, deadline, poll):
    while True:
        if newest_ok(glob, conds, active):
            return True
        if deadline and time.time() > deadline:
            return False
        time.sleep(poll)


def countdown(secs, then):
    start = time.monotonic()
    for mark in COUNT_MARKS:
        if mark >= secs:
            continue
        left = secs - (time.monotonic() - start)
        if left > mark:
            time.sleep(left - mark)
        cue(f"{mark} seconds" if mark >= 10 else str(mark))
    left = secs - (time.monotonic() - start)
    if left > 0:
        time.sleep(left)
    cue(then or "Done")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="diag <vehicle> cue", description=__doc__.split("\n")[0])
    ap.add_argument("text", nargs="?")
    ap.add_argument("--stats", action="store_true", help="say a summary of the newest (key-on) scan (read-only)")
    ap.add_argument("--when", metavar="GLOB")
    ap.add_argument("--active", action="store_true")
    ap.add_argument("--until", action="append", default=[], metavar="COND")
    ap.add_argument("--timeout", type=float, default=0)
    ap.add_argument("--delay", type=float, default=0)
    ap.add_argument("--for", dest="hold", type=float, default=0, metavar="S")
    ap.add_argument("--then")
    ap.add_argument("--confirm", action="append", default=[], metavar="COND")
    ap.add_argument("--repeat", type=float, default=10, metavar="S")
    ap.add_argument("--poll", type=float, default=0.5)
    a = ap.parse_args(argv)
    if a.stats:
        if a.text:
            ap.error("--stats takes no TEXT")
        a.text = stats_text(Path.cwd())
        if a.text is None:
            print("cue --stats: no scans/scan_* here; run it as ./diag <vehicle> cue --stats", file=sys.stderr)
            return 1
    elif not a.text:
        ap.error("TEXT is required (or --stats)")
    if (a.until or a.active or a.confirm) and not a.when:
        ap.error("--until/--active/--confirm need --when GLOB (the log to read)")
    if a.hold and a.confirm:
        ap.error("use --for or --confirm, not both")

    deadline = time.time() + a.timeout if a.timeout else None
    if a.when:
        conds = [diag.parse_cond(c) for c in a.until]
        if not wait_for(a.when, conds, a.active, deadline, a.poll):
            print(f"cue: timed out after {a.timeout:g} s waiting for {a.when}", file=sys.stderr)
            return 1
    if a.delay:
        time.sleep(a.delay)

    cue(a.text)
    if a.hold:
        countdown(a.hold, a.then)
    elif a.confirm:
        conds = [diag.parse_cond(c) for c in a.confirm]
        last = time.time()
        while not newest_ok(a.when, conds):
            if deadline and time.time() > deadline:
                print(f"cue: timed out before {' and '.join(a.confirm)}", file=sys.stderr)
                return 1
            if time.time() - last >= a.repeat:
                cue(a.text)
                last = time.time()
            time.sleep(a.poll)
        if a.then:
            cue(a.then)
    elif a.then:
        cue(a.then)
    return 0


if __name__ == "__main__":
    sys.exit(main())
