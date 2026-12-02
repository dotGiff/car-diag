#!/usr/bin/env python3
"""Mechanic pre-purchase handoff: one printed page (or one phone screen) built from scorecard.json.

    ./diag run scorecard handoff <dir> [--out PATH]

Three sections, so the paid inspection spends its time on what OBD can't see:
  1. Cleared by OBD: checks that passed on a scan or drive log, each with its evidence
     ("No misfires: 0 / 0 / 0 / 0 (Mode 06, 12-01 scan)"). Never a pending, warn, fail or assumed check.
  2. Red flags to confirm: each fail/warn with what to look at on a lift and the likely fix.
  3. Checks only a lift can do: the model's known weak spots this car wasn't checked for, then the
     inspection checks still pending or only assumed ("Not inspected; owner said assume it passes").

No price, grade or offer numbers (the buyer may hand it over in front of the seller). VIN: last 6 only.
Personal data: built only from checks, repairs, model issues and the vehicle's year/make/model/engine;
every line is also scrubbed of phone numbers, emails, full VINs and any seller/owner name the
scorecard holds. Each section is capped (CAPS) with "+N more" so it fits one page. Stdlib only.
"""
import re
from html import escape as html_escape

import scorecard as S

CAPS = {"cleared": 8, "flags": 5, "lift": 8}

# Which check each saved file decides (scorecard.apply_scan / apply_log); anything else from OBD reads "OBD".
FROM_SCAN = {"codes_not_cleared": "scan", "readiness": "scan", "mil_off": "scan", "stored_codes": "scan",
             "permanent_codes": "scan", "misfires": "Mode 06", "cam_timing": "Mode 06",
             "catalyst_b1": "Mode 06", "catalyst_b2": "Mode 06", "evap": "Mode 06"}
FROM_LOG = {"idle_trims", "cruise_trims", "lambda_cruise", "under_load", "cooling", "charging"}
SKIP_CLEARED = {"vin_match", "calibration_stock"}  # paperwork, not a mechanic's job (and vin_match holds the VIN)

# Red flag → what to look at with the car in the air (or under the hood).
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
}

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
}
NOT_LIFT = {"cold_start", "electrics_ac"}  # the buyer checks these at the car, not the mechanic
WEAK_SPOT_OPEN = {None, "", "not_checked", "unknown"}  # this_car values that still need a look

PHONE_RE = re.compile(r"(?<!\w)(?:\+?1[\s.-]?)?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}(?!\w)")
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
VIN_RE = re.compile(r"\b[A-HJ-NPR-Z0-9]{11}([A-HJ-NPR-Z0-9*]{6})\b", re.I)
PERSON_KEYS = re.compile(r"seller|owner|name|contact|phone|email|address|location|city", re.I)


def _strings(x):
    if isinstance(x, str):
        yield x
    elif isinstance(x, dict):
        for v in x.values():
            yield from _strings(v)
    elif isinstance(x, list):
        for v in x:
            yield from _strings(v)


def personal_strings(sc):
    """Values of person-like keys anywhere in listing/seller/owner blocks and vehicle.location (to scrub)."""
    out = set()

    def walk(x):
        if isinstance(x, dict):
            for k, v in x.items():
                if PERSON_KEYS.search(k) and k not in ("seller_type", "title_status"):
                    out.update(s.strip() for s in _strings(v) if len(s.strip()) >= 3)
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)
    for key in ("listing", "seller", "owner", "contact"):
        walk(sc.get(key))
    loc = (sc.get("vehicle") or {}).get("location")
    if isinstance(loc, str) and len(loc.strip()) >= 3:
        out.add(loc.strip())
    out -= {"unknown", "none", "owner", "private", "dealer"}
    return sorted(out, key=len, reverse=True)


def scrubber(sc):
    names = personal_strings(sc)
    whole = [re.compile(r"\b" + re.escape(n) + r"\b", re.I) for n in names]
    parts = [re.compile(r"\b" + re.escape(w) + r"\b", re.I)
             for n in names for w in re.split(r"[\s,]+", n) if len(w) >= 3 and w[0].isupper()]

    def clean(text):
        if not text:
            return text
        t = EMAIL_RE.sub("[removed]", str(text))
        t = PHONE_RE.sub("[removed]", t)
        t = VIN_RE.sub(lambda m: "…" + m.group(1) if "*" not in m.group(1) else "[VIN]", t)
        for rx in whole + parts:
            t = rx.sub("[removed]", t)
        return t
    return clean


def _mmdd(path):
    m = re.search(r"\d{4}-(\d{2})-(\d{2})", path or "")
    return f"{m.group(1)}-{m.group(2)}" if m else None


def evidence(c, drive):
    """'Mode 06, 12-01 scan' / '12-01 drive log' / 'OBD' for a check that came from a scan or log."""
    cid = c["id"]
    if cid in FROM_SCAN:
        day = _mmdd(drive.get("scan"))
        kind = FROM_SCAN[cid]
        where = f"{day} scan" if day else "scan"
        return where if kind == "scan" else f"{kind}, {where}"
    if cid in FROM_LOG:
        day = _mmdd(drive.get("log"))
        return f"{day} drive log" if day else "drive log"
    return "OBD"


def is_from_data(c):
    """Passed on data: an OBD-source check (scan, log, or a hand-set OBD reading), never an assumed pass."""
    return (c.get("status") == "pass" and c.get("source") == "obd" and not S.is_assumed(c)
            and c["id"] not in SKIP_CLEARED)


def cleared(sc):
    drive = sc.get("drive") or {}
    rows = [c for c in sc.get("checks", []) if is_from_data(c)]
    rows.sort(key=lambda c: S.SEV_RANK.get(c.get("severity"), 3))
    out = []
    for c in rows:
        label = re.sub(r"\s*\(Mode 06\)$", "", c["label"])
        out.append({"id": c["id"], "text": label + (f": {c['value']}" if c.get("value") else ""),
                    "evidence": evidence(c, drive)})
    return out


def codes_line(sc):
    C = S.check_map(sc)
    code = re.compile(r"\b[PBCU][0-9A-F]{4}\b")
    parts = []
    st = C.get("stored_codes")
    if st and st["status"] in ("fail", "warn"):
        found = list(dict.fromkeys(code.findall((st.get("detail") or "") + " " + (st.get("value") or ""))))
        if found:
            parts.append(("stored/pending " if st["status"] == "fail" else "pending ") + ", ".join(found))
    pm = C.get("permanent_codes")
    if pm and pm["status"] == "fail":
        found = list(dict.fromkeys(code.findall(pm.get("detail") or "")))
        if found:
            parts.append("permanent " + ", ".join(found))
    return "Codes: " + "; ".join(parts) if parts else None


def red_flags(sc, g):
    """Each fail/warn once, worst first, with what to look at. Codes/MIL fold into the code line when other
    flags explain them (the same rule as the offer sheet)."""
    C = S.check_map(sc)
    repairs = sc.get("repairs") or []
    ids = list(g.get("red_flags") or [])
    real = [i for i in ids if i not in S.SYMPTOMS]
    if real:
        ids = real
    elif ids:  # only codes/MIL: one flag for all of them
        ids = [ids[0]]
    out = []
    for cid in ids:
        c = C.get(cid) or {"id": cid, "label": cid}
        fix = [r.get("item") for r in repairs if cid in (r.get("check_ids") or []) and r.get("item")]
        look = LOOK.get(cid) or (f"Confirm: {c['detail']}" if c.get("detail") else f"Confirm: {c['label']}")
        out.append({"id": cid, "title": S.FLAG_TITLES.get(cid, c["label"]), "value": c.get("value"),
                    "status": c.get("status"), "look": look, "fix": "; ".join(fix) or None})
    return out


def lift_checks(sc):
    out = []
    for mi in sc.get("model_issues") or []:
        if mi.get("this_car") in WEAK_SPOT_OPEN and mi.get("area"):
            sign = f" Look for: {mi['signs']}." if mi.get("signs") else ""
            out.append({"id": None, "weak_spot": True,
                        "text": f"{mi['area']}: {mi.get('problem') or 'known weak spot'}.{sign}".replace("..", ".")})
    rows = [c for c in sc.get("checks", [])
            if c.get("source") == "inspection" and c["id"] not in NOT_LIFT
            and (c["status"] == "pending" or S.is_assumed(c))]
    rows.sort(key=lambda c: S.SEV_RANK.get(c.get("severity"), 3))
    for c in rows:
        out.append({"id": c["id"], "weak_spot": False, "text": LIFT.get(c["id"], c["label"])})
    return out


def capped(items, n):
    return items[:n], max(0, len(items) - n)


def handoff_data(sc, g=None):
    g = g or S.compute_grade(sc)
    clean = scrubber(sc)
    v = sc.get("vehicle") or {}
    vin = str(v.get("vin") or "")
    vin6 = vin[-6:] if len(vin) >= 6 and "*" not in vin[-6:] else None
    name = " ".join(str(x) for x in (v.get("year"), v.get("make"), v.get("model"), v.get("trim")) if x)
    drive = sc.get("drive") or {}
    sub = [x for x in (f"{v['mileage']:,} mi" if isinstance(v.get("mileage"), int) else None,
                       f"VIN …{vin6}" if vin6 else None) if x]
    spec = [x for x in (v.get("engine"), v.get("transmission"), v.get("drivetrain")) if x]
    days = sorted({d for d in (_mmdd(drive.get("scan")), _mmdd(drive.get("log"))) if d})
    c_all, f_all, l_all = cleared(sc), red_flags(sc, g), lift_checks(sc)
    c, c_more = capped(c_all, CAPS["cleared"])
    f, f_more = capped(f_all, CAPS["flags"])
    lft, l_more = capped(l_all, CAPS["lift"])
    for it in c:
        it["text"], it["evidence"] = clean(it["text"]), clean(it["evidence"])
    for it in f:
        for k in ("title", "value", "look", "fix"):
            it[k] = clean(it[k])
    for it in lft:
        it["text"] = clean(it["text"])
    return {"name": clean(name), "sub": clean(" · ".join(sub)), "spec": clean(" · ".join(spec)),
            "data_days": days, "codes": clean(codes_line(sc)),
            "cleared": c, "cleared_more": c_more, "flags": f, "flags_more": f_more,
            "lift": lft, "lift_more": l_more}


def _source_line(h):
    return ("From an OBD-II scan and drive log" + (f" ({', '.join(h['data_days'])})" if h["data_days"] else "")
            + ". OBD can't see leaks, rust or wear: that's what this inspection is for.")


def handoff_text(h):
    lines = [h["name"] + (f" · {h['sub']}" if h["sub"] else "")]
    if h["spec"]:
        lines.append(h["spec"])
    lines.append(_source_line(h))
    if h["codes"]:
        lines.append(h["codes"])
    lines += ["", "CLEARED BY OBD (no need to re-check)"]
    lines += [f"- {c['text']} ({c['evidence']})" for c in h["cleared"]] or ["- nothing yet"]
    if h["cleared_more"]:
        lines.append(f"+ {h['cleared_more']} more")
    lines += ["", "RED FLAGS TO CONFIRM"]
    for i, f in enumerate(h["flags"], 1):
        lines.append(f"{i}. {f['title']}" + (f" ({f['value']})" if f["value"] else "") + f". Look at: {f['look']}"
                     + (f". Likely fix: {f['fix']}" if f["fix"] else ""))
    if not h["flags"]:
        lines.append("- none found")
    if h["flags_more"]:
        lines.append(f"+ {h['flags_more']} more")
    lines += ["", "CHECKS ONLY A LIFT CAN DO"]
    lines += [f"- {'Known weak spot. ' if x['weak_spot'] else ''}{x['text']}" for x in h["lift"]] or ["- none left"]
    if h["lift_more"]:
        lines.append(f"+ {h['lift_more']} more")
    return "\n".join(lines)


HANDOFF_CSS = S.SHEET_CSS + """
h2 { font-size: 15px; text-transform: uppercase; letter-spacing: .06em; color: var(--muted); margin: 0 0 6px; }
ul, ol { margin: 0; padding-left: 20px; display: grid; gap: 4px; }
.ev { color: var(--muted); font-size: 14px; }
.ok h2 { color: var(--good); } .flags h2 { color: var(--bad); } .lift h2 { color: var(--accent); }
.tag { font-size: 12px; font-weight: 700; text-transform: uppercase; letter-spacing: .05em; color: var(--warn); }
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
    out.append(head + f'<p class="muted">{e(_source_line(h))}</p></header>')
    if h["codes"]:
        out.append(f"<p><b>{e(h['codes'])}</b></p>")
    more = lambda n: f'<p class="muted">+ {n} more</p>' if n else ""
    items = "".join(f'<li>{e(c["text"])} <span class="ev">({e(c["evidence"])})</span></li>' for c in h["cleared"])
    out.append('<section class="card ok"><h2>Cleared by OBD: no need to re-check</h2>'
               + (f"<ul>{items}</ul>" if items else '<p class="muted">Nothing passed on a scan or log yet.</p>')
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
    out.append('<section class="card lift"><h2>Checks only a lift can do</h2>'
               + (f"<ul>{items}</ul>" if items else '<p class="muted">None left.</p>')
               + more(h["lift_more"]) + "</section>")
    out += ["</main>", "</body>", "</html>"]
    return "\n".join(out) + "\n"
