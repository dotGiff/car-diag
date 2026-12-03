#!/usr/bin/env python3
"""Used-car purchase scorecard: one scorecard.json per car, graded and rendered to HTML.

Contract: docs/purchase-check-spec.md (schema 1, standard checks, fill-obd thresholds, grading).

    ./diag run scorecard init    <dir> --year Y --make M --model M [--trim ... --price N ...]
    ./diag run scorecard fill-obd <dir> [--scan PATH] [--log PATH]
    ./diag run scorecard set     <dir> <check_id> <status> [--value V] [--detail D] [--supersede WHY]
    ./diag run scorecard status  <dir>
    ./diag run scorecard grade   <dir>
    ./diag run scorecard render  <dir> [--out PATH]
    ./diag run scorecard sheet   <dir> [--out PATH]   (phone negotiation sheet)
    ./diag run scorecard handoff <dir> [--out PATH]   (one-page mechanic handoff, tools/handoff.py)
    ./diag run scorecard compare <dir> <dir> [...] [--offer DIR=PRICE] [--json] [--out PATH]   (tools/compare.py)

<dir> is a vehicle directory: a path (vehicles/prospects/2026-12-05-2014-honda-civic) or a name
under vehicles/ (2012-ford-fusion, prospects/2026-12-05-2014-honda-civic). Stdlib only.
"""
import argparse
import csv
import datetime as dt
import json
import math
import re
import statistics
import sys
from html import escape as html_escape
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import clear_check  # noqa: E402  (codes_not_cleared verdict and its thresholds)
from scan_data import load_scan, mode06_tests, not_read  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = ROOT / "templates" / "purchase-report.html"
KM_TO_MI = 0.621371
STATUSES = ("pending", "pass", "warn", "fail", "na")
SEV_RANK = {"high": 0, "medium": 1, "low": 2}

# id, group, label, source, severity, dealbreaker
STANDARD_CHECKS = [
    ("title_clean", "paperwork", "Clean title", "listing", "high", True),
    ("vin_match", "paperwork", "VIN matches listing/title", "obd", "high", True),
    ("mileage_consistent", "paperwork", "Mileage consistent with history", "research", "high", True),
    ("open_recalls", "paperwork", "No open safety recalls", "research", "low", False),
    ("codes_not_cleared", "obd", "Codes not recently cleared", "obd", "high", True),
    ("readiness", "obd", "Readiness monitors complete", "obd", "medium", False),
    ("mil_off", "obd", "Check engine light off", "obd", "high", False),
    ("stored_codes", "obd", "No stored/pending codes", "obd", "high", False),
    ("permanent_codes", "obd", "No permanent codes", "obd", "high", False),
    ("calibration_stock", "obd", "Stock engine calibration", "obd", "low", False),
    ("misfires", "engine", "No misfires (Mode 06)", "obd", "high", False),
    ("idle_trims", "engine", "Fuel trims at warm idle", "obd", "medium", False),
    ("cruise_trims", "engine", "Fuel trims at cruise", "obd", "high", False),
    ("lambda_cruise", "engine", "Air-fuel ratio at cruise", "obd", "medium", False),
    ("cam_timing", "engine", "Cam timing (VVT) on target", "obd", "medium", False),
    ("under_load", "engine", "Pulls cleanly under load", "obd", "medium", False),
    ("cold_start", "engine", "Cold start (no rattle, smoke)", "inspection", "medium", False),
    ("cooling", "cooling", "Warms up and holds temperature", "obd", "high", True),
    ("charging", "charging", "Charging voltage", "obd", "medium", False),
    ("catalyst_b1", "emissions", "Catalytic converter, bank 1", "obd", "high", False),
    ("catalyst_b2", "emissions", "Catalytic converter, bank 2", "obd", "high", False),
    ("evap", "emissions", "Evap system", "obd", "medium", False),
    ("trans_shifts", "drivetrain", "Transmission shifts", "inspection", "high", True),
    ("brakes", "drivetrain", "Brakes", "inspection", "medium", False),
    ("steering_suspension", "drivetrain", "Steering and suspension", "inspection", "medium", False),
    ("oil_condition", "inspection", "Oil (no milky residue)", "inspection", "high", True),
    ("coolant_condition", "inspection", "Coolant level and condition", "inspection", "medium", False),
    ("leaks", "inspection", "No fluid leaks", "inspection", "medium", False),
    ("tires", "inspection", "Tires", "inspection", "low", False),
    ("rust", "inspection", "Frame/subframe rust", "inspection", "high", True),
    ("body_accident", "inspection", "No accident repair signs", "inspection", "medium", False),
    ("electrics_ac", "inspection", "A/C, heat, windows, lights", "inspection", "low", False),
]

GRADE_LABELS = {
    "A": "Good deal", "B+": "Good deal", "B-": "Fair price for its condition",
    "C-": "Only if you do the repairs yourself", "D": "Walk away or negotiate hard", "F": "Walk away",
}
# condition-only labels (no market tiers)
COND_LABELS = {"B": "No problems found", "C": "Minor problems found", "D": "Serious problems found", "F": "Walk away"}

# A seller (or report) admitted a recent code clear (previsit answer --cleared-days at the fail level): the car
# can't be judged yet, but it weighs heavily against it until a key-on scan's clear_check verdict settles it.
# Not a dealbreaker F (owner decision, issue #13). Every ladder rung holds back this share of the good-condition
# value for whatever the clear may hide; compare adds it to the top of the true-cost range.
CANT_JUDGE_LABEL = "Can't judge yet: codes were cleared recently"
CLEARED_RESERVE_SHARE = 0.25

# How a failed/warned check reads in a red-flag list (the check labels are phrased as the passing state).
FLAG_TITLES = {
    "mil_off": "Check engine light on", "stored_codes": "Stored codes", "permanent_codes": "Permanent codes",
    "idle_trims": "Fuel trims off at idle", "cruise_trims": "Fuel trims off at cruise", "lambda_cruise": "Air-fuel off at cruise",
    "catalyst_b1": "Bank 1 converter failing", "catalyst_b2": "Bank 2 converter failing", "evap": "Evap leak",
    "misfires": "Misfires", "codes_not_cleared": "Codes recently cleared", "readiness": "Monitors incomplete",
    "vin_match": "VIN mismatch", "title_clean": "Title problem", "mileage_consistent": "Mileage doesn't add up",
}

# Short phrases for the generated verdict paragraph.
PASS_PHRASES = {
    "misfires": "no misfires", "charging": "good charging", "cooling": "normal cooling",
    "codes_not_cleared": "nobody cleared the codes before the sale", "cruise_trims": "correct fuel trims at cruise",
    "cam_timing": "cam timing on target", "trans_shifts": "good shifts", "under_load": "clean pulling under load",
}


# ----------------------------------------------------------------------------- helpers
def resolve_dir(arg):
    p = Path(arg).expanduser()
    if p.exists() or p.is_absolute():
        return p.resolve() if p.exists() else p
    if str(arg).startswith("vehicles/"):
        return ROOT / arg
    return ROOT / "vehicles" / arg


def sc_path(d):
    return d / "scorecard.json"


def load(d):
    f = sc_path(d)
    if not f.exists():
        sys.exit(f"no scorecard: {f}  (run init first)")
    return json.loads(f.read_text(encoding="utf-8"))


def save(d, sc):
    sc_path(d).write_text(json.dumps(sc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def money(v):
    return "$" + f"{int(round(v)):,}"


def mrange(r):
    if r is None:
        return "?"
    lo, hi = r
    return money(lo) if lo == hi else f"{money(lo)}–{int(round(hi)):,}"


def fmt_pct(v):
    return f"{v:+.1f}%"


def round50(v):
    return int(math.floor(v / 50.0 + 0.5) * 50)


def ceil50(v):
    return int(math.ceil(v / 50.0 - 1e-9) * 50)


def check_map(sc):
    return {c["id"]: c for c in sc.get("checks", [])}


def new_check(row):
    cid, group, label, source, sev, db = row
    return {"id": cid, "group": group, "label": label, "source": source, "severity": sev,
            "dealbreaker": db, "status": "pending", "value": None, "detail": None}


def bank_count(sc, scan=None, log_cols=None):
    """vehicle.banks wins; then the data (any bank-2 line/column → 2, data without any → 1); then the engine text."""
    v = sc.get("vehicle", {})
    if v.get("banks") in (1, 2):
        return v["banks"]
    if scan is not None or log_cols is not None:
        b2 = bool(scan and any(re.search(r"Bank 2", m["name"]) and re.search(r"Catalyst|O2", m["name"]) for m in scan["mode06"]))
        b2 = b2 or bool(log_cols and log_cols.get("b2_data"))
        return 2 if b2 else 1
    eng = (v.get("engine") or "").lower()
    if re.search(r"\bv-?\s?(6|8|10|12)\b|\bv(6|8|10|12)\b|flat|boxer|\bh-?4\b|\bh-?6\b|w12", eng):
        return 2
    if re.search(r"inline|\bi-?[3456]\b|\bl-?[456]\b|straight|[3456]-cyl|\b(three|four|five)[- ]cyl", eng):
        return 1
    has_b2 = False
    if scan and any("Bank 2" in m["name"] for m in scan["mode06"]):
        has_b2 = True
    if log_cols is not None and log_cols.get("b2_trims"):
        has_b2 = True
    return 2 if has_b2 else 1


# ----------------------------------------------------------------------------- scan parser
def parse_scan(path):
    """Parse an obd_tool scan_*.md. Missing sections come back empty/None."""
    out = {"vin": None, "dtcs": {"stored": [], "pending": [], "permanent": []}, "dtcs_undecoded": [], "mil": None,
           "monitors": {}, "distance_km": None, "warmups": None, "minutes_since_clear": None,
           "calid": None, "cvn": None, "mode06": [], "date": None}
    text = Path(path).read_text(encoding="utf-8", errors="replace")
    m = re.search(r"scan_(\d{4}-\d{2}-\d{2})", str(path))
    if m:
        out["date"] = m.group(1)
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("VIN:"):
            vin = s[4:].strip()
            out["vin"] = vin if re.fullmatch(r"[A-HJ-NPR-Z0-9]{17}", vin) else (vin or None)
        elif s.startswith("Calibration ID:"):
            out["calid"] = s.split(":", 1)[1].strip() or None
        elif s.startswith("CVN:"):
            out["cvn"] = s.split(":", 1)[1].strip() or None
        elif re.match(r"(Stored \(confirmed\)|Pending|Permanent)\s{2,}", s) or re.match(r"(Stored \(confirmed\)|Pending|Permanent)\s+\S+:", s):
            key = "stored" if s.startswith("Stored") else s.split()[0].lower()
            out["dtcs"][key] += re.findall(r"\b[PBCU][0-9A-F]{4}\b", s)
            if "couldn't decode" in s:  # obd_tool: reply arrived, codes unknown (never "none")
                out["dtcs_undecoded"].append(key)
        elif s.startswith("MIL"):
            mm = re.search(r":\s*(ON|OFF)", s, re.I)
            if mm:
                out["mil"] = mm.group(1).upper() == "ON"
        elif re.match(r"[A-Z_]+_MONITORING\s+\S", s):
            name, st = s.split()[:2]
            out["monitors"][name] = st.lower()
        elif s.startswith("Distance traveled since codes cleared"):
            mm = re.search(r"([\d.]+)\s*(kilometer|km|mile|mi)", s)
            if mm:
                v = float(mm.group(1))
                out["distance_km"] = v if mm.group(2).startswith("k") else v / KM_TO_MI
        elif s.startswith("Number of warm-ups since codes cleared"):
            mm = re.search(r"([\d.]+)", s.split("cleared", 1)[1])
            if mm:
                out["warmups"] = float(mm.group(1))
        elif s.lower().startswith("time since trouble codes cleared"):
            mm = re.search(r"([\d.]+)\s*(minute|hour)?", s[len("time since trouble codes cleared"):])
            if mm:
                v = float(mm.group(1))
                out["minutes_since_clear"] = v * 60 if mm.group(2) == "hour" else v
        elif "val=" in s and line.startswith("  "):
            left, right = s.split("val=", 1)
            parts = re.split(r"\s{2,}", left.strip(), maxsplit=1)
            name = parts[0].strip()
            desc = parts[1].strip() if len(parts) > 1 else ""
            fail = "<-- FAIL" in right
            right = right.replace("<-- FAIL", "")
            nums = re.findall(r"(?:^|\b(min|max)=)(-?[\d.]+(?:e-?\d+)?)\s*([^=]*?)(?=\s+(?:min|max)=|$)", right.strip())
            rec = {"name": name, "desc": desc, "fail": fail, "val": None, "min": None, "max": None, "unit": ""}
            for key, num, unit in nums:
                try:
                    f = float(num)
                except ValueError:
                    continue
                if not key:
                    rec["val"], rec["unit"] = f, unit.strip()
                else:
                    rec[key] = f
            out["mode06"].append(rec)
    return out


# ----------------------------------------------------------------------------- log analysis
def fnum(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def load_log(path):
    """Read an obd_log CSV, forward-filling slow PIDs (read every ~4th row)."""
    with open(path, newline="", encoding="utf-8") as f:
        rdr = csv.DictReader(f)
        cols = rdr.fieldnames or []
        rows, last = [], {}
        for r in rdr:
            row = {}
            for c in cols:
                v = fnum(r.get(c))
                if v is None:
                    v = last.get(c)
                else:
                    last[c] = v
                row[c] = v
            rows.append(row)
    return cols, rows


def mph(r):
    return r["speed_kph"] * KM_TO_MI if r.get("speed_kph") is not None else None


def is_warm_idle(r):
    """Warm idle: stopped (< 1 mph), under 1,000 RPM, coolant at least 80 °C. Rows must be forward-filled."""
    m = mph(r)
    return m is not None and m < 1 and (r.get("rpm") or 9e9) < 1000 and (r.get("coolant_C") or -99) >= 80


def is_cruise(r):
    """Cruise: 45–75 mph. Rows must be forward-filled (speed is a slow PID outside drive logs)."""
    m = mph(r)
    return m is not None and 45 <= m <= 75


def analyze_log(path):
    cols, rows = load_log(path)
    has = lambda c: c in cols and any(r.get(c) is not None for r in rows)

    def total(r, b):
        s, l = r.get(f"stft{b}_pct"), r.get(f"ltft{b}_pct")
        return s + l if s is not None and l is not None else None

    b2_trims = has("stft2_pct") and has("ltft2_pct")
    idle = [r for r in rows if is_warm_idle(r)]
    cruise_mask = [is_cruise(r) for r in rows]
    cruise = [r for r, m in zip(rows, cruise_mask) if m]

    def trims(win):
        if len(win) < 30:
            return None
        res = {}
        for b in (1, 2):
            vals = [t for t in (total(r, b) for r in win) if t is not None]
            res[f"b{b}"] = round(statistics.fmean(vals), 1) if len(vals) >= 30 else None
        return res

    def lam(c):
        vals = [r[c] for r in cruise if r.get(c) is not None and 0.5 <= r[c] <= 1.9]
        return round(statistics.median(vals), 3) if len(vals) >= 30 else None

    def crossings(c):
        n, prev = 0, None
        for r, m in zip(rows, cruise_mask):
            v = r.get(c) if m else None
            if v is not None and prev is not None and (v - 0.45) * (prev - 0.45) < 0:
                n += 1
            prev = v
        return n

    t = [r["t_s"] for r in rows if r.get("t_s") is not None]
    cruise_s = 0.0
    for i in range(1, len(rows)):
        if cruise_mask[i] and cruise_mask[i - 1] and rows[i].get("t_s") is not None and rows[i - 1].get("t_s") is not None:
            d = rows[i]["t_s"] - rows[i - 1]["t_s"]
            if 0 < d < 5:
                cruise_s += d
    running = [r for r in rows if (r.get("rpm") or 0) > 500]
    volts = [r["module_V"] for r in running if r.get("module_V") is not None]
    cool = [r["coolant_C"] for r in rows if r.get("coolant_C") is not None]
    # minutes until coolant first reached 80 °C
    warm_min = None
    for r in rows:
        if (r.get("coolant_C") or -99) >= 80 and r.get("t_s") is not None:
            warm_min = (r["t_s"] - t[0]) / 60 if t else None
            break
    wide = has("b1s1_lambda")
    drive = {
        "minutes": round((t[-1] - t[0]) / 60, 1) if len(t) > 1 else 0,
        "samples": len(rows),
        "cruise_minutes": round(cruise_s / 60, 1),
        "max_mph": round(max((mph(r) for r in rows if mph(r) is not None), default=0)),
        "max_rpm": round(max((r.get("rpm") or 0 for r in rows), default=0)),
        "trims": {"idle": trims(idle), "cruise": trims(cruise)},
        "idle_samples": len(idle), "cruise_samples": len(cruise),
        "lambda_cruise": [lam("b1s1_lambda"), lam("b2s1_lambda")] if wide else None,
        "coolant_max_C": round(max(cool)) if cool else None,
        "volts": [round(min(volts), 1), round(max(volts), 1)] if volts else None,
        "s2_crossings": ({"b1": crossings("o2_b1s2_V") if has("o2_b1s2_V") else None,
                          "b2": crossings("o2_b2s2_V") if has("o2_b2s2_V") else None,
                          "samples": len(cruise)} if len(cruise) >= 30 else None),
    }
    b2_data = any(has(c) for c in ("stft2_pct", "b2s1_lambda", "o2_b2s2_V"))
    extra = {"b2_trims": b2_trims, "b2_data": b2_data, "warm_min": warm_min, "has_wideband": wide}
    return drive, extra


# ----------------------------------------------------------------------------- fill-obd rules
def stamp(ch, by):
    """Who last wrote this check, and when (`set_by`, `set_at`). `source` is taken: it is the check's category.
    Writers: obd (fill-obd), manual (scorecard set), listing (init), previsit, drive_notes, walkthrough."""
    ch["set_by"], ch["set_at"] = by, dt.datetime.now().isoformat(timespec="seconds")


def setc(ch, status, value=None, detail=None, by="obd"):
    ch["status"], ch["value"], ch["detail"] = status, value, detail
    ch.pop("scan_note", None)  # a fresh result: no "couldn't read, kept" note
    ch.pop("override_write", None)  # another writer's result: a new base, not an override's hand decision
    stamp(ch, by)


def override_lines(ch):
    """Display-time text for the check's active `scorecard set --supersede` overrides (not undone: the one rule,
    the same one that silences their steps), latest first. Each is the override's line, "(check now <status>)"
    when the check has since moved off the override's `to`, and the override's own --value/--detail (`wrote`).
    None of this is ever stored in the check's value/detail: every view renders it from `overrides[]` (the report's
    shownDetail() does the same), so no writer has to keep it in sync."""
    out = []
    for ov in reversed(standing_overrides(ch)):
        if not ov.get("line"):
            continue
        w = ov.get("wrote") or {}
        seg = ov["line"]
        if ov.get("to") and ov["to"] != ch.get("status"):
            seg += f" (check now {ch.get('status')})"
        if w.get("value"):
            seg += f" ({w['value']})"
        if w.get("detail"):
            seg += " · " + w["detail"]
        out.append(seg)
    return out


def display_detail(ch):
    """The check's detail as shown: the active overrides' text first, then the stored detail."""
    return " · ".join(override_lines(ch) + ([ch["detail"]] if ch.get("detail") else [])) or None


def override_write(ch):
    """The standing override this check's last write restated (`scorecard set` at that override's status), or
    None. Such a write is the hand decision of that override, never a walkthrough base."""
    if ch.get("set_by") != "manual" or not ch.get("override_write"):
        return None
    return next((ov for ov in standing_overrides(ch) if ov.get("id") == ch["override_write"]), None)


def band(x, ok, warn):
    return "pass" if x <= ok else ("warn" if x <= warn else "fail")


NOT_READ_TEXT = {"readiness": "readiness and the check engine light", "pids": "miles since the clear",
                 "mode06": "Mode 06"}
NOT_READ_CHECKS = {"readiness": ("readiness", "mil_off", "codes_not_cleared", "evap"),
                   "pids": ("codes_not_cleared",),
                   "mode06": ("misfires", "cam_timing", "catalyst_b1", "catalyst_b2", "evap")}


# Checks apply_scan decides from the key-on scan: each records the scan that set it (evidence_scan), so a check
# kept because a newer scan couldn't read its section still names its real evidence (handoff, #80).
SCAN_CHECKS = ("codes_not_cleared", "readiness", "mil_off", "stored_codes", "permanent_codes", "misfires",
               "cam_timing", "catalyst_b1", "catalyst_b2", "evap")


def keep_unread(C, scan, sections):
    """Mark each check fed by a section the scan couldn't read: its result is kept as it was, with a note (never
    downgraded to pending/na because the data is missing). -> {check id: note}."""
    texts = {}
    for sec in ("readiness", "pids", "mode06"):
        if sec in sections:
            for cid in NOT_READ_CHECKS[sec]:
                texts.setdefault(cid, []).append(NOT_READ_TEXT[sec])
    file = (scan.get("record") or {}).get("file") or "the key-on scan"
    notes = {}
    for cid, t in texts.items():
        C[cid]["scan_note"] = notes[cid] = f"{file} couldn't read {' or '.join(t)}; kept previous result"
    return notes


def apply_scan(sc, scan, banks):
    C = check_map(sc)
    nr = not_read(scan.get("record"))
    for ch in C.values():
        ch.pop("scan_note", None)
    keep_unread(C, scan, nr)
    v = sc.setdefault("vehicle", {})
    # vin_match
    if scan["vin"]:
        if not v.get("vin"):
            v["vin"] = scan["vin"]
            setc(C["vin_match"], "pending", scan["vin"], "VIN read from the car; compare it to the title and the dash plate")
        elif v["vin"].upper() == scan["vin"].upper():
            setc(C["vin_match"], "pass", scan["vin"], "The car's computer reports the same VIN as the listing")
        else:
            setc(C["vin_match"], "fail", scan["vin"], f"The car reports {scan['vin']}, but the listing says {v['vin']}")
    # codes_not_cleared: one verdict, thresholds in tools/clear_check.py
    rec = scan.get("record") or {
        "since_clear": {"distance_km": scan["distance_km"], "minutes": scan["minutes_since_clear"],
                        "warmups": int(scan["warmups"]) if scan["warmups"] is not None else None},
        "readiness": scan["monitors"], "codes": scan["dtcs"],
        "dtc_undecoded": [m for m, k in (("03", "stored"), ("07", "pending"), ("0A", "permanent"))
                          if k in (scan.get("dtcs_undecoded") or [])]}
    cc = clear_check.verdict(rec, scan.get("prev_record"))
    ch = C["codes_not_cleared"]
    weak = (cc["miles"] is None and cc["warmups"] is None and not cc["cleared_since_prev"]) or \
        bool(nr & {"readiness", "pids"})
    # Can't tell → leave it. Never replace a decided check (a fill-obd run or a hand-set value, e.g. from
    # FORScan) with a weaker verdict that has no since-clear counters behind it.
    # Codes read fine but gone since the last scan, with the clear counters unread: the classic cleared-codes
    # sign, so a kept pass can't stand (#80). The previous stored/pending lists are on stored_codes.
    if "codes" in C["stored_codes"]:
        before = set(C["stored_codes"].get("codes") or []) | set(C["stored_codes"].get("pending_codes") or [])
    else:   # an older scorecard without the exact lists: the previous scan's own
        pc = (scan.get("prev_record") or {}).get("codes") or {}
        before = set(pc.get("stored") or []) | set(pc.get("pending") or [])
    now = set(scan["dtcs"].get("stored") or []) | set(scan["dtcs"].get("pending") or [])
    gone = sorted(before - now) if not ({"stored", "pending"} & set(scan.get("dtcs_undecoded") or [])) else []
    # Only a pass (or nothing decided) softens to "can't judge": a decided fail/warn (a clear already seen)
    # stays, since vanished codes are more evidence of a clear, not less.
    if nr & {"readiness", "pids"} and gone and ch["status"] not in ("fail", "warn"):
        since = scan.get("prev_fill_scan") or "the last scan"
        still = [c for c in gone if c in (scan["dtcs"].get("permanent") or [])]
        setc(ch, "pending", None,
             f"Can't judge: stored codes {', '.join(gone)} are gone since {since}"
             + (f" ({', '.join(still)} still permanent)" if still else "")
             + " and this scan couldn't read the clear counters (adapter/read failure). Re-scan with the key on")
    elif cc["status"] != "pending" and not (weak and ch["status"] != "pending"):
        val = cc["value"].replace(" and ", " · ") if cc["value"] else None
        det = cc["text"]["buyer"] + (f" ({cc['engine_hours']:,.0f} engine hours since the clear)"
                                     if cc["engine_hours"] is not None and cc["verdict"] != "unknown" else "")
        setc(ch, cc["status"], val, det)
    # readiness
    if scan["monitors"] and "readiness" not in nr:
        inc = [k for k, s in scan["monitors"].items() if s == "incomplete" and not k.startswith("EVAPORATIVE")]
        tot = len(scan["monitors"])
        done = sum(1 for s in scan["monitors"].values() if s == "complete")
        st = "pass" if not inc else ("warn" if len(inc) == 1 else "fail")
        det = ("All monitors complete" if done == tot else
               "All monitors complete except evap, which is normal" if not inc else
               "Incomplete: " + ", ".join(k.replace("_MONITORING", "").replace("_", " ").lower() for k in inc))
        setc(C["readiness"], st, f"{done}/{tot} complete", det)
    # MIL / codes
    if scan["mil"] is not None and "readiness" not in nr:
        setc(C["mil_off"], "fail" if scan["mil"] else "pass", "ON" if scan["mil"] else "off",
             "Check engine light is on" if scan["mil"] else "Check engine light is off")
    d = scan["dtcs"]
    stored, pending, perm = (list(dict.fromkeys(d[k])) for k in ("stored", "pending", "permanent"))
    C["stored_codes"]["codes"], C["stored_codes"]["pending_codes"] = stored, pending  # exact codes for compare
    C["permanent_codes"]["codes"] = perm
    undec = set(scan.get("dtcs_undecoded") or [])
    # A list read from a reply that broke off is a floor, not the list: say so and keep the car provisional
    # (compare: "code list incomplete"), never let it read as the exact codes (#39).
    C["stored_codes"]["incomplete"] = bool({"stored", "pending"} & undec)
    C["permanent_codes"]["incomplete"] = "permanent" in undec
    if stored:
        part = f" {PARTIAL}" if C["stored_codes"]["incomplete"] else ""
        setc(C["stored_codes"], "fail", ", ".join(stored) + part,
             "Stored: " + ", ".join(stored) + (("; pending: " + ", ".join(pending)) if pending else "") + part)
    elif {"stored", "pending"} & undec:  # unknown codes: never pass or warn
        setc(C["stored_codes"], "pending", ", ".join(pending) or None,
             "The car answered, but its code reply couldn't be decoded: codes unknown"
             + (f" (pending seen: {', '.join(pending)})" if pending else "") + ". Read them with another scan tool")
    elif pending:
        setc(C["stored_codes"], "warn", ", ".join(pending), "Pending only (not yet confirmed): " + ", ".join(pending))
    else:
        setc(C["stored_codes"], "pass", "none", "No stored or pending codes")
    if perm:
        part = f" {PARTIAL}" if C["permanent_codes"]["incomplete"] else ""
        setc(C["permanent_codes"], "fail", f"{len(perm)} permanent{part}", ", ".join(perm) + " stay stored until the faults are fixed and the monitors pass. It fails an emissions inspection" + part)
    elif "permanent" in (scan.get("dtcs_undecoded") or []):
        setc(C["permanent_codes"], "pending", None, "The permanent-code reply couldn't be decoded: codes unknown")
    else:
        setc(C["permanent_codes"], "pass", "none", "No permanent codes")
    # calibration
    if scan["calid"] or scan["cvn"]:
        val = "CALID " + (scan["calid"] or "n/a") + " · CVN " + (scan["cvn"] or "n/a")
        claims = " ".join(sc.get("listing", {}).get("claims") or []).lower()
        tuned = any(w in claims for w in ("tune", "tuned", "flash", "chip"))
        det = ("Listing mentions a tune: compare CALID/CVN to the stock calibration" if tuned
               else "Compare to the stock calibration for this VIN if in doubt")
        setc(C["calibration_stock"], "pending", val, det)
    # Mode 06 (not read in this scan: every check it feeds keeps its result, see keep_unread)
    if "mode06" in nr:
        return
    m6 = scan["mode06"]
    mis = {}
    for r in m6:
        mm = re.match(r"Misfire Cylinder (\d+)", r["name"])
        if mm and r["desc"].lower().startswith("misfire counts for last") and r["val"] is not None:
            mis[int(mm.group(1))] = r["val"]
    if mis:
        mx = max(mis.values())
        st = "pass" if mx == 0 else ("warn" if mx <= 10 else "fail")
        val = " / ".join(str(int(mis[k])) for k in sorted(mis))
        det = (f"All {len(mis)} cylinders read 0 on the misfire counter" if mx == 0 else
               "Misfires counted on cylinder " + ", ".join(str(k) for k in sorted(mis) if mis[k] > 0))
        setc(C["misfires"], st, val, det)
    vvt = [abs(r["val"]) for r in m6 if r["name"].startswith("VVT Monitor") and r["val"] is not None]
    if vvt:
        mx = max(vvt)
        st = "pass" if mx < 3 else ("warn" if mx < 6 else "fail")
        setc(C["cam_timing"], st, f"{min(vvt):.1f}–{mx:.1f}° error",
             "Cam phasers on target" if st == "pass" else "Cam timing error is high: chain stretch or phaser wear")
    else:
        setc(C["cam_timing"], "na", None, "No VVT results in Mode 06")
    cat = {}
    for r in m6:
        mm = re.match(r"Catalyst Monitor Bank (\d)", r["name"])
        if mm:
            cat[int(mm.group(1))] = r
    for b in (1, 2):
        ch = C[f"catalyst_b{b}"]
        if b > banks:
            setc(ch, "na", None, "Single-bank engine")
        elif b in cat:
            r = cat[b]
            st = "fail" if r["fail"] else "pass"
            setc(ch, st, f"{r['val']:.3f} / {r['max']:.3f}" if r["max"] is not None else f"{r['val']:.3f}",
                 "Mode 06 score over the fail limit (lower is better)" if r["fail"] else "Mode 06 score inside the limit (lower is better)")
        else:
            setc(ch, "na" if b == 2 and banks == 1 else "pending", None, "No catalyst result in Mode 06")
    if cat:
        h = sc.setdefault("mode06_history", {})
        lim = next((r["max"] for r in cat.values() if r["max"] is not None), None)
        if lim is not None:
            h["catalyst_limit"] = round(lim, 3)
        hist = h.setdefault("catalyst", [])
        entry = {"date": scan["date"] or dt.date.today().isoformat(),
                 "b1": round(cat[1]["val"], 3) if 1 in cat else None,
                 "b2": round(cat[2]["val"], 3) if 2 in cat else None}
        hist[:] = [e for e in hist if e.get("date") != entry["date"]] + [entry]
        hist.sort(key=lambda e: e.get("date") or "")
    ev = [r for r in m6 if "EVAP" in r["name"].upper() or r["name"].startswith("Purge")]
    if scan.get("record"):  # judge real tests, not rows: an evap split-limit pair is one test (scan_data)
        ev = [{"name": t["mid_name"] or f"MID 0x{t['mid']:02X}", "fail": t["status"] == "FAIL"}
              for t in mode06_tests(scan["record"]) if t.get("mid") is not None and 0x39 <= t["mid"] <= 0x3D]
    evap_mon = next((s for k, s in scan["monitors"].items() if k.startswith("EVAPORATIVE")), None)
    if any(r["fail"] for r in ev):
        names = sorted({r["name"] for r in ev if r["fail"]})
        size = [re.search(r'\(([\d.]+")\)', n).group(1) for n in names if re.search(r'\(([\d.]+")\)', n)]
        setc(C["evap"], "fail", (" / ".join(size) + " fail") if size else "fail",
             "Failed: " + ", ".join(names) + ". Needs a smoke test to find the leak")
    elif evap_mon == "incomplete":
        setc(C["evap"], "pending", "incomplete", "monitor not complete")
    elif ev or evap_mon == "complete":
        setc(C["evap"], "pass", "pass", "Evap tests pass")


def apply_log(sc, drive, extra, banks):
    C = check_map(sc)
    tr = drive["trims"]
    if banks == 1:
        for k in ("idle", "cruise"):
            if tr[k]:
                tr[k]["b2"] = None
        if drive.get("lambda_cruise"):
            drive["lambda_cruise"][1] = None
        if drive.get("s2_crossings"):
            drive["s2_crossings"]["b2"] = None

    def trim_check(cid, t, where):
        if not t or t.get("b1") is None:
            setc(C[cid], "pending", None, f"Fewer than 30 samples {where}")
            return
        vals = [x for x in (t.get("b1"), t.get("b2")) if x is not None]
        worst = max(abs(x) for x in vals)
        st = band(worst, 10, 15)
        val = " / ".join(fmt_pct(x) for x in vals)
        if st == "pass":
            det = f"Total trim (short + long term) within ±10% {where}"
        else:
            lean = max(vals, key=abs) > 0
            det = (f"The computer adds {worst:.0f}% fuel {where}" if lean else f"The computer removes {worst:.0f}% fuel {where}")
            if cid == "idle_trims" and lean:
                det += ". Lean at idle only points to a vacuum leak"
            elif lean:
                det += ". Lean at speed points to fuel delivery or the MAF sensor"
            else:
                det += ". Running rich"
        setc(C[cid], st, val, det)

    trim_check("idle_trims", tr["idle"], "at warm idle")
    trim_check("cruise_trims", tr["cruise"], "at 45–75 mph")
    lam = drive.get("lambda_cruise")
    if not extra["has_wideband"] or lam is None:
        setc(C["lambda_cruise"], "na", None, "No wideband O2 data")
    elif lam[0] is None:
        setc(C["lambda_cruise"], "pending", None, "Not enough cruise data")
    else:
        vals = [x for x in lam if x is not None]
        dev = max(abs(x - 1) for x in vals)
        st = "pass" if dev <= 0.03 else ("warn" if dev <= 0.05 else "fail")
        setc(C["lambda_cruise"], st, "λ " + " / ".join(f"{x:.3f}" for x in vals),
             "Air-fuel ratio on target at cruise" if st == "pass" else
             ("Lean at cruise" if max(vals, key=lambda x: abs(x - 1)) > 1 else "Rich at cruise"))
    if drive["max_rpm"] >= 3000 and C["misfires"]["status"] != "fail":
        setc(C["under_load"], "pass", f"{drive['max_rpm']:,} rpm · {drive['max_mph']} mph",
             "No stumble, misfire or lean running at full load")
    else:
        setc(C["under_load"], "pending", f"{drive['max_rpm']:,} rpm max", "Rev past 3,000 rpm under load during the drive")
    cmax = drive.get("coolant_max_C")
    if cmax is not None:
        if cmax > 112:
            setc(C["cooling"], "fail", f"peak {cmax} °C", "Overheated during the drive")
        elif cmax > 108:
            setc(C["cooling"], "warn", f"peak {cmax} °C", "Ran hotter than normal")
        elif cmax >= 80:
            setc(C["cooling"], "pass", f"peak {cmax} °C", "Warmed up and held steady")
        elif drive["minutes"] >= 10:
            setc(C["cooling"], "fail", f"peak {cmax} °C", "Never reached 80 °C after 10+ minutes: thermostat stuck open")
        else:
            setc(C["cooling"], "pending", f"peak {cmax} °C", "Drive too short to judge warm-up")
    v = drive.get("volts")
    if v:
        lo, hi = v
        st = "fail" if lo < 13.0 or hi > 15.0 else ("warn" if lo < 13.2 else "pass")
        setc(C["charging"], st, f"{lo:.1f}–{hi:.1f} V",
             {"pass": "Steady for the whole drive", "warn": "A little low; some cars use smart charging",
              "fail": "Outside 13.0–15.0 V with the engine running"}[st])
    xs = drive.get("s2_crossings")
    if xs:
        for b in (1, 2):
            ch = C[f"catalyst_b{b}"]
            n = xs.get(f"b{b}")
            if n is not None and ch["status"] != "na":
                extra_txt = f"Downstream O2 crossed 0.45 V {n:,} times in {xs['samples']:,} cruise samples"
                base = (ch["detail"] or "").split(". Downstream O2")[0]
                ch["detail"] = (base + ". " if base else "") + extra_txt
                stamp(ch, "obd")


def cmd_fill_obd(a):
    d = resolve_dir(a.dir)
    sc = load(d)
    before = {c["id"]: (c["status"], c["value"]) for c in sc["checks"]}
    scan_p = Path(a.scan) if a.scan else max(sorted((d / "scans").glob("scan_*.md")), default=None, key=lambda p: p.name)
    log_p = Path(a.log) if a.log else max((p for p in (d / "logs").glob("*test_drive*.csv") if "cold_start" not in p.name),
                                           default=None, key=lambda p: (p.stat().st_mtime, p.name))
    if scan_p and not scan_p.is_absolute() and not scan_p.exists():
        scan_p = d / scan_p
    if log_p and not log_p.is_absolute() and not log_p.exists():
        log_p = d / log_p
    scan = parse_scan(scan_p) if scan_p else None
    if scan:
        try:  # structured record for the cleared-codes verdict (the .json twin, else converted from the .md)
            scan["record"] = load_scan(scan_p)
            scan["prev_record"] = clear_check.previous_scan(scan_p)  # same rule as the clear_check CLI
        except (OSError, ValueError):
            pass
    drive = extra = None
    if log_p:
        drive, extra = analyze_log(log_p)
    m6_unread = bool(scan) and "mode06" in not_read(scan.get("record"))
    banks_known = sc.get("vehicle", {}).get("banks") in (1, 2) or extra is not None
    if m6_unread and not banks_known:  # no Mode 06 rows to count banks from: an empty list isn't "one bank"
        banks = bank_count(sc)
    else:
        banks = bank_count(sc, scan, extra)
        sc.setdefault("vehicle", {})["banks"] = banks
    rel = lambda p: str(p.resolve().relative_to(d.resolve())) if p.resolve().is_relative_to(d.resolve()) else str(p)
    prev_scan = (sc.get("drive") or {}).get("scan")
    if scan:
        if prev_scan and prev_scan != rel(scan_p):
            scan["prev_fill_scan"] = Path(prev_scan).name
        apply_scan(sc, scan, banks)
        C = check_map(sc)
        for cid in SCAN_CHECKS:
            ch = C.get(cid)
            if ch is None:
                continue
            if not ch.get("scan_note"):
                ch["evidence_scan"] = rel(scan_p)
            elif "evidence_scan" not in ch:   # kept: the scan that set it is the one fill-obd used before
                ch["evidence_scan"] = prev_scan if prev_scan and prev_scan != rel(scan_p) else None
    if drive:
        apply_log(sc, drive, extra, banks)
        for k in ("idle_samples", "cruise_samples"):
            drive.pop(k, None)
        # rebuild the log-derived keys (no stale values from an earlier log), but keep what drive_notes --apply
        # wrote: the driver's remarks are not in the log and can't be re-derived from it
        kept = {k: v for k, v in (sc.get("drive") or {}).items() if k.startswith("notes")}
        sc["drive"] = {"log": rel(log_p), "scan": rel(scan_p) if scan_p else None, **drive, **kept}
    elif scan:
        sc.setdefault("drive", {})["scan"] = rel(scan_p)
    if banks == 1 and not (m6_unread and not banks_known):
        C = check_map(sc)
        setc(C["catalyst_b2"], "na", None, "Single-bank engine")
    save(d, sc)
    print(f"scan: {scan_p or 'none'}\nlog:  {log_p or 'none'}\nbanks: {banks}")
    changed = 0
    for c in sc["checks"]:
        if (c["status"], c["value"]) != before.get(c["id"]):
            changed += 1
            ob = before.get(c["id"], ("new", None))[0]
            print(f"  {c['id']:18s} {ob} → {c['status']}" + (f"  ({c['value']})" if c["value"] else ""))
    if not changed:
        print("  no check changed")
    for c in sc["checks"]:
        if c.get("scan_note"):
            print(f"  {c['id']:18s} kept: {c['scan_note']}")


# ----------------------------------------------------------------------------- init / set
def cmd_init(a):
    d = resolve_dir(a.dir)
    if sc_path(d).exists():
        sys.exit(f"refusing to overwrite {sc_path(d)}")
    for sub in ("listing", "scans", "logs", "reports"):
        (d / sub).mkdir(parents=True, exist_ok=True)
    today = dt.date.today().isoformat()
    sc = {
        "schema": 1,
        "vehicle": {"year": a.year, "make": a.make, "model": a.model, "trim": a.trim, "engine": a.engine,
                    "transmission": a.transmission, "drivetrain": a.drivetrain, "vin": a.vin,
                    "mileage": a.mileage, "location": a.location},
        "listing": {"source": a.source or ("none" if not (a.url or a.price) else "owner"), "url": a.url,
                    "asking_price": a.price, "assumed_price": None, "price_note": None,
                    "title_status": a.title_status or "unknown", "seller_type": "unknown", "claims": [],
                    "captured": today},
        "market": {"as_of": None, "tiers": {}, "tier_notes": {}, "approximate": True, "sources": []},
        "model_issues": [], "recalls": [],
        "checks": [new_check(r) for r in STANDARD_CHECKS],
        "repairs": [], "drive": {}, "mode06_history": {},
        "seller_questions": [], "watchlist": [], "before_you_pay": [], "grade": {}, "notes": [],
    }
    ts = sc["listing"]["title_status"]
    if ts == "clean":
        setc(check_map(sc)["title_clean"], "pass", "clean", "Listing says clean title. Confirm on the paper title", by="listing")
    elif ts in ("salvage", "rebuilt"):
        setc(check_map(sc)["title_clean"], "fail", ts, f"{ts.capitalize()} title", by="listing")
    elif ts == "lien":
        setc(check_map(sc)["title_clean"], "warn", "lien", "Lien on the title: pay through the lender", by="listing")
    save(d, sc)
    print(f"created {sc_path(d)}  ({len(sc['checks'])} checks pending)")


SET_RANK = {"pass": 0, "na": 0, "pending": 1, "warn": 2, "fail": 3}
STEP_RANK = {"concern": 2, "fail": 3}  # a walkthrough step's result as a check rank (concern → warn)


def standing_overrides(ch):
    """The check's active `scorecard set --supersede` overrides: not undone by a newer photo answer. The one rule for
    "active": these silence their steps and are always shown."""
    return [ov for ov in ch.get("overrides") or [] if not ov.get("undone")]


def override_covers(ch, step):
    """True when a standing override overruled this step and the step has had no new answer since."""
    n = len(step.get("history") or [])
    return any(step.get("id") in ov.get("steps", []) and (ov.get("seen") or {}).get(step.get("id")) == n
               for ov in standing_overrides(ch))


def step_floor(ch, step):
    """The lowest check rank `scorecard set` may go to without a new reason, for a photo-backed step: its own result
    (concern = warn, fail = fail), or, when a standing override covers it, the most lenient such override's `to`."""
    n = len(step.get("history") or [])
    tos = [SET_RANK.get(ov.get("to"), 0) for ov in standing_overrides(ch)
           if step.get("id") in ov.get("steps", []) and (ov.get("seen") or {}).get(step.get("id")) == n]
    return min(tos) if tos else STEP_RANK[step["status"]]


def photo_backed(sc, ch, status=None):
    """Walkthrough steps for this check (tools/inspection.py) whose answer is a concern/fail backed by a photo, as
    (step, floor). With `status`: only those that status would go below (they need a reason). Decided from the
    steps, not from who last wrote the check."""
    import inspection  # noqa: E402  (imports this module; loaded lazily to avoid a cycle)
    out = []
    for st in (sc.get("inspection") or {}).get("steps") or []:
        if st.get("check") == ch["id"] and st.get("status") in STEP_RANK and any(
                e.get("evidence") == "photo" and e.get("result") in STEP_RANK for e in inspection.window(st)):
            floor = step_floor(ch, st)
            if status is None or SET_RANK.get(status, 0) < floor:
                out.append((st, floor))
    return out


def eye_backed(sc, ch, status):
    """Walkthrough steps for this check whose concern/fail is the buyer's word only (`--by-eye`, no photo) and that
    `status` would go below. Overruling them needs no reason, but it is recorded as an override all the same, so
    the step stops voting until it gets a newer answer (#65)."""
    photo = {st["id"] for st, _ in photo_backed(sc, ch)}
    return [st for st in (sc.get("inspection") or {}).get("steps") or []
            if st.get("check") == ch["id"] and st.get("status") in STEP_RANK and st["id"] not in photo
            and SET_RANK.get(status, 0) < step_floor(ch, st)]


def set_check(sc, check_id, status, value=None, detail=None, supersede=None):
    """`scorecard set`. Making a check milder than a photo-backed walkthrough concern/fail needs `supersede` (why);
    the override is kept on the check (`overrides[]`) and shown ahead of its detail (display_detail). Making a check worse never needs one.
    Making it milder than a by-eye concern/fail needs no reason but is recorded the same way (`by_eye: true`), so
    the overruled step stops voting until it gets a newer answer.
    Returns (check, override or None). Raises SystemExit on refusal."""
    C = check_map(sc)
    if check_id not in C:
        sys.exit(f"unknown check '{check_id}'. Known: " + ", ".join(C))
    ch = C[check_id]
    supersede = " ".join(str(supersede or "").split()) or None
    if status == "na" and photo_backed(sc, ch):
        shown = ", ".join(soft_lower(st.get("title") or st["id"]) for st, _ in photo_backed(sc, ch))
        sys.exit(f"{check_id}: a photo shows something ({shown}), so it can't be \"not applicable\". "
                 f"Use pending, warn or pass with --supersede \"why\".")
    if status == "na":  # a by-eye concern/fail saw something too: na would drop it from every list, unshown
        seen = [st for st in (sc.get("inspection") or {}).get("steps") or []
                if st.get("check") == check_id and st.get("status") in STEP_RANK]
        if seen:
            shown = ", ".join(soft_lower(st.get("title") or st["id"]) for st in seen)
            sys.exit(f"{check_id}: a by-eye answer saw something ({shown}), so it can't be \"not applicable\". "
                     f"Answer that step again instead, or use pending, warn or pass.")
    steps = [st for st, _ in photo_backed(sc, ch, status)]
    names = ", ".join(soft_lower(st.get("title") or st["id"]) for st in steps)
    if steps and not supersede:
        worst = "fail" if any(st["status"] == "fail" for st in steps) else "concern"
        sys.exit(f"{check_id}: the photo walkthrough has a {worst} ({names}). Setting it {status} overrules "
                 f"a photo: add --supersede \"why\" (e.g. the mechanic found it dry on the lift), or re-answer the "
                 f"step with `inspection record ... --supersede`.")
    eff, plain, from_ov = None, None, False  # the walkthrough's effective base now, and the check's text that isn't an override's
    if (sc.get("inspection") or {}).get("steps"):
        import inspection  # noqa: E402  (lazy: it imports this module)
        eff = inspection.refresh_base(sc, check_id) or {}  # what the check was before this write stays the base
        pre = (sc["inspection"].get("base") or {}).get(check_id) or {}
        # Invariant: an override's own value/detail lives only on the override (`wrote`) and is shown (by
        # display_detail) only while it is active. The check's value/detail never hold it: an override write, a
        # restating write and a write leaving the override's status all keep only the base's own text (`plain`).
        from_ov = eff.get("override") is not None or bool(ch.get("override_write"))
        plain = {k: (None if is_assumed(pre) else pre.get(k)) for k in ("value", "detail")}
    eye = eye_backed(sc, ch, status)
    ov = None
    if steps or eye:
        mine = [st for st in (sc.get("inspection") or {}).get("steps") or [] if st.get("check") == check_id]
        ov = {"id": len(ch.get("overrides") or []) + 1, "reason": supersede, "by": "manual",
              "at": dt.datetime.now().isoformat(timespec="seconds"),
              "to": status, "was": {k: ch.get(k) for k in ("status", "value", "set_by", "set_at")},
              "steps": [st["id"] for st in steps + eye], "seen": {st["id"]: len(st.get("history") or []) for st in mine},
              "undone": None, "wrote": {"value": value, "detail": detail}}
        allst = steps + eye
        was = "fail" if any(st["status"] == "fail" for st in allst) else "concern"
        names = ", ".join(soft_lower(st.get("title") or st["id"]) for st in allst)
        if not steps:  # only by-eye answers overruled: no reason needed, and the line says so
            ov["by_eye"] = True
        ov["line"] = (f"Override: {'photo' if steps else 'by-eye'} walkthrough {was} ({names}) → {status} by hand"
                      + (f": {supersede}" if supersede else ""))
        ch.setdefault("overrides", []).append(ov)
    hand = ov or next((o for o in reversed(standing_overrides(ch)) if o.get("to") == status), None)
    ch["status"] = status
    if plain is not None and (hand or from_ov):
        # an override write, or one leaving it: the check keeps only text that isn't the override's (the base's)
        ch["value"], ch["detail"] = plain["value"], plain["detail"]
    if not hand:  # a plain hand result: its own text goes on the check
        if value is not None:
            ch["value"] = value
        if detail is not None:
            ch["detail"] = detail
    # A write at a standing override's status restates that override (its hand decision, not a base); any other
    # write is a plain hand result. Override lines are never put in `detail` (display_detail renders them).
    if hand:
        ch["override_write"] = hand.get("id")
        if not ov:  # restating: --value/--detail given now belong to the override, never to the check
            hand.setdefault("wrote", {"value": None, "detail": None})
            for k, v in (("value", value), ("detail", detail)):
                if v is not None:
                    hand["wrote"][k] = v
    else:
        ch.pop("override_write", None)
    stamp(ch, "manual")
    return ch, ov


def cmd_set(a):
    d = resolve_dir(a.dir)
    sc = load(d)
    ch, ov = set_check(sc, a.check_id, a.status, a.value, a.detail, a.supersede)
    save(d, sc)
    shown = display_detail(ch)
    print(f"{ch['id']}: {ch['status']}" + (f" ({ch['value']})" if ch["value"] else "") + (f" · {shown}" if shown else ""))
    if a.supersede and not ov:
        print("(--supersede not needed: this doesn't overrule a photo-backed walkthrough answer; nothing recorded for it)")


# ----------------------------------------------------------------------------- grading
def issue_ids(issues):
    """One unique id per model_issues[] entry, in order: its `id`, else its area as a slug; a repeat gets _2, _3…
    (two issues with the same area must stay separately addressable)."""
    out, seen = [], set()
    for mi in issues:
        base = str(mi.get("id") or re.sub(r"[^a-z0-9]+", "_", str(mi.get("area") or "").lower()).strip("_"))
        iid, n = base, 1
        while iid and iid in seen:
            n += 1
            iid = f"{base}_{n}"
        seen.add(iid)
        out.append(iid)
    return out


def range_of(r, key):
    """A repair's [lo, hi] for `key`, or None when missing or not two numbers (e.g. [null, null] = not priced)."""
    v = r.get(key)
    if isinstance(v, (list, tuple)) and len(v) == 2 and all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in v):
        return [v[0], v[1]]
    return None


def repair_priced(r):
    """A repair with a real shop or DIY range: present, two numbers, not all zero."""
    return any(any(range_of(r, k) or [0, 0]) for k in ("shop", "diy"))


def shop_or_diy(r):
    """What the grade counts for a repair: its shop range, else its DIY range as a floor (a shop never charges less
    than the parts), else None. A DIY-only repair is never $0 in the grade (it also makes the grade provisional)."""
    return range_of(r, "shop") if any(range_of(r, "shop") or [0, 0]) else (range_of(r, "diy") if any(range_of(r, "diy") or [0, 0]) else None)


def shop_unknown(repairs):
    """Repairs priced DIY only (no real shop range): the grade counts them at the DIY range until a shop quote."""
    return [r for r in repairs if not any(range_of(r, "shop") or [0, 0]) and any(range_of(r, "diy") or [0, 0])]


def sum_ranges(repairs, key):
    """Sum of the repairs' [lo, hi] ranges; a missing or null range counts as unpriced ($0), never a crash."""
    rs = [range_of(r, key) or [0, 0] for r in repairs]
    return [sum(x[0] for x in rs), sum(x[1] for x in rs)]


PARTIAL = "(couldn't decode the rest: more may be missing)"  # a code list cut short (scan_data dtc_undecoded)


def is_assumed(c):
    return c["status"] == "pass" and (c.get("detail") or "").lower().startswith("not inspected")


def admitted_clear(sc):
    """The codes_not_cleared check when a seller or report admitted a recent clear (previsit set it to fail) and no
    key-on scan has settled it yet (fill-obd's clear_check verdict re-stamps it `obd`; `scorecard set` → manual)."""
    c = check_map(sc).get("codes_not_cleared")
    return c if c and c.get("status") == "fail" and c.get("set_by") == "previsit" else None


def compute_grade(sc):
    checks = sc.get("checks", [])
    fails = [c for c in checks if c["status"] == "fail"]
    adm = admitted_clear(sc)
    dealbreakers = [c["id"] for c in fails if c.get("dealbreaker") and c is not adm]
    high_fail = any(c["severity"] == "high" for c in fails)
    red = sorted((c for c in checks if c["status"] in ("fail", "warn")),
                 key=lambda c: (c is not adm, c["status"] != "fail", SEV_RANK.get(c["severity"], 3)))
    pending_high = [c["id"] for c in checks if c["status"] == "pending" and c["severity"] == "high"]
    repairs = sc.get("repairs") or []
    diy, shop = sum_ranges(repairs, "diy"), sum_ranges(repairs, "shop")
    # as-is value and the ladder: shop prices, with DIY-only repairs counted at their DIY range (never $0)
    dly = shop_unknown(repairs)
    unpriced = [r for r in repairs if not repair_priced(r)]  # neither range: counted $0, so the grade can't be firm
    cost = [sum(x[0] for x in (shop_or_diy(r) or [0, 0] for r in repairs)),
            sum(x[1] for x in (shop_or_diy(r) or [0, 0] for r in repairs))]
    lst = sc.get("listing", {})
    price = lst.get("asking_price")
    assumed = False
    if price is None and lst.get("assumed_price") is not None:
        price, assumed = lst["assumed_price"], True
    good = (sc.get("market", {}).get("tiers") or {}).get("good")
    g = {"letter": None, "label": None, "price": price, "price_is_assumed": assumed, "ladder": [],
         "as_is": None, "as_is_mid": None, "repairs": {"diy": diy, "shop": shop, "counted": cost,
                                          "shop_unknown": [str(r.get("item") or "a repair") for r in dly],
                                          "unpriced": [str(r.get("item") or "a repair") for r in unpriced]},
         "repair_share_pct": None,
         "provisional": bool(pending_high or adm or dly or unpriced), "red_flags": [c["id"] for c in red], "pending_high": pending_high,
         "cant_judge": ([{"id": adm["id"], "value": adm.get("value"), "settled_by": "key-on scan (clear_check)"}]
                        if adm else []), "risk_reserve": 0,
         "dealbreakers": dealbreakers, "basis": "price" if good else "condition",
         # an admitted clear (set_by previsit) is no OBD result: the car is still before its drive
         # what a seller or report said (set_by previsit) is no OBD result: the car is still before its drive
         "pre_drive": all(c["status"] == "pending" for c in checks
                          if c.get("source") == "obd" and c.get("set_by") != "previsit"),
         "note": ("The ladder is against private-party value; dealer prices typically run higher, so compare "
                  "against dealer retail too" if lst.get("seller_type") == "dealer" else None),
         "computed_at": dt.datetime.now().isoformat(timespec="seconds")}
    if good:
        glo, ghi = good
        gmid = (glo + ghi) / 2
        smid = (cost[0] + cost[1]) / 2
        g["as_is"] = [max(0, glo - cost[1]), max(0, ghi - cost[0])]
        g["as_is_mid"] = max(0, round(gmid - smid))
        res = g["risk_reserve"] = round50(CLEARED_RESERVE_SHARE * gmid) if adm else 0
        top = max(0, round50(g["as_is_mid"] - 0.10 * gmid - res))  # never a negative price
        bminus = max(top, round50(g["as_is"][1] - res))
        cminus = max(bminus, ceil50(ghi - diy[0] - res))
        topg = "B+" if high_fail else "A"
        g["ladder"] = [{"grade": topg, "max": top, "label": GRADE_LABELS[topg]},
                       {"grade": "B-", "max": bminus, "label": GRADE_LABELS["B-"]},
                       {"grade": "C-", "max": cminus, "label": GRADE_LABELS["C-"]},
                       {"grade": "D", "max": None, "label": GRADE_LABELS["D"]}]
        g["repair_share_pct"] = [round(100 * cost[0] / ghi), round(100 * cost[1] / glo)] if glo and ghi else None
        if price is not None:
            rung = next(r for r in g["ladder"] if r["max"] is None or price <= r["max"])
            g["letter"], g["label"] = rung["grade"], rung["label"]
    else:
        letter = "D" if high_fail else ("C" if fails else "B")
        g["letter"], g["label"] = letter, COND_LABELS[letter]
    if dealbreakers:
        g["letter"], g["label"] = "F", GRADE_LABELS["F"]
    elif adm:
        g["label"] = CANT_JUDGE_LABEL
    g["headline"], g["explanation"] = explain(sc, g)
    return g


def pretty(letter):
    return (letter or "").replace("-", "−")


def explain(sc, g):
    C = check_map(sc)
    lab = lambda cid: C[cid]["label"] if cid in C else cid
    passed = [cid for cid in PASS_PHRASES if cid in C and C[cid]["status"] == "pass" and not is_assumed(C[cid])]
    parts = []
    if g["dealbreakers"]:
        parts.append("Dealbreaker: " + ", ".join(lab(i).lower() for i in g["dealbreakers"]) + " failed. Walk away at any price.")
        head = "Walk away: " + lab(g["dealbreakers"][0]).lower() + " failed."
        return head, " ".join(parts)
    if g.get("cant_judge"):
        cj = g["cant_judge"][0]
        parts.append("Can't judge yet: the codes were cleared recently" + (f" ({cj['value']})" if cj.get("value") else "")
                     + ". Whatever was wrong may not show yet. That weighs heavily against this car"
                     + (f": every price below holds back {money(g['risk_reserve'])} for what the clear may hide"
                        if g.get("risk_reserve") else "")
                     + ". A key-on scan after a week of normal driving settles it.")
    if passed:
        ph = [PASS_PHRASES[i] for i in passed[:5]]
        good_txt = ", ".join(ph[:-1]) + (" and " if len(ph) > 1 else "") + ph[-1]
        parts.append(f"The good news: {good_txt}.")
    shop, diy = g["repairs"]["shop"], g["repairs"]["diy"]
    fails = [c for c in sc.get("checks", []) if c["status"] == "fail"]
    if shop[1] > 0:
        s = f"But it needs {mrange(shop)} of repairs at a shop ({mrange(diy)} if you do them yourself)."
        if g.get("repair_share_pct"):
            lo, hi = g["repair_share_pct"]
            s += f" That's {lo}–{hi}% of what a good-condition example sells for."
        parts.append(s)
    unknown = g["repairs"].get("shop_unknown") or []
    if unknown:
        dly = sum_ranges(shop_unknown(sc.get("repairs") or []), "diy")
        what = unknown[0] if len(unknown) == 1 else f"{len(unknown)} repairs ({' · '.join(unknown)})"
        parts.append((f"Shop price unknown for {what}"
                      + f": counted at the DIY price ({mrange(dly)}) until a shop quote is in, so the real cost is"
                      " likely higher."))
    nop = g["repairs"].get("unpriced") or []
    if nop:
        what = nop[0] if len(nop) == 1 else f"{len(nop)} repairs ({' · '.join(nop)})"
        parts.append(f"No price yet for {what}: counted as $0 until it's priced, so the real cost is higher.")
    covered = {cid for r in sc.get("repairs") or [] if repair_priced(r) for cid in r.get("check_ids") or []}
    symptoms = {"mil_off", "stored_codes", "permanent_codes"}
    judged_later = {x["id"] for x in g.get("cant_judge") or []}  # said above: a red flag, not a repair to price
    unpriced = [c for c in fails if c["id"] not in covered and c["id"] not in symptoms and c["id"] not in judged_later]
    if unpriced:
        parts.append("Not priced in yet: " + ", ".join(c["label"].lower() for c in unpriced) + ".")
    elif fails and not shop[1]:
        found = [c for c in fails if c["id"] not in judged_later]
        if found:
            parts.append("Problems found: " + ", ".join(FLAG_TITLES.get(c["id"], c["label"]).lower() for c in found) + ".")
    letter = pretty(g["letter"])
    if g["basis"] == "condition":
        parts.append(f"No market prices yet, so this is a condition-only grade: {letter}.")
        head = f"{letter}: {g['label'].lower()}. Add market prices for a price grade."
    elif g["price"] is None:
        parts.append(f"No asking price yet. Fair price as-is: {mrange(g['as_is'])}.")
        head = f"Fair price as-is: {mrange(g['as_is'])}."
    else:
        note = sc["listing"].get("price_note") or ""
        note = note[:1].lower() + note[1:]
        why = " (assumed" + (f": {note}" if sc["listing"].get("price_note") else "") + ")" if g["price_is_assumed"] else ""
        parts.append(f"At {money(g['price'])}{why} it's a {letter}.")
        lad = {r["grade"]: r["max"] for r in g["ladder"]}
        top = g["ladder"][0]
        if g["letter"] not in ("A", "B+", "B-"):
            parts.append(f"It's a fair price at {money(lad['B-'])} or less, and a good deal at {money(top['max'])} or less.")
        elif g["letter"] == "B-":
            parts.append(f"At {money(top['max'])} or less it's a good deal.")
        head = f"{g['label']}. Fair price as-is: {mrange(g['as_is'])}."
    if g.get("cant_judge"):
        head = CANT_JUDGE_LABEL + " (" + (pretty(g["letter"]) or "–") + " for now). A key-on scan settles it."
    if g.get("pre_drive"):
        parts.append("Before the drive: this grade assumes the drive and inspection come out clean.")
    if g["provisional"]:
        ph = g["pending_high"]
        if g["repairs"].get("shop_unknown"):
            parts.append("Provisional until a shop quote is in for the DIY-only repairs.")
        if g["repairs"].get("unpriced"):
            parts.append("Provisional until every repair is priced.")
        if ph:  # an admitted clear alone makes it provisional: said above, no empty list here
            parts.append(("Provisional until these are checked: " + ", ".join(lab(i).lower() for i in ph) + ".") if len(ph) <= 4
                         else f"Provisional: {len(ph)} high-severity checks are still pending.")
    return head, " ".join(parts)


def cmd_grade(a):
    d = resolve_dir(a.dir)
    sc = load(d)
    g = compute_grade(sc)
    sc["grade"] = g
    save(d, sc)
    print_grade(sc, g)


def print_grade(sc, g):
    C = check_map(sc)
    p = "" if g["price"] is None else f" at {money(g['price'])}" + (" (assumed)" if g["price_is_assumed"] else "")
    print(f"Grade {pretty(g['letter']) or '–'}{p} · {g['label'] or 'no price'}" + (" · PROVISIONAL" if g["provisional"] else ""))
    if g.get("note"):
        print("Note: " + g["note"])
    if g["ladder"]:
        print(("Ladder (if the drive and inspection are clean): " if g.get("pre_drive") else "Ladder: ") + " · ".join(f"{pretty(r['grade'])} ≤ {money(r['max'])}" if r["max"] is not None else f"{pretty(r['grade'])} above" for r in g["ladder"]))
        print(f"As-is {mrange(g['as_is'])} (mid {money(g['as_is_mid'])})")
    sh, dy = g["repairs"]["shop"], g["repairs"]["diy"]
    if sh[1]:
        share = f" · {g['repair_share_pct'][0]}–{g['repair_share_pct'][1]}% of value" if g.get("repair_share_pct") else ""
        print(f"Repairs: shop {mrange(sh)} · DIY {mrange(dy)}{share}")
    if g["red_flags"]:
        print("Red flags: " + ", ".join(g["red_flags"]))
    if g["dealbreakers"]:
        print("DEALBREAKER: " + ", ".join(g["dealbreakers"]))
    if g.get("cant_judge"):
        print("CAN'T JUDGE YET: " + ", ".join(x["id"] for x in g["cant_judge"]) + " (seller or report admitted a recent"
              " clear; the key-on scan settles it)" + (f" · ladder holds back {money(g['risk_reserve'])}"
                                                       if g.get("risk_reserve") else ""))
    if g["pending_high"]:
        print("Pending (high): " + ", ".join(g["pending_high"]))


# ----------------------------------------------------------------------------- status
def cmd_status(a):
    d = resolve_dir(a.dir)
    sc = load(d)
    v = sc.get("vehicle", {})
    name = " ".join(str(x) for x in (v.get("year"), v.get("make"), v.get("model"), v.get("trim")) if x)
    bits = [name]
    if v.get("mileage"):
        bits.append(f"{v['mileage']:,} mi")
    if v.get("vin"):
        bits.append("VIN …" + v["vin"][-6:])
    print(" · ".join(bits))
    g = compute_grade(sc)
    p = "" if g["price"] is None else f" at {money(g['price'])}" + (" (assumed)" if g["price_is_assumed"] else "")
    print(f"Grade now: {pretty(g['letter']) or '–'}{p}" + (" · provisional" if g["provisional"] else ""))
    checks = sc.get("checks", [])
    cnt = {s: sum(1 for c in checks if c["status"] == s) for s in STATUSES}
    print(f"✓{cnt['pass']} pass · !{cnt['warn']} warn · ✕{cnt['fail']} fail · ?{cnt['pending']} pending · –{cnt['na']} n/a")
    red = [c for c in checks if c["status"] in ("fail", "warn")]
    red.sort(key=lambda c: (c["status"] != "fail", SEV_RANK.get(c["severity"], 3)))
    if red:
        print("Red flags:")
        for c in red:
            mark = "✕" if c["status"] == "fail" else "!"
            db = (" CAN'T JUDGE YET (key-on scan settles it)" if c is admitted_clear(sc) else
                  " DEALBREAKER" if c["status"] == "fail" and c.get("dealbreaker") else "")
            print(f" {mark} {FLAG_TITLES.get(c['id'], c['label'])}" + (f": {c['value']}" if c["value"] else "") + db)
            if c.get("scan_note"):
                print(f"     ({c['scan_note']})")
    pend = sorted((c for c in checks if c["status"] == "pending"), key=lambda c: SEV_RANK.get(c["severity"], 3))
    high = [c for c in pend if c["severity"] == "high"]
    rest = [c for c in pend if c["severity"] != "high"]
    if high:
        print("Still to check (high):")
        for c in high:
            print(f" ? {c['label']}")
    if rest and (a.all or len(rest) <= 6):
        print("Still to check:")
        for c in rest:
            print(f" ? {c['label']} ({c['severity']})")
    elif rest:
        print(f"+ {len(rest)} medium/low pending (status --all to list)")
    kept = [c for c in checks if c.get("scan_note") and c["status"] not in ("fail", "warn")]
    if kept:   # a newer scan couldn't read the section these come from: the result shown is the earlier one
        print("Kept from an earlier scan:")
        for c in kept:
            print(f" {'✓' if c['status'] == 'pass' else '?'} {c['label']}: {c['status']} ({c['scan_note']})")
    ins = inspection_summary(sc)
    if ins:
        print(ins["line"])


# ----------------------------------------------------------------------------- inspection walkthrough
def soft_lower(t):
    """Lowercase only plain words, so "Weak spot: 6F35 transmission" keeps 6F35 and "A/C" stays A/C."""
    return " ".join(w if any(ch.isdigit() for ch in w) or (len(w) > 1 and w.isupper()) else w.lower() for w in str(t).split(" "))


def inspection_summary(sc):
    """Counts and the not-checked list from the photo walkthrough (tools/inspection.py). None without one.
    A step nobody answered, or answered "not checked", is never counted as a pass."""
    steps = (sc.get("inspection") or {}).get("steps") or []
    if not steps:
        return None
    cnt = {k: sum(1 for s in steps if s.get("status") == k) for k in ("pass", "concern", "fail", "not_checked")}
    missing = [s.get("title") or s.get("id") for s in steps if s.get("status") not in ("pass", "concern", "fail")]
    line = (f"Walkthrough: {len(steps) - cnt['not_checked']}/{len(steps)} photo steps checked · ✓{cnt['pass']} "
            f"!{cnt['concern']} ✕{cnt['fail']}" + (f" · not checked: {', '.join(soft_lower(m) for m in missing)}" if missing else ""))
    return {"total": len(steps), "counts": cnt, "not_checked": missing, "line": line}


# ----------------------------------------------------------------------------- render
def cmd_render(a):
    d = resolve_dir(a.dir)
    sc = load(d)
    sc["grade"] = compute_grade(sc)
    save(d, sc)
    v = sc.get("vehicle", {})
    model = str(v.get("model") or "")
    if len(model) <= 3 and v.get("make"):  # "2015 Mazda 3", not "2015 3"
        model = f"{v['make']} {model}"
    title = " ".join(str(x) for x in (v.get("year"), model) if x) + " Buy Check"
    data = vin_safe_copy(sc)  # a published page: VIN last 6 only, everywhere in the embedded JSON
    data["_render"] = {"date": dt.date.today().isoformat(), "title": title}
    blob = json.dumps(data, ensure_ascii=False).replace("</", "<\\/").replace("<!--", "<\\!--")
    html = TEMPLATE.read_text(encoding="utf-8")
    if "/*SCORECARD_JSON*/" not in html:
        sys.exit(f"template missing /*SCORECARD_JSON*/ placeholder: {TEMPLATE}")
    esc = title.replace("&", "&amp;").replace("<", "&lt;")
    html = html.replace("{{TITLE}}", esc).replace("/*SCORECARD_JSON*/", blob)
    out = Path(a.out) if a.out else d / "reports" / f"{dt.date.today().isoformat()}_purchase-report.html"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8")
    print_grade(sc, sc["grade"])
    print(out)


# ----------------------------------------------------------------------------- phone negotiation sheet
SHEET_FLAGS = 5
SYMPTOMS = {"mil_off", "stored_codes", "permanent_codes"}  # read through the repairs that fix them


def negotiation(g):
    """Opening, target and walk-away, read straight off the grade's ladder (no new math).

    opening = the top rung (good deal), target = B− (fair for its condition), walk_away = C− (above it: D).
    None when there is no ladder (no market prices). A dealbreaker means walk away at any price.
    upside_down: the shop repairs eat the whole good-condition value (as-is mid or as-is hi is $0).
    An opening of $0 alone isn't upside down: there's no good-deal price, but target and walk-away still stand.
    """
    if g.get("dealbreakers"):
        return {"walk_away_any_price": True, "upside_down": False, "opening": None, "target": None, "walk_away": None}
    lad = g.get("ladder") or []
    if not lad:
        return None
    by = {r["grade"]: r["max"] for r in lad}
    as_is = g.get("as_is") or [0, 0]
    upside_down = not g.get("as_is_mid") or not as_is[1]  # shop repairs eat the whole good-condition value
    return {"walk_away_any_price": False, "upside_down": upside_down,
            "opening": lad[0]["max"], "target": by.get("B-"), "walk_away": by.get("C-")}


# a VIN-like run standing on its own: 17 VIN characters with at least one letter and one digit, not part of a
# longer letter/digit run (a 17-digit listing id, a hash or a part number survives); the car's own VIN is also
# caught glued to text by vin_tail_masker's known-VIN pattern
VIN_RUN_RE = re.compile(r"(?<![A-Za-z0-9])(?=[A-Za-z0-9]*[A-Za-z])(?=[A-Za-z0-9]*[0-9])[A-HJ-NPR-Z0-9]{17}(?![A-Za-z0-9])", re.I)


def vin_tail_masker(sc):
    """Shared pages show a VIN as its last 6 only: the car's VIN (separators allowed between its characters) and
    any 17-character VIN-like run (e.g. a different VIN read from the car on a mismatch) become "…<last 6>"."""
    known = re.sub(r"[^A-Za-z0-9]", "", str((sc.get("vehicle") or {}).get("vin") or "").split("*")[0])
    # a masked VIN ("3FAHP0HG5CR******") goes whole, stars included
    rx = re.compile(r"[^A-Za-z0-9]*".join(map(re.escape, known)) + r"\**", re.I) if len(known) >= 8 else None

    def tail(m):
        flat = re.sub(r"[^A-Za-z0-9]", "", m.group(0))
        return "…" + flat[-6:].upper() if len(flat) == 17 else "[VIN]"

    def mask(t):
        if t is None:
            return t
        t = str(t)
        t = rx.sub(tail, t) if rx else t
        return VIN_RUN_RE.sub(tail, t)
    return mask


def vin_safe_copy(sc):
    """A deep copy for a shared page: every string through vin_tail_masker, and vehicle.vin as "…<last 6>" (None
    when the last 6 aren't known). The scorecard itself keeps the full VIN."""
    mask = vin_tail_masker(sc)

    def walk(o):
        if isinstance(o, dict):
            return {k: walk(v) for k, v in o.items()}
        if isinstance(o, list):
            return [walk(v) for v in o]
        return mask(o) if isinstance(o, str) else o
    out = walk(sc)
    vin = re.sub(r"[^A-Za-z0-9*]", "", str((sc.get("vehicle") or {}).get("vin") or ""))
    if isinstance(out.get("vehicle"), dict) and "vin" in out["vehicle"]:
        out["vehicle"]["vin"] = "…" + vin[-6:].upper() if len(vin) == 17 and "*" not in vin[-6:] else None
    return out


def sheet_flags(sc, g, limit=SHEET_FLAGS):
    """Red flags in grade order, one entry per repair (each listed once, with its own ranges), then repairs that
    cover no red flag ("other"), then nothing else. Returns (shown, hidden) where hidden = {count, shop, diy},
    so the shown ranges plus the hidden sums add up to the grade's repair totals."""
    C = check_map(sc)
    repairs = sc.get("repairs") or []
    fixes = {}
    for i, r in enumerate(repairs):
        for cid in r.get("check_ids") or []:
            fixes.setdefault(cid, []).append(i)
    entries, used = [], set()
    # symptoms fold into repairs only when some repair fixes a red flag behind them; else they'd vanish
    folded = any(fixes.get(f) for f in g.get("red_flags") or [] if f not in SYMPTOMS)
    for cid in g.get("red_flags") or []:
        c = C.get(cid, {"id": cid, "label": cid, "value": None})
        title = FLAG_TITLES.get(cid, c["label"])
        idx = fixes.get(cid) or []
        if idx:
            for i in idx:
                if i not in used:
                    used.add(i)
                    r = repairs[i]
                    entries.append({"id": cid, "title": title, "value": c.get("value"), "repair": r.get("item"),
                                    "shop": range_of(r, "shop"), "diy": range_of(r, "diy"), "other": False})
        elif not (cid in SYMPTOMS and folded):
            entries.append({"id": cid, "title": title, "value": c.get("value"), "repair": None,
                            "shop": None, "diy": None, "other": False,
                            "cant_judge": any(x["id"] == cid for x in g.get("cant_judge") or [])})
    for i, r in enumerate(repairs):
        if i not in used:
            entries.append({"id": None, "title": "Other repair", "value": None, "repair": r.get("item"),
                            "shop": range_of(r, "shop"), "diy": range_of(r, "diy"), "other": True})
    mask = vin_tail_masker(sc)
    for f in entries:  # values and repair items go on shared pages (sheet, compare): VIN last 6 only
        f["value"], f["repair"] = mask(f["value"]), mask(f["repair"])
    shown, rest = entries[:limit], entries[limit:]
    return shown, {"count": len(rest), "shop": sum_ranges(rest, "shop"), "diy": sum_ranges(rest, "diy")}


CANT_JUDGE_COST = "can't judge yet: weighs heavily; the key-on scan settles it"


def cost_text(f):
    """Shop range first; DIY-only repairs still show their cost; 'not priced yet' only when neither is known."""
    if f.get("cant_judge"):
        return CANT_JUDGE_COST
    if f["shop"]:
        return f"shop {mrange(f['shop'])}, DIY {mrange(f['diy']) if f['diy'] else '?'}"
    if f["diy"]:
        return f"DIY {mrange(f['diy'])}, shop ?"
    return "not priced yet"


def sheet_data(sc, g=None):
    """Everything the sheet shows, from compute_grade (the same numbers render puts in the full report)."""
    g = g or compute_grade(sc)
    v = sc.get("vehicle", {})
    vin = str(v.get("vin") or "")
    vin6 = vin[-6:] if len(vin) >= 6 and "*" not in vin[-6:] else None
    C = check_map(sc)
    codes = [C[k]["value"] for k in ("stored_codes",) if k in C and C[k]["status"] in ("fail", "warn") and C[k].get("value")]
    flags, hidden = sheet_flags(sc, g)
    return {"name": " ".join(str(x) for x in (v.get("year"), v.get("make"), v.get("model"), v.get("trim")) if x),
            "mileage": v.get("mileage"), "vin6": vin6, "letter": g["letter"], "label": g["label"],
            "price": g["price"], "price_is_assumed": g["price_is_assumed"], "provisional": g["provisional"],
            "pending_high": [C[i]["label"] if i in C else i for i in g["pending_high"]], "pre_drive": g.get("pre_drive"),
            "dealbreakers": [C[i]["label"] if i in C else i for i in g["dealbreakers"]],
            "negotiation": negotiation(g), "flags": flags, "hidden": hidden,
            "cant_judge": bool(g.get("cant_judge")), "risk_reserve": g.get("risk_reserve") or 0,
            "repairs": g["repairs"], "as_is": g["as_is"], "codes": vin_tail_masker(sc)(codes[0]) if codes else None,
            "inspection": inspection_summary(sc), "kept": kept_line(sc)}


def kept_line(sc):
    """One line naming the checks fill-obd kept from an earlier scan because the newest couldn't read their
    section (scan_note), or None."""
    kept = [c for c in sc.get("checks", []) if c.get("scan_note")]
    if not kept:
        return None
    return ("Kept from an earlier scan (the newest couldn't read them, adapter/read failure): "
            + ", ".join(f"{c['label'].lower()} {c['status']}" for c in kept))


UPSIDE_DOWN = "Repairs cost more than the car is worth: walk away, or parts-car price only."


def price_gap_lines(s):
    """Provisional because a repair isn't fully priced: the offer numbers count it at $0 (no price) or at its DIY
    price (no shop price), so they run high."""
    out, r = [], s.get("repairs") or {}
    n = len(r.get("unpriced") or [])
    if n:
        out.append(f"Provisional: {n} repair{'s' if n > 1 else ''} not priced yet, counted as $0: offer numbers run high.")
    n = len(r.get("shop_unknown") or [])
    if n:
        out.append(f"Provisional: no shop price for {n} repair{'s' if n > 1 else ''}, counted at the DIY price.")
    return out


def hidden_text(h):
    cost = f": shop {mrange(h['shop'])}, DIY {mrange(h['diy'])}" if h["shop"][1] or h["diy"][1] else ""
    return f"+ {h['count']} more in the full report{cost}"


def sheet_text(s):
    lines = [s["name"] + (f" · {s['mileage']:,} mi" if s["mileage"] else "") + (f" · VIN …{s['vin6']}" if s["vin6"] else "")]
    p = "" if s["price"] is None else f" at {money(s['price'])}" + (" (assumed)" if s["price_is_assumed"] else "")
    lines.append(f"Grade {pretty(s['letter']) or '–'}{p}: {s['label'] or 'no price'}" + (" · provisional" if s["provisional"] else ""))
    if s.get("cant_judge"):
        lines.append(cant_judge_text(s))
    n = s["negotiation"]
    if n and n["walk_away_any_price"]:
        lines.append("WALK AWAY at any price: " + ", ".join(x.lower() for x in s["dealbreakers"]) + " failed.")
    elif n and n["upside_down"]:
        lines.append(UPSIDE_DOWN)
    elif n:
        lines.append(f"Open {money(n['opening'])}" + (" (no good-deal price)" if not n["opening"] else "") + f" · Target {money(n['target'])} · Walk away above {money(n['walk_away'])}")
    else:
        lines.append("No market prices yet: no offer numbers.")
    multi = {}
    for f in s["flags"]:
        multi[f["id"]] = multi.get(f["id"], 0) + 1
    for i, f in enumerate(s["flags"], 1):
        what = f" ({f['value']})" if f["value"] else ""
        if f["repair"] and (f["other"] or multi.get(f["id"], 0) > 1):
            what += f" ({f['repair']})"
        lines.append(f"{i}. {f['title']}{what}: {cost_text(f)}")
    if s["hidden"]["count"]:
        lines.append(hidden_text(s["hidden"]))
    sh, dy = s["repairs"]["shop"], s["repairs"]["diy"]
    if sh[1]:
        lines.append(f"Repairs total: shop {mrange(sh)} · DIY {mrange(dy)}")
    lines += price_gap_lines(s)
    if s["codes"]:
        lines.append(f"Show the seller: codes {s['codes']}")
    if s.get("inspection") and s["inspection"]["not_checked"]:
        lines.append(inspection_gap_text(s["inspection"]))
    if s.get("kept"):
        lines.append(s["kept"])
    return "\n".join(lines)


def cant_judge_text(s):
    return ("RED FLAG: codes cleared recently. Can't judge the car until a key-on scan after a week of driving"
            + (f"; offers hold back {money(s['risk_reserve'])} for what the clear may hide." if s.get("risk_reserve") else "."))


def inspection_gap_text(ins):
    miss = ins["not_checked"]
    return (f"Not checked in the walkthrough ({len(miss)} of {ins['total']}): " + ", ".join(soft_lower(m) for m in miss[:6])
            + (f" + {len(miss) - 6} more" if len(miss) > 6 else ""))


SHEET_CSS = """
:root { --bg:#F2F4F5; --surface:#FFFFFF; --ink:#16202A; --muted:#5A6774; --line:#D5DBE0; --accent:#1D5C8C;
  --good:#2C7A4B; --warn:#A86B12; --bad:#B23A2E; --bad-soft:#F6DEDA; color-scheme: light; }
@media (prefers-color-scheme: dark) { :root:not([data-theme="light"]) { --bg:#0E141A; --surface:#161F28; --ink:#E5EBF0;
  --muted:#94A2AF; --line:#2A3643; --accent:#72AADA; --good:#5DC08B; --warn:#E2A94B; --bad:#F07468; --bad-soft:#3B1C19; color-scheme: dark; } }
:root[data-theme="dark"] { --bg:#0E141A; --surface:#161F28; --ink:#E5EBF0; --muted:#94A2AF; --line:#2A3643; --accent:#72AADA;
  --good:#5DC08B; --warn:#E2A94B; --bad:#F07468; --bad-soft:#3B1C19; color-scheme: dark; }
* { box-sizing: border-box; }
html { -webkit-text-size-adjust: 100%; }
body { margin: 0; background: var(--bg); color: var(--ink); font: 16px/1.45 system-ui, -apple-system, "Segoe UI", sans-serif; overflow-x: hidden; }
main { max-width: 480px; margin: 0 auto; padding: 16px; display: grid; gap: 12px; }
main > * { min-width: 0; }
h1 { font-size: 22px; line-height: 1.2; margin: 0; overflow-wrap: anywhere; }
p { margin: 0; overflow-wrap: anywhere; }
.muted { color: var(--muted); font-size: 14px; }
.card { background: var(--surface); border: 1px solid var(--line); border-radius: 10px; padding: 12px 14px; }
.grade { font-size: 18px; font-weight: 600; }
.nums { display: grid; gap: 8px; }
.num { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: baseline; gap: 4px 12px; }
.num b { font-size: 40px; line-height: 1.05; font-variant-numeric: tabular-nums; letter-spacing: -.01em; }
.num span { font-size: 15px; font-weight: 600; text-transform: uppercase; letter-spacing: .06em; color: var(--muted); }
.open b { color: var(--good); } .target b { color: var(--accent); } .walk b { color: var(--bad); }
.stop { background: var(--bad-soft); border-color: var(--bad); color: var(--ink); font-size: 20px; font-weight: 700; }
ol { margin: 0; padding-left: 22px; display: grid; gap: 10px; }
li { overflow-wrap: anywhere; }
.cost { font-size: 22px; font-weight: 700; font-variant-numeric: tabular-nums; }
.total { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 2px 12px; font-weight: 600; font-variant-numeric: tabular-nums; }
"""


def sheet_html(s, title):
    e = lambda x: html_escape(str(x))
    n = s["negotiation"]
    out = ["<!doctype html>", '<html lang="en">', "<head>", '<meta charset="utf-8">',
           '<meta name="viewport" content="width=device-width, initial-scale=1">', f"<title>{e(title)}</title>",
           f"<style>{SHEET_CSS}</style>", "</head>", "<body>", "<main>"]
    sub = " · ".join(x for x in ((f"{s['mileage']:,} mi" if s["mileage"] else ""), (f"VIN …{s['vin6']}" if s["vin6"] else "")) if x)
    out.append(f"<header><h1>{e(s['name'])}</h1>" + (f'<p class="muted">{e(sub)}</p>' if sub else "") + "</header>")
    p = "" if s["price"] is None else f" at {money(s['price'])}" + (" (assumed)" if s["price_is_assumed"] else "")
    out.append(f'<p class="grade">Grade {e(pretty(s["letter"]) or "–")}{e(p)}: {e((s["label"] or "no price").lower())}</p>')
    if s.get("cant_judge"):
        out.append(f'<div class="card stop">{e(cant_judge_text(s))}</div>')
    if n and n["walk_away_any_price"]:
        out.append(f'<div class="card stop">Walk away at any price: {e(", ".join(x.lower() for x in s["dealbreakers"]))} failed.</div>')
    elif n and n["upside_down"]:
        out.append(f'<div class="card stop">{e(UPSIDE_DOWN)}</div>')
    elif n:
        out.append('<section class="card nums" aria-label="Offer numbers">'
                   f'<div class="num open"><span>Open at</span><b>{money(n["opening"])}</b></div>'
                   f'<div class="num target"><span>Target</span><b>{money(n["target"])}</b></div>'
                   f'<div class="num walk"><span>Walk away above</span><b>{money(n["walk_away"])}</b></div>'
                   + ('<p class="muted">No good-deal price at this repair cost: open low and work up to the target.</p>'
                      if not n["opening"] else "")
                   + '<p class="muted">Between target and walk-away it only pays if you do the repairs yourself.</p></section>')
    else:
        out.append('<div class="card">No market prices yet, so no offer numbers. Grade it with market prices first.</div>')
    if s["flags"]:
        items = []
        for f in s["flags"]:
            head = f"<b>{e(f['title'])}</b>" + (f' <span class="muted">{e(f["value"])}</span>' if f["value"] else "")
            what = f' · {e(f["repair"])}' if f["repair"] else ""
            if f.get("cant_judge"):
                body = f'<p class="muted">{e(CANT_JUDGE_COST)}</p>'
            elif f["shop"]:
                body = (f'<div class="cost">{e(mrange(f["shop"]))}</div>'
                        f'<p class="muted">shop · DIY {e(mrange(f["diy"]) if f["diy"] else "?")}{what}</p>')
            elif f["diy"]:
                body = f'<div class="cost">DIY {e(mrange(f["diy"]))}</div><p class="muted">shop ?{what}</p>'
            else:
                body = f'<p class="muted">not priced yet{what}</p>'
            items.append(f"<li>{head}{body}</li>")
        more = f'<p class="muted">{e(hidden_text(s["hidden"]))}</p>' if s["hidden"]["count"] else ""
        out.append(f'<section class="card"><p class="muted">Red flags</p><ol>{"".join(items)}</ol>{more}</section>')
    sh, dy = s["repairs"]["shop"], s["repairs"]["diy"]
    if sh[1]:
        out.append(f'<div class="card total"><span>Repairs, shop</span><span>{e(mrange(sh))}</span>'
                   f'<span class="muted">Repairs, DIY</span><span class="muted">{e(mrange(dy))}</span></div>')
    notes = price_gap_lines(s)
    if s["codes"]:
        notes.append(f"Show the seller: codes {s['codes']} and the scan.")
    if s["pre_drive"]:
        notes.append("Before the drive: assumes the drive and inspection come out clean.")
    if s["provisional"] and s["pending_high"]:
        notes.append("Not checked yet: " + ", ".join(x.lower() for x in s["pending_high"]) + ".")
    if s.get("inspection") and s["inspection"]["not_checked"]:
        notes.append(inspection_gap_text(s["inspection"]) + ".")
    if s.get("kept"):
        notes.append(s["kept"] + ".")
    for t in notes:
        out.append(f'<p class="muted">{e(t)}</p>')
    out += ["</main>", "</body>", "</html>"]
    return "\n".join(out) + "\n"


def cmd_sheet(a):
    d = resolve_dir(a.dir)
    sc = load(d)
    s = sheet_data(sc)
    v = sc.get("vehicle", {})
    title = " ".join(str(x) for x in (v.get("year"), v.get("model")) if x) + " Offer Sheet"
    out = Path(a.out) if a.out else d / "reports" / f"{dt.date.today().isoformat()}_offer-sheet.html"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(sheet_html(s, title), encoding="utf-8")
    print(sheet_text(s))
    print(out)


# ----------------------------------------------------------------------------- mechanic handoff (tools/handoff.py)
def cmd_handoff(a):
    import handoff  # noqa: E402  (imports this module; loaded lazily to avoid a cycle)
    d = resolve_dir(a.dir)
    sc = load(d)
    h = handoff.handoff_data(sc, d)
    title = f"{h['name']} Mechanic Handoff"  # the filtered name: listing fields only in their known shapes
    out = Path(a.out) if a.out else d / "reports" / f"{dt.date.today().isoformat()}_mechanic-handoff.html"
    out.parent.mkdir(parents=True, exist_ok=True)
    text = handoff.handoff_text(h)
    out.write_text(handoff.handoff_html(h, title), encoding="utf-8")
    out.with_suffix(".txt").write_text(text + "\n", encoding="utf-8")
    print(text)
    print(out)
    print(out.with_suffix(".txt"))


# ----------------------------------------------------------------------------- CLI
def main():
    ap = argparse.ArgumentParser(description="Used-car purchase scorecard (docs/purchase-check-spec.md)")
    sp = ap.add_subparsers(dest="cmd", required=True)
    p = sp.add_parser("init", help="create a scorecard with all standard checks pending")
    p.add_argument("dir")
    p.add_argument("--year", type=int, required=True)
    p.add_argument("--make", required=True)
    p.add_argument("--model", required=True)
    for f in ("trim", "engine", "transmission", "drivetrain", "vin", "url", "source", "location"):
        p.add_argument(f"--{f}")
    p.add_argument("--title-status", choices=["clean", "salvage", "rebuilt", "lien", "unknown"])
    p.add_argument("--mileage", type=int)
    p.add_argument("--price", type=int, help="asking price")
    p.set_defaults(fn=cmd_init)
    p = sp.add_parser("fill-obd", help="fill OBD checks and drive data from a scan and a drive log")
    p.add_argument("dir")
    p.add_argument("--scan")
    p.add_argument("--log")
    p.set_defaults(fn=cmd_fill_obd)
    p = sp.add_parser("set", help="record a check result")
    p.add_argument("dir")
    p.add_argument("check_id")
    p.add_argument("status", choices=STATUSES)
    p.add_argument("--value")
    p.add_argument("--detail")
    p.add_argument("--supersede", metavar="WHY", help="required to make milder a check the photo walkthrough set "
                   "to concern/fail: why the photo is overruled (kept on the check and shown in the report)")
    p.set_defaults(fn=cmd_set)
    p = sp.add_parser("status", help="phone-readable summary")
    p.add_argument("dir")
    p.add_argument("--all", action="store_true", help="list every pending check")
    p.set_defaults(fn=cmd_status)
    p = sp.add_parser("grade", help="compute and save the grade")
    p.add_argument("dir")
    p.set_defaults(fn=cmd_grade)
    p = sp.add_parser("render", help="grade, then write the HTML report")
    p.add_argument("dir")
    p.add_argument("--out")
    p.set_defaults(fn=cmd_render)
    p = sp.add_parser("sheet", help="phone negotiation sheet: top red flags, opening, target, walk-away")
    p.add_argument("dir")
    p.add_argument("--out")
    p.set_defaults(fn=cmd_sheet)
    p = sp.add_parser("handoff", help="one-page mechanic handoff: cleared by OBD, red flags to confirm, lift checks")
    p.add_argument("dir")
    p.add_argument("--out")
    p.set_defaults(fn=cmd_handoff)
    p = sp.add_parser("compare", help="rank two or more prospects by true cost (price + shop repairs)")
    import compare  # noqa: E402  (tools/compare.py imports this module, so import it late)
    compare.add_args(p)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
