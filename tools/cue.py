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

Prints `CUE HH:MM:SS <text>` for every cue, so the chat/log shows exactly when it was said.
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
    print(f"CUE {dt.datetime.now():%H:%M:%S} {text}", flush=True)
    if pu.voice_enabled():  # when off, the CUE line above is the whole output
        pu.speak(text, wait=True)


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
    ap.add_argument("text")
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
