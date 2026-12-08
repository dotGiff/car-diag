#!/usr/bin/env python3
"""Two clocks for one drive log (#99): when logging started vs how long the car was driven.

Logging may start well before the drive: at key on (auto_drive, #85, so the crank is captured) or while the car
idles parked (car_checks phase C on 2026-12-05 logged 20 minutes of idle before the owner drove 3), and it may run
on after parking. Drive time told to the driver ("drive 15 minutes", "driving 12 min") is moving time: seconds
with the speed above 0 (forward-filled: slow PIDs are blank between reads). The drive span runs from the first
moving row (or the owner's "I'm driving", at most LEAD_MAX_S before it) to the last moving row. The capture clock
(first to last logged row) only says how long logging ran. No moving row = no drive, whatever the owner said.

    import drive_clock
    c = drive_clock.clock("logs/2026-12-05_test_drive_1100.csv", said_wall="11:20:05")
    c["moving_s"], c["drive_s"], drive_clock.describe(c)

Reads a saved CSV only; never opens a port.
"""
import csv

SPEED_COL = "speed_kph"
LEAD_MAX_S = 120   # an "I'm driving" this long before the first moving row at most counts (parked idle doesn't)


def _num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _sec(wall):
    """HH:MM:SS -> seconds of the day, or None."""
    try:
        h, m, s = (int(float(x)) for x in str(wall).strip().split(":"))
        return h * 3600 + m * 60 + s
    except (TypeError, ValueError):
        return None


def _said_t(rows, said_wall):
    """The log's t_s at the owner's "I'm driving" time of day, matched on the wall column (the logger's t_s starts
    at its own t0 after connecting, not at `drive start`). A log that runs past midnight is followed."""
    target = _sec(said_wall)
    if target is None:
        return None
    day, prev, first = 0, None, None
    for t, _s, wall in rows:
        sec = _sec(wall)
        if sec is None:
            continue
        if prev is not None and sec < prev - 43200:
            day += 86400
        prev = sec
        sec += day
        if first is None:
            first = sec
            if target < first - 43200:   # said after midnight, log started before it
                target += 86400
            if target <= first:
                return t
        if sec >= target:
            return t
    return None   # after the last row


def clock(path, said_wall=None):
    """Clocks of a drive log, or None when it can't be read. `said_wall`: when the owner said "I'm driving"
    (HH:MM:SS, matched to the log's wall column; None = never said). Keys:
      rows, has_speed, first_t / last_t, capture_s (logging), moved, move_t / move_wall (first moving row),
      last_move_t / last_move_wall (end of the last moving row), said_t, start ("moving" / "owner" / None),
      start_t, moving_s (drive time: seconds with the speed above 0), drive_s (start_t to the end of the last
      moving row, stops at lights included), before_s (logging before start_t), after_s (logging after the last
      moving row: parked idle)."""
    try:
        with open(path, encoding="utf-8", errors="replace", newline="") as f:
            rd = csv.DictReader(f)
            has_speed = SPEED_COL in (rd.fieldnames or [])
            rows = []
            speed = None
            for r in rd:
                t = _num(r.get("t_s"))
                if t is None:
                    continue
                s = _num(r.get(SPEED_COL))
                if s is not None:
                    speed = s   # forward-fill: blank between slow reads means "same as last read"
                rows.append((t, speed, (r.get("wall") or "").strip()))
    except (OSError, TypeError):
        return None
    c = {"rows": len(rows), "has_speed": has_speed, "first_t": None, "last_t": None, "capture_s": 0.0,
         "moved": False, "move_t": None, "move_wall": None, "last_move_t": None, "last_move_wall": None,
         "said_t": None, "start": None, "start_t": None, "moving_s": 0.0, "drive_s": 0.0, "before_s": 0.0,
         "after_s": 0.0}
    if not rows:
        return c
    c["first_t"], c["last_t"] = rows[0][0], rows[-1][0]
    c["capture_s"] = round(max(0.0, c["last_t"] - c["first_t"]), 1)
    moving = 0.0
    for i, (t, s, w) in enumerate(rows):
        if s is None or s <= 0:
            continue
        if c["move_t"] is None:
            c["moved"], c["move_t"], c["move_wall"] = True, t, w or None
        nxt = rows[i + 1] if i + 1 < len(rows) else None
        if nxt and nxt[0] > t:
            moving += nxt[0] - t
        c["last_move_t"], c["last_move_wall"] = (nxt[0], nxt[2] or None) if nxt else (t, w or None)
    c["moving_s"] = round(moving, 1)
    c["said_t"] = _said_t(rows, said_wall) if said_wall else None
    if c["moved"]:
        start, why = c["move_t"], "moving"
        if c["said_t"] is not None and c["said_t"] < start:
            start, why = max(c["said_t"], start - LEAD_MAX_S, c["first_t"]), "owner"
        c["start"], c["start_t"] = why, start
        c["drive_s"] = round(max(0.0, c["last_move_t"] - start), 1)
        c["before_s"] = round(start - c["first_t"], 1)
        c["after_s"] = round(max(0.0, c["last_t"] - c["last_move_t"]), 1)
    else:
        c["before_s"] = c["capture_s"]
    return c


def _min(s):
    return f"{(s or 0) / 60:.1f} min"


def describe(c):
    """One line for the driver: moving time, then the drive span and logging time apart."""
    if not c or not c["rows"]:
        return "drive clock: no rows logged yet"
    if not c["has_speed"]:
        return f"drive clock: unknown (no speed column); logging ran {_min(c['capture_s'])}"
    if not c["moved"]:
        return (f"drive clock not started: the car hasn't moved (speed 0); logging ran {_min(c['capture_s'])}, "
                "the drive clock starts when the car moves")
    first = f" at {c['move_wall']}" if c["move_wall"] else ""
    return (f"driving {_min(c['moving_s'])} moving since the car first moved{first} "
            f"({_min(c['drive_s'])} with stops); logging ran {_min(c['capture_s'])}: {_min(c['before_s'])} before "
            f"the drive, {_min(c['after_s'])} after the last movement")


def record(c):
    """The fields a start record keeps (drive.py writes them into <drive>_start.json)."""
    if not c:
        return {}
    return {"first_moving_wall": c["move_wall"], "first_moving_t_s": c["move_t"],
            "last_moving_wall": c["last_move_wall"], "drive_clock_start": c["start"], "moving_s": c["moving_s"],
            "drive_s": c["drive_s"], "logging_s": c["capture_s"], "logging_before_drive_s": c["before_s"],
            "logging_after_drive_s": c["after_s"]}
