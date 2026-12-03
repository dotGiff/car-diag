#!/usr/bin/env python3
"""EVAP (fuel vapor) verdicts from saved scans and logs. Read-only: never talks to the adapter.

    ./diag run evap_check scan    <dir> [scan.md]  [--json]   # codes, readiness, Mode 06 evap tests
    ./diag run evap_check log     <dir> [log.csv]  [--json]   # purge windows vs tank pressure
    ./diag run evap_check monitor <dir>            [--json]   # could the evap monitor have run?

<dir> is a vehicle directory: a path (vehicles/2012-ford-fusion), a name under vehicles/, or omitted
when run from inside the vehicle dir (./diag <vehicle> evap_check scan). Defaults: the newest
scans/scan_*.md and the newest logs/*.csv that has purge_cmd_pct (never *_annotated.csv).
Plain-language verdict first, details below. Stdlib only. Thresholds follow the /evap-leak skill.
"""
import argparse
import csv
import datetime as dt
import json
import re
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from scan_data import load_scan, mode06_tests, not_read  # noqa: E402
from scorecard import PARTIAL, parse_scan, resolve_dir  # noqa: E402  (stdlib-only module, same folder)
from cold_check import COLD_MAX, SOAK_GAP  # noqa: E402  (stdlib-only: cold engine ≤ COLD_MAX; soaked = coolant within SOAK_GAP of intake air)

PA_PER_INH2O = 249.089
FUEL_LO, FUEL_HI = 25.0, 75.0
PURGE_ON = 5.0        # % commanded purge that counts as "purging"
PURGE_REAL = 20.0     # % purge that should pull visible vacuum (skill table)
VAC_PULL = -125.0     # Pa (≈ −0.5 inH2O): purge is pulling vacuum on the tank side
NEAR_ZERO = 60.0      # Pa (≈ 0.25 inH2O): "stays ≈ 0"
EVAP_MIDS = {0x39: 'cap off / 0.150"', 0x3A: '0.090" leak', 0x3B: '0.040" leak', 0x3C: '0.020" leak',
             0x3D: "purge flow"}
NAME_TO_MID = {'(Cap Off / 0.150")': 0x39, '(0.090")': 0x3A, '(0.040")': 0x3B, '(0.020")': 0x3C,
               "Purge Flow": 0x3D}
EVAP_CODES = {
    "P0440": "Evap system malfunction (general)",
    "P0441": "Evap incorrect purge flow",
    "P0442": "Small evap leak (about 0.040\")",
    "P0443": "Purge valve circuit",
    "P0444": "Purge valve circuit open",
    "P0445": "Purge valve circuit shorted",
    "P0446": "Vent valve/control performance (vent blocked or stuck)",
    "P0447": "Vent valve circuit open",
    "P0448": "Vent valve circuit shorted",
    "P0449": "Vent valve/solenoid circuit",
    "P0450": "Tank pressure sensor circuit",
    "P0451": "Tank pressure sensor range/performance",
    "P0452": "Tank pressure sensor reads low",
    "P0453": "Tank pressure sensor reads high",
    "P0454": "Tank pressure sensor intermittent",
    "P0455": "Gross evap leak (about 0.090\"+) or no vacuum reached in the test",
    "P0456": "Very small evap leak (about 0.020\"), often a cap seal",
    "P0457": "Evap leak: fuel cap / capless filler loose or off",
    "P0496": "Evap flow during a non-purge condition (purge valve stuck open)",
    "P0497": "Evap low purge flow",
    "P2196": "O2 sensor stuck rich (bank 1); often a stuck-open purge valve on cars with evap trouble",
    "P2198": "O2 sensor stuck rich (bank 2); often a stuck-open purge valve on cars with evap trouble",
}
ENABLE = ("Typical enable conditions (vary by maker): 6–8 h cold soak (engine off, coolant ≈ ambient), "
          "tank between ¼ and ¾, ambient ≈ 4–35 °C (40–95 °F), then a normal drive with some steady cruise. "
          "Some makers run it with the key off after parking.")
DO_THIS = ("Keep the tank between ¼ and ¾, let the car sit 8 h (overnight), then drive normally 20+ min "
           "with some steady 40–60 mph cruise, then re-scan.")


def inh2o(pa):
    return pa / PA_PER_INH2O


def pa_txt(pa):
    return f"{pa:+.0f} Pa ({inh2o(pa):+.2f} inH2O)"


def fnum(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def pick_dir_and_file(paths, want):
    """[dir] [file] in either order; dir defaults to the current directory."""
    d = f = None
    for p in paths:
        q = Path(p).expanduser()
        if q.is_file() or q.suffix in (".md", ".csv"):
            f = q
        else:
            d = resolve_dir(p)
    d = d or Path.cwd()
    if f is not None and not f.exists() and (d / f).exists():
        f = d / f
    if not (d / "scans").exists() and not (d / "logs").exists():
        sys.exit(f"{d}: not a vehicle dir (no scans/ or logs/). Pass vehicles/<slug> or <slug>.")
    return d, f


def scan_time(p):
    m = re.search(r"scan_(\d{4}-\d{2}-\d{2})_(\d{4})", p.name)
    return dt.datetime.strptime(m.group(1) + m.group(2), "%Y-%m-%d%H%M") if m else None


def all_scans(d):
    return sorted((d / "scans").glob("scan_*.md"), key=lambda p: p.name)


CLEAR_MARKER = re.compile(r"\[(?:maint:)?clear\]", re.I)    # typed marker: the clear was done
CLEAR_MENTION = re.compile(r"\w*clear\w*|\berase\w*|\breset\w*|\bmode ?0?4\b", re.I)
CLEAR_DONE = re.compile(r"\bcleared\b|\berased\b|\bclear --yes\b", re.I)
CLEAR_HEDGE = re.compile(r"\b(?:recommend\w*|need(?:s|ed)?|due|will|to be|should|plan\w*|pending|scheduled|next|"
                         r"todo|to-do|later|declined|not|never|without|unclear|if|whether|maybe|may|might|"
                         r"\w+n't)\b", re.I)
NO_BEFORE = re.compile(r"\bno\s+(?:(?:codes?|dtcs?)\s+)?$", re.I)   # "no clear", "no codes cleared"


def clear_kind(text):
    """How a repair-log text speaks of a code clear: "cleared" (a [clear] / [maint:clear] marker, or a clause
    with done wording such as "cleared"/"erased"/"clear --yes" and no intent, hedge or negation word: will,
    should, recommended, pending, not, never, …n't; "no" only right before the clear word), "maybe" (it
    mentions clearing/erasing/resetting codes some other way: the reader must check the quote), or None.
    Clauses split at ; , . ( ) — a dash or colon doesn't end one."""
    text = str(text or "")
    if CLEAR_MARKER.search(text):
        return "cleared"
    if not CLEAR_MENTION.search(text):
        return None
    for clause in re.split(r"[;,.()]", text):
        for m in CLEAR_DONE.finditer(clause):
            if not CLEAR_HEDGE.search(clause) and not NO_BEFORE.search(clause[:m.start()]):
                return "cleared"
    return "maybe"


def says_cleared(text):
    """True only for a confident clear (see clear_kind)."""
    return clear_kind(text) == "cleared"


def repair_log_clears(d):
    """Repair-log rows that mention a code clear: [(date, text, kind)], kind "cleared" (text = work_done) or
    "maybe" (text = the field that mentions it, for the quote).
    A row is "cleared" when any of work_done / codes_after says so, else "maybe" when either mentions it."""
    f = d / "repair-log.csv"
    if not f.exists():
        return []
    out = []
    with f.open(newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            kinds = {k: clear_kind(r.get(k)) for k in ("work_done", "codes_after")}
            if "cleared" in kinds.values():
                out.append((r.get("date") or "", (r.get("work_done") or "").strip(), "cleared"))
            elif "maybe" in kinds.values():   # quote the words that mention it
                field = next(k for k, v in kinds.items() if v == "maybe")
                out.append((r.get("date") or "", (r.get(field) or "").strip(), "maybe"))
    return out


def clears_from_repair_log(d):
    """Repair-log rows that say codes were cleared: [(date, text)]."""
    return [(dd, t) for dd, t, k in repair_log_clears(d) if k == "cleared"]


def possible_clears_from_repair_log(d):
    """Repair-log rows that mention a clear but don't clearly say it was done: [(date, text)]. Never treat
    these as "not cleared": quote them for the reader."""
    return [(dd, t) for dd, t, k in repair_log_clears(d) if k == "maybe"]


def scan_engine(path):
    """(rpm, coolant_C) from a scan .md's live snapshot; None for what it didn't record."""
    rpm = cool = None
    for line in Path(path).read_text(encoding="utf-8", errors="replace").splitlines():
        m = re.match(r"\s*Engine RPM\s+(-?[\d.]+)", line)
        if m:
            rpm = float(m.group(1))
        m = re.match(r"\s*Engine Coolant Temperature\s+(-?[\d.]+)", line)
        if m:
            cool = float(m.group(1))
    return rpm, cool


KEY_ON_LEAD = dt.timedelta(minutes=20)  # a key-on scan this long before a log start can borrow its intake air
SAME_COOLANT_C = 3  # the log's first coolant within this of the scan's: the engine didn't run in between


def keeps_soak(scan, logs):
    """True when a scan is a key-on, engine-off look at a still-cold engine, so it doesn't end the soak: RPM 0,
    coolant ≤ cold_check.COLD_MAX (a heat-soaked engine on a hot day can sit near intake air), and the next log starts within KEY_ON_LEAD with its first coolant within SAME_COOLANT_C of the scan's
    (the engine didn't run in between) and the scan's coolant within SOAK_GAP of that log's starting intake
    air (either way). Anything missing or inconsistent → False: the scan counts as activity, as before."""
    t, rpm, cool = scan["time"], scan.get("rpm"), scan.get("coolant_C")
    if t is None or rpm is None or rpm > 0 or cool is None or cool > COLD_MAX:
        return False
    nxt = next((x for x in logs if t <= x["start"] <= t + KEY_ON_LEAD), None)
    if not nxt or nxt["iat_start_C"] is None or nxt.get("coolant_start_C") is None:
        return False
    return abs(nxt["coolant_start_C"] - cool) <= SAME_COOLANT_C and abs(cool - nxt["iat_start_C"]) <= SOAK_GAP


def clear_before_scan(prev, cur):
    """A since-clear counter (warm-ups or distance) dropped between two scans: a clear happened between them."""
    if not prev or not cur:
        return False
    return bool((prev["km"] is not None and cur["km"] is not None and cur["km"] < prev["km"] - 1)
                or (prev["warmups"] is not None and cur["warmups"] is not None and cur["warmups"] < prev["warmups"]))


SAME_DAY_CLEAR_MAX_WARMUPS = 1   # since-clear counters that fit a clear earlier the same day as the scan
SAME_DAY_CLEAR_MAX_KM = 80       # ≈ 50 mi


def clears_after(clears, scan, prev, possible=()):
    """Repair-log clears that may come after `scan`: a later date, or the scan's own date unless the scan
    shows that clear: its since-clear counters dropped since `prev` and fit a clear that same day (at most
    SAME_DAY_CLEAR_MAX_WARMUPS warm-ups and SAME_DAY_CLEAR_MAX_KM), and exactly one logged clear, counting
    `possible` (maybe) rows, falls between `prev`'s date and the scan's date (inclusive), on the scan's day.
    The repair log has dates, not times, so anything else is ambiguous and the clear counts as after."""
    if not scan or not scan["time"]:
        return list(clears)
    day = scan["time"].date().isoformat()
    since = prev["time"].date().isoformat() if prev and prev.get("time") else None
    between = [c for c in list(clears) + list(possible) if since is not None and since <= c[0] <= day]
    fits = (scan.get("warmups") is not None and scan["warmups"] <= SAME_DAY_CLEAR_MAX_WARMUPS
            and scan.get("km") is not None and scan["km"] <= SAME_DAY_CLEAR_MAX_KM)
    shown = len(between) == 1 and between[0][0] == day and fits and clear_before_scan(prev, scan)
    return [c for c in clears if c[0] > day or (c[0] == day and not shown)]


# ----------------------------------------------------------------------------- scan
def evap_rows(path):
    """Mode 06 evap rows from a scan .md, in order, one per row as the car reported it. MID/TID come from
    the [MID xx TID yy] tag when the scan has one (scans from 2026-12-02 on), else from the test name (TID
    unknown). "index" = the row's place within its MID (as scan_data numbers them). Judge with evap_tests."""
    rows, seen = [], {}
    for line in Path(path).read_text(encoding="utf-8", errors="replace").splitlines():
        if "val=" not in line or not line.startswith("  "):
            continue
        s = line.strip()
        left, right = s.split("val=", 1)
        name = re.split(r"\s{2,}", left.strip())[0]
        mid = next((m for k, m in NAME_TO_MID.items() if k in name), None)
        tag = re.search(r"\[MID ([0-9A-F]{2}) TID ([0-9A-F]{2})\]", right)
        if tag:
            mid = int(tag.group(1), 16)
        if mid not in EVAP_MIDS:
            continue
        nums = {k: fnum(v) for k, v in re.findall(r"(^|min=|max=)(-?[\d.]+(?:e-?\d+)?)", right)}
        val, lo, hi = nums.get(""), nums.get("min="), nums.get("max=")
        unit = (re.match(r"-?[\d.]+(?:e-?\d+)?\s+([^\s=]+(?: / [^\s=]+)?)", right) or [None, ""])[1]
        if val is None or lo is None or hi is None:
            continue
        status = "NOT RUN" if val == lo == hi == 0 else ("PASS" if lo <= val <= hi else "FAIL")
        idx = seen[mid] = seen.get(mid, -1) + 1
        rows.append({"mid": mid, "test": EVAP_MIDS[mid], "tid": int(tag.group(2), 16) if tag else None,
                     "index": idx, "value": val, "min": lo, "max": hi, "unit": unit, "status": status})
    return rows


def evap_tests(rows):
    """One result per real evap test (scan_data.mode06_tests). Some cars (the 2012 Fusion's 0.090" test)
    report one test as two rows with the same value and limits that meet at one boundary: any value passes
    one row and fails the other. Such a pair is one test that passes at or below the boundary (vacuum
    reached): -2400 Pa passes, -519 fails. Each test is an evap row plus "split", "boundary" and "rows"
    (the row indexes within its MID); min/max are the passing range."""
    by_key = {(r["mid"], r["index"]): r for r in rows}
    m6 = [{"mid": r["mid"], "mid_name": r["test"], "tid": r["tid"], "index": r["index"], "value": r["value"],
           "min": r["min"], "max": r["max"], "units": r["unit"], "status": r["status"]} for r in rows]
    out = []
    for t in mode06_tests({"mode06": m6}):
        r = by_key[(t["mid"], t["indexes"][0])]
        out.append({**r, "min": t["min"], "max": t["max"], "status": t["status"], "split": t["split"],
                    "boundary": t["boundary"], "rows": t["indexes"]})
    return out


def mid_verdict(tests):
    """{mid: PASS/FAIL/NOT RUN} from evap_tests — FAIL if any test fails, NOT RUN if every row is all zeros."""
    out = {}
    for r in tests:
        cur = out.get(r["mid"])
        if r["status"] == "FAIL" or cur == "FAIL":
            out[r["mid"]] = "FAIL"
        elif r["status"] == "PASS" or cur == "PASS":
            out[r["mid"]] = "PASS"
        else:
            out[r["mid"]] = "NOT RUN"
    return out


def interpret(rows, unread=False):
    """One-line meaning of the Mode 06 evap results (rows = evap_tests). unread: the scan couldn't read Mode 06."""
    v = mid_verdict(rows)
    if not rows and unread:
        return "This scan couldn't read Mode 06 (adapter/read failure): evap results unknown. Re-scan with the key on."
    if not rows:
        return "No Mode 06 evap results in this scan (car doesn't report them, or the scan predates Mode 06)."
    for mid in (0x39, 0x3A, 0x3B, 0x3C):
        if v.get(mid) != "FAIL":
            continue
        r = next(r for r in rows if r["mid"] == mid and r["status"] == "FAIL")
        lim = r["max"] if r["value"] > r["max"] else r["min"]
        size = EVAP_MIDS[mid].split()[0]
        if r["unit"] == "pascal" and lim < 0 and r["value"] > lim:   # vacuum target not reached
            pct = max(0.0, r["value"] / lim * 100)
            what = ("large leak or vent not sealing" if pct < 60 else
                    "a leak near the test size (seal, cracked hose end)" if pct < 90 else
                    "just short: small leak or borderline seal")
            return (f"{size} test reached {pct:.0f}% of the vacuum it needs ({r['value']:g} of {lim:g} Pa) "
                    f"→ {what}.")
        return f"{size} leak test FAIL ({r['value']:g} {r['unit']} vs limit {lim:g}) → leak at or above that size."
    if v.get(0x3D) == "FAIL":
        return "Purge flow test FAIL → purge valve not flowing, or the purge line is off/blocked."
    if all(s == "NOT RUN" for s in v.values()):
        return "Evap tests all zeros → not run since the last clear. Not a pass."
    ran = [EVAP_MIDS[m].split()[0] for m, s in sorted(v.items()) if s == "PASS"]
    notrun = [EVAP_MIDS[m].split()[0] for m, s in sorted(v.items()) if s == "NOT RUN"]
    return ("Evap tests that ran pass (" + ", ".join(ran) + ")"
            + (f"; not run yet: {', '.join(notrun)}" if notrun else "") + ".")


def scan_not_read(path):
    """Sections this scan couldn't read (scan_data not_read); empty for an unreadable or older twin."""
    try:
        return not_read(load_scan(path))
    except (OSError, ValueError):
        return set()


def scan_report(d, path):
    s = parse_scan(path)
    unread = scan_not_read(path)
    raw = evap_rows(path)
    rows = evap_tests(raw)
    codes = {k: [c for c in v if c in EVAP_CODES] for k, v in s["dtcs"].items()}
    evap_mon = next((st for k, st in s["monitors"].items() if k.startswith("EVAPORATIVE")), None)
    t = scan_time(path)
    prev_p = next((q for q in reversed(all_scans(d)) if q.name < Path(path).name), None)
    prev = None
    if prev_p is not None:
        ps = parse_scan(prev_p)
        prev = {"time": scan_time(prev_p), "km": ps["distance_km"], "warmups": ps["warmups"]}
    possible = possible_clears_from_repair_log(d)
    later_clears = clears_after(clears_from_repair_log(d), {"time": t, "km": s["distance_km"],
                                                            "warmups": s["warmups"]}, prev, possible) if t else []
    maybe_later = [c for c in possible if not t or c[0] >= t.date().isoformat()]
    return {"scan": str(path), "scan_time": t.isoformat() if t else None, "vin": s["vin"], "mil": s["mil"],
            "codes": codes, "all_codes": s["dtcs"], "codes_unreadable": list(s.get("dtcs_undecoded") or []),
            "code_meanings": {c: EVAP_CODES[c] for v in codes.values() for c in v},
            "evap_readiness": evap_mon, "warmups_since_clear": s["warmups"],
            "distance_since_clear_km": s["distance_km"], "mode06_evap": rows, "mode06_evap_rows": raw,
            "mode06_verdict": {EVAP_MIDS[m]: st for m, st in mid_verdict(rows).items()},
            "interpretation": interpret(rows, "mode06" in unread), "not_read": sorted(unread), "clears_on_or_after_scan": later_clears,
            "possible_clears_on_or_after_scan": maybe_later}


def print_scan(r):
    c = r["codes"]
    unread = set(r.get("codes_unreadable") or [])
    active = sorted(set(c["stored"]) | set(c["pending"]))
    none_txt = ("codes unreadable (the scan couldn't decode the reply)" if unread & {"stored", "pending"}
                else "no evap codes stored/pending")
    print(f"EVAP from {Path(r['scan']).name}")
    part = f" {PARTIAL}"
    print(f"• Codes: {(', '.join(active) + (part if unread & {'stored', 'pending'} else '')) if active else none_txt}"
          + (f"; permanent {', '.join(c['permanent'])}" + (part if "permanent" in unread else "")
             if c["permanent"] else "")
          + ("; permanent codes unreadable" if "permanent" in unread and not c["permanent"] else ""))
    mon = r["evap_readiness"]
    no_mon = ("couldn't read (adapter/read failure)" if "readiness" in (r.get("not_read") or [])
              else "not reported")
    print(f"• Evap monitor: {mon.upper() if mon else no_mon}"
          + (" (normal for days after a clear)" if mon == "incomplete" and (r["warmups_since_clear"] or 0) < 10
             else ""))
    print(f"• {r['interpretation']}")
    for date, what in r["clears_on_or_after_scan"]:
        print(f"• Note: repair-log shows a code clear on {date} ({what}). This scan may predate it.")
    for date, what in r.get("possible_clears_on_or_after_scan", []):
        print(f"• Possible clear, check: '{what}' (repair-log {date}). If codes were cleared, this scan may "
              f"predate it.")
    print("\nDetails")
    for k, label in (("stored", "Stored"), ("pending", "Pending"), ("permanent", "Permanent")):
        got = ", ".join(r["all_codes"][k])
        print(f"  {label:10s} {(got + (part if k in unread else '')) if got else ('unreadable' if k in unread else 'none')}")
    for code, m in r["code_meanings"].items():
        print(f"  {code}  {m}")
    if r["warmups_since_clear"] is not None:
        km = r["distance_since_clear_km"]
        print(f"  Since last clear: {r['warmups_since_clear']:.0f} warm-ups"
              + (f", {km * 0.621371:,.0f} mi" if km is not None else ""))
    print("  Mode 06 evap tests (MID / TID: value, limits, result):")
    for x in r["mode06_evap"]:
        tid = f"TID {x['tid']:02X}" if x["tid"] is not None else "TID ? "
        extra = f" ({inh2o(x['value']):+.2f} inH2O)" if x["unit"] == "pascal" else ""
        lim = (f"passes at or below {x['boundary']:g} (rows {'+'.join(str(i) for i in x['rows'])}: one test, "
               f"split limits)" if x.get("split") else f"limits {x['min']:g} to {x['max']:g}")
        print(f"    {x['mid']:02X} {x['test']:16s} {tid}  {x['value']:g} {x['unit']}{extra}  {lim}  {x['status']}")
    if not r["mode06_evap"]:
        print("    none")


# ----------------------------------------------------------------------------- log
def load_rows(path):
    """CSV rows with every numeric column forward-filled (slow PIDs are read about 1 row in 4)."""
    with open(path, newline="", encoding="utf-8") as f:
        rdr = csv.DictReader(f)
        cols = rdr.fieldnames or []
        rows, last = [], {}
        for r in rdr:
            for c in cols:
                v = fnum(r.get(c)) if c != "wall" else (r.get(c) or None)
                if v is not None:
                    last[c] = v
            rows.append(dict(last))
    return cols, rows


def newest_log(d):
    best = None
    for p in (d / "logs").glob("*.csv"):
        if "annotated" in p.name:
            continue
        with p.open(encoding="utf-8") as f:
            head = f.readline()
        if "purge_cmd_pct" in head and (best is None or (p.stat().st_mtime, p.name) > (best.stat().st_mtime, best.name)):
            best = p
    return best


def stats(vals):
    return {"min": min(vals), "max": max(vals), "mean": statistics.mean(vals)} if vals else None


def windows(rows, gap=10.0, min_len=4.0):
    """Purge-active windows (purge > PURGE_ON %, engine running), merging gaps ≤ `gap` s."""
    out, cur = [], None
    for r in rows:
        t = r.get("t_s")
        on = (r.get("purge_cmd_pct") or 0) > PURGE_ON and (r.get("rpm") or 0) > 400
        if t is None:
            continue
        if on:
            if cur and t - cur["end"] <= gap:
                cur["end"], cur["rows"] = t, cur["rows"] + [r]
            else:
                cur = {"start": t, "end": t, "rows": [r]}
                out.append(cur)
    return [w for w in out if w["end"] - w["start"] >= min_len]


def log_report(d, path):
    cols, rows = load_rows(path)
    pcol = next((c for c in ("evap_Pa", "evap_wide_Pa") if c in cols), None)
    has = {c: c in cols for c in ("purge_cmd_pct", "fuel_level_pct", "evap_Pa", "evap_wide_Pa", "evap_abs_kPa", "rpm")}
    rep = {"log": str(path), "columns": has, "pressure_column": pcol, "windows": [], "verdict": None, "notes": []}
    if not has["purge_cmd_pct"]:
        rep["verdict"] = "This log has no purge_cmd_pct (PID 0x2E) column, so purge behavior can't be read."
        return rep
    running = [r for r in rows if (r.get("rpm") or 0) > 400]
    off = [r for r in running if (r.get("purge_cmd_pct") or 0) == 0]
    for w in windows(rows):
        wr = w["rows"]
        p = [r["purge_cmd_pct"] for r in wr if r.get("purge_cmd_pct") is not None]
        pr = [r[pcol] for r in wr if pcol and r.get(pcol) is not None]
        fu = [r["fuel_level_pct"] for r in wr if r.get("fuel_level_pct") is not None]
        rep["windows"].append({"start_wall": wr[0].get("wall"), "end_wall": wr[-1].get("wall"),
                               "start_s": w["start"], "secs": round(w["end"] - w["start"], 1),
                               "purge_pct": stats(p), "pressure_Pa": stats(pr), "fuel_pct": stats(fu)})
    W = rep["windows"]
    on_rows = [r for w in windows(rows) for r in w["rows"]]
    fuel = [r["fuel_level_pct"] for r in rows if r.get("fuel_level_pct") is not None]
    rep["fuel_pct"] = stats(fuel)
    rep["purge_secs"] = round(sum(w["secs"] for w in W), 1)
    rep["purge_max_pct"] = max((w["purge_pct"]["max"] for w in W), default=0.0)
    if fuel and (min(fuel) < FUEL_LO or max(fuel) > FUEL_HI):
        rep["notes"].append(f"Fuel {min(fuel):.0f}–{max(fuel):.0f}% leaves ¼–¾: the evap monitor won't run "
                            f"on this drive, so Mode 06 numbers stay stale.")
    if not pcol:
        rep["verdict"] = ("No tank-pressure column (PID 0x32/0x54 not supported or not logged): "
                          "rely on Mode 06 (evap_check scan).")
        return rep
    p_on = [r[pcol] for r in on_rows if (r.get("purge_cmd_pct") or 0) >= PURGE_REAL and r.get(pcol) is not None]
    p_off = [r[pcol] for r in off if r.get(pcol) is not None]
    rep["pressure_purge_on_Pa"] = stats(p_on)
    rep["pressure_purge_off_Pa"] = stats(p_off)
    base = statistics.median(p_off) if p_off else 0.0
    rep["notes"].append("During purge the vent valve is normally open, so only a little tank vacuum is expected; "
                        "the sealed leak test is Mode 06.")
    if p_off and statistics.median(p_off) <= -250:
        rep["pattern"] = "vacuum_without_purge"
        rep["verdict"] = (f"Tank vacuum with purge at 0% (median {pa_txt(statistics.median(p_off))}) "
                          f"→ purge valve stuck open (look for rich trims, P2196, idle stall).")
    elif not p_on:
        rep["pattern"] = "purge_low"
        rep["verdict"] = (f"Purge never held ≥ {PURGE_REAL:.0f}% while running (max {rep['purge_max_pct']:.0f}%): "
                          f"too little purge to judge. Log a longer warm drive with steady cruise.")
    else:
        mean_on, mn = statistics.mean(p_on), min(p_on)
        if mean_on > base + NEAR_ZERO and max(p_on) > 250:
            rep["pattern"] = "positive_while_purging"
            rep["verdict"] = (f"Tank pressure goes positive while purging (mean {pa_txt(mean_on)}) "
                              f"→ vent valve blocked/stuck, or a clogged canister/vent filter.")
        elif mn > -NEAR_ZERO and mean_on > base - NEAR_ZERO:
            rep["pattern"] = "no_pull"
            rep["verdict"] = (f"Purge up to {rep['purge_max_pct']:.0f}% but tank pressure stays ≈ 0 "
                              f"(lowest {pa_txt(mn)}) → purge valve not flowing, purge line off between valve "
                              f"and canister, or a big leak / open vent letting air in.")
        else:
            rep["pattern"] = "pulls_vacuum"
            sc = all_scans(d)
            gross = mid_verdict(evap_tests(evap_rows(sc[-1]))).get(0x3A) if sc else None
            rep["latest_scan_090"] = gross
            pulled = f"pulls the tank to {pa_txt(mn)} (purge-off baseline {pa_txt(base)})"
            if gross == "FAIL":
                rep["verdict"] = (f"Purge flows and {pulled}, but the 0.090\" test fails hard → big leak downstream "
                                  f"of the purge valve: filler neck/capless filler, canister, vent stuck open, "
                                  f"or a tank-side hose.")
            else:
                rep["verdict"] = (f"Purge flows and {pulled} → the purge side works; consistent with a sealed system. "
                                  f"Mode 06 decides (0.090\" test: {gross or 'no scan'}).")
    return rep


def print_log(r):
    print(f"EVAP purge behavior from {Path(r['log']).name}")
    print(f"• {r['verdict']}")
    W = r["windows"]
    if W:
        print(f"• {len(W)} purge windows, {r['purge_secs'] / 60:.0f} min purging in all, purge up to "
              f"{r['purge_max_pct']:.0f}%.")
    f = r.get("fuel_pct")
    if f:
        print(f"• Fuel {f['min']:.0f}–{f['max']:.0f}% ({'in' if f['min'] >= FUEL_LO and f['max'] <= FUEL_HI else 'OUTSIDE'} "
              f"the ¼–¾ range the monitor needs).")
    print("\nDetails")
    miss = [c for c in ("evap_Pa", "evap_wide_Pa", "evap_abs_kPa", "fuel_level_pct") if not r["columns"].get(c)]
    if miss:
        print(f"  Columns not in this log: {', '.join(miss)}")
    for key, label in (("pressure_purge_on_Pa", "purge ≥ 20%"), ("pressure_purge_off_Pa", "purge 0%, running")):
        s = r.get(key)
        if s:
            print(f"  Tank pressure, {label:18s} min {pa_txt(s['min'])}  max {pa_txt(s['max'])}  mean {pa_txt(s['mean'])}")
    for n in r["notes"]:
        print(f"  Note: {n}")
    if W:
        print(f"  {'start':8s} {'secs':>5s} {'purge % mean/max':>16s}  {'tank Pa min/max/mean':>22s}  "
              f"{'inH2O min/max':>13s}  fuel %")
    for w in W:
        p, pr, fu = w["purge_pct"], w["pressure_Pa"], w["fuel_pct"]
        prs = f"{pr['min']:+5.0f}/{pr['max']:+5.0f}/{pr['mean']:+5.0f}" if pr else "-"
        inw = f"{inh2o(pr['min']):+.2f}/{inh2o(pr['max']):+.2f}" if pr else "-"
        fus = f"{fu['min']:.0f}–{fu['max']:.0f}" if fu else "-"
        print(f"  {w['start_wall'] or w['start_s']:8} {w['secs']:5.0f} {p['mean']:8.0f}/{p['max']:<7.0f}  "
              f"{prs:>22s}  {inw:>13s}  {fus}")


# ----------------------------------------------------------------------------- monitor
def log_span(p):
    """(start, end, first IAT °C, last fuel %) of a log, from its filename date and wall clock."""
    m = re.match(r"(\d{4}-\d{2}-\d{2})", p.name)
    if not m:
        return None
    cols, rows = load_rows(p)
    walls = [r.get("wall") for r in rows if r.get("wall")]
    if not walls:
        return None
    day = dt.date.fromisoformat(m.group(1))
    try:
        t0 = dt.datetime.combine(day, dt.time.fromisoformat(walls[0]))
        t1 = dt.datetime.combine(day, dt.time.fromisoformat(walls[-1]))
    except ValueError:
        return None
    if t1 < t0:
        t1 += dt.timedelta(days=1)
    first_iat = next((r["iat_C"] for r in rows if r.get("iat_C") is not None), None)
    first_cool = next((r["coolant_C"] for r in rows if r.get("coolant_C") is not None), None)
    fuel = [r["fuel_level_pct"] for r in rows if r.get("fuel_level_pct") is not None]
    return {"log": p.name, "start": t0, "end": t1, "iat_start_C": first_iat, "coolant_start_C": first_cool,
            "fuel_last_pct": fuel[-1] if fuel else None, "fuel_range": (min(fuel), max(fuel)) if fuel else None}


def monitor_report(d, now=None):
    now = now or dt.datetime.now()
    scans = []
    for p in all_scans(d):
        s, t = parse_scan(p), scan_time(p)
        rows = evap_tests(evap_rows(p))
        scans.append({"scan": p.name, "time": t, "evap": next((st for k, st in s["monitors"].items()
                                                                 if k.startswith("EVAPORATIVE")), None),
                      "warmups": s["warmups"], "km": s["distance_km"], "mil": s["mil"],
                      **dict(zip(("rpm", "coolant_C"), scan_engine(p))),
                      "evap_codes": sorted({c for v in s["dtcs"].values() for c in v if c in EVAP_CODES}),
                      "codes_unreadable": list(s.get("dtcs_undecoded") or []),
                      "gross_090": mid_verdict(rows).get(0x3A),
                      "gross_090_values": [x["value"] for x in rows if x["mid"] == 0x3A and x["status"] != "NOT RUN"],
                      "not_read": sorted(scan_not_read(p))})
    logs = [x for x in (log_span(p) for p in (d / "logs").glob("*.csv") if "annotated" not in p.name) if x]
    logs.sort(key=lambda x: x["start"])
    for s in scans:  # a key-on look at a still-cold engine (standard procedure: scan, then logger) isn't a run
        s["key_on_cold"] = keeps_soak(s, logs)
    events = [(s["time"], "scan", s["scan"]) for s in scans if s["time"] and not s["key_on_cold"]] + \
             [(x["end"], "log", x["log"]) for x in logs]
    events.sort()
    # soak before each logged drive = gap since the previous log end / scan that may have run the engine
    # (estimate: unlogged drives don't show)
    for x in logs:
        prev = [t for t, _, name in events if t <= x["start"] and name != x["log"]]
        x["soak_before_h_est"] = round((x["start"] - max(prev)).total_seconds() / 3600, 1) if prev else None
        x["minutes"] = round((x["end"] - x["start"]).total_seconds() / 60)
    for s in scans:  # a scan within 10 min of a log's end is a hot scan
        s["hot"] = bool(s["time"] and any(x["start"] <= s["time"] <= x["end"] + dt.timedelta(minutes=10) for x in logs))
    changes, clears = [], []

    def read(sec):   # scans that read this section: a blank one is never compared as a change (#80)
        return [s for s in scans if sec not in s["not_read"]]
    skipped = [f"{s['scan']} couldn't read {' and '.join(x for x in ('readiness', 'mode06', 'pids') if x in s['not_read'])}"
               " (adapter/read failure): left out of the comparisons below" for s in scans
               if {"readiness", "mode06", "pids"} & set(s["not_read"])]
    m6 = read("mode06")
    for a, b in zip(m6, m6[1:]):
        if a["gross_090_values"] and b["gross_090_values"] and a["gross_090_values"] != b["gross_090_values"] \
                and b["gross_090"] == "FAIL":
            changes.append(f"0.090\" value changed {a['gross_090_values'][0]:g} → {b['gross_090_values'][0]:g} Pa "
                           f"and still fails: the test re-ran between these scans and failed again")
    rd = read("readiness")
    for a, b in zip(rd, rd[1:]):
        if a["evap"] != b["evap"]:
            changes.append(f"{a['scan']} {a['evap']} → {b['scan']} {b['evap']}")
    pd = read("pids")
    for a, b in zip(pd, pd[1:]):
        if a["warmups"] is not None and b["warmups"] is not None and b["warmups"] < a["warmups"]:
            clears.append(f"between {a['scan']} and {b['scan']} (warm-ups {a['warmups']:.0f} → {b['warmups']:.0f})")
    last = scans[-1] if scans else None
    rd_unread = bool(last and "readiness" in last["not_read"])
    possible = possible_clears_from_repair_log(d)
    log_clears = clears_after(clears_from_repair_log(d), last, scans[-2] if len(scans) > 1 else None, possible)
    last_day = last["time"].date().isoformat() if last and last["time"] else ""
    maybe_clears = [c for c in possible if c[0] >= last_day]   # on or after the latest scan's day: ambiguous
    fuel_log = next((x for x in reversed(logs) if x["fuel_last_pct"] is not None), None)
    last_activity = events[-1][0] if events else None
    soak_now = round((now - last_activity).total_seconds() / 3600, 1) if last_activity else None
    ambient = next((x["iat_start_C"] for x in reversed(logs) if x["iat_start_C"] is not None), None)

    blockers = []
    if rd_unread:
        blockers.append(f"Monitor blockers from the scan skipped: {last['scan']} couldn't read readiness "
                        "(adapter/read failure), so the evap monitor's state is unknown. Re-scan with the key on.")
    if last and last["evap"] == "incomplete":
        if log_clears:
            blockers.append(f"Codes were cleared on {log_clears[-1][0]} (repair-log), after the latest scan: "
                            f"readiness restarted from zero, and the evap monitor usually takes several "
                            f"cold-soak + drive cycles.")
        elif maybe_clears:
            blockers.append(f"Possible clear, check: '{maybe_clears[-1][1]}' (repair-log {maybe_clears[-1][0]}). "
                            f"If codes were cleared after the latest scan, readiness restarted from zero.")
        if last["gross_090"] == "FAIL":
            blockers.append("The 0.090\" leak test is failing: the monitor can't pass until the leak is fixed; "
                            "it will keep failing or stay incomplete.")
        if last["warmups"] is not None and last["warmups"] > 20 and not log_clears:
            blockers.append(f"{last['warmups']:.0f} warm-ups since the clear and still incomplete: the enable "
                            f"conditions (soak, fuel level) are not being met, or the test keeps aborting/failing.")
    if fuel_log:
        f = fuel_log["fuel_last_pct"]
        lo, hi = fuel_log["fuel_range"]
        if not FUEL_LO <= f <= FUEL_HI or lo < FUEL_LO or hi > FUEL_HI:
            blockers.append(f"Fuel was {lo:.0f}–{hi:.0f}% on the last logged drive ({fuel_log['log']}): outside ¼–¾.")
    drives = [x for x in logs if x["minutes"] >= 15]
    if drives and drives[-1]["soak_before_h_est"] is not None and drives[-1]["soak_before_h_est"] < 6:
        blockers.append(f"Only ≈ {drives[-1]['soak_before_h_est']:.1f} h of soak before the last logged drive "
                        f"({drives[-1]['log']}, estimate): short of the usual 6–8 h.")
    if ambient is not None and not 4 <= ambient <= 35:
        blockers.append(f"Intake air at the last log start was {ambient:.0f} °C: outside ≈ 4–35 °C.")
    if last is None:
        headline = "No scans yet: run `obd_tool scan` (key on, engine off) first."
    elif rd_unread:
        headline = (f"Evap monitor: couldn't read readiness at {last['scan']} (adapter/read failure); re-scan with "
                    "the key on.")
    elif last["evap"] == "complete" and not log_clears:
        headline = (f"Evap monitor COMPLETE at {last['scan']}"
                    + (" but the 0.090\" test fails" if last["gross_090"] == "FAIL" else "")
                    + (f", but it may have been reset since (possible clear, check: '{maybe_clears[-1][1]}')"
                       if maybe_clears else "") + ".")
    else:
        headline = f"Evap monitor {('INCOMPLETE' if last['evap'] == 'incomplete' else last['evap'] or 'not reported')} " \
                   f"at {last['scan']}" + (" and codes were cleared since" if log_clears else
                                           f"; it may have been reset since (possible clear, check: "
                                           f"'{maybe_clears[-1][1]}')" if maybe_clears else "") + "."
    return {"headline": headline, "blockers": blockers, "do_this": DO_THIS, "enable_conditions": ENABLE,
            "scans": [{**s, "time": s["time"].isoformat() if s["time"] else None} for s in scans],
            "readiness_changes": changes, "clears_seen_in_scans": clears, "skipped_unread": skipped,
            "clears_in_repair_log_since_latest_scan": log_clears,
            "possible_clears_in_repair_log_since_latest_scan": maybe_clears,
            "last_fuel": {"log": fuel_log["log"], "last_pct": fuel_log["fuel_last_pct"],
                          "range": fuel_log["fuel_range"]} if fuel_log else None,
            "logs": [{**x, "start": x["start"].isoformat(), "end": x["end"].isoformat()} for x in logs],
            "iat_at_last_log_start_C": ambient,
            "last_activity": last_activity.isoformat() if last_activity else None,
            "hours_since_last_activity_est": soak_now,
            "soak_note": "Soak times are estimates from file timestamps: drives that weren't logged don't show."}


def print_monitor(r):
    print(r["headline"])
    for b in r["blockers"] or ["Nothing obvious blocking it in the saved data."]:
        print(f"• {b}")
    print(f"• Do this: {r['do_this']}")
    print("\nDetails")
    for s in r["scans"]:
        wu = f"{s['warmups']:.0f} warm-ups" if s["warmups"] is not None else "warm-ups ?"
        g = s["gross_090"] or "-"
        if s["gross_090_values"]:
            g += f" ({s['gross_090_values'][0]:g} Pa)"
        print(f"  {s['scan']:24s} {'hot' if s['hot'] else 'key-on':6s}  evap {s['evap'] or '?':10s} {wu:14s} "
              f"0.090\" {g:18s} codes {(', '.join(s['evap_codes']) + (' + unreadable rest' if s.get('codes_unreadable') else '')) if s['evap_codes'] else ('unreadable' if s.get('codes_unreadable') else 'none')}")
    for x in r["logs"]:
        if x["minutes"] < 15:
            continue
        soak = f"≈{x['soak_before_h_est']} h" if x["soak_before_h_est"] is not None else "?"
        fr = f"{x['fuel_range'][0]:.0f}–{x['fuel_range'][1]:.0f}%" if x["fuel_range"] else "?"
        print(f"  Drive {x['log']:34s} {x['start'][:16].replace('T', ' ')} {x['minutes']:3d} min  soak before {soak:9s} "
              f"fuel {fr}")
    for c in r.get("skipped_unread", []):
        print(f"  Skipped: {c}")
    for c in r["readiness_changes"]:
        print(f"  Readiness change: {c}")
    for c in r["clears_seen_in_scans"]:
        print(f"  Clear seen in scans: {c}")
    for date, what in r["clears_in_repair_log_since_latest_scan"]:
        print(f"  Repair-log clear {date}: {what}")
    for date, what in r.get("possible_clears_in_repair_log_since_latest_scan", []):
        print(f"  Possible clear, check: '{what}' (repair-log {date})")
    if r["last_fuel"]:
        lf = r["last_fuel"]
        print(f"  Last logged fuel: {lf['last_pct']:.0f}% (range {lf['range'][0]:.0f}–{lf['range'][1]:.0f}%) in {lf['log']}")
    if r["iat_at_last_log_start_C"] is not None:
        print(f"  Intake air at last log start: {r['iat_at_last_log_start_C']:.0f} °C (rough ambient if started cold)")
    if r["hours_since_last_activity_est"] is not None:
        print(f"  Last logged activity {r['last_activity'][:16].replace('T', ' ')}: ≈ {r['hours_since_last_activity_est']:.1f} h ago "
              f"(soak so far if it hasn't run since)")
    print(f"  {r['soak_note']}")
    print(f"  {r['enable_conditions']}")


# ----------------------------------------------------------------------------- main
def jdump(r):
    print(json.dumps(r, indent=2, default=str, ensure_ascii=False))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["scan", "log", "monitor"])
    ap.add_argument("paths", nargs="*", help="[vehicle dir] [scan.md | log.csv]")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    d, f = pick_dir_and_file(a.paths, a.cmd)
    if a.cmd == "scan":
        f = f or (all_scans(d)[-1] if all_scans(d) else None)
        if not f:
            sys.exit(f"no scans in {d / 'scans'}: run `./diag <vehicle> obd_tool scan` first")
        r = scan_report(d, f)
        jdump(r) if a.json else print_scan(r)
    elif a.cmd == "log":
        f = f or newest_log(d)
        if not f:
            sys.exit(f"no log with purge_cmd_pct in {d / 'logs'}: run `obd_log evap_drive 1800` first")
        r = log_report(d, f)
        jdump(r) if a.json else print_log(r)
    else:
        r = monitor_report(d)
        jdump(r) if a.json else print_monitor(r)


if __name__ == "__main__":
    main()
