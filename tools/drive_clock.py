#!/usr/bin/env python3
"""Two clocks for one drive log (#99): when logging started vs when the drive started.

Logging may start well before the drive: at key on (auto_drive, #85, so the crank is captured) or while the car
idles parked (car_checks phase C on 2026-12-05 logged 20 minutes of idle before the owner drove 3). Any time
told to the driver ("drive 15 minutes", "driving 12 min") counts from the drive clock, which starts at the first
moving row (speed above 0, forward-filled: slow PIDs are blank between reads) or when the owner said
"I'm driving", whichever came first. The capture clock (first to last logged row) only says how long logging ran.

    import drive_clock
    c = drive_clock.clock("logs/2026-12-05_test_drive_1100.csv", said_driving_s=None)
    c["drive_s"], c["start"], drive_clock.describe(c)

Reads a saved CSV only; never opens a port.
"""
import csv

SPEED_COL = "speed_kph"


def _num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def clock(path, said_driving_s=None):
    """Clocks of a drive log, or None when it can't be read. `said_driving_s`: when the owner said "I'm driving",
    in the log's t_s seconds (None: never said). Keys:
      rows, has_speed (a speed_kph column), first_t / last_t (t_s of the first / last row), capture_s,
      moved (a row with speed > 0), move_t / move_wall (the first moving row), start ("moving" / "owner" / None),
      start_t (t_s the drive clock starts), drive_s (start_t to the last row; 0 if it never started),
      moving_s (seconds with the speed above 0), before_s (logging before the drive clock started)."""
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
         "moved": False, "move_t": None, "move_wall": None, "start": None, "start_t": None, "drive_s": 0.0,
         "moving_s": 0.0, "before_s": 0.0}
    if not rows:
        return c
    c["first_t"], c["last_t"] = rows[0][0], rows[-1][0]
    c["capture_s"] = round(max(0.0, c["last_t"] - c["first_t"]), 1)
    moving = 0.0
    for (t0, s0, _), (t1, _s1, _) in zip(rows, rows[1:]):
        if s0 is not None and s0 > 0 and t1 > t0:
            moving += t1 - t0
    c["moving_s"] = round(moving, 1)
    hit = next(((t, w) for t, s, w in rows if s is not None and s > 0), None)
    if hit:
        c["moved"], c["move_t"], c["move_wall"] = True, hit[0], hit[1] or None
    said = _num(said_driving_s)
    cands = [(t, why) for t, why in ((c["move_t"], "moving"), (said, "owner")) if t is not None]
    if cands:
        t, why = min(cands)
        t = max(t, c["first_t"])
        c["start"], c["start_t"] = why, t
        c["drive_s"] = round(max(0.0, c["last_t"] - t), 1)
        c["before_s"] = round(t - c["first_t"], 1)
    else:
        c["before_s"] = c["capture_s"]
    return c


def _min(s):
    return f"{(s or 0) / 60:.1f} min"


def describe(c):
    """One line for the driver: drive time from the drive clock, logging time apart."""
    if not c or not c["rows"]:
        return "drive clock: no rows logged yet"
    if not c["has_speed"]:
        return f"drive clock: unknown (no speed column); logging ran {_min(c['capture_s'])}"
    if c["start"] is None:
        return (f"drive clock not started: the car hasn't moved (speed 0); logging ran {_min(c['capture_s'])}, "
                "the drive clock starts when the car moves")
    since = (f"the car first moved at {c['move_wall']}" if c["start"] == "moving" and c["move_wall"]
             else "the car first moved" if c["start"] == "moving" else "you said you were driving")
    return (f"driving {_min(c['drive_s'])} since {since} ({_min(c['moving_s'])} moving); logging ran "
            f"{_min(c['capture_s'])}, {_min(c['before_s'])} of it before the drive")


def record(c):
    """The fields a start record keeps (drive.py writes them into <drive>_start.json)."""
    if not c:
        return {}
    return {"first_moving_wall": c["move_wall"], "first_moving_t_s": c["move_t"], "drive_clock_start": c["start"],
            "drive_s": c["drive_s"], "moving_s": c["moving_s"], "logging_s": c["capture_s"],
            "logging_before_drive_s": c["before_s"]}
