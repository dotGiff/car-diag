#!/usr/bin/env python3
"""Trends across sessions: is the car getting better or worse? Stdlib only, no adapter.

    ./diag <vehicle> trend [--all] [--measure TEXT] [--json] [--chart OUT.svg|OUT.html]
    ./diag run trend <vehicle_dir> [same options]

One row per date for each tracked measure, with its limit, and a flag on any measure that moved toward
its limit by a meaningful amount (first reading vs latest). Sources, all already saved for the vehicle:

  scans/scan_*.json|md   Mode 06 test results (via scan_data.load_scans and scan_data.mode06_tests, one per
                         real test; per test, the last scan of a day that ran it wins, so a NOT RUN
                         re-scan after a clear doesn't erase that day's reading)
  logs/*.csv             warm-idle fuel trims, cruise trims, cruise λ, charging volts (obd_log CSVs; slow
                         PIDs forward-filled before windowing; warm idle and cruise are found with the same
                         rules as scorecard fill-obd: idle < 1 mph, < 1,000 RPM, coolant ≥ 80 °C; cruise
                         45–75 mph). All logs of one date are pooled. Logs without speed (leak_hunt) add none.
  history.csv            optional, hand-entered earlier readings that never came from a scan or log here
                         (another scan tool, a shop printout, a number in profile.md). Columns:
                           date,measure,value,min,max,source,note
                         date YYYY-MM-DD; measure is a measure id (below); min/max optional (Mode 06 takes
                         the limits from the scans when blank). A scan or log value on the same date wins.
  scorecard.json         purchase checks only: its mode06_history.catalyst rows count like history.csv.

Measure ids (stable; skills match on them):
  mode06:0xMM:I          Mode 06 MID 0xMM, result I within that MID (scan_data "index"; ":I" may be left
                         off in history.csv for 0). E.g. mode06:0x22:0 = catalyst bank 2. One measure per
                         real test (scan_data.mode06_tests): an evap split-limit pair (same value, limits
                         that meet at one boundary, e.g. the Fusion's 0.090" test as rows 0 and 2) is one
                         test with the id of its first row (mode06:0x3A:0) and its passing range as limits.
                         Changed 2026-12-02: such a pair used to give two ids (mode06:0x3A:0 always PASS,
                         mode06:0x3A:2 always FAIL); the second id (mode06:0x3A:2) is no longer produced.
                         A history.csv row that still names it stays a separate measure.
  idle_trim_b1/_b2       mean total trim (STFT + LTFT, %) at warm idle          normal −10..+10
  cruise_trim_b1/_b2     mean total trim at cruise                               normal −10..+10
  cruise_lambda_b1/_b2   median wideband λ (bank sensor 1) at cruise              normal 0.97..1.03
  charging_volts         median module volts with the engine running (> 500 RPM) normal 13.2..15.0

Flag rule. Headroom = distance from the value to the nearest active limit (negative = outside). Mode 06
limits are the scan's min/max. A min of 0 is "no lower limit" (lower is better) only when the test can't
read below 0 and no reading did; otherwise 0 is a real lower limit (limit.zero_floor in the JSON). "Can't
read below 0" comes from the scan's unit/scaling ID when it recorded one (scan_data "uas"/"signed": signed
IDs >= 0x80 and 0x39 can go negative). Scans without it (converted markdown) fall back to a guess from the
unit name (ratio, count, ms, A, V, %, degree... count as unsigned; pascal, mV/s and unknown units don't):
the scan didn't record signedness, so the guess can be wrong (limit.zero_floor_basis "unit_guess"). Log
measures
use the normal ranges above. Verdict, first reading vs latest:
  worse   headroom fell by ≥ the step, or the value crossed a limit  → flagged. For Mode 06 the latest
          value must also sit in the half of the range nearest the limit
  moving  Mode 06 only: headroom fell by ≥ the step but the value is still in the safe half of its range
          (a misfire share going 0 → 5% of a 32% limit). Shown, not flagged
  better  headroom grew by ≥ the step, or it came back inside
  steady  otherwise;  "one reading" with a single date;  "no limit" when there is nothing to measure against;
  context Mode 06 temperatures (test conditions such as catalyst temperature, not health): never flagged
Step: Mode 06 = 10% of the range; trims 5 points; λ 0.02; volts 0.3 V. The Mode 06 range is min..max when
both ends are real (a 0 floor counts), else the size of the one real limit (if that limit is 0: the
largest reading's size). A Mode 06 limit at the end of
the 16-bit encoding (65535 counts, ±8192 Pa, 7995 mV: 65535, 32767 or −32768 × a J1979 scaling factor) is a
placeholder, i.e. no limit on that side. With the scan's unit/scaling ID only that ID's ends count; without
it, a limit must sit within half a scale step of some ID's end, so round real limits (100 ms, 200, 50) stay
limits. Mode 06 counts with no real limit (misfire counters) are judged by
the value itself: a rise of 10 counts or more is "worse".
The same verdict is also worked out for the last step (previous reading vs latest, with 3+ dates). A measure
is flagged when either one is "worse", so a recent turn for the worse is caught even when an old reading
makes the whole span look steady. A measure whose latest reading is a scan result marked FAIL is always
flagged and always shown (flag_reason "scan_fail" when nothing else flagged it): the scan is never
contradicted.

--json (schema 1; add fields freely, bump SCHEMA on any change a reader must know about):
  {"schema": 1, "vehicle": dir name, "generated_at": "YYYY-MM-DDTHH:MM:SS",
   "sources": {"scans": [stem], "logs": [file name], "history": [file name],
               "not_read": [scan file]},   scans that couldn't read Mode 06 (scan_data not_read): no points
   "flags": [measure id],                       measures with "flag": true, in output order
   "measures": [{
     "id", "name", "kind": "mode06" | "log", "units",
     "mid": int | null, "index": int | null, "tid": int | null, "bank": int | null,
     "indexes": [int] | null, "split": bool,            Mode 06: the scan rows behind this test (two for an
                                                        evap split-limit pair, then "split" is true)
     "uas": int | null, "signed": bool | null,           Mode 06 unit/scaling ID and signedness from the latest
                                                        scan that recorded them; null when none did
     "limit": {"min": float|null, "max": float|null,     raw, from the latest reading (scan min/max, which
                                                        may be placeholders such as 65535 or ±8192)
               "kind": "fail" | "normal",
               "active": {"min": float|null, "max": float|null},   the limits the verdict uses: placeholder
                                                        ends are null, and so is a Mode 06 min of 0 when
                                                        zero_floor; for log measures, the normal range
               "zero_floor": bool,                      Mode 06 min 0 is the floor of a lower-is-better test
                                                        (the test can't read below 0, and no reading did).
                                                        False for signed tests, any reading below 0, and log
                                                        measures: then 0 is a real lower limit
               "zero_floor_basis": "scan" | "unit_guess" | null,   scan = from the recorded unit/scaling ID;
                                                        unit_guess = a guess from the unit name, the scan
                                                        didn't record signedness; null for log measures
               "rule": "headroom" | "count_rise" | "none"},   how the verdict was judged: distance to the
                                                        active limits; a rise in a Mode 06 count with no real
                                                        limit; or nothing to judge against ("no limit")
     "better": "lower" | "higher" | "inside" | null,    from the active limits; "lower" for count_rise;
                                                        null when rule is "none"
     "points": [{"date", "value", "min", "max", "status": "pass"|"fail"|"outside"|"inside"|null,
                 "headroom": float|null, "source": "scan"|"log"|"history"|"scorecard",
                 "file": str|null, "samples": int|null, "note": str|null}],      oldest first
     "change": {"first": float, "latest": float, "delta": float, "headroom_delta": float|null,
                "verdict": "worse"|"moving"|"better"|"steady"|"one reading"|"no limit"|"context",
                "crossed": bool, "last_step": same verdict words | null},
     "flag": bool,                              verdict or last_step is "worse", or the latest scan says FAIL
     "flag_reason": "overall" | "last_step" | "scan_fail" | null}]}   overall = first vs latest; last_step =
                                                        only the last step; scan_fail = the latest reading is a
                                                        scan result marked FAIL (never contradicted)
--chart writes an SVG (or an HTML page holding it) for a report or an artifact: catalyst, every flagged
Mode 06 test, idle and cruise trims, cruise λ and charging volts, with limits and normal ranges drawn.
"""
import argparse
import csv
import datetime as dt
import json
import math
import re
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from scan_data import MID_NAMES, load_scans, mode06_tests, not_read  # noqa: E402
from scorecard import is_cruise, is_warm_idle, load_log  # noqa: E402

SCHEMA = 1
M06_STEP = 0.10  # share of the Mode 06 min..max range that counts as a meaningful move
COUNT_STEP = 10  # Mode 06 counts with no real limit (misfire counters): a rise this big is "worse"
NEAR = 0.5       # Mode 06 "worse" also needs the latest value within this share of the range from the limit

LOG_MEASURES = {  # id: (name, units, lo, hi, step)
    "idle_trim_b1": ("Warm-idle fuel trim, bank 1", "%", -10.0, 10.0, 5.0),
    "idle_trim_b2": ("Warm-idle fuel trim, bank 2", "%", -10.0, 10.0, 5.0),
    "cruise_trim_b1": ("Cruise fuel trim, bank 1", "%", -10.0, 10.0, 5.0),
    "cruise_trim_b2": ("Cruise fuel trim, bank 2", "%", -10.0, 10.0, 5.0),
    "cruise_lambda_b1": ("Cruise λ, bank 1", "λ", 0.97, 1.03, 0.02),
    "cruise_lambda_b2": ("Cruise λ, bank 2", "λ", 0.97, 1.03, 0.02),
    "charging_volts": ("Charging volts (engine running)", "V", 13.2, 15.0, 0.3),
}
MIN_SAMPLES = 30  # rows a window needs before it counts (same as scorecard)
SOURCE_RANK = {"scan": 0, "log": 0, "history": 1, "scorecard": 2}  # lower wins on the same date


# ----------------------------------------------------------------------------- measure ids
def m06_id(mid, index=0):
    return f"mode06:0x{mid:02X}:{index}"


def parse_id(text):
    """Normalize a measure id from history.csv. Returns the canonical id or None."""
    t = text.strip()
    m = re.fullmatch(r"mode06:(?:0x)?([0-9A-Fa-f]{1,2})(?::(\d+))?", t)
    if m:
        return m06_id(int(m.group(1), 16), int(m.group(2) or 0))
    return t if t in LOG_MEASURES else None


def bank_of(name):
    m = re.search(r"Bank (\d)", name or "")
    return int(m.group(1)) if m else None


# ----------------------------------------------------------------------------- limits and verdicts
# J1979 Mode 06 unit/scaling IDs (Appendix E): (scale, offset). A limit that equals the 16-bit end of the
# encoding (raw 65535 unsigned; 32767 or -32768 signed, IDs >= 0x80) is a placeholder: "no limit on that side".
UAS_SCALE = {
    0x01: (1, 0), 0x02: (0.1, 0), 0x03: (0.01, 0), 0x04: (0.001, 0), 0x05: (0.0000305, 0), 0x06: (0.000305, 0),
    0x07: (0.25, 0), 0x08: (0.01, 0), 0x09: (1, 0), 0x0A: (0.122, 0), 0x0B: (0.001, 0), 0x0C: (0.01, 0),
    0x0D: (0.00390625, 0), 0x0E: (0.001, 0), 0x0F: (0.01, 0), 0x10: (1, 0), 0x11: (100, 0), 0x12: (1, 0),
    0x13: (1, 0), 0x14: (1, 0), 0x15: (1, 0), 0x16: (0.1, -40.0), 0x17: (0.01, 0), 0x18: (0.0117, 0),
    0x19: (0.079, 0), 0x1A: (1, 0), 0x1B: (10, 0), 0x1C: (0.01, 0), 0x1D: (0.5, 0), 0x1E: (0.0000305, 0),
    0x1F: (0.05, 0), 0x20: (0.00390625, 0), 0x21: (1, 0), 0x22: (1, 0), 0x23: (1, 0), 0x24: (1, 0), 0x25: (1, 0),
    0x26: (0.1, 0), 0x27: (0.01, 0), 0x28: (1, 0), 0x29: (0.25, 0), 0x2A: (0.001, 0), 0x2B: (1, 0),
    0x2C: (0.01, 0), 0x2D: (0.01, 0), 0x2F: (0.01, 0), 0x30: (0.001526, 0), 0x31: (0.001, 0),
    0x32: (0.0000305, 0), 0x33: (0.00024414, 0), 0x34: (1, 0), 0x35: (10, 0), 0x36: (0.01, 0), 0x37: (0.1, 0),
    0x38: (1, 0), 0x39: (0.01, -327.68), 0x3A: (0.001, 0), 0x3B: (0.0001, 0), 0x3C: (0.1, 0), 0x3D: (0.01, 0),
    0x3E: (0.00006103516, 0), 0x3F: (0.01, 0), 0x40: (1, 0), 0x41: (0.01, 0),
    0x81: (1, 0), 0x82: (0.1, 0), 0x83: (0.01, 0), 0x84: (0.001, 0), 0x85: (0.0000305, 0), 0x86: (0.000305, 0),
    0x87: (1, 0), 0x8A: (0.122, 0), 0x8B: (0.001, 0), 0x8C: (0.01, 0), 0x8D: (0.00390625, 0), 0x8E: (0.001, 0),
    0x90: (1, 0), 0x96: (0.1, 0), 0x99: (0.1, 0), 0x9C: (0.01, 0), 0x9D: (0.5, 0), 0xA8: (1, 0), 0xA9: (0.25, 0),
    0xAD: (0.01, 0), 0xAE: (0.1, 0), 0xAF: (0.01, 0), 0xB0: (0.003052, 0), 0xB1: (2, 0), 0xFC: (0.01, 0),
    0xFD: (0.001, 0), 0xFE: (0.25, 0),
}


def placeholder_values(uas):
    """[(value, scale)] at the ends of the 16-bit encoding for one unit/scaling ID."""
    scale, off = UAS_SCALE[uas]
    raws = (32767, -32768) if uas >= 0x80 else (65535,)
    return [(r * scale + off, scale) for r in raws]


ALL_PLACEHOLDERS = sorted({pv for u in UAS_SCALE for pv in placeholder_values(u)})


def is_placeholder(b, uas=None):
    """True when limit b is the end of the 16-bit encoding (no real limit). With the scan's unit/scaling ID,
    only that ID's ends count. Without it, every ID's ends are tried, but within half a scale step only (so a
    round real limit such as 100 ms or 200 is not mistaken for 65535 x 0.001526 = 100.006)."""
    if b is None or b == 0:
        return False
    if not math.isfinite(b):
        return True
    cands = placeholder_values(uas) if uas in UAS_SCALE else ALL_PLACEHOLDERS
    return any(abs(b - v) <= s / 2 + 1e-9 * abs(v) for v, s in cands)


# Fallback only, for scans that didn't record the unit/scaling ID (converted markdown, older obd_tool): a
# guess from the unit name. python-OBD uses the same names for signed and unsigned IDs (millivolt is 0x0A and
# 0x8A), so it can be wrong. Signed-only units (pascal, mV/s, ...) and unknown ones keep 0 as a real limit.
NONNEG_UNITS = {"ratio", "count", "millisecond", "second", "minute", "ampere", "milliampere", "volt", "millivolt",
                "ohm", "kiloohm", "milliohm", "hertz", "kilohertz", "millihertz", "kilometer", "gram",
                "gram / second", "percent", "degree", "kilogram / hour", "liter", "inch"}


def can_go_negative(uas):
    """J1979 unit/scaling ID: signed IDs (>= 0x80), and unsigned 0x39 (percent with a -327.68 offset)."""
    return uas >= 0x80 or uas == 0x39


def zero_floor_for(units, values, uas=None, signed=None):
    """(zero_floor, basis). zero_floor: a Mode 06 min of 0 is a floor, i.e. the test can't read below 0 and
    no reading did. basis "scan" when the scan recorded the unit/scaling ID (or signed), else "unit_guess"."""
    none_below = all(v >= 0 for v in values if v is not None)
    if uas is not None:
        return none_below and not can_go_negative(uas), "scan"
    if signed is not None:
        return none_below and not signed, "scan"
    return none_below and (units or "").strip().lower() in NONNEG_UNITS, "unit_guess"


def active_limits(kind, lo, hi, zero_floor=True, uas=None):
    """Mode 06 limits worth approaching. A limit at the end of the 16-bit encoding (65535 counts, ±8192 Pa,
    7995 mV...) is a placeholder, and min = 0 is the floor of a lower-is-better test when zero_floor (an
    unsigned unit, no reading below 0): neither counts."""
    if kind == "fail":
        if (lo == 0 and zero_floor) or is_placeholder(lo, uas):
            lo = None
        if is_placeholder(hi, uas):
            hi = None
    return lo, hi


def span(kind, lo, hi, values=(), uas=None):
    """Scale for steps and "near the limit": the min..max range when both ends are real (a 0 floor counts),
    else the size of the one real limit (when that limit is 0: the largest reading's size)."""
    if kind == "fail":
        lo = None if is_placeholder(lo, uas) else lo
        hi = None if is_placeholder(hi, uas) else hi
    if lo is not None and hi is not None:
        return hi - lo if hi > lo else None
    one = hi if hi is not None else lo
    if one == 0:
        one = max((abs(v) for v in values if v is not None), default=0)
    return abs(one) if one else None


def headroom(value, kind, lo, hi, zero_floor=True, uas=None):
    if value is None:
        return None
    lo, hi = active_limits(kind, lo, hi, zero_floor, uas)
    d = [x for x in ((value - lo) if lo is not None else None, (hi - value) if hi is not None else None)
         if x is not None]
    return min(d) if d else None


def step_for(m):
    if m["kind"] == "log":
        return LOG_MEASURES[m["id"]][4]
    sp = span("fail", m["limit"]["min"], m["limit"]["max"], [p["value"] for p in m["points"]], m.get("uas"))
    return M06_STEP * sp if sp else None


def verdict(h0, h1, step):
    if h0 is None or h1 is None or step is None:
        return "no limit", False
    crossed = h0 >= 0 > h1
    if crossed or h1 - h0 <= -step:
        return "worse", crossed
    if h0 < 0 <= h1 or h1 - h0 >= step:
        return "better", False
    return "steady", False


def is_context(m):
    """Mode 06 temperatures (e.g. the catalyst temperature the misfire monitor ran at) describe the test
    conditions, not the car's health: shown, never flagged."""
    return m["kind"] == "mode06" and "celsius" in (m["units"] or "").lower()


def near_limit(m, h):
    """Mode 06: latest headroom inside the half of the range (see span) nearest the limit."""
    sp = span("fail", m["limit"]["min"], m["limit"]["max"], [p["value"] for p in m["points"]], m.get("uas"))
    return h is None or not sp or h < NEAR * sp


def lims(m):
    """A measure's active limits (see active_limits), with its own zero-floor decision."""
    return active_limits(m["limit"]["kind"], m["limit"]["min"], m["limit"]["max"],
                         m["limit"].get("zero_floor", True), m.get("uas"))


def is_count_without_limit(m):
    lo, hi = lims(m)
    return m["kind"] == "mode06" and lo is None and hi is None and (m["units"] or "").lower() == "count"


def count_verdict(v0, v1):
    """Counts with no real limit (misfire counters, 0..65535): more is worse, by COUNT_STEP or more."""
    if v1 - v0 >= COUNT_STEP:
        return "worse"
    if v0 - v1 >= COUNT_STEP:
        return "better"
    return "steady"


def better_word(m):
    lo, hi = lims(m)
    if lo is None and hi is not None:
        return "lower"
    if hi is None and lo is not None:
        return "higher"
    if lo is not None:
        return "inside"
    return "lower" if is_count_without_limit(m) else None


# ----------------------------------------------------------------------------- collect
def new_measure(mid_=None, index=None, name=None, units=None, tid=None, log_id=None):
    if log_id:
        n, u, lo, hi, _ = LOG_MEASURES[log_id]
        return {"id": log_id, "name": n, "kind": "log", "units": u, "mid": None, "index": None, "tid": None,
                "bank": int(log_id[-1]) if log_id[-1].isdigit() else None, "indexes": None, "split": False,
                "limit": {"min": lo, "max": hi, "kind": "normal"}, "points": []}
    name = name or MID_NAMES.get(mid_, f"MID 0x{mid_:02X}")
    return {"id": m06_id(mid_, index), "name": name, "kind": "mode06", "units": units, "mid": mid_,
            "index": index, "tid": tid, "bank": bank_of(name), "indexes": [index], "split": False,
            "limit": {"min": None, "max": None, "kind": "fail"}, "points": []}


def add_point(measures, m, pt):
    """Keep one point per date: the best source wins (scan/log over history over scorecard)."""
    cur = measures.setdefault(m["id"], m)
    old = next((p for p in cur["points"] if p["date"] == pt["date"]), None)
    if old is not None:
        if SOURCE_RANK[pt["source"]] >= SOURCE_RANK[old["source"]]:
            return
        cur["points"].remove(old)
    cur["points"].append(pt)


def collect_scans(vdir, measures, sources):
    """One Mode 06 point per test per date: the day's last scan that ran that test. A later same-day scan with
    the test NOT RUN (a re-scan after a clear) doesn't erase the day's real reading."""
    latest = {}  # (measure id, date) -> (measure, point, split indexes or None)
    for rec in load_scans(vdir):  # oldest first, so a later run scan of the same day replaces an earlier one
        if not rec.get("taken_at"):
            continue
        if "mode06" in not_read(rec):   # no readings, not "no change": named so the trend isn't read as current
            sources.setdefault("not_read", []).append(rec.get("file"))
            continue
        date = rec["taken_at"][:10]
        rows = {(r.get("mid"), r.get("index", 0)): r for r in rec.get("mode06") or []}
        # one result per real test: an evap split-limit pair is one test, judged on its passing range
        for t in mode06_tests(rec):
            if t.get("mid") is None or t.get("status") == "NOT RUN" or fnum(t.get("value")) is None:
                continue
            idx = [0 if i is None else i for i in t["indexes"]]
            r = rows.get((t["mid"], idx[0]), {})
            m = new_measure(t["mid"], idx[0], t.get("mid_name"), t.get("units"), t.get("tid"))
            m["indexes"], m["split"] = idx, bool(t.get("split"))
            pt = {"date": date, "value": t["value"], "min": t.get("min"), "max": t.get("max"),
                  "source": "scan", "file": rec.get("file"), "samples": None, "note": None,
                  "status": (t.get("status") or "").lower() or None,
                  "_uas": r.get("uas"), "_signed": r.get("signed")}
            latest[(m["id"], date)] = (m, pt, idx if t.get("split") else None)
    used = {}
    for (_, date), (m, pt, split_idx) in sorted(latest.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        add_point(measures, m, pt)
        if split_idx:  # the measure may already exist (history.csv): mark it as the merged test
            measures[m["id"]]["indexes"], measures[m["id"]]["split"] = split_idx, True
        used.setdefault(pt["file"], date)
    sources["scans"].extend(sorted(used, key=lambda f: (used[f], f or "")))  # scans that gave a reading


def log_files(vdir):
    out = []
    for p in sorted((vdir / "logs").glob("*.csv")):
        if p.name.endswith("_annotated.csv"):
            continue
        m = re.match(r"(\d{4}-\d{2}-\d{2})", p.name)
        if m:
            out.append((m.group(1), p))
    return out


def window_stats(paths):
    """Pool every log of one date and return {measure_id: (value, samples, [files])}."""
    idle, cruise, running = [], [], []
    used = {"idle": set(), "cruise": set(), "run": set()}
    for p in paths:
        try:
            cols, rows = load_log(p)  # slow PIDs forward-filled
        except (OSError, csv.Error, UnicodeDecodeError):
            continue
        for r in rows:
            r = {k: (v if v is None or math.isfinite(v) else None) for k, v in r.items()}
            if is_warm_idle(r):
                idle.append(r)
                used["idle"].add(p.name)
            elif is_cruise(r):
                cruise.append(r)
                used["cruise"].add(p.name)
            if (r.get("rpm") or 0) > 500 and r.get("module_V") is not None:
                running.append(r["module_V"])
                used["run"].add(p.name)
    out = {}

    def trim(win, b):
        vals = [r[f"stft{b}_pct"] + r[f"ltft{b}_pct"] for r in win
                if r.get(f"stft{b}_pct") is not None and r.get(f"ltft{b}_pct") is not None]
        return (round(statistics.fmean(vals), 1), len(vals)) if len(vals) >= MIN_SAMPLES else None

    for b in (1, 2):
        for key, win, w in ((f"idle_trim_b{b}", idle, "idle"), (f"cruise_trim_b{b}", cruise, "cruise")):
            t = trim(win, b)
            if t:
                out[key] = (*t, sorted(used[w]))
        lam = [r[f"b{b}s1_lambda"] for r in cruise
               if r.get(f"b{b}s1_lambda") is not None and 0.5 <= r[f"b{b}s1_lambda"] <= 1.9]
        if len(lam) >= MIN_SAMPLES:
            out[f"cruise_lambda_b{b}"] = (round(statistics.median(lam), 3), len(lam), sorted(used["cruise"]))
    if len(running) >= MIN_SAMPLES:
        out["charging_volts"] = (round(statistics.median(running), 2), len(running), sorted(used["run"]))
    return out


def collect_logs(vdir, measures, sources):
    by_date = {}
    for date, p in log_files(vdir):
        by_date.setdefault(date, []).append(p)
        sources["logs"].append(p.name)
    for date, paths in sorted(by_date.items()):
        for mid_, (val, n, files) in window_stats(paths).items():
            add_point(measures, new_measure(log_id=mid_), {
                "date": date, "value": val, "min": None, "max": None, "source": "log",
                "file": ", ".join(files), "samples": n, "note": None, "status": None})


def fnum(x):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def collect_history(vdir, measures, sources, warn):
    p = vdir / "history.csv"
    if not p.is_file():
        return
    sources["history"].append(p.name)
    with open(p, newline="", encoding="utf-8-sig") as f:  # -sig: Excel/Numbers save a BOM
        for i, r in enumerate(csv.DictReader(f), start=2):
            mid_ = parse_id(r.get("measure") or "")
            date, val = (r.get("date") or "").strip(), fnum(r.get("value"))
            if not mid_ or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date) or val is None:
                warn(f"history.csv line {i}: skipped (need date YYYY-MM-DD, a known measure id, a number)")
                continue
            if mid_.startswith("mode06:"):
                _, mm, idx = mid_.split(":")
                m = new_measure(int(mm, 16), int(idx))
            else:
                m = new_measure(log_id=mid_)
            note = " · ".join(x for x in ((r.get("source") or "").strip(), (r.get("note") or "").strip()) if x)
            add_point(measures, m, {"date": date, "value": val, "min": fnum(r.get("min")), "max": fnum(r.get("max")),
                                    "source": "history", "file": p.name, "samples": None,
                                    "note": note or None, "status": None})


def collect_scorecard(vdir, measures, sources):
    p = vdir / "scorecard.json"
    if not p.is_file():
        return
    try:
        h = (json.loads(p.read_text(encoding="utf-8")).get("mode06_history") or {})
    except (OSError, ValueError):
        return
    lim, used = h.get("catalyst_limit"), False
    for e in h.get("catalyst") or []:
        for b in (1, 2):
            if e.get(f"b{b}") is None or not e.get("date"):
                continue
            used = True
            add_point(measures, new_measure(0x20 + b, 0), {
                "date": e["date"], "value": e[f"b{b}"], "min": 0.0 if lim is not None else None, "max": lim,
                "source": "scorecard", "file": p.name, "samples": None, "note": "scorecard mode06_history",
                "status": None})
    if used:
        sources["history"].append(p.name)


# ----------------------------------------------------------------------------- finish
def finish(m):
    m["points"].sort(key=lambda p: p["date"])
    if m["kind"] == "mode06":
        # limits: the latest reading that has them; fill readings without limits (history) from it
        lim_pt = next((p for p in reversed(m["points"]) if p["max"] is not None or p["min"] is not None), None)
        if lim_pt:
            m["limit"]["min"], m["limit"]["max"] = lim_pt["min"], lim_pt["max"]
        if not m["units"]:
            m["units"] = None
        for p in m["points"]:
            if p["min"] is None and p["max"] is None:
                p["min"], p["max"] = m["limit"]["min"], m["limit"]["max"]
    lo_hi = lambda p: (p["min"], p["max"]) if m["kind"] == "mode06" else (m["limit"]["min"], m["limit"]["max"])
    kind = m["limit"]["kind"]
    src = next((p for p in reversed(m["points"]) if p.get("_uas") is not None or p.get("_signed") is not None),
               {})
    m["uas"], m["signed"] = src.get("_uas"), src.get("_signed")
    if m["uas"] is not None:
        m["signed"] = m["uas"] >= 0x80
    for p in m["points"]:
        p.pop("_uas", None)
        p.pop("_signed", None)
    if m["kind"] == "mode06":
        zf, basis = zero_floor_for(m["units"], [p["value"] for p in m["points"]], m["uas"], m["signed"])
    else:
        zf, basis = False, None
    m["limit"]["zero_floor"], m["limit"]["zero_floor_basis"] = zf, basis
    for p in m["points"]:
        h = headroom(p["value"], kind, *lo_hi(p), zf, m["uas"] if m["kind"] == "mode06" else None)
        p["headroom"] = round(h, 6) if h is not None else None
        if p["status"] is None and h is not None:
            p["status"] = ("pass" if h >= 0 else "fail") if kind == "fail" else ("inside" if h >= 0 else "outside")
    a_lo, a_hi = lims(m)
    m["limit"]["active"] = {"min": a_lo, "max": a_hi}
    m["limit"]["rule"] = ("count_rise" if is_count_without_limit(m) else
                          "headroom" if a_lo is not None or a_hi is not None else "none")
    m["better"] = better_word(m)
    pts, step = m["points"], step_for(m)
    first, last = pts[0], pts[-1]
    if len(pts) == 1:
        v, crossed, last_step = "one reading", False, None
    elif is_context(m):
        v, crossed, last_step = "context", False, None
    elif is_count_without_limit(m):
        v, crossed = count_verdict(first["value"], last["value"]), False
        last_step = count_verdict(pts[-2]["value"], last["value"]) if len(pts) > 2 else None
    else:
        def judged(p0):
            w, c = verdict(p0["headroom"], last["headroom"], step)
            if w == "worse" and not c and m["kind"] == "mode06" and not near_limit(m, last["headroom"]):
                w = "moving"  # toward the limit, but still in the safe half of its range: shown, not flagged
            return w, c
        v, crossed = judged(first)
        last_step = judged(pts[-2])[0] if len(pts) > 2 else None
    hd = (last["headroom"] - first["headroom"]) if first["headroom"] is not None and last["headroom"] is not None \
        else None
    m["change"] = {"first": first["value"], "latest": last["value"], "delta": round(last["value"] - first["value"], 6),
                   "headroom_delta": round(hd, 6) if hd is not None else None, "verdict": v, "crossed": crossed,
                   "last_step": last_step}
    scan_fail = last["source"] == "scan" and last["status"] == "fail"
    m["flag"] = v == "worse" or last_step == "worse" or scan_fail
    m["flag_reason"] = ("overall" if v == "worse" else "last_step" if last_step == "worse" else
                        "scan_fail" if scan_fail else None)
    return m


def order_key(m):
    if m["kind"] == "log":
        return (1, list(LOG_MEASURES).index(m["id"]), 0)
    return (0, m["mid"], m["index"])


def build(vdir, warn=lambda s: print(s, file=sys.stderr)):
    vdir = Path(vdir)
    measures, sources = {}, {"scans": [], "logs": [], "history": [], "not_read": []}
    if (vdir / "scans").is_dir():
        collect_scans(vdir, measures, sources)
    if (vdir / "logs").is_dir():
        collect_logs(vdir, measures, sources)
    collect_history(vdir, measures, sources, warn)
    collect_scorecard(vdir, measures, sources)
    ms = sorted((finish(m) for m in measures.values() if m["points"]), key=order_key)
    return {"schema": SCHEMA, "vehicle": vdir.resolve().name,
            "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
            "sources": sources, "flags": [m["id"] for m in ms if m["flag"]], "measures": ms}


# ----------------------------------------------------------------------------- text
def fmt(v, units=None):
    if v is None:
        return "?"
    if units == "%":
        return f"{v:+.1f}%"
    if units == "λ":
        return f"{v:.3f}"
    if units == "V":
        return f"{v:.2f} V"
    a = abs(v)
    s = f"{v:.0f}" if a >= 100 else f"{v:.3f}".rstrip("0").rstrip(".") if a < 10 else f"{v:.1f}"
    return s


def limit_text(m):
    lo, hi = lims(m)
    u = m["units"] if m["kind"] == "log" else None
    if m["limit"]["kind"] == "normal":
        return f"normal {fmt(lo, u)} to {fmt(hi, u)}"
    if lo is None and hi is not None:
        return f"lower is better, fail above {fmt(hi)}"
    if hi is None and lo is not None:
        return f"higher is better, fail below {fmt(lo)}"
    if lo is not None:
        return f"pass between {fmt(lo)} and {fmt(hi)}"
    if is_count_without_limit(m):
        return f"no limit; judged on count rise, {COUNT_STEP}+ counts = worse"
    return "no limit"


def interesting(m):
    """Mode 06 tests shown without --all: flagged, improved, or failing on the latest reading."""
    return m["kind"] == "log" or m["flag"] or m["change"]["verdict"] in ("better", "moving") or \
        m["points"][-1]["status"] == "fail" or \
        (m["points"][-1]["headroom"] is not None and m["points"][-1]["headroom"] < 0)


def label(m):
    if m["kind"] == "mode06":
        res = ("results " + "+".join(str(i) for i in m["indexes"]) + ", one test" if m.get("split")
               else f"result {m['index']}")
        return f"{m['name']} (Mode 06 MID 0x{m['mid']:02X}, {res}{', ' + m['units'] if m['units'] else ''})"
    return m["name"]


def src_text(p):
    if p["source"] == "log":
        return f"{p['samples']} samples: {p['file']}"
    if p["source"] == "scan":
        return p["file"] or "scan"
    return f"{p['file']}" + (f" ({p['note']})" if p.get("note") else "")


def render_text(res, show_all=False):
    out = [f"Trends for {res['vehicle']}: {len(res['sources']['scans'])} scan dates, "
           f"{len(res['sources']['logs'])} logs" + (f", earlier readings from {', '.join(res['sources']['history'])}"
                                                     if res["sources"]["history"] else "")]
    for f in res["sources"].get("not_read") or []:
        out.append(f"Skipped {f}: it couldn't read Mode 06 (adapter/read failure), so its readings are missing, "
                   "not unchanged. Re-scan with the key on.")
    hidden = 0
    for m in res["measures"]:
        if not show_all and not interesting(m):
            hidden += 1
            continue
        u = m["units"] if m["kind"] == "log" else None
        out += ["", f"{label(m)}   [{limit_text(m)}]"]
        for p in m["points"]:
            out.append(f"  {p['date']}  {fmt(p['value'], u):>9}  {(p['status'] or '').upper():<7}  {src_text(p)}")
        c = m["change"]
        if c["verdict"] == "one reading":
            continue
        tag = {"worse": ">> WORSE", "better": "   better", "steady": "   steady", "no limit": "   no limit",
               "context": "   test condition, not a health score",
               "moving": "   moving toward the limit (still in the safe half)"}[c["verdict"]]
        line = f"{tag}: {fmt(c['first'], u)} → {fmt(c['latest'], u)}"
        lo, hi = lims(m)
        if c["verdict"] == "worse" and hi is not None and m["better"] == "lower":
            line += f" (limit {fmt(hi, u)})"
        if m["points"][-1]["headroom"] is not None and m["points"][-1]["headroom"] < 0:
            line += ", now outside the limit" if m["limit"]["kind"] == "fail" else ", now outside the normal range"
        elif m["points"][-1]["status"] == "fail":
            line += ", and the scan marks it FAIL"
        if m.get("flag_reason") == "scan_fail":
            line = ">> FAIL (scan), " + line.strip()
        if c["last_step"] and c["last_step"] != c["verdict"]:
            prev = m["points"][-2]
            step_txt = f"{fmt(prev['value'], u)} → {fmt(c['latest'], u)}"
            if m.get("flag_reason") == "last_step":
                line = f">> WORSE since the last reading: {step_txt}. Overall " + line.strip()
            else:
                line += f". Last step {c['last_step']}: {step_txt}"
        out.append(line)
    if hidden:
        out += ["", f"{hidden} more Mode 06 results steady and inside their limits (--all shows them)."]
    flags = [m for m in res["measures"] if m["flag"]]
    out += ["", "Flagged (getting worse or failing): " + (", ".join(m["name"] + (f" [{m['index']}]" if m["kind"] == "mode06"
                                                                               and m["index"] else "")
                                                             for m in flags) if flags else "none")]
    return "\n".join(out)


# ----------------------------------------------------------------------------- chart (SVG)
SERIES = ["#257de0", "#f47230"]  # dataviz categorical slots 1-2 (light); dark steps in the <style>
SERIES_DARK = ["#338ced", "#e76624"]


def panels(res):
    """[(title, units, [measures])]: catalyst, flagged Mode 06, then the log measures by bank pair."""
    by = {m["id"]: m for m in res["measures"]}
    out, seen = [], set()
    cat = [by[i] for i in (m06_id(0x21), m06_id(0x22)) if i in by]
    if cat:
        out.append(("Catalyst (Mode 06, lower is better)", None, cat))
        seen.update(m["id"] for m in cat)
    for m in res["measures"]:
        if m["kind"] == "mode06" and m["flag"] and m["id"] not in seen:
            out.append((f"{m['name']} [{m['index']}]", m["units"], [m]))
    for title, ids in (("Warm-idle fuel trim (%)", ("idle_trim_b1", "idle_trim_b2")),
                       ("Cruise fuel trim (%)", ("cruise_trim_b1", "cruise_trim_b2")),
                       ("Cruise λ", ("cruise_lambda_b1", "cruise_lambda_b2")),
                       ("Charging volts", ("charging_volts",))):
        ms = [by[i] for i in ids if i in by]
        if ms:
            out.append((title, ms[0]["units"], ms))
    return out


def nice_ticks(lo, hi, n=4):
    """Round axis ticks (1, 2, 2.5, 5 × 10^k) covering lo..hi."""
    import math
    raw = (hi - lo) / n or 1
    mag = 10 ** math.floor(math.log10(raw))
    step = next(k * mag for k in (1, 2, 2.5, 5, 10) if k * mag >= raw)
    start = math.floor(lo / step) * step
    out, v = [], start
    while v < hi + step * 0.5:
        out.append(round(v, 10))
        v += step
    return out if len(out) > 1 else [start, start + step]


def esc(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def render_svg(res):
    ps = panels(res)
    dates = sorted({p["date"] for _, _, ms in ps for m in ms for p in m["points"]})
    W, PH, L, R, T = 640, 170, 64, 24, 34
    H = 40 + len(ps) * PH + 10
    day = lambda d: dt.date.fromisoformat(d).toordinal()
    if not dates:
        dates = [dt.date.today().isoformat()]
    d0, d1 = day(dates[0]), day(dates[-1])
    span = max(d1 - d0, 1)
    x = lambda d: L + (day(d) - d0) / span * (W - L - R) if d1 > d0 else (L + W - R) / 2
    s = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="{W}" height="{H}" '
         f'role="img" aria-label="Trends for {esc(res["vehicle"])}">',
         "<style>svg{--bg:#fff;--ink:#191919;--ink2:#666;--grid:#e6e6e6;--band:#00b89422;--lim:#dc3c3d;"
         f"--s1:{SERIES[0]};--s2:{SERIES[1]}}}"
         "@media (prefers-color-scheme:dark){svg{--bg:#191919;--ink:#efefef;--ink2:#9c9c9c;--grid:#333;"
         f"--band:#00a88833;--lim:#eb6263;--s1:{SERIES_DARK[0]};--s2:{SERIES_DARK[1]}}}}}"
         "text{font:12px system-ui,-apple-system,sans-serif;fill:var(--ink)}.sub{fill:var(--ink2);font-size:11px}"
         ".t{font-weight:600;font-size:13px}</style>",
         f'<rect width="{W}" height="{H}" fill="var(--bg)"/>',
         f'<text x="{L}" y="22" class="t">Trends: {esc(res["vehicle"])}</text>',
         f'<circle cx="{W - 190}" cy="18" r="4" fill="var(--s1)"/><text x="{W - 182}" y="22" class="sub">bank 1</text>'
         f'<circle cx="{W - 130}" cy="18" r="4" fill="var(--s2)"/><text x="{W - 122}" y="22" class="sub">bank 2</text>'
         f'<line x1="{W - 72}" y1="18" x2="{W - 56}" y2="18" stroke="var(--lim)" stroke-width="1.5" stroke-dasharray="4 3"/>'
         f'<text x="{W - 52}" y="22" class="sub">limit</text>']
    for i, (title, units, ms) in enumerate(ps):
        top = 40 + i * PH + T
        bot = 40 + (i + 1) * PH - 24
        vals = [p["value"] for m in ms for p in m["points"] if math.isfinite(p["value"])]
        limit_vals = []
        for m in ms:
            lo, hi = lims(m)
            limit_vals += [v for v in (lo, hi) if v is not None]
        near = [v for v in limit_vals if not vals or abs(v - statistics.fmean(vals)) <= 3 * (max(vals) - min(vals) + 1e-9) + abs(statistics.fmean(vals))]
        lo_v, hi_v = min(vals + near), max(vals + near)
        pad = (hi_v - lo_v) * 0.15 or abs(hi_v) * 0.1 or 1
        ticks = nice_ticks(lo_v - pad, hi_v + pad)
        lo_v, hi_v = ticks[0], ticks[-1]
        y = lambda v: bot - (v - lo_v) / (hi_v - lo_v) * (bot - top)
        s.append(f'<text x="{L}" y="{top - 12}" class="t">{esc(title)}</text>')
        for g in ticks:
            s.append(f'<line x1="{L}" x2="{W - R}" y1="{y(g):.1f}" y2="{y(g):.1f}" stroke="var(--grid)" stroke-width="1"/>'
                     f'<text x="{L - 6}" y="{y(g) + 4:.1f}" text-anchor="end" class="sub">{esc(fmt(g))}</text>')
        m0 = ms[0]
        lo, hi = lims(m0)
        if m0["limit"]["kind"] == "normal" and lo is not None and hi is not None:
            a, b = max(min(hi, hi_v), lo_v), min(max(lo, lo_v), hi_v)
            s.append(f'<rect x="{L}" width="{W - L - R}" y="{y(a):.1f}" height="{max(y(b) - y(a), 0):.1f}" fill="var(--band)">'
                     f'<title>normal range {fmt(lo)} to {fmt(hi)}</title></rect>')
        elif m0["limit"]["kind"] == "fail":
            for v in (lo, hi):
                if v is not None and lo_v <= v <= hi_v:
                    s.append(f'<line x1="{L}" x2="{W - R}" y1="{y(v):.1f}" y2="{y(v):.1f}" stroke="var(--lim)" '
                             f'stroke-width="1.5" stroke-dasharray="4 3"><title>limit {fmt(v)}</title></line>')
        ends = []
        for k, m in enumerate(ms):
            col = f"var(--s{(m['bank'] or 1) if len(ms) > 1 else 1})"
            pts = [(x(p["date"]), y(p["value"]), p) for p in m["points"]]
            if len(pts) > 1:
                s.append('<polyline fill="none" stroke="' + col + '" stroke-width="2" points="' +
                         " ".join(f"{a:.1f},{b:.1f}" for a, b, _ in pts) + '"/>')
            for a, b, p in pts:
                s.append(f'<circle cx="{a:.1f}" cy="{b:.1f}" r="4.5" fill="{col}" stroke="var(--bg)" stroke-width="2">'
                         f'<title>{esc(m["name"])} {p["date"]}: {esc(fmt(p["value"], m["units"] if m["kind"] == "log" else None))}'
                         f' ({esc(p["source"])})</title></circle>')
            if pts:  # direct label on the latest point; the second one goes below when they'd collide
                a, b, p = pts[-1]
                ly = b + 17 if any(abs(b - e) < 24 for e in ends) else b - 8
                ends.append(b)
                s.append(f'<text x="{min(a + 8, W - R - 30):.1f}" y="{ly:.1f}" class="sub">'
                         f'{esc(fmt(p["value"], m["units"] if m["kind"] == "log" else None))}</text>')
        for d in dates:
            s.append(f'<text x="{x(d):.1f}" y="{bot + 16}" text-anchor="middle" class="sub">{d[5:]}</text>')
    s.append("</svg>")
    return "\n".join(s)


def render_html(res):
    rows = "".join(f"<tr><td>{esc(m['name'])}</td><td>{p['date']}</td><td>{esc(fmt(p['value']))}</td>"
                   f"<td>{esc(p['status'] or '')}</td><td>{esc(m['change']['verdict'])}</td></tr>"
                   for _, _, ms in panels(res) for m in ms for p in m["points"])
    return ("<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>Trends {esc(res['vehicle'])}</title><style>:root{{color-scheme:light dark}}"
            "body{margin:0;padding:16px;background:#fff;color:#191919;font:14px system-ui,sans-serif}"
            "@media (prefers-color-scheme:dark){body{background:#191919;color:#efefef}}"
            "svg{max-width:100%;height:auto}table{border-collapse:collapse;margin-top:16px}"
            "td,th{padding:4px 10px;border-bottom:1px solid #8884;text-align:left}</style></head><body>"
            + render_svg(res) +
            "<details><summary>Table</summary><table><tr><th>Measure</th><th>Date</th><th>Value</th><th>Status</th>"
            f"<th>Trend</th></tr>{rows}</table></details></body></html>")


# ----------------------------------------------------------------------------- CLI
def main(argv=None):
    ap = argparse.ArgumentParser(description="Trends across sessions for one vehicle (no adapter).")
    ap.add_argument("dir", nargs="?", default=".", help="vehicle dir (default: current dir, as ./diag <v> trend)")
    ap.add_argument("--json", action="store_true", help="machine-readable output (schema in this file's docstring)")
    ap.add_argument("--all", action="store_true", help="show every Mode 06 result, not just moving or failing ones")
    ap.add_argument("--measure", action="append", default=[],
                    help="only measures whose id or name contains TEXT (repeatable), e.g. catalyst, 0x22, idle")
    ap.add_argument("--chart", metavar="OUT", help="write a chart: .svg (for a report) or .html (for an artifact)")
    a = ap.parse_args(argv)
    vdir = Path(a.dir)
    if not vdir.is_dir():
        sys.exit(f"{a.dir}: not a vehicle dir")
    res = build(vdir)
    if a.measure:
        keep = [t.lower() for t in a.measure]
        res["measures"] = [m for m in res["measures"]
                           if any(t in m["id"].lower() or t in m["name"].lower() for t in keep)]
        res["flags"] = [m["id"] for m in res["measures"] if m["flag"]]
    if not res["measures"]:
        print("No scans, logs or history.csv readings to trend yet.", file=sys.stderr)
    if a.chart:
        out = Path(a.chart)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(render_html(res) if out.suffix.lower() in (".html", ".htm") else render_svg(res),
                       encoding="utf-8")
        print(f"chart: {out}", file=sys.stderr if a.json else sys.stdout)
    if a.json:
        print(json.dumps(res, indent=1, ensure_ascii=False))
    else:
        print(render_text(res, show_all=a.all or bool(a.measure)))


if __name__ == "__main__":
    main()
