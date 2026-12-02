#!/usr/bin/env python3
"""Catalytic converter verdict per bank, and the gate before any converter. Read-only: never talks to the
adapter, never speaks.

    ./diag run cat_check <dir> [cruise.csv] [--test-b LOG] [--json]
    ./diag <vehicle> cat_check [cruise.csv] [--test-b LOG] [--json]

<dir> is a vehicle dir (vehicles/<slug>, a name under vehicles/, examples/2012-ford-fusion). It reads only
saved files, so it's safe while a logger runs. Five parts:

1. Codes and readiness (newest scan, scan_data.load_scan): P0420-P0424 = bank 1, P0430-P0434 = bank 2;
   catalyst and O2 sensor monitors.
2. Mode 06 now: the newest scan's catalyst tests (MID 0x21-0x24 = bank 1-4), judged with
   scan_data.mode06_tests (never raw rows). Lower is better; FAIL = over the limit.
   Trend: `trend --json` (run as a separate process: its JSON is the contract, not its internals), the
   mode06:0x21..0x24 measures: every reading with its date, headroom to the limit, % of the limit used,
   and trend's verdict (worse / steady / better ...).
3. O2 switching at steady cruise, per bank, from an obd_log CSV (default: the newest log in logs/ with
   downstream O2 and at least MIN_CRUISE_S of steady cruise). Slow PIDs are forward-filled first
   (scorecard.load_log), then rows are windowed:
     steady cruise = 45-75 mph (scorecard.is_cruise), coolant >= 70 C when logged, closed loop when
     fuel_sys (PID 03) is logged, no fuel cut (wideband lambda > 1.3) and no enrichment (cmd_lambda < 0.98).
     Runs of such rows with no gap over 5 s form segments; segments shorter than MIN_SEG_S are dropped.
   Crossings are counted inside each segment, with a dead band so sensor noise isn't a switch:
     narrowband (o2_bNs1_V upstream, o2_bNs2_V downstream): 0.45 V +/- 0.05 V (below 0.40 -> above 0.50)
     wideband upstream (bNs1_lambda): lambda 1.00 +/- 0.01 (the swing a narrowband sensor would switch on)
   ratio = downstream crossings / upstream crossings (needs >= 10 upstream). A converter that stores oxygen
   smooths the swings out, so its downstream sensor sits steady at 0.6-0.8 V:
     ratio < RATIO_WEAK (0.40)   "ok"          storing oxygen
     0.40 .. RATIO_FAIL (0.75)   "weak"
     >= 0.75                     "not_storing" downstream switches about as often as upstream
   No upstream column (a narrowband car logged before obd_log read PIDs 14/18): verdict "no_upstream",
   only the banks are compared. Banks compared: one bank's downstream switching >= 2x the other's (and
   >= 5 per minute) is named. Downstream stuck under 0.1 V for most of the cruise = "stuck_low" (sensor or
   an exhaust leak ahead of it), not a converter verdict.
4. The gate (CLAUDE.md: no converter until misfires and lean running are fixed). It runs the real checks
   as separate processes and reads their JSON:
     misfire   `misfire check <dir> --json`: clear only when misfires_ruled_out is true. A clear_check
               "warn" (codes cleared fairly recently) leaves it clear but with a caution (misfire reference).
     lean      `lean_check trims <dir> [--test-b LOG] --json` (newest *2500* log): clear only when
               verdict.lean is false, pattern "normal" and confidence not "low" (lean-vacuum's rule).
               Stricter than that rule on one point: pattern "rich" blocks too (a rich mixture overheats
               and fouls a converter, new or old) and goes to /check-engine's rich branch. No test B log
               = not tested = blocked.
   Fix first: misfires before lean (a misfire dumps raw fuel into the converter), except a spread misfire,
   which is the lean path itself. Routes: /misfire, /lean-vacuum, /check-engine (rich).
5. Converter (only when the gate is clear and a bank is failing): where it is, from profile.md (the
   "Bank N = ..." line for the bank's position, the line that mentions the converter/catalyst for the
   location), and whether the part is typically dealer-only (a profile line that says so wins; otherwise a
   rule by location: built into the manifold -> OEM usually dealer-only, aftermarket direct-fit often
   exists). Part lookups go through /parts.

Bank verdict: "failing" (Mode 06 FAIL now, or the O2 ratio says not storing), "weak" (Mode 06 at >= 80% of
its limit, an O2 ratio in the weak band, or a catalyst code with no other evidence), "ok" (Mode 06 PASS
below that and no worse O2 evidence), "unknown".

--json (schema 1; add fields freely, bump SCHEMA on any change a reader must know about):
  {"schema": 1, "tool": "cat_check", "vehicle", "scan", "taken_at",
   "codes": {"stored", "pending", "permanent"} (catalyst codes only), "readiness": {"catalyst", "o2"},
   "mode06": [{"bank", "mid", "value", "limit", "status", "used_pct"}],
   "trend": [{"bank", "id", "points": [{"date", "value", "status", "source"}], "latest", "limit",
              "headroom", "used_pct", "verdict", "flag"}],
   "o2": {"log", "cruise_s", "segments", "banks": [{"bank", "upstream": {"col", "kind", "crossings",
          "per_min"} | null, "downstream": {"col", "crossings", "per_min", "median_V", "low_share"} | null,
          "ratio", "verdict"}], "compare", "note"} | null,
   "banks": [{"bank", "position", "verdict", "evidence": [str]}],
   "gate": {"clear": bool, "fix_first": "/misfire" | "/lean-vacuum" | "/check-engine" | null, "order": [...],
            "misfire": {"status": "clear" | "caution" | "blocked", "verdict", "summary", "route", ...},
            "lean": {"status": "clear" | "blocked", "pattern", "confidence", "log", "summary", "route"}},
   "converter": {"recommend": bool, "banks": [int], "text", "location", "location_kind",
                 "profile_lines": [str], "dealer"},
   "summary", "next", "after"}
Stdlib only.
"""
import argparse
import json
import re
import statistics
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from scan_data import load_scan, mode06_tests, scan_files  # noqa: E402
from scorecard import is_cruise, load_log  # noqa: E402

SCHEMA = 1
TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent

CAT_MIDS = {0x21: 1, 0x22: 2, 0x23: 3, 0x24: 4}
NB_MID, NB_BAND = 0.45, 0.05      # narrowband switch point and dead band (V)
WB_MID, WB_BAND = 1.00, 0.01      # wideband lambda switch point and dead band
RATIO_WEAK, RATIO_FAIL = 0.40, 0.75
MIN_UP = 10                       # upstream crossings needed before a ratio means anything
MIN_SEG_S = 20.0                  # s: a steady-cruise segment shorter than this is dropped
MIN_CRUISE_S = 120.0              # s of steady cruise needed for an O2 verdict
GAP_S = 5.0                       # s between rows that splits a segment
WARM_C = 70                       # C coolant for the cruise window
FUEL_CUT_LAMBDA = 1.3
ENRICH_CMD = 0.98
LOW_V, LOW_SHARE = 0.10, 0.6      # downstream under 0.1 V for 60%+ of the cruise = stuck low
BANK_X = 2.0                      # one bank's downstream switching this many times the other's is named
BANK_MIN_RATE = 5.0               # ... and at least this many switches per minute
NEAR_LIMIT = 0.80                 # Mode 06 at this share of its limit = weak


# ----------------------------------------------------------------------------- helpers
def resolve_dir(arg):
    for c in (Path(arg).expanduser(), ROOT / "vehicles" / arg, ROOT / arg):
        if c.is_dir():
            return c.resolve()
    sys.exit(f"no vehicle dir: {arg}")


def cat_bank(code):
    """P0420-P0424 -> 1, P0430-P0434 -> 2; else None."""
    m = re.fullmatch(r"P04([23])([0-4])", code or "")
    return (1 if m.group(1) == "2" else 2) if m else None


def run_json(args):
    """Run another tool as its own process and read its --json. (None, error text) on failure."""
    p = subprocess.run([sys.executable, *map(str, args)], capture_output=True, text=True, encoding="utf-8")
    if p.returncode != 0:
        return None, (p.stderr or p.stdout).strip().splitlines()[-1:] or ["failed"]
    try:
        return json.loads(p.stdout), None
    except json.JSONDecodeError as e:
        return None, [f"bad JSON: {e}"]


def fmt_ratio(x):
    return f"{x:.3f}" if x is not None else "?"


# ----------------------------------------------------------------------------- profile
def profile_text(d):
    p = d / "profile.md"
    return p.read_text(encoding="utf-8") if p.exists() else ""


def plain(s):
    return re.sub(r"[*_`]", "", s).strip()


def bank_positions(text):
    """{bank: 'front bank (cylinders 4–6, radiator side)'} from 'Bank N = ...' lines."""
    out = {}
    for m in re.finditer(r"Bank\s*(\d)\s*=\s*([^.;\n]+)", plain(text)):
        out.setdefault(int(m.group(1)), m.group(2).strip())
    return out


def converter_lines(text):
    """Profile lines that say where the converter is (not status or history lines)."""
    out = []
    for line in text.splitlines():
        s = plain(line).lstrip("-• ").strip()
        low = s.lower()
        if not re.search(r"converter|catalyst|\bcats?\b", low) or s.startswith("|"):
            continue
        if re.search(r"manifold|underbody|under the car|downpipe|close[- ]coupled|front pipe|y-pipe|located|"
                     r"behind|ahead of|dealer|aftermarket", low) and not re.search(r"fail|don't buy|mode 06", low):
            out.append(s)
    return out


def location_kind(lines):
    low = " ".join(lines).lower()
    if "manifold" in low:
        return "manifold"
    if re.search(r"underbody|under the car|downpipe|front pipe|y-pipe", low):
        return "underbody"
    return None


def dealer_note(lines, text, kind):
    own = [s for s in lines if re.search(r"dealer|aftermarket", s, re.I)]
    if own:
        return own[0]
    carb = next((part.strip() for l in text.splitlines() if "CARB" in l
                 for part in plain(l).lstrip("-• ").split(";") if "CARB" in part), None)
    carb_txt = f" Profile: {carb[0].lower() + carb[1:]}" if carb else " CARB states (California and others) need a CARB-approved one."
    if kind == "manifold":
        return ("The converter is part of the exhaust manifold, so the part is the whole manifold. OEM: usually "
                "dealer-only and pricey. Aftermarket direct-fit (EPA) ones exist for many engines." + carb_txt)
    if kind == "underbody":
        return ("Underbody converter: aftermarket direct-fit ones are common at parts stores; OEM is usually "
                "dealer-only." + carb_txt)
    return "Not in the profile yet: look up where this engine's converters sit and whether OEM is dealer-only."


# ----------------------------------------------------------------------------- O2 switching
def crossings(vals, mid, band):
    """Switches through mid with a dead band: a value has to go from below mid-band to above mid+band."""
    n, state = 0, None
    for v in vals:
        if v is None:
            continue
        s = 1 if v > mid + band else (-1 if v < mid - band else None)
        if s is None:
            continue
        if state is not None and s != state:
            n += 1
        state = s
    return n


def steady(r, cols):
    if not is_cruise(r):
        return False
    if "coolant_C" in cols and r.get("coolant_C") is not None and r["coolant_C"] < WARM_C:
        return False
    if "fuel_sys" in cols and r.get("fuel_sys") is not None and int(r["fuel_sys"]) != 2:
        return False
    if any((r.get(f"b{b}s1_lambda") or 0) > FUEL_CUT_LAMBDA for b in (1, 2)):
        return False
    if r.get("cmd_lambda") is not None and r["cmd_lambda"] < ENRICH_CMD:
        return False
    return True


def segments(rows, cols):
    segs, cur, prev_t = [], [], None
    for r in rows:
        t = r.get("t_s")
        ok = steady(r, cols) and t is not None
        if ok and cur and prev_t is not None and t - prev_t > GAP_S:
            segs.append(cur)
            cur = []
        if ok:
            cur.append(r)
            prev_t = t
        elif cur:
            segs.append(cur)
            cur = []
    if cur:
        segs.append(cur)
    return [s for s in segs if s[-1]["t_s"] - s[0]["t_s"] >= MIN_SEG_S]


def o2_switching(path):
    cols, rows = load_log(path)
    have = lambda c: c in cols and any(r.get(c) is not None for r in rows)
    segs = segments(rows, cols)
    secs = sum(s[-1]["t_s"] - s[0]["t_s"] for s in segs)
    mins = secs / 60 if secs else 0
    res = {"log": Path(path).name, "cruise_s": round(secs, 1), "segments": len(segs), "banks": [],
           "compare": None, "note": None}
    if secs < MIN_CRUISE_S:
        res["note"] = (f"only {secs / 60:.1f} min of steady cruise (45–75 mph, warm, closed loop); "
                       f"need {MIN_CRUISE_S / 60:.0f}+ min")
    for b in (1, 2, 3, 4):
        dcol = f"o2_b{b}s2_V"
        if not have(dcol):
            continue
        ucol, kind = (f"o2_b{b}s1_V", "narrowband") if have(f"o2_b{b}s1_V") else \
                     ((f"b{b}s1_lambda", "wideband") if have(f"b{b}s1_lambda") else (None, None))
        dvals = [r.get(dcol) for s in segs for r in s if r.get(dcol) is not None]
        dn = sum(crossings([r.get(dcol) for r in s], NB_MID, NB_BAND) for s in segs)
        down = {"col": dcol, "crossings": dn, "per_min": round(dn / mins, 1) if mins else None,
                "median_V": round(statistics.median(dvals), 3) if dvals else None,
                "low_share": round(sum(v < LOW_V for v in dvals) / len(dvals), 2) if dvals else None}
        up = None
        if ucol:
            mid, band = (NB_MID, NB_BAND) if kind == "narrowband" else (WB_MID, WB_BAND)
            un = sum(crossings([r.get(ucol) for r in s], mid, band) for s in segs)
            up = {"col": ucol, "kind": kind, "crossings": un, "per_min": round(un / mins, 1) if mins else None}
        ratio, verdict = None, "too_short"
        if secs >= MIN_CRUISE_S:
            if down["low_share"] is not None and down["low_share"] >= LOW_SHARE:
                verdict = "stuck_low"
            elif up is None:
                verdict = "no_upstream"
            elif up["crossings"] < MIN_UP:
                verdict = "upstream_quiet"
            else:
                ratio = round(dn / up["crossings"], 2)
                verdict = "not_storing" if ratio >= RATIO_FAIL else ("weak" if ratio >= RATIO_WEAK else "ok")
        res["banks"].append({"bank": b, "upstream": up, "downstream": down, "ratio": ratio, "verdict": verdict})
    rates = [(x["bank"], x["downstream"]["per_min"]) for x in res["banks"] if x["downstream"]["per_min"] is not None]
    if len(rates) == 2 and secs >= MIN_CRUISE_S:
        (b_hi, r_hi), (b_lo, r_lo) = sorted(rates, key=lambda t: -t[1])
        if r_hi >= BANK_MIN_RATE and r_hi >= BANK_X * max(r_lo, 0.1):
            res["compare"] = {"bank": b_hi, "other": b_lo, "times": round(r_hi / max(r_lo, 0.1), 1),
                              "text": f"Bank {b_hi}'s downstream sensor switches {r_hi / max(r_lo, 0.1):.1f}× as "
                                      f"often as bank {b_lo}'s ({r_hi:.0f} vs {r_lo:.0f} per min)."}
    return res


def has_cruise_o2(path):
    try:
        cols, rows = load_log(path)
    except (OSError, UnicodeDecodeError):
        return False
    if not any(c.startswith("o2_b") and c.endswith("s2_V") for c in cols) or "speed_kph" not in cols:
        return False
    segs = segments(rows, cols)
    return sum(s[-1]["t_s"] - s[0]["t_s"] for s in segs) >= MIN_CRUISE_S


def pick_cruise_log(d):
    logs = sorted((p for p in (d / "logs").glob("*.csv") if not p.name.endswith("_annotated.csv")),
                  key=lambda p: p.name, reverse=True) if (d / "logs").is_dir() else []
    return next((p for p in logs if has_cruise_o2(p)), None)


# ----------------------------------------------------------------------------- scan, Mode 06, trend
def scan_part(d):
    fs = scan_files(d)
    if not fs:
        return None
    rec = load_scan(fs[-1])
    codes = {k: [c for c in (rec.get("codes") or {}).get(k, []) if cat_bank(c)]
             for k in ("stored", "pending", "permanent")}
    ready = rec.get("readiness") or {}
    m06 = []
    for t in mode06_tests(rec):
        b = CAT_MIDS.get(t.get("mid"))
        if b is None:
            continue
        lim = t.get("max")
        m06.append({"bank": b, "mid": t["mid"], "value": t.get("value"), "limit": lim, "status": t.get("status"),
                    "used_pct": round(100 * t["value"] / lim) if lim and t.get("value") is not None else None})
    return {"rec": rec, "codes": codes, "m06": m06,
            "readiness": {"catalyst": ready.get("CATALYST_MONITORING"), "o2": ready.get("OXYGEN_SENSOR_MONITORING")}}


def trend_part(d):
    data, _ = run_json([TOOLS / "trend.py", d, "--json"])
    out = []
    for m in (data or {}).get("measures", []):
        b = CAT_MIDS.get(m.get("mid"))
        if b is None or m.get("kind") != "mode06" or not m.get("points"):
            continue
        last = m["points"][-1]
        lim = ((m.get("limit") or {}).get("active") or {}).get("max")
        out.append({"bank": b, "id": m["id"], "latest": last["value"], "limit": lim,
                    "points": [{k: p.get(k) for k in ("date", "value", "status", "source")} for p in m["points"]],
                    "headroom": last.get("headroom"),
                    "used_pct": round(100 * last["value"] / lim) if lim else None,
                    "verdict": (m.get("change") or {}).get("verdict"), "flag": m.get("flag")})
    return sorted(out, key=lambda x: x["bank"])


# ----------------------------------------------------------------------------- gate
def misfire_gate(d):
    m, err = run_json([TOOLS / "misfire.py", "check", d, "--json"])
    if not m:
        return {"status": "blocked", "verdict": "not_checked", "route": "/misfire",
                "summary": f"Misfires not checked: {err[0] if err else 'no scan'}. Scan after a drive first."}
    g = {"verdict": m.get("verdict"), "summary": m.get("summary"), "scan": m.get("scan"),
         "route": None if m.get("misfires_ruled_out") else (m.get("route") or "/misfire")}
    if g["route"] and g["route"].startswith("/misfire"):
        g["route"] = "/misfire"
    if not m.get("misfires_ruled_out"):
        g["status"] = "blocked"
        return g
    g["status"] = "clear"
    cc, _ = run_json([TOOLS / "clear_check.py", d, "--json"])
    if cc and cc.get("level") == "warn":
        g["status"] = "caution"
        g["summary"] += f" Codes were cleared fairly recently ({cc.get('value')}): rescan after a few more drives."
    return g


def lean_gate(d, test_b=None):
    args = [TOOLS / "lean_check.py", "trims", d] + ([test_b] if test_b else []) + ["--json"]
    r, err = run_json(args)
    if not r:
        return {"status": "blocked", "pattern": "not_tested", "confidence": None, "log": None, "route": "/lean-vacuum",
                "summary": "Lean running not checked: no test B log (warm idle → 2,500 → idle)."}
    v = r.get("verdict") or {}
    g = {"pattern": v.get("pattern"), "confidence": v.get("confidence"), "lean": v.get("lean"),
         "log": Path(r.get("log") or "").name or None, "summary": v.get("summary"),
         "idle_total_pct": v.get("idle_total_pct"), "load_total_pct": v.get("load_total_pct")}
    if v.get("lean") is False and v.get("pattern") == "normal" and v.get("confidence") != "low":
        g.update(status="clear", route=None)
    elif v.get("pattern") == "rich":
        g.update(status="blocked", route="/check-engine")
    else:
        g.update(status="blocked", route="/lean-vacuum")
    return g


def gate(mis, lean):
    blocked = [k for k, g in (("misfire", mis), ("lean", lean)) if g["status"] == "blocked"]
    if "misfire" in blocked and "lean" in blocked and mis.get("route") == "/lean-vacuum":
        blocked = ["lean", "misfire"]  # a spread misfire is the lean path itself
    first = {"misfire": mis, "lean": lean}[blocked[0]]["route"] if blocked else None
    return {"clear": not blocked, "fix_first": first, "order": blocked, "misfire": mis, "lean": lean}


# ----------------------------------------------------------------------------- verdicts
def bank_verdicts(scan, trend, o2, positions):
    banks = sorted({x["bank"] for x in (scan or {}).get("m06", [])} | {x["bank"] for x in trend}
                   | {x["bank"] for x in (o2 or {}).get("banks", [])}
                   | {cat_bank(c) for k in ("stored", "pending") for c in (scan or {}).get("codes", {}).get(k, [])})
    out = []
    for b in banks:
        ev, verdict = [], "unknown"
        m = next((x for x in (scan or {}).get("m06", []) if x["bank"] == b), None)
        o = next((x for x in (o2 or {}).get("banks", []) if x["bank"] == b), None)
        codes = [c for k in ("stored", "pending") for c in (scan or {}).get("codes", {}).get(k, []) if cat_bank(c) == b]
        fail = m and m["status"] == "FAIL"
        near = m and m["status"] == "PASS" and m["used_pct"] is not None and m["used_pct"] >= NEAR_LIMIT * 100
        if m and m["status"] != "NOT RUN":
            ev.append(f"Mode 06 {fmt_ratio(m['value'])} vs limit {fmt_ratio(m['limit'])} ({m['status']})")
        if o and o["ratio"] is not None:
            ev.append(f"O2 ratio {o['ratio']:.2f} ({o['verdict'].replace('_', ' ')})")
        if codes:
            ev.append(" ".join(sorted(set(codes))))
        o2_bad = o and o["verdict"] == "not_storing"
        if fail or (o2_bad and (codes or not m or m["status"] == "NOT RUN")):
            verdict = "failing"  # the PCM's own test failed, or the O2 data with nothing that says otherwise
        elif o2_bad:
            verdict = "weak"  # O2 says not storing, Mode 06 says pass: the two disagree, so not a part yet
            ev.append("Mode 06 passes, so this needs another drive and scan")
        elif near or (o and o["verdict"] == "weak") or codes:
            verdict = "weak"
        elif (m and m["status"] == "PASS") or (o and o["verdict"] == "ok"):
            verdict = "ok"
        out.append({"bank": b, "position": positions.get(b), "verdict": verdict, "evidence": ev})
    return out


def blocker(g):
    """'Fix the vacuum leak' / 'Rule out misfires' ...: the first thing the gate waits on, in words."""
    k = g["order"][0] if g["order"] else None
    if k == "misfire":
        v = g["misfire"].get("verdict")
        if v in ("single", "few", "spread", "code_only", "clearing"):
            return "Fix the misfire"
        return "Rule out misfires (scan after a drive)"
    if k == "lean":
        p = g["lean"].get("pattern")
        return {"vacuum_leak": "Fix the vacuum leak", "fuel_or_maf": "Fix the lean running (fuel delivery or MAF)",
                "rich": "Fix the rich mixture", "not_tested": "Rule out lean running (test B)"}.get(
                    p, "Rule out lean running (a clear, warm test B)")
    return "Fix the root cause"


def bank_label(b, pos):
    return f"bank {b}" + (f", the {pos[b]}" if pos.get(b) else "")


def converter_part(d, text, banks, trend, g):
    failing = [x["bank"] for x in banks if x["verdict"] == "failing"]
    lines = converter_lines(text)
    kind = location_kind(lines)
    pos = bank_positions(text)
    conv = {"recommend": False, "banks": failing, "location": lines[0] if lines else None, "location_kind": kind,
            "profile_lines": lines, "dealer": None, "confirmed_fails": {}, "text": ""}
    if not failing:
        conv["text"] = "No converter needed: no bank is failing."
        return conv
    names = "; ".join(bank_label(b, pos) for b in failing)
    if not g["clear"]:
        conv["text"] = (f"NOT YET for {names}. {blocker(g)} first ({g['fix_first']}). Misfires and a wrong "
                        "mixture can fail the catalyst test on a good converter, and they ruin a new one.")
        return conv
    conv["recommend"] = True
    conv["dealer"] = dealer_note(lines, text, kind)
    for b in failing:
        t = next((t for t in trend if t["bank"] == b), None)
        conv["confirmed_fails"][b] = sum(p["status"] == "fail" for p in t["points"]) if t else None
    conv["text"] = f"Replace the converter on {names}."
    return conv


# ----------------------------------------------------------------------------- main analysis
def analyse(d, log=None, test_b=None):
    d = Path(d)
    text = profile_text(d)
    positions = bank_positions(text)
    scan = scan_part(d)
    trend = trend_part(d)
    log = Path(log) if log else pick_cruise_log(d)
    if log and not log.exists() and (d / "logs" / log.name).exists():
        log = d / "logs" / log.name
    o2 = o2_switching(log) if log else None
    banks = bank_verdicts(scan, trend, o2, positions)
    g = gate(misfire_gate(d), lean_gate(d, test_b))
    conv = converter_part(d, text, banks, trend, g)
    failing = [x["bank"] for x in banks if x["verdict"] == "failing"]
    weak = [x["bank"] for x in banks if x["verdict"] == "weak"]
    if failing:
        summary = f"Bank {', '.join(map(str, failing))} converter failing."
    elif weak:
        summary = f"Bank {', '.join(map(str, weak))} converter weak (not failing yet)."
    elif banks:
        summary = "Converters OK."
    else:
        summary = "No catalyst data: scan after a warm drive, and log a cruise (test C)."
    if failing and not g["clear"]:
        nxt = f"{blocker(g)} first: run {g['fix_first']}" + {
            "/misfire": ".", "/lean-vacuum": " (test B, then the spray test).",
            "/check-engine": ", rich branch (purge stuck open, leaking injector, coolant sensor, MAF)."}[g["fix_first"]]
        after = ("Re-run test B (lean_check normal) and misfire check, drive 2–4 warm drives with 5+ min at "
                 "40–60 mph, rescan, re-run cat_check.")
    elif failing:
        n = [v for v in conv["confirmed_fails"].values() if v is not None]
        nxt = ("Confirm it: Mode 06 has to fail again on a scan after the fixes (2+ warm drives), then look up "
               "the exact part with /parts." if not n or min(n) < 2 else
               "Look up the exact part with /parts (fitment, stock near you, dealer-only or not).")
        after = "After the new converter: /fix-check on the catalyst code."
    elif not g["clear"]:
        nxt = f"Converters look OK, but {g['fix_first']} has work to do first."
        after = "Re-run cat_check after that fix."
    else:
        nxt, after = "Nothing to replace. Watch the trend after each scan.", "Re-run cat_check after the next scan."
    rec = (scan or {}).get("rec") or {}
    return {"schema": SCHEMA, "tool": "cat_check", "vehicle": d.name, "scan": rec.get("file"),
            "taken_at": rec.get("taken_at"), "codes": (scan or {}).get("codes"),
            "readiness": (scan or {}).get("readiness"), "mode06": (scan or {}).get("m06", []), "trend": trend,
            "o2": o2, "banks": banks, "gate": g, "converter": conv, "summary": summary, "next": nxt, "after": after}


# ----------------------------------------------------------------------------- text output
def bank_name(r, b):
    p = next((x["position"] for x in r["banks"] if x["bank"] == b), None)
    return f"Bank {b}" + (f" ({p.split('(')[0].strip()})" if p else "")


def render(r):
    out = [f"Catalyst check: {r['vehicle']}  (scan {r['scan'] or 'none'}"
           + (f", log {r['o2']['log']}" if r.get("o2") else ", no cruise log") + ")"]
    c = r.get("codes") or {}
    codes = sorted({x for k in ("stored", "pending", "permanent") for x in c.get(k, [])})
    if codes:
        out.append("Codes: " + "; ".join(f"{x} (bank {cat_bank(x)}): "
                                          + ", ".join(k for k in ("stored", "pending", "permanent") if x in c.get(k, []))
                                          for x in codes))
    else:
        out.append("Codes: no catalyst codes.")
    rd = r.get("readiness") or {}
    if rd.get("catalyst") and rd["catalyst"] != "complete":
        out.append(f"Catalyst monitor {rd['catalyst']}: Mode 06 may be old or not run (/fix-check has the drive).")
    out.append("")
    out.append("Mode 06 catalyst (lower is better; over the limit = FAIL):")
    for t in r["trend"] or []:
        pts = t["points"]
        hist = " → ".join(f"{p['value']:.3f}" for p in pts[-4:])
        out.append(f"  {bank_name(r, t['bank'])}: {t['latest']:.3f} vs limit {fmt_ratio(t['limit'])} = "
                   f"{t['used_pct']}% of the limit"
                   + (f", {abs(t['headroom']):.3f} over" if t["headroom"] is not None and t["headroom"] < 0 else
                      (f", {t['headroom']:.3f} headroom" if t["headroom"] is not None else ""))
                   + f". Trend {t['verdict']}" + (f": {hist} ({pts[0]['date']} → {pts[-1]['date']})" if len(pts) > 1 else ""))
    if not r["trend"]:
        for m in r["mode06"]:
            out.append(f"  {bank_name(r, m['bank'])}: {fmt_ratio(m['value'])} vs limit {fmt_ratio(m['limit'])} {m['status']}")
        if not r["mode06"]:
            out.append("  none in the scans (the car may not report it, or the monitor hasn't run).")
    out.append("")
    o2 = r.get("o2")
    if not o2:
        out.append("O2 switching: no log with downstream O2 and 2+ min of steady cruise. Run test C (cruise).")
    else:
        out.append(f"O2 switching at steady cruise ({o2['cruise_s'] / 60:.1f} min at 45–75 mph, warm, closed loop):")
        if o2["note"]:
            out.append(f"  Not enough: {o2['note']}.")
        words = {"ok": "storing oxygen (OK)", "weak": "weak", "not_storing": "not storing oxygen (failing)",
                 "no_upstream": "no upstream sensor logged", "upstream_quiet": "upstream hardly switched",
                 "stuck_low": "downstream stuck low: sensor or an exhaust leak ahead of it", "too_short": "too short"}
        for x in o2["banks"]:
            up, dn = x["upstream"], x["downstream"]
            s = f"  {bank_name(r, x['bank'])}: "
            s += f"upstream {up['crossings']} ({up['kind']}), " if up else ""
            s += f"downstream {dn['crossings']}"
            s += f" → ratio {x['ratio']:.2f}" if x["ratio"] is not None else ""
            s += f": {words.get(x['verdict'], x['verdict'])}."
            if dn["median_V"] is not None:
                s += f" Downstream median {dn['median_V']:.2f} V."
            out.append(s)
        if o2.get("compare"):
            out.append("  " + o2["compare"]["text"])
    out.append("")
    out.append("Verdict: " + r["summary"] + " " + "; ".join(
        f"Bank {x['bank']} {x['verdict']}" + (f" ({', '.join(x['evidence'])})" if x["evidence"] else "")
        for x in r["banks"]))
    g = r["gate"]
    out.append("")
    out.append("Gate (root causes before any converter):")
    m = g["misfire"]
    out.append(f"  Misfires: {'ruled out' if m['status'] != 'blocked' else 'NOT clear'}"
               + (" (caution)" if m["status"] == "caution" else "") + f". {m.get('summary') or ''}".rstrip())
    ln = g["lean"]
    lean_txt = f"  Lean running: {'clear' if ln['status'] == 'clear' else 'NOT clear'}"
    if ln.get("pattern") and ln["pattern"] != "not_tested":
        lean_txt += f": {ln['pattern'].replace('_', ' ')}"
        it, lt = ln.get("idle_total_pct") or {}, ln.get("load_total_pct") or {}
        if it:
            lean_txt += (f" (test B {ln.get('log')}: idle " + "/".join(f"{v:+.0f}%" for v in it.values())
                         + (", 2,500 " + "/".join(f"{v:+.0f}%" for v in lt.values()) if lt else "") + ")")
        lean_txt += "."
    else:
        lean_txt += f". {ln.get('summary')}"
    out.append(lean_txt)
    out.append("")
    cv = r["converter"]
    out.append(f"Converter: {cv['text']}")
    if cv["recommend"]:
        out.append(f"  Where: {cv['location'] or 'not in the profile: look it up and add it to Engine facts.'}")
        out.append(f"  Part: {cv['dealer']}")
    out.append(f"Next: {r['next']}")
    out.append(f"After that: {r['after']}")
    return "\n".join(out)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("paths", nargs="*", help="[vehicle dir] [cruise log.csv]")
    ap.add_argument("--test-b", metavar="LOG", help="test B log for the lean gate (default: newest *2500* log)")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    d, log = None, None
    for p in a.paths:
        if p.endswith(".csv"):
            log = Path(p).expanduser()
        else:
            d = resolve_dir(p)
    d = d or Path(".").resolve()
    if log and not log.exists() and not (d / "logs" / log.name).exists():
        sys.exit(f"no such log: {log}")
    r = analyse(d, log, a.test_b)
    print(json.dumps(r, indent=1, ensure_ascii=False) if a.json else render(r))


if __name__ == "__main__":
    main()
