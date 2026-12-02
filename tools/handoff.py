#!/usr/bin/env python3
"""Mechanic pre-purchase handoff: one printed page (or one phone screen) built from scorecard.json.

    ./diag run scorecard handoff <dir> [--out PATH]

Three sections, so the paid inspection spends its time on what OBD can't see:
  1. Cleared by OBD: a check counts only when it passed, its source is obd, it isn't an assumed pass, and the
     scan or drive log that decided it (drive.scan / drive.log) is recorded and exists on disk. Each line names
     that evidence ("No misfires: 0 / 0 / 0 / 0 (Mode 06, 12-01 scan)"). If the scan VIN doesn't match the car
     (vin_match fail, or still pending while OBD passes exist) the section holds one warning line instead.
  2. Red flags to confirm: each fail/warn check with fixed "look at" and "likely fix" text, model issues the
     seller or a report admitted (this_car "yes"), and the codes / check engine light on one line.
  3. Checks only a lift can do: open model weak spots, inspection checks still pending or only assumed. Below it,
     one line each for OBD checks with no data ("Not checked by OBD: …"), recall/TSB checks by VIN, and the
     buyer's paperwork, so nothing pending is dropped silently.

Personal data and prices: the page prints only fixed per-check text, the vehicle's year/make/model/trim/engine,
check values that look like readings (numbers, units, codes), and model-issue text written at intake (with $
amounts and phone-like digit runs removed). It never prints a check's free-text `detail`, notes, listing claims,
seller answers or repair items. Every line has the full VIN replaced, and is capped at LINE_MAX characters.
Each section is capped (CAPS) with "+N more" so it fits one page. Stdlib only.
"""
import re
from html import escape as html_escape
from pathlib import Path

import scorecard as S

CAPS = {"cleared": 8, "flags": 5, "lift": 8}
LINE_MAX = 160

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

# A check value is printed only when it reads like a measurement: numbers, units, codes and these words.
VALUE_WORDS = {"mi", "km", "warm", "ups", "complete", "incomplete", "error", "rpm", "mph", "peak", "fail", "pass",
               "permanent", "on", "off", "none", "min", "hours", "since", "clear"}
CODE_RE = re.compile(r"\b[PBCU][0-9A-F]{4}\b")
MONEY_RE = re.compile(r"(?:US)?\$\s?\d[\d,]*(?:\.\d+)?\s?[kK]?|\$")
PHONE_RE = re.compile(r"\+?\d(?:[\s().-]*\d){6,}")  # 7+ digits with spaces, dots, dashes or brackets between
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
VIN_RE = re.compile(r"[A-HJ-NPR-Z0-9]{17}", re.I)  # anywhere: IMG_<vin>.jpg, VIN<vin>, <vin>_door


def clip(s, n=LINE_MAX):
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def vin_masker(sc):
    """Replace the car's VIN (case-insensitive, no word boundaries) and any 17-character VIN-like run."""
    vin = str((sc.get("vehicle") or {}).get("vin") or "").strip()
    known = vin.split("*")[0] if "*" in vin else vin
    rx = re.compile(re.escape(known), re.I) if len(known) >= 8 else None

    def mask(t):
        if not t:
            return t
        t = rx.sub("[VIN]", t) if rx else t
        return VIN_RE.sub("[VIN]", t)
    return mask


def filt(t):
    """Intake-written text (model issues): drop $ amounts, phone-like digit runs and emails."""
    t = EMAIL_RE.sub("", str(t or ""))
    t = MONEY_RE.sub("", t)
    t = PHONE_RE.sub(lambda m: m.group(0) if len(re.sub(r"\D", "", m.group(0))) < 7 else "", t)
    return re.sub(r"\s+([,.;:)])", r"\1", re.sub(r"\(\s*\)", "", t)).strip()


def trusted_value(v):
    """The value only when every word in it is a unit, a status or a code; else None (free text)."""
    if v is None or "$" in str(v):
        return None
    s = str(v)
    for w in re.findall(r"[^\W\d_]+", CODE_RE.sub(" ", s)):
        if len(w) > 1 and w.lower() not in VALUE_WORDS:
            return None
    return s if len(re.sub(r"\D", "", s)) < 12 else None


def _mmdd(path):
    m = re.search(r"\d{4}-(\d{2})-(\d{2})", path or "")
    return f"{m.group(1)}-{m.group(2)}" if m else None


def data_files(sc, d):
    """{'scan': (relpath, mm-dd), 'log': ...} for the drive.scan / drive.log files that exist."""
    drive = sc.get("drive") or {}
    out = {}
    for k in ("scan", "log"):
        rel = drive.get(k)
        if not rel or d is None:
            continue
        p = Path(rel)
        p = p if p.is_absolute() else Path(d) / p
        if p.is_file():
            out[k] = (rel, _mmdd(rel))
    return out


def evidence(cid, files):
    """'Mode 06, 12-01 scan' / '12-01 drive log', or None when the deciding file isn't there."""
    if cid in FROM_SCAN and "scan" in files:
        day = files["scan"][1]
        where = f"{day} scan" if day else "scan"
        return where if FROM_SCAN[cid] == "scan" else f"{FROM_SCAN[cid]}, {where}"
    if cid in FROM_LOG and "log" in files:
        day = files["log"][1]
        return f"{day} drive log" if day else "drive log"
    return None


def title_of(c):
    return TITLES.get(c["id"]) or f"Problem: {c['label']}"


def cleared(sc, files):
    """(items, not_backed): OBD passes with evidence on disk, and OBD passes without it."""
    rows = [c for c in sc.get("checks", []) if c.get("status") == "pass" and c.get("source") == "obd"
            and not S.is_assumed(c) and c["id"] not in SKIP_CLEARED]
    rows.sort(key=lambda c: S.SEV_RANK.get(c.get("severity"), 3))
    out, unbacked = [], []
    for c in rows:
        ev = evidence(c["id"], files)
        if not ev:
            unbacked.append(c)
            continue
        label = re.sub(r"\s*\(Mode 06\)$", "", c["label"])
        val = trusted_value(c.get("value"))
        out.append({"id": c["id"], "text": label + (f": {val}" if val else ""), "evidence": ev})
    return out, unbacked


def vin_warning(sc, has_passes):
    st = (S.check_map(sc).get("vin_match") or {}).get("status")
    if st == "fail":
        return "Scan VIN doesn't match the car: re-check everything"
    if st == "pending" and has_passes:
        return "Scan VIN not yet matched to the car: re-check everything"
    return None


def codes_line(sc):
    C = S.check_map(sc)
    parts = []
    st = C.get("stored_codes")
    if st and st["status"] in ("fail", "warn"):
        found = list(dict.fromkeys(CODE_RE.findall(f"{st.get('detail') or ''} {st.get('value') or ''}")))
        if found:
            parts.append(("stored/pending " if st["status"] == "fail" else "pending ") + ", ".join(found))
    pm = C.get("permanent_codes")
    if pm and pm["status"] in ("fail", "warn"):
        found = list(dict.fromkeys(CODE_RE.findall(f"{pm.get('detail') or ''} {pm.get('value') or ''}")))
        parts.append(("permanent " + ", ".join(found)) if found else "permanent codes present")
    mil = C.get("mil_off")
    lamp = mil and mil["status"] == "fail"
    if not parts:
        return "Check engine light on" if lamp else None
    return ("Check engine light on. " if lamp else "") + "Codes: " + "; ".join(parts)


def red_flags(sc, g):
    """Check flags worst first (codes/MIL fold into the code line when other flags explain them), then model
    issues the seller or a report admitted, then one line for weak spots the data already showed."""
    C = S.check_map(sc)
    ids = list(g.get("red_flags") or [])
    real = [i for i in ids if i not in S.SYMPTOMS]
    ids = real or ids[:1]
    out = []
    for cid in ids:
        c = C.get(cid) or {"id": cid, "label": cid, "source": None}
        look = LOOK.get(cid) or LIFT.get(cid) or f"Confirm: {c['label'].lower()}"
        title = title_of(c)
        if c.get("source") != "obd":
            title = f"{title}: {STATUS_WORD.get(c.get('status'), 'open')}"
        out.append({"id": cid, "title": title, "value": trusted_value(c.get("value")) if c.get("source") == "obd" else None,
                    "look": look, "fix": FIX.get(cid)})
    found = []
    for mi in sc.get("model_issues") or []:
        if mi.get("this_car") != "yes" or not mi.get("area"):
            continue
        note = str(mi.get("this_car_note") or "")
        who = "seller says yes" if note.startswith("Seller") else ("report says yes" if note.startswith("Report") else None)
        if who:
            out.append({"id": None, "title": f"{filt(mi['area'])} ({who})", "value": None,
                        "look": filt(mi.get("signs") or mi.get("problem") or "known weak spot"), "fix": None})
        else:
            found.append(filt(mi["area"]))
    if found:
        out.append({"id": None, "title": "Known weak spots the data showed", "value": None,
                    "look": ", ".join(found), "fix": None})
    return out


def lift_checks(sc):
    out = []
    for mi in sc.get("model_issues") or []:
        if mi.get("this_car") not in WEAK_SPOT_DONE and mi.get("area"):
            sign = f" Look for: {filt(mi['signs'])}." if mi.get("signs") else ""
            text = f"{filt(mi['area'])}: {filt(mi.get('problem')) or 'known weak spot'}.{sign}"
            out.append({"id": None, "weak_spot": True, "text": text.replace("..", ".")})
    rows = [c for c in sc.get("checks", [])
            if c.get("source") == "inspection" and c["id"] not in NOT_LIFT
            and (c["status"] == "pending" or S.is_assumed(c))]
    rows.sort(key=lambda c: S.SEV_RANK.get(c.get("severity"), 3))
    for c in rows:
        out.append({"id": c["id"], "weak_spot": False, "text": LIFT.get(c["id"], c["label"])})
    return out


def also_lines(sc, unbacked):
    """Pending things outside the three sections, one line each, so nothing is dropped silently."""
    checks = sc.get("checks", [])
    lines = []
    obd = [c for c in checks if c.get("source") == "obd" and c["status"] == "pending"] + unbacked
    if obd:
        lines.append("Not checked by OBD: " + ", ".join(dict.fromkeys(c["label"] for c in obd)))
    vin = [filt(mi["area"]) for mi in sc.get("model_issues") or [] if mi.get("this_car") == "check_by_vin" and mi.get("area")]
    if vin:
        lines.append("Recall/TSB check by VIN: " + ", ".join(vin))
    buyer = [c["label"] for c in checks if c.get("source") in ("listing", "research") and c["status"] == "pending"]
    buyer += [c["label"] for c in checks if c["id"] in NOT_LIFT and (c["status"] == "pending" or S.is_assumed(c))]
    if buyer:
        lines.append("Buyer checks, not for the lift: " + ", ".join(buyer))
    return lines


def capped(items, n):
    return items[:n], max(0, len(items) - n)


def handoff_data(sc, d=None, g=None):
    """Everything the page shows. `d` is the vehicle dir (evidence files are looked up there)."""
    g = g or S.compute_grade(sc)
    mask = vin_masker(sc)
    v = sc.get("vehicle") or {}
    vin = str(v.get("vin") or "")
    vin6 = vin[-6:] if len(vin) >= 6 and "*" not in vin[-6:] else None
    name = " ".join(str(x) for x in (v.get("year"), v.get("make"), v.get("model"), v.get("trim")) if x)
    sub = [x for x in (f"{v['mileage']:,} mi" if isinstance(v.get("mileage"), int) else None,
                       f"VIN …{vin6}" if vin6 else None) if x]
    spec = [str(x) for x in (v.get("engine"), v.get("transmission"), v.get("drivetrain")) if x]
    files = data_files(sc, d)
    c_all, unbacked = cleared(sc, files)
    warn = vin_warning(sc, bool(c_all))
    if warn:
        c_all = []
    f_all, l_all = red_flags(sc, g), lift_checks(sc)
    c, c_more = capped(c_all, CAPS["cleared"])
    f, f_more = capped(f_all, CAPS["flags"])
    lft, l_more = capped(l_all, CAPS["lift"])
    m = lambda s: clip(mask(s)) if s else s
    for it in c:
        it["text"], it["evidence"] = m(it["text"]), m(it["evidence"])
    for it in f:
        for k in ("title", "value", "look", "fix"):
            it[k] = m(it[k])
    for it in lft:
        it["text"] = m(it["text"])
    return {"name": m(name), "sub": m(" · ".join(sub)), "spec": m(" · ".join(spec)),
            "source": m(source_line(files)), "codes": m(codes_line(sc)), "vin_warning": warn,
            "cleared": c, "cleared_more": c_more, "flags": f, "flags_more": f_more,
            "lift": lft, "lift_more": l_more, "also": [m(x) for x in also_lines(sc, unbacked)]}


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
        lines += [f"- {c['text']} ({c['evidence']})" for c in h["cleared"]] or ["- nothing yet"]
    if h["cleared_more"]:
        lines.append(f"+ {h['cleared_more']} more")
    lines += ["", "RED FLAGS TO CONFIRM"]
    for i, f in enumerate(h["flags"], 1):
        lines.append(clip(f"{i}. {f['title']}" + (f" ({f['value']})" if f["value"] else "")))
        lines.append("   " + clip(f"Look at: {f['look']}", LINE_MAX - 3))
        if f["fix"]:
            lines.append("   " + clip(f"Likely fix: {f['fix']}", LINE_MAX - 3))
    if not h["flags"]:
        lines.append("- none found")
    if h["flags_more"]:
        lines.append(f"+ {h['flags_more']} more")
    lines += ["", "CHECKS ONLY A LIFT CAN DO"]
    lines += [clip(f"- {'Known weak spot. ' if x['weak_spot'] else ''}{x['text']}") for x in h["lift"]] or ["- none left"]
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
@page { size: auto; margin: 12mm; }
@media print {
  :root, :root[data-theme="dark"] { --bg:#FFFFFF; --surface:#FFFFFF; --ink:#000000; --muted:#444444; --line:#BBBBBB;
    --accent:#1D5C8C; --good:#2C7A4B; --warn:#8A5500; --bad:#9E2A20; color-scheme: light; }
  body { font-size: 10pt; line-height: 1.25; background: #FFFFFF; }
  main { max-width: none; padding: 0; gap: 6px; }
  h1 { font-size: 15pt; } h2 { font-size: 10pt; margin-bottom: 3px; }
  .card { padding: 6px 10px; border-radius: 4px; break-inside: avoid; }
  ul, ol { gap: 1px; } .ev, .muted { font-size: 9.5pt; }
}
"""


def handoff_html(h, title):
    e = lambda x: html_escape(str(x))
    out = ["<!doctype html>", '<html lang="en">', "<head>", '<meta charset="utf-8">',
           '<meta name="viewport" content="width=device-width, initial-scale=1">', f"<title>{e(title)}</title>",
           f"<style>{HANDOFF_CSS}</style>", "</head>", "<body>", "<main>"]
    head = f"<header><h1>{e(h['name'])}: pre-purchase inspection</h1>"
    head += "".join(f'<p class="muted">{e(x)}</p>' for x in (h["sub"], h["spec"]) if x)
    out.append(head + f'<p class="muted">{e(h["source"])}</p></header>')
    if h["codes"]:
        out.append(f"<p><b>{e(h['codes'])}</b></p>")
    more = lambda n: f'<p class="muted">+ {n} more</p>' if n else ""
    if h["vin_warning"]:
        body = f'<p class="stopline">{e(h["vin_warning"])}</p>'
    else:
        items = "".join(f'<li>{e(c["text"])} <span class="ev">({e(c["evidence"])})</span></li>' for c in h["cleared"])
        body = f"<ul>{items}</ul>" if items else '<p class="muted">Nothing passed on a saved scan or log yet.</p>'
    out.append('<section class="card ok"><h2>Cleared by OBD: no need to re-check</h2>' + body
               + more(h["cleared_more"]) + "</section>")
    items = "".join(
        f"<li><b>{e(f['title'])}</b>" + (f' <span class="ev">{e(f["value"])}</span>' if f["value"] else "")
        + f"<br>Look at: {e(f['look'])}" + (f'<br><span class="ev">Likely fix: {e(f["fix"])}</span>' if f["fix"] else "")
        + "</li>" for f in h["flags"])
    out.append('<section class="card flags"><h2>Red flags to confirm</h2>'
               + (f"<ol>{items}</ol>" if items else '<p class="muted">None found on the scan or drive.</p>')
               + more(h["flags_more"]) + "</section>")
    items = "".join(f"<li>" + ('<span class="tag">Known weak spot</span> ' if x["weak_spot"] else "")
                    + f"{e(x['text'])}</li>" for x in h["lift"])
    also = "".join(f'<p class="muted">{e(x)}</p>' for x in h["also"])
    out.append('<section class="card lift"><h2>Checks only a lift can do</h2>'
               + (f"<ul>{items}</ul>" if items else '<p class="muted">None left.</p>')
               + more(h["lift_more"]) + also + "</section>")
    out += ["</main>", "</body>", "</html>"]
    return "\n".join(out) + "\n"
