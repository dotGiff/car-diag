#!/usr/bin/env python3
"""Mechanic pre-purchase handoff: one printed page (or one phone screen) built from scorecard.json.

    ./diag run scorecard handoff <dir> [--out PATH]

Three sections, so the paid inspection spends its time on what OBD can't see:
  1. Cleared by OBD: a check counts only when it passed, its source is obd, it isn't an assumed pass, and the
     scan or drive log that decided it is recorded in drive.scan / drive.log, sits inside the vehicle dir
     (scans/scan_*.md|json, logs/*.csv) and exists. Each line names that evidence ("No misfires: 0 / 0 / 0 / 0
     (Mode 06, 12-01 scan)"). The section is one re-check line instead when vin_match failed, or OBD passes exist
     but vin_match isn't pass or the scan's own VIN doesn't match vehicle.vin (or has none).
  2. Red flags to confirm: each fail/warn check with fixed "look at" and "likely fix" text, model issues the
     seller or a report admitted (this_car "yes"), and the codes / check engine light (on, or "needs a look" for a
     warn) on one line. A code / lamp check folds into that line only when the line covers it.
  3. Checks only a lift can do: open model weak spots and inspection checks still pending or only assumed, by
     severity: high and dealbreaker checks first, then weak spots with no mapped check, then medium, then low. A
     weak spot takes its check's severity; when that check is itself listed, the area joins its line
     ("… · weak spots: 6F35 transmission") so the lift text never prints twice. Below it,
     one line each for OBD checks with no data ("Not checked by OBD: …"), recall/TSB checks by VIN, and the
     buyer's own checks, so nothing pending is dropped silently.

Personal data and prices: print only things that match a known shape; anything else is dropped, never filtered.
  - Vehicle: year as 4 digits (1980 to next year); make (1-3 words), model (1-6) and trim (1-2 words of at most 12
    characters) only in name shape (name_ok: no 4+ digit runs, price words, domains or handles, and no VIN even
    split across words); engine reduced to displacement, cylinder layout, turbo / hybrid /
    flex fuel; transmission and drivetrain mapped to a fixed vocabulary.
  - Check values: only in the exact shape fill-obd writes for that check (CHECK_SHAPES). Custom check labels in name shape.
  - Model issues: the area in name shape (else "Known weak spot (see intake notes)") plus the fixed lift text of
    the check it maps to (inspect.check, else repair.check_ids, else "general"). Problem and signs prose never.
  - Never: a check's `detail`, notes, listing claims, seller answers, this_car_note, repair items, or the photo
    walkthrough (`inspection`: step reasons, photos, history; set_by / set_at stamps).
A pass counts as cleared only when OBD set it (`set_by` obd, or missing on older scorecards) and its evidence is
there; a drive-log pass also needs a present scan whose VIN matches the car. Red flags go by severity, then fail
before warn; weak spots the car showed rank high. Joined lines hold at most ITEM_CAP whole items plus "+N more".
Every line has the VIN replaced and is capped at LINE_MAX characters (PRINT_LINE on paper). Sections are capped
(CAPS on screen, PRINT_CAPS on paper) with "+N more" so it fits one page. Stdlib only.
"""
import datetime as dt
import math
import re
from html import escape as html_escape
from pathlib import Path

import scorecard as S

CAPS = {"cleared": 8, "flags": 5, "lift": 8}
PRINT_CAPS = {"cleared": 6, "flags": 4, "lift": 6}
LINE_MAX = 160
PRINT_LINE = 110
ITEM_CAP = 6   # items on a joined line (weak spots found, recall/TSB, buyer checks, not checked by OBD)
ITEM_MAX = 40  # one item on a joined line

# Which saved file decides each check (scorecard.apply_scan / apply_log) and how its evidence reads.
FROM_SCAN = {"codes_not_cleared": "scan", "readiness": "scan", "mil_off": "scan", "stored_codes": "scan",
             "permanent_codes": "scan", "misfires": "Mode 06", "cam_timing": "Mode 06",
             "catalyst_b1": "Mode 06", "catalyst_b2": "Mode 06", "evap": "Mode 06"}
FROM_LOG = {"idle_trims", "cruise_trims", "lambda_cruise", "under_load", "cooling", "charging"}
SKIP_CLEARED = {"vin_match", "calibration_stock"}  # paperwork, not a mechanic's job (and vin_match holds the VIN)

# A failed or warned check never shows its passing label: these titles name the problem.
TITLES = dict(S.FLAG_TITLES, **{
    "open_recalls": "Open recall", "calibration_stock": "Engine calibration not stock",
    "cam_timing": "Cam timing off", "under_load": "Stumbles under load", "cold_start": "Cold-start problem",
    "cooling": "Cooling problem", "charging": "Charging voltage off", "trans_shifts": "Shift problem",
    "brakes": "Brake problem", "steering_suspension": "Steering or suspension problem",
    "oil_condition": "Oil condition problem", "coolant_condition": "Coolant low or dirty", "leaks": "Fluid leaks",
    "tires": "Tire wear", "rust": "Rust", "body_accident": "Accident repair signs",
    "electrics_ac": "A/C, heat, windows or lights problem",
})
STATUS_WORD = {"fail": "failed", "warn": "needs a look"}

# Inspection checks a mechanic can do better on a lift; checks the buyer does themselves are left out.
LIFT = {
    "rust": "Frame, subframe, rockers and brake lines for rust or rot",
    "leaks": "Oil, coolant, transmission and power-steering leaks from below",
    "oil_condition": "Oil level and condition; milky residue under the cap (head gasket)",
    "trans_shifts": "Transmission fluid level, color and smell; mounts",
    "coolant_condition": "Coolant level and condition; crust at the pump, hoses and radiator",
    "brakes": "Pad and rotor thickness, calipers, brake lines and hoses",
    "steering_suspension": "Ball joints, tie rods, control-arm bushings, struts, CV boots",
    "body_accident": "Accident repair: weld seams, overspray, straightened frame rails",
    "tires": "Tread depth and wear pattern (alignment)",
    "cold_start": "Cold start: rattle, smoke, long crank",
    "electrics_ac": "A/C, heat, windows and lights work",
}
NOT_LIFT = {"cold_start", "electrics_ac"}  # pending ones: the buyer checks these at the car

# Red flag → what to look at, and the usual fix (fixed text: repair items may hold quotes and prices).
LOOK = {
    "idle_trims": "Smoke-test the intake for a vacuum leak: intake gasket, PCV and brake-booster hoses",
    "cruise_trims": "Fuel pressure and the MAF sensor; exhaust leaks ahead of the front O2 sensors",
    "lambda_cruise": "Exhaust leaks ahead of the front O2 sensors; fuel pressure",
    "catalyst_b1": "Exhaust leaks ahead of the rear O2 sensor, converter rattle (tap test), O2 sensor wiring",
    "catalyst_b2": "Exhaust leaks ahead of the rear O2 sensor, converter rattle (tap test), O2 sensor wiring",
    "evap": "Smoke-test the evap system: filler neck, lines along the tank, canister, purge and vent valves",
    "misfires": "Plugs and coils on the counted cylinders; compression test if it stays",
    "cooling": "Thermostat, radiator, fan, hoses, water-pump weep",
    "charging": "Battery terminals and ground straps, belt, alternator output",
    "cam_timing": "Timing chain noise at cold start, oil level and condition (phasers)",
    "under_load": "Misfire under load: plugs, coils, fuel pressure",
    "codes_not_cleared": "Codes were cleared recently: rescan after a week of driving",
    "readiness": "Monitors not finished: rescan after a full drive cycle",
    "vin_match": "VIN plates on the dash, door jamb and frame against the title",
    "mil_off": "Read the codes and find their cause",
    "stored_codes": "Read the codes and find their cause",
    "permanent_codes": "Read the codes and find their cause",
    "calibration_stock": "Ask for the tune details; compare the calibration ID with the dealer's",
    "open_recalls": "Recall work done? Check the VIN with a dealer",
}
FIX = {
    "idle_trims": "Seal the vacuum leak (gasket, hose or PCV part)",
    "cruise_trims": "Fuel pump or filter, or the MAF sensor, once tested",
    "lambda_cruise": "Exhaust leak or fuel delivery repair, once tested",
    "catalyst_b1": "Converter, only after misfires and lean running are fixed",
    "catalyst_b2": "Converter, only after misfires and lean running are fixed",
    "evap": "The leaking evap part the smoke test finds (filler neck, seal, line or valve)",
    "misfires": "Plug or coil on that cylinder; injector or compression if it stays",
    "cooling": "Thermostat, fan or water pump, once found",
    "charging": "Battery, alternator or a cable/ground repair, once tested",
    "cam_timing": "Timing chain, tensioner or phaser, once confirmed",
}

WEAK_SPOT_DONE = {"no_sign", "yes", "check_by_vin"}  # anything else (not_checked, unknown, empty, typos) is open

# ---- known shapes: a value or field prints only when all of it matches one; anything else is dropped, not filtered
CODE_RE = re.compile(r"\b[PBCU][0-9A-F]{4}\b")
VIN_RE = re.compile(r"[A-HJ-NPR-Z0-9]{17}", re.I)  # anywhere: IMG_<vin>.jpg, VIN<vin>, <vin>_door
# Each OBD check's value has the one shape fill-obd writes for it (tools/scorecard.py apply_scan / apply_log);
# a value in any other shape, or on a check not listed, is dropped. A cooling value of "2,860 mi" never prints.
_MI = r"\d{1,2}(?:,\d{3})?|\d{1,3}"                    # miles since the clear: 0x31 tops out at 65,535
_WU = r"\d{1,3} warm-ups?"                              # warm-ups since the clear: 0x30 tops out at 255
_DEC = r"\d\.\d{3}"                                     # Mode 06 / λ ratio: 0.121, 1.010
_PCT = r"[+\-−]\d{1,2}\.\d%"                            # fmt_pct: +5.1%, -0.5%
_CODES = r"[PBCU][0-9A-F]{4}(?:, [PBCU][0-9A-F]{4}){0,9}"
CHECK_SHAPES = {cid: re.compile(x) for cid, x in {
    "codes_not_cleared": rf"(?:{_MI}) mi(?: · {_WU})?|{_WU}",
    "readiness": r"\d{1,2}/\d{1,2} complete",
    "mil_off": r"ON|off",
    "stored_codes": rf"(?:{_CODES})(?: {re.escape(S.PARTIAL)})?|none",
    "permanent_codes": rf"\d{{1,2}} permanent(?: {re.escape(S.PARTIAL)})?|none",
    "misfires": r"\d{1,3}(?: / \d{1,3}){0,11}",
    "cam_timing": r"\d{1,2}\.\d–\d{1,2}\.\d° error",
    "catalyst_b1": rf"{_DEC}(?: / {_DEC})?",
    "catalyst_b2": rf"{_DEC}(?: / {_DEC})?",
    "evap": r'(?:0\.\d{3}" / ){0,3}0\.\d{3}" fail|fail|pass|incomplete',
    "idle_trims": rf"{_PCT}(?: / {_PCT})?",
    "cruise_trims": rf"{_PCT}(?: / {_PCT})?",
    "lambda_cruise": rf"λ {_DEC}(?: / {_DEC})?",
    "under_load": r"\d{1,2},\d{3} rpm · \d{1,3} mph|(?:\d{1,2},)?\d{3} rpm max",
    "cooling": r"peak -?\d{1,3}(?:\.\d)? °C",
    "charging": r"\d{1,2}\.\d–\d{1,2}\.\d V",
}.items()}

def clip(s, n=LINE_MAX):
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def vin_masker(sc):
    """Replace the car's VIN (case-insensitive, no word boundaries, separators allowed between its characters)
    and any 17-character VIN-like run."""
    vin = str((sc.get("vehicle") or {}).get("vin") or "").strip()
    known = re.sub(r"[^A-Za-z0-9]", "", vin.split("*")[0] if "*" in vin else vin)
    # the known part even with separators between its characters ("1FAHP: 3HN5C: W12…")
    rx = re.compile(r"[^A-Za-z0-9]*".join(map(re.escape, known)), re.I) if len(known) >= 8 else None

    def mask(t):
        if not t:
            return t
        t = rx.sub("[VIN]", t) if rx else t
        return VIN_RE.sub("[VIN]", t)
    return mask


def trusted_value(v, cid):
    """The value only when it has the exact shape fill-obd writes for check `cid` (CHECK_SHAPES); else None."""
    rx = CHECK_SHAPES.get(cid)
    s = re.sub(r"\s+", " ", str(v)).strip() if v is not None else ""
    return s if rx and s and len(s) <= 60 and rx.fullmatch(s) else None


# Names (vehicle make/model/trim, model-issue areas, custom check labels) print only in a plain name shape:
# 1–N words of letters, digits, hyphens, slashes and periods (a word may end in one colon: "Evap:"). Rejected:
# a run of 4+ digits (except in a TSB id, 16-0043); a run of 3 digits outside a short model code that mixes
# letters and digits (6F35, 4T65E, F-150, 4R100); a letter-digit mix longer than 10 (a VIN piece); a price
# word (2k, 2.8K); a domain or handle shape (dwight.schrute, gmail.com/jdoe). The whole field also fails when,
# with everything but letters and digits taken out, it holds 7+ characters in a row of the car's VIN (or a
# 6+ character visible part of a masked one) or a VIN-shaped run. Model-issue prose (problem, signs) never prints.
WORD_RE = re.compile(r"[A-Za-z0-9./-]{1,24}:?")
TSB_RE = re.compile(r"\d\d-\d{3,4}")
MODEL_CODE_RE = re.compile(r"(?=.*[A-Za-z])(?=.*\d)[A-Za-z0-9-]{2,8}")
PRICE_WORD_RE = re.compile(r"\d+(?:\.\d+)?[kK]")
DOMAIN_RE = re.compile(r"[A-Za-z]{2,}\.[A-Za-z]{2,}")
NO_NAME = "Known weak spot (see intake notes)"
# A VIN with the gaps taken out: check digit (0-9 or X) 9th and a numeric serial at the end, so plain words run
# together ("Ford 6F35 halfshaft seal") don't read as one.
VIN_RUN = 7  # this many characters in a row of the car's VIN on file drop a name field
FLAT_VIN_RE = re.compile(r"[A-HJ-NPR-Z0-9]{8}[0-9X][A-HJ-NPR-Z0-9]{4}[0-9]{4}")


def _word_ok(w, max_len):
    if len(w) > max_len + 1 or not WORD_RE.fullmatch(w):
        return False
    w = w[:-1] if w.endswith(":") else w
    if TSB_RE.fullmatch(w):
        return True
    if re.search(r"\d{4,}", w) or PRICE_WORD_RE.fullmatch(w) or DOMAIN_RE.search(w):
        return False
    mixed = bool(re.search(r"[A-Za-z]", w)) and bool(re.search(r"\d", w))
    if mixed and len(w.replace("-", "")) > 10:
        return False
    return not re.search(r"\d{3}", w) or bool(MODEL_CODE_RE.fullmatch(w))


def holds_vin(s, vin=None):
    """True when `s` holds a 17-character VIN, or, with everything but letters and digits removed, holds a
    VIN-shaped run (FLAT_VIN_RE), any VIN_RUN (7) characters in a row of the car's VIN, or a whole visible part
    (6+ characters) of a masked one."""
    flat = re.sub(r"[^A-Za-z0-9]", "", str(s or "")).upper()
    if VIN_RE.search(str(s or "")) or FLAT_VIN_RE.search(flat):
        return True
    for p in re.split(r"[^A-Z0-9]+", str(vin or "").upper()):  # visible parts of a masked VIN, or the whole VIN
        if len(p) >= 6 and p in flat:
            return True
        if any(p[i:i + VIN_RUN] in flat for i in range(len(p) - VIN_RUN + 1)):
            return True
    return False


def name_ok(s, max_words=6, max_len=24, vin=None):
    """True when `s` is 1–max_words plain words (see above), each at most max_len characters, and holds no VIN."""
    words = str(s or "").split()
    if not 1 <= len(words) <= max_words or holds_vin(s, vin):
        return False
    return all(_word_ok(w, max_len) for w in words)


def car_vin(sc):
    return (sc.get("vehicle") or {}).get("vin") if isinstance(sc, dict) else None


def area_of(mi, vin=None):
    """A model issue's area if it is a plain name, else a fixed stand-in (never its problem or signs text)."""
    a = " ".join(str(mi.get("area") or "").split())
    return a if name_ok(a, vin=vin) else NO_NAME


LABELS = {t[0]: t[2] for t in S.STANDARD_CHECKS}
SEV = {t[0]: t[4] for t in S.STANDARD_CHECKS}


def label_of(c):
    """A check's label: the standard one by id, a custom one only in name shape."""
    if c.get("id") in LABELS:
        return LABELS[c["id"]]
    lab = " ".join(str(c.get("label") or "").split())
    return lab if name_ok(lab) else "Other check"


def issue_check(mi):
    """The lift check a weak spot belongs to: inspect.check, else its repair's check_ids, else None (general)."""
    ins = mi.get("inspect")
    ids = [ins.get("check")] if isinstance(ins, dict) else []
    ids += list((mi.get("repair") or {}).get("check_ids") or [])
    return next((c for c in ids if c in LIFT), None)


def weak_spot_line(mi, vin=None):
    """'<area> · check: <check label>: <fixed lift text>' (or 'check: general')."""
    cid = issue_check(mi)
    return f"{area_of(mi, vin)} · check: " + (f"{LABELS.get(cid, cid)}: {LIFT[cid]}" if cid else "general")


def join_items(prefix, items, width=PRINT_LINE):
    """prefix + up to ITEM_CAP items + ' +N more', fitted to `width` by dropping whole items (counted in +N),
    never by cutting the line; only a single over-long item is cut."""
    items = [clip(x, ITEM_MAX) for x in items]  # no dedupe: three unnamed weak spots are three, not one
    n = len(items)
    for k in range(min(n, ITEM_CAP), 0, -1):
        line = prefix + ", ".join(items[:k]) + (f" +{n - k} more" if n > k else "")
        if len(line) <= width:
            return line
    tail = f" +{n - 1} more" if n > 1 else ""
    return prefix + clip(items[0], max(8, width - len(prefix) - len(tail))) + tail


# Vehicle fields come from the listing: print only what matches a name shape or a fixed vocabulary.
TRANS = [(r"\bcvt\b|continuously variable", "CVT"), (r"\bdct\b|dual[- ]clutch", "DCT"),
         (r"\bmanual\b|\bstick\b", "manual"), (r"\bautomatic\b|\bauto\b", "automatic")]
DRIVE = [(r"\b(?:4wd|4x4|four[- ]wheel)\b", "4WD"), (r"\b(?:awd|all[- ]wheel)\b", "AWD"),
         (r"\b(?:fwd|front[- ]wheel)\b", "FWD"), (r"\b(?:rwd|rear[- ]wheel)\b", "RWD")]


def vehicle_lines(v):
    """(name, spec): year make model [trim], each field only in its shape (else dropped), and engine /
    transmission / drivetrain reduced to known words."""
    year = str(v.get("year") or "").strip()
    year = year if re.fullmatch(r"\d{4}", year) and 1980 <= int(year) <= dt.date.today().year + 1 else ""
    make = " ".join(str(v.get("make") or "").split())
    model = " ".join(str(v.get("model") or "").split())
    trim = " ".join(str(v.get("trim") or "").split())
    vin = v.get("vin")
    fields = [year, make if name_ok(make, 3, vin=vin) else "", model if name_ok(model, vin=vin) else "",
              trim if name_ok(trim, 2, 12, vin=vin) else ""]
    name = " ".join(x for x in fields if x)
    eng = str(v.get("engine") or "")
    parts = []
    m = re.search(r"\b(\d\.\d)\s?L\b", eng, re.I)
    if m:
        parts.append(m.group(1) + "L")
    m = re.search(r"\b([VIHW])-?(\d{1,2})\b", eng, re.I)
    if m:
        parts.append(m.group(1).upper() + m.group(2))
    for word, rx in (("turbo", r"turbo"), ("hybrid", r"\bhybrid\b"), ("flex fuel", r"\bflex[- ]?fuel\b")):
        if re.search(rx, eng, re.I):
            parts.append(word)
    spec = [" ".join(parts)] if parts else []
    for field, vocab in (("transmission", TRANS), ("drivetrain", DRIVE)):
        val = str(v.get(field) or "")
        hit = next((w for rx, w in vocab if re.search(rx, val, re.I)), None)
        if hit:
            spec.append(hit)
    return name, " · ".join(spec)


def _mmdd(path):
    m = re.search(r"\d{4}-(\d{2})-(\d{2})", path or "")
    return f"{m.group(1)}-{m.group(2)}" if m else None


def vins_agree(car, scan):
    """Compare where both are readable (masked VINs use '*'); at least 6 shared characters must match."""
    car, scan = str(car or "").upper().strip(), str(scan or "").upper().strip()
    if len(car) != 17 or len(scan) != 17:
        return False
    both = [(a, b) for a, b in zip(car, scan) if a != "*" and b != "*"]
    return len(both) >= 6 and all(a == b for a, b in both)


def data_files(sc, d):
    """{'scan': (relpath, mm-dd), 'log': ...} for drive.scan / drive.log files that exist inside the vehicle dir
    (scans/scan_*.md|json, logs/*.csv), plus 'scan_vin_ok': does the scan's VIN match vehicle.vin?"""
    drive = sc.get("drive") or {}
    out = {}
    if d is None:
        return out
    root = Path(d).resolve()
    for k in ("scan", "log"):
        f = _data_file(sc, root, k, drive.get(k))
        if f:
            out[k] = f[:2]
            if k == "scan":
                out["scan_vin_ok"] = f[2]
    # A check fill-obd kept because the newer scan couldn't read its section was set by an earlier scan
    # (evidence_scan): that scan is its evidence, never drive.scan (#80). No such file -> not backed.
    out["kept"] = {}
    for c in sc.get("checks") or []:
        if c.get("scan_note"):
            out["kept"][c["id"]] = _data_file(sc, root, "scan", c.get("evidence_scan"))
    return out


_SHAPES = {"scan": re.compile(r"scans/scan_[^/]+\.(?:md|json)"), "log": re.compile(r"logs/[^/]+\.csv")}


def _data_file(sc, root, k, rel):
    """(relpath, mm-dd, scan VIN matches the car) for a scan/log path inside the vehicle dir, else None."""
    if not rel or not isinstance(rel, str):
        return None
    p = Path(rel)
    p = (p if p.is_absolute() else root / p).resolve()
    if not p.is_file() or not p.is_relative_to(root) or not _SHAPES[k].fullmatch(p.relative_to(root).as_posix()):
        return None
    ok = None
    if k == "scan":
        try:
            from scan_data import load_scan
            rec = load_scan(p)
        except (OSError, ValueError, KeyError):
            return None
        ok = vins_agree((sc.get("vehicle") or {}).get("vin"), rec.get("vin"))
    return p.relative_to(root).as_posix(), _mmdd(p.name), ok


def evidence(cid, files):
    """'Mode 06, 12-01 scan' / '12-01 drive log', or None when the deciding file isn't there. A drive log names
    no car, so log evidence also needs a present scan whose VIN matches the car."""
    if "scan" not in files or not files.get("scan_vin_ok"):
        return None
    if cid in (files.get("kept") or {}):   # kept from an earlier scan: that scan, or nothing
        k = files["kept"][cid]
        if cid not in FROM_SCAN or not k or not k[2]:
            return None
        where = f"{k[1]} scan" if k[1] else "earlier scan"
        return where if FROM_SCAN[cid] == "scan" else f"{FROM_SCAN[cid]}, {where}"
    if cid in FROM_SCAN:
        day = files["scan"][1]
        where = f"{day} scan" if day else "scan"
        return where if FROM_SCAN[cid] == "scan" else f"{FROM_SCAN[cid]}, {where}"
    if cid in FROM_LOG and "log" in files:
        day = files["log"][1]
        return f"{day} drive log" if day else "drive log"
    return None


def title_of(c):
    return TITLES.get(c["id"]) or f"Problem: {label_of(c)}"


def cleared(sc, files):
    """(items, not_backed, by_hand, kept): OBD passes with evidence on disk; OBD passes without it; OBD passes a
    fill-obd kept from an earlier scan because the newest couldn't read their section ((mm-dd, label)); and
    OBD passes a person set (`set_by` other than obd; a missing stamp is an older scorecard, where fill-obd wrote them)."""
    rows = [c for c in sc.get("checks", []) if c.get("status") == "pass" and c.get("source") == "obd"
            and not S.is_assumed(c) and c["id"] not in SKIP_CLEARED]
    rows.sort(key=lambda c: S.SEV_RANK.get(c.get("severity"), 3))
    out, unbacked, by_hand, kept = [], [], [], []
    for c in rows:
        if c.get("set_by") not in (None, "obd"):
            by_hand.append(c)
            continue
        ev = evidence(c["id"], files)
        if not ev:
            unbacked.append(c)
            continue
        if c.get("scan_note"):   # the newest scan couldn't read its section: never "no need to re-check" (#80)
            day = (files.get("kept") or {}).get(c["id"]) or ("", "")
            kept.append((day[1], label_of(c)))
            continue
        label = re.sub(r"\s*\(Mode 06\)$", "", label_of(c))
        val = trusted_value(c.get("value"), c["id"])
        out.append({"id": c["id"], "text": label + (f": {val}" if val else ""), "evidence": ev,
                    "note": c.get("scan_note")})
    return out, unbacked, by_hand, kept


def vin_warning(sc, backed, any_passes, files):
    """One re-check line instead of the cleared list when the scan may belong to another car: vin_match failed;
    OBD passes exist but the saved scan's VIN doesn't match (or wasn't read); or passes are backed but vin_match
    isn't pass. With no scan at all the passes are simply not backed ("Not checked by OBD")."""
    st = (S.check_map(sc).get("vin_match") or {}).get("status")
    if st == "fail":
        return "Scan VIN doesn't match the car: re-check everything"
    if any_passes and "scan" in files and not files.get("scan_vin_ok"):
        return "Scan VIN doesn't match the car (or wasn't read): re-check everything"
    if backed and st != "pass":
        return "Scan VIN not yet matched to the car: re-check everything"
    return None


LAMP = {"fail": "Check engine light on", "warn": "Check engine light: needs a look"}


def _codes(c):
    return list(dict.fromkeys(CODE_RE.findall(f"{c.get('detail') or ''} {c.get('value') or ''}")))


def codes_info(sc, width=LINE_MAX):
    """(code line, every permanent code shown). The line is never cut mid-code: when it would pass `width`,
    whole stored codes go first, then permanent ones, each list ending '+N more codes'."""
    C = S.check_map(sc)
    st, pm = C.get("stored_codes"), C.get("permanent_codes")
    st = st if st and st["status"] in ("fail", "warn") else None
    pm = pm if pm and pm["status"] in ("fail", "warn") else None
    s_all, p_all = (_codes(st) if st else []), (_codes(pm) if pm else [])
    lamp = LAMP.get((C.get("mil_off") or {}).get("status"))
    if not st and not pm:
        return lamp, True

    def part(word, codes, k, none):
        if not codes:
            return none
        return word + ", ".join(codes[:k]) + (f" +{len(codes) - k} more codes" if k < len(codes) else "")

    def line(ks, kp):
        parts = []
        if st:
            parts.append(part("stored/pending " if st["status"] == "fail" else "pending ", s_all, ks,
                              "Stored/pending codes present (not read)"))
        if pm:
            parts.append(part("permanent ", p_all, kp, "permanent codes present"))
        more = " " + S.PARTIAL if (st and st.get("incomplete")) or (pm and pm.get("incomplete")) else ""
        return (f"{lamp}. " if lamp else "") + "Codes: " + "; ".join(parts) + more
    ks, kp = len(s_all), len(p_all)
    while len(line(ks, kp)) > width and (ks > 1 or kp > 1):
        if ks > 1:
            ks -= 1
        else:
            kp -= 1
    return line(ks, kp), kp == len(p_all)


def codes_line(sc):
    return codes_info(sc)[0]


def codes_covered(sc):
    """The code / lamp checks codes_line speaks for (fail or warn); only these may fold out of the flags. The
    permanent-codes check is not covered when the line had to leave a permanent code out."""
    C = S.check_map(sc)
    out = {cid for cid in ("stored_codes", "permanent_codes", "mil_off")
           if (C.get(cid) or {}).get("status") in ("fail", "warn")}
    return out if codes_info(sc)[1] else out - {"permanent_codes"}


def red_flags(sc, g):
    """Red flags ordered by severity (high > medium > low), then fail before warn. A code / lamp check folds into
    the code line only when that line covers it and other flags explain it. Model issues the car showed
    (this_car "yes") rank as high: one flag each when a seller or report admitted it, the rest on one
    "Known weak spots the data showed" line."""
    C = S.check_map(sc)
    vin = car_vin(sc)
    ids = list(g.get("red_flags") or [])
    covered = codes_covered(sc)
    real = [i for i in ids if i not in S.SYMPTOMS]
    ids = [i for i in ids if not (real and i in covered)] if real else \
        ids[:1] + [i for i in ids[1:] if i not in covered]
    rows = []  # (severity rank, 0 fail / 1 warn, flag)
    later = {x["id"] for x in g.get("cant_judge") or []}  # an admitted recent clear: first, "can't judge yet"
    for cid in ids:
        c = C.get(cid) or {"id": cid, "label": cid, "source": None}
        look = LOOK.get(cid) or LIFT.get(cid) or f"Confirm: {label_of(c).lower()}"
        title = title_of(c)
        if cid in later:
            title += " (seller or report says): can't judge yet"
        if c.get("source") != "obd":
            title = f"{title}: {STATUS_WORD.get(c.get('status'), 'open')}"
        rows.append((-1 if cid in later else S.SEV_RANK.get(c.get("severity"), 3), 0 if c.get("status") == "fail" else 1,
                     {"id": cid, "title": title, "value": trusted_value(c.get("value"), cid) if c.get("source") == "obd" else None,
                      "look": look, "fix": FIX.get(cid), "note": c.get("scan_note")}))
    found = []
    for mi in sc.get("model_issues") or []:
        if mi.get("this_car") != "yes":
            continue
        note = str(mi.get("this_car_note") or "")
        who = "seller says yes" if note.startswith("Seller") else ("report says yes" if note.startswith("Report") else None)
        if who:
            cid = issue_check(mi)
            rows.append((0, 1, {"id": None, "title": f"{area_of(mi, vin)} ({who})", "value": None,
                                "look": (f"{LABELS.get(cid, cid)}: {LIFT[cid]}" if cid else "Confirm this known weak spot on the lift"),
                                "fix": None}))
        else:
            found.append(area_of(mi, vin))
    if found:
        rows.append((0, 1, {"id": None, "title": "Known weak spots the data showed", "value": None,
                            "look": join_items("", found, PRINT_LINE - len("Look at: ")), "fix": None}))
    rows.sort(key=lambda r: (r[0], r[1]))  # stable: grade order within a rank
    return [r[2] for r in rows]


def lift_checks(sc):
    """Open weak spots and inspection checks pending or only assumed, by severity: high (dealbreakers first),
    then weak spots with no mapped check ("general"), then medium, then low. A weak spot takes its check's
    severity; when that check is itself on the list, the weak spot's area joins that check's line instead of
    repeating its text. Only fixed text and plain-name areas: problem/signs prose never prints."""
    C = S.check_map(sc)
    vin = car_vin(sc)
    pending = [c for c in sc.get("checks", [])
               if c.get("source") == "inspection" and c["id"] not in NOT_LIFT
               and (c["status"] == "pending" or S.is_assumed(c))]
    listed = {c["id"] for c in pending}
    joined, rows = {}, []  # rows: (severity rank, 0 dealbreaker / 1 check / 2 weak spot, item)
    for mi in sc.get("model_issues") or []:
        if mi.get("this_car") in WEAK_SPOT_DONE:
            continue
        cid = issue_check(mi)
        if cid in listed:
            joined.setdefault(cid, []).append(area_of(mi, vin))
            continue
        rank = S.SEV_RANK.get((C.get(cid) or {}).get("severity") or SEV.get(cid), 1) if cid else 0.5
        rows.append((rank, 2, {"id": None, "weak_spot": True, "text": weak_spot_line(mi, vin)}))
    for c in pending:
        text = LIFT.get(c["id"], label_of(c))
        if joined.get(c["id"]):
            text = join_items(f"{text} · weak spots: ", joined[c["id"]])
        rank = S.SEV_RANK.get(c.get("severity"), 3)
        rows.append((0 if c.get("dealbreaker") else rank, 0 if c.get("dealbreaker") else 1,
                     {"id": c["id"], "weak_spot": False, "text": text}))
    rows.sort(key=lambda r: (r[0], r[1]))
    return [r[2] for r in rows]


def also_lines(sc, unbacked, by_hand=(), kept=()):
    """Pending things outside the three sections, one line each, so nothing is dropped silently. Each line holds
    at most ITEM_CAP whole items and says '+N more' for the rest."""
    checks = sc.get("checks", [])
    lines = []
    obd = [c for c in checks if c.get("source") == "obd" and c["status"] == "pending"] + list(unbacked)
    if obd:
        lines.append(join_items("Not checked by OBD: ", [label_of(c) for c in obd]))
    if by_hand:
        lines.append(join_items("Not checked by OBD (set by hand): ", [label_of(c) for c in by_hand]))
    for day in dict.fromkeys(k for k, _ in kept):   # one line per earlier scan, its day first so it never clips
        lines.append(join_items(f"Re-check, passed only on the {day or 'earlier'} scan (the newest couldn't read "
                                "it): ", [label for k, label in kept if k == day]))
    vin = [area_of(mi, car_vin(sc)) for mi in sc.get("model_issues") or [] if mi.get("this_car") == "check_by_vin"]
    if vin:
        lines.append(join_items("Recall/TSB check by VIN: ", vin))
    buyer = [label_of(c) for c in checks if c.get("source") not in ("obd", "inspection") and c["status"] == "pending"]
    buyer += [label_of(c) for c in checks if c["id"] in NOT_LIFT and (c["status"] == "pending" or S.is_assumed(c))]
    if buyer:
        lines.append(join_items("Buyer checks, not for the lift: ", buyer))
    return lines


def capped(items, n):
    return items[:n], max(0, len(items) - n)


def handoff_data(sc, d=None, g=None):
    """Everything the page shows. `d` is the vehicle dir (evidence files are looked up there)."""
    g = g or S.compute_grade(sc)
    mask = vin_masker(sc)
    v = sc.get("vehicle") or {}
    vin = str(v.get("vin") or "")
    vin6 = vin[-6:] if len(vin) == 17 and re.fullmatch(r"[A-HJ-NPR-Z0-9]{6}", vin[-6:], re.I) else None
    name, spec = vehicle_lines(v)
    mileage = v.get("mileage")
    real = isinstance(mileage, (int, float)) and not isinstance(mileage, bool) and math.isfinite(mileage) and mileage >= 0
    sub = [x for x in (f"{int(round(mileage)):,} mi" if real else None,
                       f"VIN …{vin6.upper()}" if vin6 else None) if x]
    files = data_files(sc, d)
    c_all, unbacked, by_hand, kept = cleared(sc, files)
    warn = vin_warning(sc, bool(c_all), bool(c_all or unbacked), files)
    if warn:
        c_all = []
    f_all, l_all = red_flags(sc, g), lift_checks(sc)
    c, c_more = capped(c_all, CAPS["cleared"])
    f, f_more = capped(f_all, CAPS["flags"])
    lft, l_more = capped(l_all, CAPS["lift"])
    m = lambda s: clip(mask(s)) if s else s
    for it in c:
        it["text"], it["evidence"], it["note"] = m(it["text"]), m(it["evidence"]), m(it.get("note"))
    for it in f:
        for k in ("title", "value", "look", "fix", "note"):
            it[k] = m(it.get(k))
    for it in lft:
        it["text"] = m(it["text"])
    return {"name": m(name) or "Vehicle", "sub": " · ".join(sub), "spec": m(spec),
            "source": m(source_line(files)), "codes": m(codes_line(sc)), "vin_warning": warn,
            "cleared": c, "cleared_more": c_more, "cleared_total": len(c_all),
            "flags": f, "flags_more": f_more, "flags_total": len(f_all),
            "lift": lft, "lift_more": l_more, "lift_total": len(l_all),
            "also": [m(x) for x in also_lines(sc, unbacked, by_hand, [] if warn else kept)]}


def source_line(files):
    s, lg = files.get("scan"), files.get("log")
    day = lambda x: f" ({x[1]})" if x[1] else ""
    if s and lg:
        have = f"From an OBD-II scan{day(s)} and a drive log{day(lg)}."
    elif s:
        have = f"From an OBD-II scan{day(s)}; no drive log."
    elif lg:
        have = f"No OBD scan yet; from a drive log{day(lg)} only."
    else:
        have = "No OBD scan yet."
    return have + " OBD can't see leaks, rust or wear: that's what this inspection is for."


def handoff_text(h):
    lines = [h["name"] + (f" · {h['sub']}" if h["sub"] else "")]
    if h["spec"]:
        lines.append(h["spec"])
    lines.append(h["source"])
    if h["codes"]:
        lines.append(h["codes"])
    lines += ["", "CLEARED BY OBD (no need to re-check)"]
    if h["vin_warning"]:
        lines.append("- " + h["vin_warning"])
    else:
        lines += [f"- {c['text']} ({c['evidence']}" + (f"; {c['note']}" if c.get("note") else "") + ")"
                  for c in h["cleared"]] or ["- nothing yet"]
    if h["cleared_more"]:
        lines.append(f"+ {h['cleared_more']} more")
    lines += ["", "RED FLAGS TO CONFIRM"]
    for i, f in enumerate(h["flags"], 1):
        lines.append(clip(f"{i}. {f['title']}" + (f" ({f['value']})" if f["value"] else "")))
        lines.append("   " + clip(f"Look at: {f['look']}", LINE_MAX - 3))
        if f["fix"]:
            lines.append("   " + clip(f"Likely fix: {f['fix']}", LINE_MAX - 3))
        if f.get("note"):
            lines.append("   " + clip(f"Note: {f['note']}", LINE_MAX - 3))
    if not h["flags"]:
        lines.append("- none found")
    if h["flags_more"]:
        lines.append(f"+ {h['flags_more']} more")
    lines += ["", "CHECKS ONLY A LIFT CAN DO"]
    tag = lambda x: "Known weak spot. " if x["weak_spot"] and not x["text"].startswith(NO_NAME) else ""
    lines += [clip(f"- {tag(x)}{x['text']}") for x in h["lift"]] or ["- none left"]
    if h["lift_more"]:
        lines.append(f"+ {h['lift_more']} more")
    lines += [f"* {x}" for x in h["also"]]
    lead = lambda s: s[: len(s) - len(s.lstrip())]
    return "\n".join(lead(x) + clip(x, LINE_MAX - len(lead(x))) if x.strip() else "" for x in lines)


HANDOFF_CSS = S.SHEET_CSS + """
h2 { font-size: 15px; text-transform: uppercase; letter-spacing: .06em; color: var(--muted); margin: 0 0 6px; }
ul, ol { margin: 0; padding-left: 20px; display: grid; gap: 4px; }
.ev { color: var(--muted); font-size: 14px; }
.ok h2 { color: var(--good); } .flags h2 { color: var(--bad); } .lift h2 { color: var(--accent); }
.tag { font-size: 12px; font-weight: 700; text-transform: uppercase; letter-spacing: .05em; color: var(--warn); }
.stopline { color: var(--bad); font-weight: 700; }
.prt { display: none; }
@page { size: auto; margin: 12mm; }
@media print {
  :root, :root[data-theme="dark"] { --bg:#FFFFFF; --surface:#FFFFFF; --ink:#000000; --muted:#444444; --line:#BBBBBB;
    --accent:#1D5C8C; --good:#2C7A4B; --warn:#8A5500; --bad:#9E2A20; color-scheme: light; }
  body { font-size: 10pt; line-height: 1.25; background: #FFFFFF; }
  main { max-width: none; padding: 0; gap: 6px; }
  h1 { font-size: 15pt; } h2 { font-size: 10pt; margin-bottom: 3px; }
  .card { padding: 6px 10px; border-radius: 4px; break-inside: avoid; }
  ul, ol { gap: 1px; } .ev, .muted { font-size: 9.5pt; }
  .scr, .np { display: none !important; }
  .prt { display: inline; } p.prt { display: block; }
}
"""


def handoff_html(h, title):
    e = lambda x: html_escape(str(x))

    def t(s):
        """Screen text (≤ LINE_MAX), and a ≤ PRINT_LINE copy for paper when it's longer."""
        s = str(s)
        if len(s) <= PRINT_LINE:
            return e(s)
        return f'<span class="scr">{e(s)}</span><span class="prt">{e(clip(s, PRINT_LINE))}</span>'

    def more(k):
        """'+N more' for the screen cap, and a separate one for the (smaller) print cap."""
        total, shown, pcap = h[f"{k}_total"], len(h[k]), PRINT_CAPS[k]
        scr, prt = total - shown, total - min(shown, pcap)
        out = f'<p class="muted scr">+ {scr} more</p>' if scr else ""
        return out + (f'<p class="muted prt">+ {prt} more</p>' if prt else "")

    np = lambda k, i: ' class="np"' if i >= PRINT_CAPS[k] else ""
    out = ["<!doctype html>", '<html lang="en">', "<head>", '<meta charset="utf-8">',
           '<meta name="viewport" content="width=device-width, initial-scale=1">', f"<title>{e(title)}</title>",
           f"<style>{HANDOFF_CSS}</style>", "</head>", "<body>", "<main>"]
    head = f"<header><h1>{e(h['name'])}: pre-purchase inspection</h1>"
    head += "".join(f'<p class="muted">{t(x)}</p>' for x in (h["sub"], h["spec"]) if x)
    out.append(head + f'<p class="muted">{t(h["source"])}</p></header>')
    if h["codes"]:
        out.append(f"<p><b>{e(h['codes'])}</b></p>")  # never clipped on paper: it wraps
    if h["vin_warning"]:
        body = f'<p class="stopline">{e(h["vin_warning"])}</p>'
    else:
        items = "".join(f'<li{np("cleared", i)}>{t(c["text"])} <span class="ev">({e(c["evidence"])}'
                        + (f'; {e(c["note"])}' if c.get("note") else "") + ")</span></li>"
                        for i, c in enumerate(h["cleared"]))
        body = (f"<ul>{items}</ul>" + more("cleared")) if items else \
            '<p class="muted">Nothing passed on a saved scan or log yet.</p>'
    out.append('<section class="card ok"><h2>Cleared by OBD: no need to re-check</h2>' + body + "</section>")
    items = "".join(
        f"<li{np('flags', i)}><b>{t(f['title'])}</b>" + (f' <span class="ev">{e(f["value"])}</span>' if f["value"] else "")
        + f"<br>{t('Look at: ' + f['look'])}" + (f'<br><span class="ev">{t("Likely fix: " + f["fix"])}</span>' if f["fix"] else "")
        + (f'<br><span class="ev">{t("Note: " + f["note"])}</span>' if f.get("note") else "")
        + "</li>" for i, f in enumerate(h["flags"]))
    out.append('<section class="card flags"><h2>Red flags to confirm</h2>'
               + ((f"<ol>{items}</ol>" + more("flags")) if items else '<p class="muted">None found on the scan or drive.</p>')
               + "</section>")
    items = "".join(f"<li{np('lift', i)}>" + ('<span class="tag">Known weak spot</span> ' if x["weak_spot"] and not x["text"].startswith(NO_NAME) else "")
                    + f"{t(x['text'])}</li>" for i, x in enumerate(h["lift"]))
    also = "".join(f'<p class="muted">{t(x)}</p>' for x in h["also"])
    out.append('<section class="card lift"><h2>Checks only a lift can do</h2>'
               + ((f"<ul>{items}</ul>" + more("lift")) if items else '<p class="muted">None left.</p>')
               + also + "</section>")
    out += ["</main>", "</body>", "</html>"]
    return "\n".join(out) + "\n"
