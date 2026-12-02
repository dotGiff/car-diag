#!/usr/bin/env python3
"""Parts and fitment records with the no-premature-parts gate. Offline, stdlib only: no web calls here.

    ./diag <vehicle> parts gate --part "upper intake manifold gasket" [--confirmed TEXT ...]
                               [--supported-by TEXT --evidence FILE ...] [--trims-log LOG] [--json]
    ./diag <vehicle> parts template --part "..."           # skeleton lookup JSON to fill from the web
    ./diag <vehicle> parts check <lookup.json>             # validate a filled lookup (sources, labels, privacy)
    ./diag <vehicle> parts add <lookup.json> [gate args] [--research]   # gate + validate, then save to parts.json
    ./diag <vehicle> parts show [--json]                   # what's saved, prices labeled approximate
    (or ./diag run parts <cmd> <vehicle dir> ...)

The web lookups (OEM number, aftermarket, dealer-only, prices, stock near the owner) are done by Claude at
run time with WebSearch/WebFetch (the /parts skill). This tool only gates, validates and records them.

Gate (the no-premature-parts rule): a part is OPEN only when a diagnosis verdict supports it. The kind comes from
the part text (category(); tests/test_parts.py CATEGORY_TABLE is the contract). --category may make a part
stricter, never looser: a gated kind stated on `other` text must pass that kind's checks AND other's. `add`
always gates the lookup's own part (a different --part is refused).
  intake_leak  (intake/plenum gasket, intake manifold or tube, vacuum hose, booster port, PCV; not sensors or
               solenoids that sit on the intake): lean_check trims on a test B log says
               pattern vacuum_leak with confidence not low, AND at least one --confirmed physical check
               (a spray hit that survived the drift checks, a crack, a snapped bolt). Pattern + physical = two
               independent pieces of evidence, as /lean-vacuum requires.
  catalyst     (catalytic converter, pre-cat; an exhaust manifold, not its gasket/studs, only when profile.md
               says the converter is built into it, else other): lean_check says no lean running (lean false, pattern
               normal or rich, confidence not low); misfire.analyse() on the newest scan says
               misfires_ruled_out (so no recent clear, no permanent misfire code, misfire monitor complete),
               and per-cylinder Mode 06 misfire counts exist and all read 0 (misfire verdict "no_data", no
               per-cylinder counts, blocks a converter; a clear_check "warn" clear is a caution, not a block); and the catalyst Mode 06 test for that bank (0x21 bank 1,
               0x22 bank 2; the text must name the bank, or a side the profile's "Bank N = ..." line maps) FAILS
               (any of that MID's tests failing counts) in at least CAT_FAILS separate monitor runs at or after the test B log's start (date + time): a
               scan counts only on another day, after more warm-ups, or with a new value (Mode 06 keeps the last
               result, so a key-on and a hot scan of one session are one run).
  other        any other part: at least one --supported-by (the diagnosis skill's verdict in words, e.g.
               "cooling_check: thermostat stuck_open, confirmed at cruise") with an --evidence file that exists
               in the vehicle dir (the log, scan or report it came from), AND at least one --confirmed check.
`add` refuses a BLOCKED part unless --research, which saves it as research_only with the reasons.

Lookup record (one entry in <vehicle>/parts.json "lookups", schema PARTS_SCHEMA):
  part, category, date, vehicle {description, vin_last6}, status "offered" | "research_only",
  gate {open, category, reasons[], evidence[]},
  oem[]          {number, description, source_url, checked, [price_usd, price_label, fits, note]}
  aftermarket[]  {brand, number, description, source_url, checked, [price_usd, price_label, fits, note]}
  dealer_only    true | false | null (unknown), dealer_only_note
  availability[] {seller, in_stock true|false|null, source_url, checked, [price_usd, price_label, note]}
                 seller = chain or site name only. Never a store address, city or ZIP: the owner's location
                 is used in the search at run time and never saved.
  fitment_notes[], not_cited[] (pages that wouldn't open: named, never quoted)
Every OEM/aftermarket/availability entry needs an http(s) source_url and a checked date (YYYY-MM-DD). Every
price gets price_label "approximate" (added on save; any other label is refused).
"""
import argparse
import datetime as dt
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import clear_check  # noqa: E402
import lean_check  # noqa: E402
import misfire  # noqa: E402
from scan_data import load_scans, mode06_tests  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
PARTS_SCHEMA = 1
CAT_FAILS = 2              # catalyst must fail in this many scans after the mixture is proven right
PRICE_LABEL = "approximate"
CAT_MID = {1: 0x21, 2: 0x22}

# Category from the part text, checked in this order (tests/test_parts.py CATEGORY_TABLE is the contract):
#  1. NOT_GATED_RX: parts that only sound like a gated kind: Ford's "catalyst monitor sensor" (downstream O2), a
#     converter heat shield, cat-back exhaust, a torque converter, evap parts (/evap-leak's job) -> other
#  2. CONTROL_RX: sensors, solenoids, actuators, runner/tuning/EGR valves that sit on the intake -> other,
#     unless it's the part's seal (MAP sensor seal) and the leak pattern matches
#  3. CATALYST_RX: converter, pre-cat; MANIFOLD_RX: an exhaust manifold (not its gasket/studs) only when the
#     profile says the converter is built into it (converter_in_manifold), else -> other
#  4. INTAKE_LEAK_RX: the narrow list of parts a vacuum leak can name (PCV valve and check valves stay here)
NOT_GATED_RX = re.compile(
    r"catalyst monitor sensor|heat shield|\bcat[- ]?back\b|torque converter|\b(o2|oxygen|a/?f|air[- ]fuel)\s+sensor\b"
    r"|\bevap\b|canister|\bpurge\b|fuel (filler|cap)|gas cap", re.I)
CONTROL_RX = re.compile(
    r"\b(sensor|solenoid|actuator|switch|motor|module|camshaft|cam)\b|\begr\b|runner control|\bimrc\b|\bimtv?\b"
    r"|tuning valve|control valve|idle air", re.I)
SEAL_RX = re.compile(r"\b(seal|o-?rings?|grommet|gasket)\b", re.I)
CATALYST_RX = re.compile(
    r"catalyst|catalytic|converter|\bcat\b|\bpre-?cat|precat", re.I)
MANIFOLD_RX = re.compile(r"exhaust manifold(?!\s*(gasket|stud|bolt|nut))", re.I)
INTAKE_LEAK_RX = re.compile(
    r"\bintake\b.*\b(gasket|manifold|plenum|runner|boot|tube|hose|coupler|bolt)\b|\bplenum\b"
    r"|\bvacuum\s+(hose|line|cap|port|tee|leak|check valve|reservoir|canister|pump)\b|\bbooster\b|\bpcv\b"
    r"|positive crankcase ventilation|crankcase (breather|vent)|\bbreather (hose|tube|pipe)\b|\bvent hose\b"
    r"|oil separator|throttle body (gasket|coupler|boot|seal)|\bair (intake )?(boot|coupler|duct)\b"
    r"|injector (o-?rings?|seals?)|\bmap sensor\s+(seal|o-?ring|grommet)\b", re.I)
GATED = ("intake_leak", "catalyst")
CATEGORIES = GATED + ("other",)
LOCATION_KEYS = {"zip", "zipcode", "zip_code", "postal", "postal_code", "postcode", "city", "town", "address",
                 "street", "location", "lat", "latitude", "lon", "lng", "longitude", "coords", "store_address"}
ZIP_RE = re.compile(r"\b\d{5}(?:-\d{4})?\b")
FULL_VIN_RE = re.compile(r"\b(?=[A-HJ-NPR-Z0-9]*\d)(?=[A-HJ-NPR-Z0-9]*[A-HJ-NPR-Z])[A-HJ-NPR-Z0-9]{17}\b")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ENTRY_LISTS = ("oem", "aftermarket", "availability")


# ------------------------------------------------------------------------------------- helpers
def resolve_dir(p):
    for c in (Path(p).expanduser(), ROOT / p, ROOT / "vehicles" / p):
        if c.is_dir():
            return c.resolve()
    sys.exit(f"no vehicle dir: {p}")


def converter_in_manifold(d):
    """True when profile.md says the converter is built into the exhaust manifold: a line naming the converter
    and the manifold that isn't a table row or a status line (fail / don't buy / Mode 06), as cat_check reads it."""
    prof = Path(d) / "profile.md" if d is not None else None
    if not prof or not prof.exists():
        return False
    for line in prof.read_text(encoding="utf-8").splitlines():
        low = re.sub(r"[*_`]", "", line).lstrip("-• ").strip().lower()
        if low.startswith("|") or not re.search(r"converter|catalyst|\bcats?\b", low):
            continue
        if "manifold" in low and not re.search(r"fail|don't buy|mode 06", low):
            return True
    return False


def category(part, d=None):
    """The part's kind. `d` (vehicle dir) is needed only for an exhaust manifold: catalyst when its profile says
    the converter is built in, else other."""
    t = part or ""
    if NOT_GATED_RX.search(t):
        return "other"
    if CONTROL_RX.search(t) and not (SEAL_RX.search(t) and INTAKE_LEAK_RX.search(t)):
        return "other"
    if CATALYST_RX.search(t) or (MANIFOLD_RX.search(t) and converter_in_manifold(d)):
        return "catalyst"
    if INTAKE_LEAK_RX.search(t):
        return "intake_leak"
    return "other"


def pick_category(part, stated=None, d=None):
    """(category, problem, also_other). A stated category can only make a part stricter. Text that reads as a
    gated kind must keep it. Text that reads as `other` may be stated as intake_leak/catalyst, but then it must
    pass that kind's checks AND other's (verdict + evidence + confirmed): also_other is True."""
    implied = category(part, d)
    if not stated or stated == implied:
        return implied, None, False
    if stated not in CATEGORIES:
        return implied, f"unknown category {stated!r} (use {', '.join(CATEGORIES)})", False
    if implied in GATED:
        return implied, f"--category {stated} doesn't match the part text, which reads as {implied}", False
    return stated, None, True


SIDE_WORDS = ("front", "rear", "firewall", "radiator", "driver", "passenger", "left", "right")


def bank_layout(d):
    """{side word: bank} from profile.md lines like 'Bank 1 = rear bank (cylinders 1-3, firewall side)'. A word
    that describes both banks is dropped."""
    prof = Path(d) / "profile.md"
    if not prof.exists():
        return {}
    words = {}
    for m in re.finditer(r"Bank ([12])\s*=\s*([^.\n]*)", prof.read_text(encoding="utf-8"), re.I):
        for w in SIDE_WORDS:
            if re.search(rf"\b{w}\b", m.group(2), re.I):
                words.setdefault(w, set()).add(int(m.group(1)))
    return {w: next(iter(b)) for w, b in words.items() if len(b) == 1}


def bank_of(part, d=None):
    """Bank 1/2 from the text ('bank 2', 'B1'), else from a side word the profile's bank layout names; else None."""
    m = re.search(r"\b(?:bank\s*|b)([12])\b", part or "", re.I)
    if m:
        return int(m.group(1))
    if d is not None:
        layout = bank_layout(d)
        hits = {b for w, b in layout.items() if re.search(rf"\b{w}\b", part or "", re.I)}
        if len(hits) == 1:
            return hits.pop()
    return None


def identity(d):
    """(description, vin_last6) from profile.md's Identity section and the newest scan."""
    desc = None
    prof = d / "profile.md"
    if prof.exists():
        sec = prof.read_text(encoding="utf-8").split("## Identity", 1)
        if len(sec) == 2:
            m = re.search(r"^-\s*\*\*(.+?)\*\*", sec[1], re.M)
            desc = m.group(1).strip() if m else None
    vin6 = None
    try:
        scans = load_scans(d)
        vin6 = next((s.get("vin_last6") for s in reversed(scans) if s.get("vin_last6")), None)
    except Exception:  # noqa: BLE001 - no scans is fine here
        pass
    return desc, vin6


def trims_log(d, given):
    if given:
        p = Path(given).expanduser()
        if not p.exists() and (d / given).exists():
            p = d / given
        return p if p.exists() else None
    return lean_check.newest(d, ["2500"]) if (d / "logs").is_dir() else None


# ------------------------------------------------------------------------------------- gate
def log_start(path):
    """'YYYY-MM-DDTHH:MM' when a log started: the name's date, and its HHMM or else the first row's wall clock."""
    p = Path(path)
    m = re.match(r"(\d{4}-\d{2}-\d{2})(?:_(\d{2})(\d{2}))?_", p.name)
    if not m:
        return ""
    if m.group(2):
        return f"{m.group(1)}T{m.group(2)}:{m.group(3)}"
    try:
        with open(p, encoding="utf-8") as fh:
            head = fh.readline().strip().split(",")
            row = fh.readline().strip().split(",")
        w = row[head.index("wall")] if "wall" in head else ""
        t = lean_check.TIME_RE.search(w)
        if t:
            return f"{m.group(1)}T{int(t.group(1)):02d}:{t.group(2)}"
    except (OSError, IndexError, ValueError):
        pass
    return m.group(1)


def _mid_result(s, mid):
    """MID `mid`'s result in one scan, judged over every test of that MID (scan_data.mode06_tests, one test per
    row for non-split MIDs): any FAIL makes it a FAIL (that test is returned), else the first test; None when
    the MID is missing."""
    tests = [x for x in mode06_tests(s) if x.get("mid") == mid]
    return next((x for x in tests if x.get("status") == "FAIL"), tests[0] if tests else None)


def catalyst_fails(scans, mid, since=""):
    """Scans (at or after `since`) where catalyst MID `mid` FAILS, counting a result once: Mode 06 keeps the last
    result until the monitor re-runs, so a scan counts only on a different day, after more warm-ups, or with a
    changed value than the last counted one."""
    out, last = [], None
    for s in scans:
        if (s.get("taken_at") or "") < since:
            continue
        r = _mid_result(s, mid)
        if not r or r.get("status") != "FAIL":
            continue
        wu = (s.get("since_clear") or {}).get("warmups")
        cur = {"file": s["file"], "day": (s.get("taken_at") or "")[:10], "warmups": wu, "value": r.get("value"),
               "max": r.get("max")}
        if last is not None:
            reran = (cur["day"] != last["day"]
                     or (wu is not None and last["warmups"] is not None and wu > last["warmups"])
                     or cur["value"] != last["value"])
            if not reran:
                continue
        out.append(cur)
        last = cur
    return out


def _check_intake(tv, confirmed, reasons, ev):
    if tv is not None and not (tv["pattern"] == "vacuum_leak" and tv["confidence"] != "low"):
        reasons.append(f"test B says {tv['pattern']} (confidence {tv['confidence']}), not a vacuum leak")
    if not confirmed:
        reasons.append("no confirmed physical check: a spray hit that passed the drift checks, a crack "
                       "or a broken part (/lean-vacuum §4)")
    ev += [f"confirmed: {c}" for c in confirmed]


def _check_catalyst(d, part, tv, tlog, scans, reasons, ev, cautions):
    if tv is not None and not (tv["lean"] is False and tv["pattern"] in ("normal", "rich")
                               and tv["confidence"] != "low"):
        reasons.append(f"lean running not ruled out (test B: {tv['pattern']}, lean {json.dumps(tv['lean'])}): "
                       "fix that first, a lean engine kills converters")
    if not scans:
        reasons.append("no scans: run obd_tool scan")
        return
    last = scans[-1]
    # Misfires: /misfire's verdict decides (recent clears, permanent codes, monitor incomplete...), so the gate
    # and /misfire never disagree. On top, stricter: any count above 0 on any cylinder blocks too.
    m = misfire.analyse(last)
    if not m["misfires_ruled_out"]:
        reasons.append(f"misfires not ruled out ({last['file']}: misfire verdict {m['verdict']}; "
                       f"{m.get('ruled_out_basis') or m.get('summary') or ''}): /misfire first")
    else:
        ev.append(f"{last['file']}: misfire verdict {m['verdict']} ({m.get('ruled_out_basis') or ''}), "
                  f"confidence {m.get('confidence')}")
    cyls = misfire.cylinder_counts(last)
    # Converters only: misfire's "no_data" (monitor complete, no codes, but no per-cylinder counts) rules
    # misfires out for /misfire with low confidence. That isn't enough for the most expensive part: the counts
    # must exist.
    if m["verdict"] == "no_data" or not any(x.get("current") is not None or x.get("avg10") is not None
                                            for x in cyls.values()):
        reasons.append("no per-cylinder misfire counts on this car: can't rule out misfires from Mode 06. "
                       "Clear misfire codes and a smooth idle aren't proof; get a shop misfire check")
    busy = sorted(c for c, x in cyls.items() if (x["current"] or 0) > 0 or (x["avg10"] or 0) > 0)
    if busy:
        reasons.append(f"Mode 06 misfire counts above 0 on cylinder {', '.join(map(str, busy))}")
    cl = clear_check.verdict(last)
    if cl.get("verdict") == "recent" and cl.get("level") == "warn":
        cautions.append(f"codes cleared fairly recently ({clear_check._since(cl.get('miles'), cl.get('warmups'))}"
                        "): the misfire and catalyst monitors have had few runs; re-scan after more driving")
    b = bank_of(part, d)
    if b is None:
        reasons.append("say which bank (bank 1 = the cylinder 1 side; see the profile's Engine facts), e.g. "
                       "'bank 2 catalytic converter': each bank's converter has its own Mode 06 test")
        return
    mid = CAT_MID[b]
    since = log_start(tlog) if tlog else ""
    fails = catalyst_fails(scans, mid, since)
    tag = f"MID 0x{mid:02X} (bank {b} catalyst)"
    if fails:
        ev.append(f"{tag} FAIL: " + ", ".join(
            f"{f['file']} {f['value']:.3f} (max {f['max']:.3f})" if f["value"] is not None and f["max"] is not None
            else f["file"] for f in fails))
    if len(fails) < CAT_FAILS:
        reasons.append(f"{tag} fails in {len(fails)} separate run(s) since the test B log"
                       f"{' (' + since + ')' if since else ''}; need {CAT_FAILS} after the root causes are fixed "
                       "(a scan counts once per monitor run: another day, more warm-ups or a new value)")


def _check_other(d, supported_by, evidence, confirmed, reasons, ev):
    sup = [s for s in supported_by if s and s.strip()]
    files = []
    for e in evidence:
        p = Path(e).expanduser()
        p = (p if p.is_absolute() else d / e).resolve()
        if not p.is_relative_to(Path(d).resolve()):
            reasons.append(f"evidence file not in the vehicle dir: {e}")
        elif p.is_file():
            files.append(e)
        else:
            reasons.append(f"evidence file not found: {e}")
    if not sup:
        reasons.append("no diagnosis verdict (--supported-by): which skill or tool said the data points here?")
    if not files:
        reasons.append("no --evidence file (the log, scan or report the verdict came from)")
    if not confirmed:
        reasons.append("no confirmed physical check (--confirmed)")
    ev += [f"verdict: {s}" for s in sup] + [f"file: {f}" for f in files]
    ev += [f"confirmed: {c}" for c in confirmed if f"confirmed: {c}" not in ev]


def gate(d, part, confirmed=(), supported_by=(), evidence=(), trims=None, scans=None, stated=None):
    """{open, category, reasons[], evidence[]} for this part on this vehicle. `scans` overrides load_scans(d).
    `stated`: the caller's category (see pick_category)."""
    d = Path(d)
    cat, problem, also_other = pick_category(part, stated, d)
    reasons, ev, cautions = ([problem] if problem else []), [], []
    confirmed = [c for c in confirmed if c and c.strip()]
    tv = tlog = None
    if cat in GATED:
        tlog = trims_log(d, trims)
        if tlog is None:
            reasons.append("no test B log (warm idle → 2,500 → idle): run /lean-vacuum §3 first")
        else:
            tv = lean_check.analyse_trims(tlog)["verdict"]
            ev.append(f"lean_check trims {tlog.name}: {tv['pattern']} ({tv['scope'] or '-'}), "
                      f"confidence {tv['confidence']}")
    if cat == "intake_leak":
        _check_intake(tv, confirmed, reasons, ev)
    elif cat == "catalyst":
        _check_catalyst(d, part, tv, tlog, load_scans(d) if scans is None else scans, reasons, ev, cautions)
    if cat == "other" or also_other:
        _check_other(d, supported_by, evidence, confirmed, reasons, ev)
    reasons = list(dict.fromkeys(reasons))
    return {"open": not reasons, "category": cat, "part": part, "reasons": reasons, "evidence": ev,
            "cautions": cautions}


# ------------------------------------------------------------------------------------- record format
def _walk(o, path=""):
    if isinstance(o, dict):
        for k, v in o.items():
            yield f"{path}.{k}" if path else k, k, v
            yield from _walk(v, f"{path}.{k}" if path else k)
    elif isinstance(o, list):
        for i, v in enumerate(o):
            yield from _walk(v, f"{path}[{i}]")


def _strings(o, path=""):
    """(path, text) for every string anywhere in o, list items included."""
    if isinstance(o, str):
        yield path, o
    elif isinstance(o, dict):
        for k, v in o.items():
            yield from _strings(v, f"{path}.{k}" if path else k)
    elif isinstance(o, list):
        for i, v in enumerate(o):
            yield from _strings(v, f"{path}[{i}]")


def validate(lookup):
    """List of problems with a filled lookup (empty = fine). Doesn't touch the web."""
    errs = []
    if not isinstance(lookup, dict):
        return ["lookup must be a JSON object"]
    if not (lookup.get("part") or "").strip():
        errs.append("part: missing")
    for path, key, val in _walk(lookup):
        if key.lower() in LOCATION_KEYS:
            errs.append(f"{path}: location fields are never saved (use the location only in the search)")
    for path, val in _strings(lookup):
        if FULL_VIN_RE.search(val.upper()):
            errs.append(f"{path}: full VIN; save only vin_last6")
    for name in ENTRY_LISTS:
        entries = lookup.get(name) or []
        if not isinstance(entries, list):
            errs.append(f"{name}: must be a list")
            continue
        for i, e in enumerate(entries):
            at = f"{name}[{i}]"
            if not isinstance(e, dict):
                errs.append(f"{at}: must be an object")
                continue
            url = e.get("source_url") or ""
            if not re.match(r"^https?://\S+$", url):
                errs.append(f"{at}: source_url missing (every number, price and stock claim needs its page)")
            if not DATE_RE.match(str(e.get("checked") or "")):
                errs.append(f"{at}: checked date missing (YYYY-MM-DD, the day the page was opened)")
            if name in ("oem", "aftermarket") and not (e.get("number") or "").strip():
                errs.append(f"{at}: number missing")
            if name == "aftermarket" and not (e.get("brand") or "").strip():
                errs.append(f"{at}: brand missing")
            if name == "availability":
                if not (e.get("seller") or "").strip():
                    errs.append(f"{at}: seller missing")
                if ZIP_RE.search(str(e.get("seller") or "")):    # not `note`: part numbers have five digits
                    errs.append(f"{at}.seller: looks like a ZIP code; name the chain or site only")
            if "price_usd" in e and e["price_usd"] is not None:
                if not isinstance(e["price_usd"], (int, float)) or e["price_usd"] < 0:
                    errs.append(f"{at}.price_usd: must be a number")
                if e.get("price_label") not in (None, PRICE_LABEL):
                    errs.append(f"{at}.price_label: must be '{PRICE_LABEL}'")
    if lookup.get("dealer_only") not in (True, False, None):
        errs.append("dealer_only: true, false or null")
    return errs


def finalize(lookup, g, d, research=False, today=None):
    """The record as saved: labels added, gate attached, identity filled."""
    rec = json.loads(json.dumps(lookup))
    for name in ENTRY_LISTS:
        for e in rec.get(name) or []:
            if e.get("price_usd") is not None:
                e["price_label"] = PRICE_LABEL
    desc, vin6 = identity(d)
    veh = rec.setdefault("vehicle", {})
    veh.setdefault("description", desc)
    if vin6:
        veh.setdefault("vin_last6", vin6)
    rec["category"] = g["category"]
    rec["date"] = rec.get("date") or (today or dt.date.today().isoformat())
    rec["gate"] = g
    rec["status"] = "offered" if g["open"] else "research_only"
    if not g["open"] and not research:
        raise ValueError("gate is BLOCKED")
    rec.setdefault("dealer_only", None)
    return rec


def load_parts(d):
    p = d / "parts.json"
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
    return {"schema": PARTS_SCHEMA, "lookups": []}


def save_record(d, rec):
    data = load_parts(d)
    data["lookups"] = [x for x in data["lookups"]
                       if not (x.get("part", "").lower() == rec["part"].lower() and x.get("date") == rec["date"])]
    data["lookups"].append(rec)
    (d / "parts.json").write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    return d / "parts.json"


def template(d, part):
    desc, vin6 = identity(d)
    src = {"source_url": "https://...", "checked": dt.date.today().isoformat()}
    return {"part": part, "vehicle": {"description": desc, "vin_last6": vin6},
            "oem": [{"number": "", "description": "", "fits": "", "price_usd": None, **src}],
            "aftermarket": [{"brand": "", "number": "", "fits": "", "price_usd": None, **src}],
            "dealer_only": None, "dealer_only_note": "",
            "availability": [{"seller": "", "in_stock": None, "price_usd": None, "note": "", **src}],
            "fitment_notes": [], "not_cited": []}


# ------------------------------------------------------------------------------------- printing
def money(e):
    p = e.get("price_usd")
    return f" ~${p:,.2f} ({PRICE_LABEL})" if p is not None else ""


def print_gate(g):
    print(f"{'OPEN' if g['open'] else 'BLOCKED'}: {g['part']} ({g['category']})")
    for r in g["reasons"]:
        print(f"  - not yet: {r}")
    for c in g.get("cautions") or []:
        print(f"  ! caution: {c}")
    for e in g["evidence"]:
        print(f"  + {e}")
    if not g["open"]:
        print("  Don't offer this part yet. Research only (`add --research`), and say why.")


def print_record(r):
    tag = "" if r.get("status") == "offered" else "  [RESEARCH ONLY: gate blocked, not offered]"
    print(f"{r['part']} — {(r.get('vehicle') or {}).get('description') or '?'} ({r.get('date')}){tag}")
    for e in r.get("oem") or []:
        print(f"  OEM {e['number']} {e.get('description') or ''}{money(e)}".rstrip())
        print(f"      source: {e['source_url']} (checked {e['checked']})")
    for e in r.get("aftermarket") or []:
        print(f"  Aftermarket {e['brand']} {e['number']}{money(e)}")
        print(f"      source: {e['source_url']} (checked {e['checked']})")
    do = r.get("dealer_only")
    print(f"  Dealer-only: {'yes' if do else 'no' if do is False else 'unknown'}"
          f"{': ' + r['dealer_only_note'] if r.get('dealer_only_note') else ''}")
    for e in r.get("availability") or []:
        s = {True: "in stock", False: "not in stock", None: "stock unknown"}[e.get("in_stock")]
        print(f"  {e['seller']}: {s}{money(e)}{' - ' + e['note'] if e.get('note') else ''}")
        print(f"      source: {e['source_url']} (checked {e['checked']})")
    for n in r.get("fitment_notes") or []:
        print(f"  Fitment: {n}")
    if not (r.get("gate") or {}).get("open", True):
        for x in r["gate"]["reasons"]:
            print(f"  Blocked: {x}")


# ------------------------------------------------------------------------------------- CLI
def _gate_args(p):
    p.add_argument("--part", help="part description, e.g. 'bank 2 manifold catalytic converter'")
    p.add_argument("--confirmed", action="append", default=[], help="a physical check that confirmed it")
    p.add_argument("--supported-by", action="append", default=[], help="the diagnosis verdict in words")
    p.add_argument("--evidence", action="append", default=[], help="file the verdict came from (vehicle dir)")
    p.add_argument("--trims-log", help="test B log for lean_check (default: newest logs/*2500*.csv)")
    p.add_argument("--category", choices=CATEGORIES,
                   help="state the kind; may make a part stricter, never looser than its text implies")


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("gate")
    g.add_argument("dir", nargs="?", default=".")
    _gate_args(g)
    g.add_argument("--json", action="store_true")
    t = sub.add_parser("template")
    t.add_argument("dir", nargs="?", default=".")
    t.add_argument("--part", required=True)
    c = sub.add_parser("check")
    c.add_argument("args", nargs="+", help="[dir] lookup.json")
    a_ = sub.add_parser("add")
    a_.add_argument("args", nargs="+", help="[dir] lookup.json")
    _gate_args(a_)
    a_.add_argument("--research", action="store_true", help="save even when BLOCKED, as research_only")
    s = sub.add_parser("show")
    s.add_argument("dir", nargs="?", default=".")
    s.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)

    if a.cmd == "gate":
        if not a.part:
            sys.exit("gate needs --part")
        r = gate(resolve_dir(a.dir), a.part, a.confirmed, a.supported_by, a.evidence, a.trims_log,
                 stated=a.category)
        print(json.dumps(r, indent=1, ensure_ascii=False)) if a.json else print_gate(r)
        return 0 if r["open"] else 2
    if a.cmd == "template":
        print(json.dumps(template(resolve_dir(a.dir), a.part), indent=1, ensure_ascii=False))
        return 0
    if a.cmd == "show":
        data = load_parts(resolve_dir(a.dir))
        if a.json:
            print(json.dumps(data, indent=1, ensure_ascii=False))
        elif not data["lookups"]:
            print("no parts lookups saved yet")
        for r in data["lookups"]:
            print_record(r)
            print()
        return 0
    # check / add: [dir] lookup.json (one argument = run from the vehicle dir, as ./diag <vehicle> parts does)
    if len(a.args) > 2:
        sys.exit(f"{a.cmd}: too many arguments: {' '.join(a.args)} (want [vehicle dir] lookup.json)")
    d = resolve_dir(a.args[0]) if len(a.args) > 1 else Path.cwd()
    if a.cmd == "add" and not (d / "profile.md").is_file():
        sys.exit(f"add: {d} isn't a vehicle dir (no profile.md): run ./diag <vehicle> parts add <lookup.json>")
    f = Path(a.args[-1]).expanduser()
    lookup = json.loads(f.read_text(encoding="utf-8"))
    errs = validate(lookup)
    if errs:
        print("NOT SAVED: fix these first:" if a.cmd == "add" else "problems:")
        for e in errs:
            print(f"  - {e}")
        return 1
    if a.cmd == "check":
        print("ok: every entry has a source, a checked date, and no location")
        return 0
    part = lookup["part"]          # always gate the part that gets saved, never a different --part
    if a.part and a.part.strip().lower() != part.strip().lower():
        print(f"NOT SAVED: --part {a.part!r} isn't this lookup's part ({part!r}). Gate the part you save.")
        return 1
    stated = a.category or lookup.get("category")
    gr = gate(d, part, a.confirmed, a.supported_by, a.evidence, a.trims_log, stated=stated)
    try:
        rec = finalize(lookup, gr, d, research=a.research)
    except ValueError:
        print_gate(gr)
        print("NOT SAVED: blocked. Use --research to keep the lookup for later, labeled research only.")
        return 2
    out = save_record(d, rec)
    print_gate(gr)
    print(f"saved {rec['status']}: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
