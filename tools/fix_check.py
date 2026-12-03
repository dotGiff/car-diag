#!/usr/bin/env python3
"""Fix confirmation: did the repair hold? Read-only, never talks to the adapter. Stdlib only.

    ./diag <vehicle> fix_check start --codes P0455 P0457 --odometer 162300 [--work TEXT] [--date YYYY-MM-DD]
                                     [--baseline SCAN] [--cleared] [--parts-cost N] [--no-log]
    ./diag <vehicle> fix_check cleared [--fix ID] [--at YYYY-MM-DDTHH:MM]
    ./diag <vehicle> fix_check status  [--fix ID] [--scan SCAN] [--drives N] [--json]
                                       [--apply --odometer N]
    ./diag run fix_check recipe P0455 P0430 ...          # monitor + drive recipe per code, no vehicle needed
    ./diag run fix_check <cmd> <vehicle_dir> ...         # same, from the repo root

start    Records a repair in <vehicle>/fixes.json: date, odometer (from the owner), the codes it was meant to
         fix, and a baseline scan (default: the newest scan; take it after the repair, before any clear).
         Appends a row to repair-log.csv (skip with --no-log when the row already exists). --cleared: codes
         were cleared at the repair (obd_tool clear saves no scan, so say so here or with `cleared`).
cleared  Notes a code clear (Mode 04) after `start`. Clears are also detected from the scans: the
         distance / warm-ups / minutes since clear counters went down.
status   Judges each targeted code on the scans taken after the baseline:
           not_held  the code came back as pending or stored, or the monitor's Mode 06 test failed after the
                     repair (a fresh result: after a clear, or changed from the baseline)
           held      the monitor completed since the clear (or the code's own Mode 06 test passed fresh) and
                     the code stayed away. Continuous monitors (misfire, fuel system, components) report
                     "complete" all the time, so for them: 3+ warm-up drives since the repair with no code
           waiting   the monitor hasn't run yet; says what's still missing and the drive recipe
         Permanent codes are tracked until they clear, with the reason each one is still there.
         --apply (needs --odometer from the owner) saves the check in fixes.json, updates a marked block in
         profile.md's "Current status", and appends a repair-log row once a fix is decided (held / not held).
recipe   The monitor for each code and a plain drive recipe that makes it run.

fixes.json (schema 1):
  {"schema": 1, "fixes": [{
     "id": "YYYY-MM-DD_N", "date": "YYYY-MM-DD", "odometer": int, "work": str, "codes": [code],
     "baseline_scan": scan stem, "cleared": bool, "cleared_at": "YYYY-MM-DDTHH:MM" | null (null + cleared =
     at the repair, after the baseline), "parts_cost": float, "created_at": "YYYY-MM-DDTHH:MM:SS",
     "baseline_not_read": [section]   only when start --anyway took a baseline that couldn't read them; a
                                      baseline without Mode 06 never makes a later Mode 06 result count as new,
     "status": "open" | "held" | "not_held"   open until every code is decided; not_held if any code didn't,
     "decided": {code: "held" | "not_held"}   written by status --apply; one repair-log row per new decision,
     "checks": [{"at": time of the run, "scan": stem, "odometer": int, "verdict": str,
                 "codes": {code: verdict}, "permanent": [code]}]}]}
status --json (schema 1): {"schema", "vehicle", "fix": {the record}, "baseline": stem, "latest": stem | null,
  "latest_taken_at": "YYYY-MM-DDTHH:MM" | null, "post_scans": [stem], "cleared": {"cleared": bool, "how": "noted" | "counters" | null, "scan": stem | null},
  "drives_since_repair": int | null, "verdict": "held" | "not_held" | "waiting",
  "codes": [{"code", "monitor", "monitor_name", "continuous", "readiness", "verdict", "reason", "text",
             "missing": [str], "recipe": str, "mode06": "pass" | "fail" | "partial" | "not_run" | "stale" | null,
             "permanent": bool | null}],   null: the latest scan couldn't decode its permanent-code reply
  "permanent": [{"code", "targeted": bool, "reason", "text"}],
  "permanent_cleared": [{"code", "scan"}],
  "permanent_unreadable": bool}  true: the latest scan couldn't decode its permanent-code reply, so "permanent"
                                 and "permanent_cleared" are unknown (empty), never "erased"
Reason ids (stable): back_stored, back_pending, mode06_fail, monitor_complete, mode06_pass, went_away,
  drives_ok, no_scan, monitor_incomplete, not_cleared, few_drives, no_counter, codes_unreadable,
  readiness_unread (the latest scan couldn't read readiness: never monitor_incomplete or held from a blank).
Permanent reason ids: fault_back, monitor_not_run, monitor_unknown, needs_another_pass, not_cleared_never_erases,
  other_fault.
"""
import argparse
import csv
import datetime as dt
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from clear_check import counters_dropped  # noqa: E402  (#2: one rule for 'cleared in between')
from scan_data import load_scan, mode06_tests, not_read, scan_files, unreadable  # noqa: E402

SCHEMA = 1
DRIVES_HELD = 3  # warm-up drives with no code before a continuous-monitor fix counts as held
FIXES = "fixes.json"
MARK_START, MARK_END = "<!-- fix_check:start -->", "<!-- fix_check:end -->"
KM_PER_MI = 1.609344

# ----------------------------------------------------------------------------- monitors and recipes
_COLD = "a cold start after the car sat 6+ hours (engine at outside temperature)"
MONITORS = {
    "catalyst": dict(
        readiness="CATALYST_MONITORING", name="catalyst monitor", continuous=False, mids=[0x21, 0x22, 0x23, 0x24],
        recipe="Warm the engine fully (10+ min driving). Then hold a steady 40–60 mph for 5+ min on light "
               "throttle, no stops. It often needs 2–4 such drives, and the O2 sensor monitor usually finishes first."),
    "evap": dict(
        readiness="EVAPORATIVE_SYSTEM_MONITORING", name="evap monitor", continuous=False,
        mids=[0x39, 0x3A, 0x3B, 0x3C, 0x3D],
        recipe=f"Fuel between ¼ and ¾. Outside about 4–35 °C (40–95 °F). Start with {_COLD}, then drive "
               "20+ min with some steady cruise and a little idle at the end. Some makers run it after you park "
               "(key off). Expect it to take a few days; /evap-leak §6 and `evap_check monitor` say what blocks it."),
    "o2": dict(
        readiness="OXYGEN_SENSOR_MONITORING", name="O2 sensor monitor", continuous=False, mids=list(range(0x01, 0x11)),
        recipe="Warm engine. Hold a steady 40–55 mph for 3+ min, then coast down from about 55 to 30 mph "
               "with your foot off the gas and no braking. Repeat once or twice."),
    "o2_heater": dict(
        readiness="OXYGEN_SENSOR_HEATER_MONITORING", name="O2 heater monitor", continuous=False,
        mids=list(range(0x41, 0x51)),
        recipe=f"{_COLD[0].upper() + _COLD[1:]}, then idle 2 min before driving off. It runs in the first minutes."),
    "egr_vvt": dict(
        readiness="EGR_VVT_SYSTEM_MONITORING", name="EGR/VVT monitor", continuous=False, mids=list(range(0x31, 0x39)),
        recipe="Warm engine. Steady cruise at 45–60 mph, then several long coast-downs from 50+ mph (foot off, "
               "no braking): EGR and cam timing are checked then. A few drives."),
    "secondary_air": dict(
        readiness="SECONDARY_AIR_SYSTEM_MONITORING", name="secondary air monitor", continuous=False,
        mids=[0x71, 0x72, 0x73, 0x74],
        recipe=f"{_COLD[0].upper() + _COLD[1:]}; idle the first 1–2 min. It only runs on a cold engine."),
    "heated_catalyst": dict(
        readiness="HEATED_CATALYST_MONITORING", name="heated catalyst monitor", continuous=False,
        mids=[0x61, 0x62, 0x63, 0x64], recipe=f"{_COLD[0].upper() + _COLD[1:]}, then a normal drive."),
    "misfire": dict(
        readiness="MISFIRE_MONITORING", name="misfire monitor", continuous=True, mids=list(range(0xA1, 0xAE)),
        recipe="Continuous: it watches every drive. Drive normally on 3+ days, including the condition in the "
               "freeze frame (idle, cold start, load or highway)."),
    "fuel": dict(
        readiness="FUEL_SYSTEM_MONITORING", name="fuel system monitor", continuous=True, mids=[0x81, 0x82, 0x83, 0x84],
        recipe="Continuous: 3+ warm drives, each with 5 min of warm idle and some steady cruise. Total trims "
               "should come back within ±10% (lean_check when it lands, or test B / C)."),
    "thermostat": dict(
        readiness="COMPONENT_MONITORING", name="thermostat check (component monitor)", continuous=True, mids=[],
        recipe=f"{_COLD[0].upper() + _COLD[1:]}, then 15+ min of driving with some 40+ mph. "
               "Once per cold start; do it on 3 days (/cooling)."),
    "component": dict(
        readiness="COMPONENT_MONITORING", name="component monitor", continuous=True, mids=[],
        recipe="Continuous: drive normally on 3+ days, including the conditions in the freeze frame "
               "(when the code set: cold or warm, idle or speed)."),
    "maker": dict(
        readiness=None, name="maker-specific check (no standard monitor)", continuous=True, mids=[],
        recipe="Drive normally on 3+ days, including the conditions when it set. Read this module with the maker's "
               "software (FORScan for Ford) to see its own test status."),
}


# Evap codes judged on their own Mode 06 test, not the whole evap family (a purge pass says nothing about a leak).
# Codes not listed use every evap MID, which only counts as a pass when all of them ran and passed.
EVAP_CODE_MIDS = {"P0455": [0x3A], "P0457": [0x3A],   # gross leak / cap off: the 0.090" test
                  "P0442": [0x3B],                     # 0.040"
                  "P0456": [0x3C],                     # 0.020"
                  "P0441": [0x3D], "P0496": [0x3D], "P0497": [0x3D]}  # purge flow


def code_monitor(code):
    """(monitor key, Mode 06 MIDs for this code)."""
    c = (code or "").upper().strip()
    if len(c) != 5 or c[0] != "P" or not c[1:].isalnum():
        return "maker", []
    try:
        n = int(c[1:], 16)  # P0430 -> 0x0430; P2195 -> 0x2195 (compare in hex, ranges below are hex too)
    except ValueError:
        return "maker", []

    def mon(key, mids=None):
        return key, (MONITORS[key]["mids"] if mids is None else mids)

    if c[1] in "13":  # P1xxx / P3xxx: manufacturer codes
        return "maker", []
    if 0x0420 <= n <= 0x0424:
        return mon("catalyst", [0x21])
    if 0x0430 <= n <= 0x0434:
        return mon("catalyst", [0x22])
    if 0x0440 <= n <= 0x0457 or 0x0496 <= n <= 0x0499 or n in (0x2400, 0x2401, 0x2402, 0x2418, 0x2419, 0x2450):
        return mon("evap", EVAP_CODE_MIDS.get(c))
    if (0x0030 <= n <= 0x0064) or n in (0x0135, 0x0141, 0x0155, 0x0161):
        return mon("o2_heater")
    if 0x0130 <= n <= 0x0167 or 0x2195 <= n <= 0x2198 or 0x2270 <= n <= 0x2273 or 0x2A00 <= n <= 0x2A03:
        return mon("o2")
    if 0x0400 <= n <= 0x0409 or 0x0010 <= n <= 0x0025 or n in (0x0026, 0x0027, 0x0028, 0x0029):
        return mon("egr_vvt")
    if 0x0410 <= n <= 0x0419 or 0x2440 <= n <= 0x2444:
        return mon("secondary_air")
    if c[1:3] == "03" and c[3:].isdigit() and int(c[3:]) <= 12:
        cyl = int(c[3:])  # decimal: P0310 is cylinder 10, not 0x10
        return mon("misfire", [0xA1 + cyl] if 1 <= cyl <= 12 else None)
    if 0x0313 <= n <= 0x0316:  # misfire with low fuel, single-cylinder, rough road, at startup
        return mon("misfire")
    if n in (0x0171, 0x0172) or n in (0x2187, 0x2188):
        return mon("fuel", [0x81])
    if n in (0x0174, 0x0175) or n in (0x2189, 0x2190):
        return mon("fuel", [0x82])
    if 0x0170 <= n <= 0x0175 or 0x2187 <= n <= 0x2191:
        return mon("fuel")
    if n in (0x0125, 0x0128, 0x2181):
        return mon("thermostat")
    if c[1] == "0" or c[1] == "2":
        return mon("component")
    return "maker", []


# ----------------------------------------------------------------------------- vehicle data
def resolve_dir(arg):
    p = Path(arg).expanduser()
    if p.is_dir():
        return p.resolve()
    root = Path(__file__).resolve().parent.parent
    for c in (root / "vehicles" / arg, root / arg):
        if c.is_dir():
            return c.resolve()
    sys.exit(f"no vehicle dir: {arg}")


def fixes_path(d):
    return Path(d) / FIXES


def load_fixes(d):
    p = fixes_path(d)
    if not p.exists():
        return {"schema": SCHEMA, "fixes": []}
    return json.loads(p.read_text(encoding="utf-8"))


def save_fixes(d, data):
    fixes_path(d).write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")


def all_scans(d):
    """[(stem, record)] oldest first."""
    out = []
    for p in scan_files(d):
        rec = load_scan(p)
        out.append((rec.get("file") or p.stem, rec))
    out.sort(key=lambda sr: (sr[1].get("taken_at") or "", sr[0]))
    return out


def find_scan(scans, ref):
    """A scan by stem, file name or path."""
    stem = Path(ref).name
    for suf in (".json", ".md"):
        if stem.endswith(suf):
            stem = stem[: -len(suf)]
    for s, rec in scans:
        if s == stem:
            return s, rec
    sys.exit(f"no scan {ref} under scans/ (have: {', '.join(s for s, _ in scans) or 'none'})")


def pick_fix(data, fid=None):
    fixes = data.get("fixes") or []
    if not fixes:
        sys.exit("no repair recorded yet: run `fix_check start --codes ... --odometer N` first")
    if fid:
        for f in fixes:
            if f["id"] == fid:
                return f
        sys.exit(f"no fix {fid} (have: {', '.join(f['id'] for f in fixes)})")
    open_ = [f for f in fixes if f.get("status", "open") == "open"]
    return (open_ or fixes)[-1]


def codes_of(rec, kind):
    return list((rec.get("codes") or {}).get(kind) or [])


def code_summary(rec):
    """'P0430 P0457 (perm P0455 P0430 P0457)', the repair-log style; pending-only codes are marked."""
    st, pe, pm = codes_of(rec, "stored"), codes_of(rec, "pending"), codes_of(rec, "permanent")
    parts = st + [f"{c} (pending)" for c in pe if c not in st]
    if pm:
        parts.append(f"(perm {' '.join(pm)})")
    return " ".join(parts) or "none"


# ----------------------------------------------------------------------------- judging
def _counter(rec, key):
    return (rec.get("since_clear") or {}).get(key)


def clear_info(fix, base, post):
    """Index into post of the first scan known to be after a clear since the repair, and how we know."""
    if fix.get("cleared"):
        at = fix.get("cleared_at")
        if not at or at <= (base.get("taken_at") or ""):
            return 0, "noted"
        for i, (_, rec) in enumerate(post):
            if (rec.get("taken_at") or "") >= at:
                return i, "noted"
    prev = base
    for i, (_, rec) in enumerate(post):
        if counters_dropped(prev, rec):
            return i, "counters"
        if "pids" not in not_read(rec):   # a scan that couldn't read the counters can't anchor the next compare
            prev = rec
    return None, None


def m6_rows(rec, mids):
    """This code's Mode 06 tests (scan_data.mode06_tests: a split-limit row pair counts as one test)."""
    return [r for r in mode06_tests(rec) if r.get("mid") in mids]


def mode06_anchor(base, post):
    """The scan Mode 06 results are compared against: the baseline, or when the baseline couldn't read Mode 06
    the first later scan before the latest that did. None: no read scan to compare with (#80)."""
    if "mode06" not in not_read(base):
        return base
    return next((r for _, r in post[:-1] if "mode06" not in not_read(r)), None)


def mode06_state(rec, base, mids, fresh):
    """pass / fail / partial / not_run / stale / None (no rows) for this code's Mode 06 tests.
    pass needs every test to have run and passed; some still NOT RUN (none failed) is "partial".
    `base` None (the baseline couldn't read Mode 06 and no later read scan stands in): any result that ran is
    "stale", clear or no clear: nothing shows it came after the repair."""
    rows = m6_rows(rec, mids)
    if not rows:
        return None
    ran = [r for r in rows if r.get("status") != "NOT RUN"]
    if not ran:
        return "not_run"
    if base is None:
        return "stale"
    if not fresh:
        key = lambda r: (r.get("mid"), tuple(r.get("indexes") or ()))  # noqa: E731
        before = {key(r): (r.get("value"), r.get("status")) for r in m6_rows(base, mids)}
        now = {key(r): (r.get("value"), r.get("status")) for r in ran}
        if all(before.get(k) == v for k, v in now.items()):
            return "stale"  # unchanged since the baseline: may be the old result, not a new run
    if any(r.get("status") == "FAIL" for r in ran):
        return "fail"
    return "pass" if len(ran) == len(rows) else "partial"


def num(v):
    if v is None:
        return "?"
    return f"{v:,.1f}".rstrip("0").rstrip(".") if abs(v) >= 100 else (f"{v:.3f}".rstrip("0").rstrip(".") or "0")


def fail_rows_text(rec, mids):
    out = []
    for r in m6_rows(rec, mids):
        if r.get("status") == "FAIL":
            lim = (f"passes at or below {num(r['boundary'])}" if r.get("split")
                   else f"limit {num(r.get('min'))} to {num(r.get('max'))}")
            out.append(f"{r.get('mid_name')} {num(r.get('value'))} {r.get('units') or ''} ({lim})".replace("  ", " "))
    return "; ".join(out)


def drives_since(fix, base, latest, fresh, override=None):
    if override is not None:
        return override
    if latest is None:
        return 0
    w1 = _counter(latest, "warmups")
    if fresh and w1 is not None:
        return int(w1)
    w0 = _counter(base, "warmups")
    if not fresh and w0 is not None and w1 is not None and w1 >= w0:
        return int(w1 - w0)
    return None


def judge_code(code, fix, base, post, clear_idx, drives):
    key, mids = code_monitor(code)
    M = MONITORS[key]
    out = dict(code=code, monitor=key, monitor_name=M["name"], continuous=M["continuous"], readiness=None,
               verdict="waiting", reason=None, text="", missing=[], recipe=M["recipe"], mode06=None,
               permanent=False)
    if not post:
        out.update(reason="no_scan", text="no scan since the repair yet.",
                   missing=["Drive the recipe below, then a key-on scan (`obd_tool scan`)."])
        out["permanent"] = code in codes_of(base, "permanent")
        return out
    latest = post[-1][1]
    out["permanent"] = None if "permanent" in unreadable(latest) else code in codes_of(latest, "permanent")
    base_set = set(codes_of(base, "stored")) | set(codes_of(base, "pending"))

    # 1. The code came back: stored or pending in a scan after the repair.
    for i, (stem, rec) in enumerate(post):
        fresh_i = clear_idx is not None and i >= clear_idx
        for kind in ("stored", "pending"):
            if code in codes_of(rec, kind) and (fresh_i or code not in base_set or
                                                 any(code not in codes_of(r, "stored") + codes_of(r, "pending")
                                                     for _, r in post[:i])):
                when = (rec.get("taken_at") or stem)[:10]
                out.update(verdict="not_held", reason=f"back_{kind}",
                           text=f"back as {kind} on {when}, {stem}.")
                return out

    fresh = clear_idx is not None
    latest_fresh = fresh  # clear_idx always <= last index when set
    ready = (latest.get("readiness") or {}).get(M["readiness"]) if M["readiness"] else None
    out["readiness"] = ready
    anchor = mode06_anchor(base, post)
    m6 = mode06_state(latest, anchor, mids, latest_fresh) if mids else None
    out["mode06"] = m6
    if mids and anchor is None:
        out["missing"].append("The baseline scan couldn't read Mode 06 (adapter/read failure), so a Mode 06 "
                              "result can't be shown to be newer than the repair: the monitor completing after a "
                              "clear decides instead.")
    still_set = code in codes_of(latest, "stored") + codes_of(latest, "pending")

    # 2. Its own Mode 06 test failed after the repair.
    if m6 == "fail":
        out.update(verdict="not_held", reason="mode06_fail",
                   text=f"the {M['name']}'s Mode 06 test failed after the repair "
                        f"({fail_rows_text(latest, mids)}). The code usually follows within a drive or two.")
        return out

    unread = [k for k in ("stored", "pending") if k in unreadable(latest)]
    if unread:  # the latest scan's stored/pending replies couldn't be decoded: no code list, so no "held"
        out.update(reason="codes_unreadable",
                   text=f"can't tell: the latest scan couldn't decode the car's {' and '.join(unread)}-code reply, "
                        "so a returned code would not show.")
        out["missing"].append("A scan whose code replies decode (see Raw DTC replies in the scan).")
        return out

    if still_set:  # not cleared since the repair and still set from before it
        out.update(reason="not_cleared",
                   text="still set from before the repair (codes not cleared since). It goes away by itself "
                        "after passing drives, or clear it once, with the owner's OK.")
        out["missing"].append("A clear (owner's OK, `obd_tool clear --yes`) or passing drives, then a fresh scan.")
        return out

    # 3. Did the monitor run since the repair?
    rd_unread = "readiness" in not_read(latest)
    if not M["continuous"] and rd_unread and m6 != "pass":
        # no monitor status was read: "hasn't run" / "complete" can't be said from a blank (#80)
        out.update(reason="readiness_unread",
                   text="can't tell: the latest scan couldn't read readiness (adapter/read failure), so whether the "
                        f"{M['name']} has run is unknown. Re-scan with the key on.")
        out["missing"].append("A key-on scan that reads readiness (`obd_tool scan`).")
        return out
    if not M["continuous"]:
        if ready == "complete" and latest_fresh:
            out.update(verdict="held", reason="monitor_complete",
                       text=f"the {M['name']} completed since the clear and the code stayed away.")
            return out
        if m6 == "pass":
            out.update(verdict="held", reason="mode06_pass",
                       text=f"the {M['name']}'s Mode 06 test passed after the repair and the code stayed away.")
            return out
        if ready == "complete" and code in base_set:
            out.update(verdict="held", reason="went_away",
                       text=f"the code went away after passing drives (no clear detected since the repair), "
                            f"{M['name']} complete.")
            return out
        if ready == "complete":
            out.update(reason="not_cleared",
                       text=f"can't tell yet: the {M['name']} says complete, but codes weren't cleared after the "
                            "repair, so that may be its result from before the fix.")
            out["missing"].append("A fresh result: Mode 06 changing from the baseline, or a clear (owner's OK) and "
                                  "the monitor completing again.")
            return out
        if ready != "not_supported":  # not supported: judged by drives below, like a continuous monitor
            out.update(reason="monitor_incomplete",
                       text=f"the {M['name']} hasn't run since the {'clear' if fresh else 'repair'}.")
            out["missing"] += monitor_missing(key, latest, mids)
            return out

    # 4. Continuous monitors (and unsupported ones): enough drives with no code.
    if drives is None:
        out.update(reason="no_counter",
                   text=("the latest scan couldn't read warm-ups since clear (adapter/read failure), so drives "
                         "can't be counted yet. Re-scan with the key on." if "pids" in not_read(latest) else
                         "this car doesn't report warm-ups since clear, so drives can't be counted."))
        out["missing"].append(f"Tell me how many warm-up drives since the repair (`--drives N`); "
                              f"{DRIVES_HELD} with no code = held.")
        return out
    if drives >= DRIVES_HELD:
        out.update(verdict="held", reason="drives_ok",
                   text=f"{drives} warm-up drives since the repair and no pending or stored code.")
        return out
    out.update(reason="few_drives",
               text=f"{drives} warm-up drive{'s' if drives != 1 else ''} since the repair, "
                    f"{DRIVES_HELD} needed with no code.")
    out["missing"].append(f"{DRIVES_HELD - drives} more warm-up drive{'s' if DRIVES_HELD - drives != 1 else ''} "
                          "that include the conditions it set in, then a scan.")
    return out


def monitor_missing(key, latest, mids):
    miss = []
    sc = latest.get("since_clear") or {}
    bits = []
    if sc.get("warmups") is not None:
        bits.append(f"{int(sc['warmups'])} warm-up{'' if int(sc['warmups']) == 1 else 's'}")
    if sc.get("distance_km") is not None:
        bits.append(f"{sc['distance_km'] / KM_PER_MI:,.0f} mi")
    if bits:
        miss.append("Since the clear: " + ", ".join(bits) + ". The recipe's conditions haven't all been met yet.")
    ready = latest.get("readiness") or {}
    if key == "catalyst" and ready.get("OXYGEN_SENSOR_MONITORING") == "incomplete":
        miss.append("The O2 sensor monitor isn't done either; it usually has to finish first (its recipe: "
                    + MONITORS["o2"]["recipe"] + ")")
    if key == "evap":
        miss.append("Cold soak and fuel level can't be read from a scan: check them (`evap_check monitor`).")
    nr = [r for r in m6_rows(latest, mids) if r.get("status") == "NOT RUN"]
    if nr:
        miss.append(f"Mode 06: {len(nr)} of {len(m6_rows(latest, mids))} {MONITORS[key]['name']} results "
                    "still NOT RUN.")
    return miss


def judge_permanent(latest, results, targets):
    """Every permanent code in the latest scan, with why it's still there."""
    out = []
    by_code = {r["code"]: r for r in results}
    ready = (latest or {}).get("readiness") or {}
    rd_unread = "readiness" in not_read(latest)
    for code in codes_of(latest or {}, "permanent"):
        r = by_code.get(code)
        key, _ = code_monitor(code)
        M = MONITORS[key]
        mstate = ready.get(M["readiness"]) if M["readiness"] else None
        if r is None:
            reason = "other_fault"
            text = (f"it stays until the {M['name']} passes"
                    + (" (couldn't read readiness in the latest scan: whether it has run is unknown)." if rd_unread
                       else " (not run since the clear)." if mstate == "incomplete" else "."))
        elif r["verdict"] == "not_held":
            reason, text = "fault_back", "the fault is back; it stays until a repair works and the monitor passes."
        elif r["verdict"] == "held":
            reason = "needs_another_pass"
            text = ("the monitor passed; most cars erase a permanent code after one more complete passing drive "
                    "(some need 3, some a key-off after it). Re-scan after the next drive.")
        elif r["reason"] in ("readiness_unread", "no_counter") and (rd_unread or "pids" in not_read(latest)):
            reason = "monitor_unknown"
            text = (f"it stays until the {M['name']} passes; the latest scan couldn't read whether it has run "
                    "(adapter/read failure). Re-scan with the key on.")
        elif r["reason"] in ("not_cleared",):
            reason = "not_cleared_never_erases"
            text = "a clear never erases a permanent code; only a passing monitor run does."
        else:
            reason = "monitor_not_run"
            text = (f"the {M['name']} hasn't passed since the repair; a clear never erases a permanent code, "
                    "only a passing run does.")
        out.append(dict(code=code, targeted=code in targets, reason=reason, text=text))
    return out


def evaluate(d, fix, scan_ref=None, drives=None):
    scans = all_scans(d)
    bstem, base = find_scan(scans, fix["baseline_scan"])
    bt = base.get("taken_at") or ""
    post = [(s, r) for s, r in scans if (r.get("taken_at") or "") > bt and s != bstem]
    if scan_ref:
        stem, rec = find_scan(scans, scan_ref)
        post = [(s, r) for s, r in post if (r.get("taken_at") or "") <= (rec.get("taken_at") or "")]
    clear_idx, how = clear_info(fix, base, post)
    latest = post[-1][1] if post else None
    fresh = clear_idx is not None
    nd = drives_since(fix, base, latest, fresh, drives)
    results = [judge_code(c, fix, base, post, clear_idx, nd) for c in fix["codes"]]
    verdicts = [r["verdict"] for r in results]
    verdict = "not_held" if "not_held" in verdicts else ("held" if verdicts and all(v == "held" for v in verdicts)
                                                         else "waiting")
    perm = judge_permanent(latest, results, fix["codes"]) if latest else [
        dict(code=c, targeted=c in fix["codes"], reason="monitor_not_run",
             text="no scan since the repair yet; a clear never erases a permanent code.")
        for c in codes_of(base, "permanent")]
    # permanent codes seen at the baseline or a later scan that are gone now, with the first scan of the run
    # of scans (up to the latest) that no longer has them
    gone = []
    perm_unknown = latest is not None and "permanent" in unreadable(latest)
    if perm_unknown:  # no permanent list in the latest scan: nothing can be called erased (#39)
        perm = []
    if latest is not None and not perm_unknown:
        seen = set(codes_of(base, "permanent"))
        for _, r in post:
            seen |= set(codes_of(r, "permanent"))
        for c in sorted(seen - set(codes_of(latest, "permanent"))):
            first = post[-1][0]
            for s, r in reversed(post):
                if c in codes_of(r, "permanent") or "permanent" in unreadable(r):
                    break
                first = s
            gone.append(dict(code=c, scan=first))
    return dict(schema=SCHEMA, vehicle=Path(d).name, fix=fix, baseline=bstem,
                latest=post[-1][0] if post else None, latest_taken_at=latest.get("taken_at") if latest else None,
                post_scans=[s for s, _ in post],
                cleared=dict(cleared=fresh, how=how, scan=post[clear_idx][0] if fresh and post else None),
                drives_since_repair=nd, verdict=verdict, codes=results, permanent=perm, permanent_cleared=gone,
                permanent_unreadable=perm_unknown)


# ----------------------------------------------------------------------------- output
WORD = {"held": "FIX HELD", "not_held": "DIDN'T HOLD", "waiting": "WAITING"}
SHORT = {"held": "held", "not_held": "didn't hold", "waiting": "waiting"}


def render(res):
    f = res["fix"]
    L = [f"Fix check: {f['date']}, {f.get('work') or 'repair'} ({f['odometer']:,} mi). "
         f"Targets {' '.join(f['codes'])}."]
    if res["latest"]:
        c = res["cleared"]
        cl = {"noted": "yes (noted)", "counters": f"yes (counters reset by {c['scan']})"}.get(c["how"], "no")
        L.append(f"Baseline {res['baseline']}; latest {res['latest']}. Cleared since the repair: {cl}. "
                 f"Warm-up drives since: {'unknown' if res['drives_since_repair'] is None else res['drives_since_repair']}.")
    else:
        L.append(f"Baseline {res['baseline']}; no scan since the repair yet.")
    counts = {}
    for r in res["codes"]:
        counts[r["verdict"]] = counts.get(r["verdict"], 0) + 1
    L.append(f"Verdict: {WORD[res['verdict']]} (" + ", ".join(f"{n} {SHORT[k]}" for k, n in counts.items()) + ")")
    L.append("")
    said = {}  # (monitor, reason) -> first code: codes sharing a monitor share its steps
    for r in res["codes"]:
        L.append(f"{r['code']} ({r['monitor_name']}) → {WORD[r['verdict']]}: {r['text']}")
        k = (r["monitor"], r["reason"])
        if r["verdict"] == "waiting" and k in said:
            L.append(f"   Same steps as {said[k]}.")
            continue
        for m in r["missing"]:
            L.append(f"   Still missing: {m}")
        if r["verdict"] == "waiting":
            L.append(f"   Drive recipe: {r['recipe']}")
            said[k] = r["code"]
    if res.get("permanent_unreadable"):
        L.append("")
        L.append("Permanent codes: can't tell (the latest scan couldn't decode the permanent-code reply).")
    elif res["permanent"] or res["permanent_cleared"]:
        L.append("")
        L.append("Permanent codes:")
        for p in res["permanent"]:
            L.append(f"  {p['code']}{'' if p['targeted'] else ' (not part of this repair)'}: still there, {p['text']}")
        for p in res["permanent_cleared"]:
            L.append(f"  {p['code']}: erased (gone since {p['scan']}).")
    return "\n".join(L)


def one_line(res):
    f = res["fix"]
    per = "; ".join(f"{r['code']} {SHORT[r['verdict']]}"
                    + (f" ({r['text'].rstrip('.')})" if r["verdict"] != "held" else "")
                    for r in res["codes"])
    perm = ", ".join(p["code"] for p in res["permanent"])
    gone = ", ".join(p["code"] for p in res["permanent_cleared"])
    s = (f"- **Fix check ({SHORT[res['verdict']]}, from {res['latest'] or res['baseline']}):** "
         f"{f.get('work') or 'repair'} on {f['date']}. {per}.")
    if perm:
        s += f" Permanent still: {perm}."
    if gone:
        s += f" Permanent erased: {gone}."
    if res.get("permanent_unreadable"):
        s += " Permanent codes: can't tell (unreadable in the latest scan)."
    s += " Details: `./diag <v> fix_check status`."
    return s


# ----------------------------------------------------------------------------- writing
REPAIR_COLS = ["date", "odometer", "work_done", "codes_before", "codes_after", "parts_cost", "notes"]


def append_repair_log(d, row):
    p = Path(d) / "repair-log.csv"
    new = not p.exists() or p.stat().st_size == 0
    if not new:
        with p.open("rb") as fh:
            fh.seek(-1, 2)
            if fh.read(1) not in (b"\n", b"\r"):
                with p.open("a", encoding="utf-8") as fa:
                    fa.write("\n")
    with p.open("a", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        if new:
            w.writerow(REPAIR_COLS)
        w.writerow([row.get(k, "") for k in REPAIR_COLS])


def update_profile(d, line):
    """Replace (or add) the marked fix_check block at the top of the profile's Current status section."""
    p = Path(d) / "profile.md"
    block = f"{MARK_START}\n{line}\n{MARK_END}"
    text = p.read_text(encoding="utf-8") if p.exists() else ""
    if MARK_START in text and MARK_END in text:
        a = text.index(MARK_START)
        b = text.index(MARK_END) + len(MARK_END)
        text = text[:a] + block + text[b:]
    else:
        lines = text.split("\n")
        idx = next((i for i, l in enumerate(lines) if l.lower().startswith("## current status")), None)
        if idx is None:
            text = text.rstrip("\n") + ("\n\n" if text else "") + "## Current status\n" + block + "\n"
        else:
            lines.insert(idx + 1, block)
            text = "\n".join(lines)
    p.write_text(text, encoding="utf-8")


def now_iso():
    return dt.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


# ----------------------------------------------------------------------------- commands
def cmd_start(a):
    d = resolve_dir(a.dir)
    scans = all_scans(d)
    if not scans:
        sys.exit("no scans yet: take the baseline scan first (`./diag <v> obd_tool scan`, key on, engine off)")
    bstem, base = find_scan(scans, a.baseline) if a.baseline else scans[-1]
    unread = sorted(not_read(base))
    if unread and not a.anyway:
        sys.exit(f"baseline {bstem} couldn't read {', '.join(unread)} (adapter/read failure): later scans would "
                 "have nothing to compare with. Re-scan with the key on first (or --anyway to use it).")
    codes = [c.upper() for c in a.codes]
    date = a.date or dt.date.today().isoformat()
    data = load_fixes(d)
    n = sum(1 for f in data["fixes"] if f["date"] == date) + 1
    fix = dict(id=f"{date}_{n}", date=date, odometer=a.odometer, work=a.work or "", codes=codes,
               baseline_scan=bstem, cleared=bool(a.cleared), cleared_at=None, parts_cost=a.parts_cost,
               created_at=now_iso(), status="open", checks=[])
    if unread:
        fix["baseline_not_read"] = unread
        print(f"Warning: baseline {bstem} couldn't read {', '.join(unread)}: Mode 06 results can't be shown new "
              "against it; re-scan with the key on when you can.")
    data["fixes"].append(fix)
    save_fixes(d, data)
    if not a.no_log:
        append_repair_log(d, dict(
            date=date, odometer=a.odometer, work_done=a.work or "Repair (fix_check start)",
            codes_before=code_summary(base), codes_after="cleared" if a.cleared else "not cleared",
            parts_cost=f"{a.parts_cost:g}", notes=f"fix_check {fix['id']}: targets {' '.join(codes)}; baseline {bstem}"))
    print(f"Recorded fix {fix['id']}: {' '.join(codes)}, {a.odometer:,} mi, baseline {bstem} "
          f"({code_summary(base)}).")
    print("To prove it worked, each code's monitor has to run:")
    by_mon = {}
    for c in codes:
        by_mon.setdefault(code_monitor(c)[0], []).append(c)
    for key, cs in by_mon.items():
        print(f"  {' '.join(cs)} → {MONITORS[key]['name']}: {MONITORS[key]['recipe']}")
    print("Then a key-on scan and `fix_check status`.")


def cmd_cleared(a):
    d = resolve_dir(a.dir)
    data = load_fixes(d)
    fix = pick_fix(data, a.fix)
    fix["cleared"] = True
    fix["cleared_at"] = a.at
    save_fixes(d, data)
    print(f"Noted: codes cleared {'at ' + a.at if a.at else 'at the repair'} for fix {fix['id']}.")


def cmd_status(a):
    d = resolve_dir(a.dir)
    data = load_fixes(d)
    fix = pick_fix(data, a.fix)
    res = evaluate(d, fix, a.scan, a.drives)
    if a.apply:
        if a.odometer is None:
            sys.exit("--apply needs --odometer (ask the owner; never guess it)")
        latest = res["latest"]
        fix.setdefault("checks", [])
        if not (fix["checks"] and fix["checks"][-1].get("scan") == latest and fix["checks"][-1].get("verdict") == res["verdict"]):
            fix["checks"].append(dict(at=now_iso(), scan=latest, odometer=a.odometer, verdict=res["verdict"],
                                      codes={r["code"]: r["verdict"] for r in res["codes"]},
                                      permanent=(None if res.get("permanent_unreadable")
                                                 else [p["code"] for p in res["permanent"]])))
        # One repair-log row each time a code is newly decided (held / didn't hold), never twice for the same
        # decision. The fix closes once every code is decided.
        decided = fix.setdefault("decided", {})
        new = [r for r in res["codes"] if r["verdict"] != "waiting" and decided.get(r["code"]) != r["verdict"]]
        for r in new:
            decided[r["code"]] = r["verdict"]
        if len(decided) == len(fix["codes"]) and all(decided.get(c) for c in fix["codes"]):
            fix["status"] = "held" if all(v == "held" for v in decided.values()) else "not_held"
        else:
            fix["status"] = "open"
        logged = bool(new)
        if new:
            date = (res["latest_taken_at"] or "")[:10] or dt.date.today().isoformat()
            append_repair_log(d, dict(
                date=date, odometer=a.odometer, work_done=f"Fix check: {fix.get('work') or 'repair'} ({fix['date']})",
                codes_before=" ".join(fix["codes"]),
                codes_after="; ".join(f"{r['code']} {SHORT[r['verdict']]}" for r in res["codes"]),
                parts_cost="0",
                notes=f"fix_check {fix['id']} on {latest}: "
                      + "; ".join(f"{r['code']} {SHORT[r['verdict']]}: {r['text'].rstrip('.')}" for r in new)
                      + (f"; permanent still {' '.join(p['code'] for p in res['permanent'])}" if res["permanent"] else "")
                      + ("; permanent codes unreadable" if res.get("permanent_unreadable") else "")))
        save_fixes(d, data)
        update_profile(d, one_line(res))
        res["applied"] = dict(fixes=True, profile=True, repair_log=logged)
    if a.json:
        print(json.dumps(res, indent=1, ensure_ascii=False))
    else:
        print(render(res))
        if a.apply:
            print(f"\nSaved: fixes.json, profile.md Current status{', repair-log.csv' if res['applied']['repair_log'] else ''}.")


def cmd_recipe(a):
    for c in a.codes:
        key, mids = code_monitor(c.upper())
        M = MONITORS[key]
        kind = "continuous" if M["continuous"] else "runs once per drive cycle when its conditions are met"
        m6 = (" Mode 06 MIDs " + ", ".join(f"0x{m:02X}" for m in mids) + ".") if mids else ""
        print(f"{c.upper()} → {M['name']} ({kind}).{m6}\n  {M['recipe']}")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Did the repair hold? (no adapter)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("start", help="record a repair and its baseline scan")
    s.add_argument("dir", nargs="?", default=".")
    s.add_argument("--codes", nargs="+", required=True)
    s.add_argument("--odometer", type=int, required=True, help="miles, from the owner")
    s.add_argument("--work", default="")
    s.add_argument("--date", help="YYYY-MM-DD (default today)")
    s.add_argument("--baseline", help="scan stem or file (default: newest scan)")
    s.add_argument("--cleared", action="store_true", help="codes were cleared at the repair")
    s.add_argument("--parts-cost", type=float, default=0.0)
    s.add_argument("--no-log", action="store_true", help="don't add a repair-log row (it already exists)")
    s.add_argument("--anyway", action="store_true", help="use a baseline scan that couldn't read some sections")
    s.set_defaults(func=cmd_start)
    c = sub.add_parser("cleared", help="note a code clear after the repair")
    c.add_argument("dir", nargs="?", default=".")
    c.add_argument("--fix")
    c.add_argument("--at", help="YYYY-MM-DDTHH:MM (default: at the repair)")
    c.set_defaults(func=cmd_cleared)
    t = sub.add_parser("status", help="did it hold? per code, from the scans since the baseline")
    t.add_argument("dir", nargs="?", default=".")
    t.add_argument("--fix")
    t.add_argument("--scan", help="judge as of this scan (default: newest)")
    t.add_argument("--drives", type=int, help="warm-up drives since the repair, when the car has no counter")
    t.add_argument("--json", action="store_true")
    t.add_argument("--apply", action="store_true", help="save to fixes.json, profile.md and repair-log.csv")
    t.add_argument("--odometer", type=int, help="miles now, from the owner (needed with --apply)")
    t.set_defaults(func=cmd_status)
    r = sub.add_parser("recipe", help="monitor and drive recipe for codes")
    r.add_argument("codes", nargs="+")
    r.set_defaults(func=cmd_recipe)
    a = ap.parse_args(argv)
    a.func(a)


if __name__ == "__main__":
    main()
