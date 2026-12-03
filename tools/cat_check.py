#!/usr/bin/env python3
"""Catalytic converter verdict per bank, and the gate before any converter. Read-only: never talks to the
adapter, never speaks.

    ./diag run cat_check <dir> [cruise.csv] [--test-b LOG] [--json]
    ./diag <vehicle> cat_check [cruise.csv] [--test-b LOG] [--json]

<dir> is a vehicle dir (vehicles/<slug>, a name under vehicles/, examples/2012-ford-fusion). It reads only
saved files, so it's safe while a logger runs. Five parts:

1. Codes and readiness (newest scan, scan_data.load_scan): P0420-P0424 = bank 1, P0430-P0434 = bank 2;
   catalyst and O2 sensor monitors.
2. Mode 06 now: the newest scan's catalyst tests (MID 0x21-0x24 = bank 1-4), one result per bank over
   every TID of its MID (converter_gate.mid_result on scan_data.mode06_tests, never raw rows): any TID
   failing fails the bank, and the failing TID is shown. Lower is better; FAIL = over the limit.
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
4. The gate (CLAUDE.md: no converter until misfires and lean running are fixed): converter_gate.gate, the
   same function /parts uses, so the two never disagree (rules in tools/converter_gate.py):
     misfire   misfire.analyse() on the newest scan: misfires_ruled_out, AND per-cylinder counts that exist
               (verdict "no_data" blocks) and all read 0. A clear_check "warn" is a caution, not a block.
     lean      lean_check.analyse_trims() on the test B log (--test-b, else the newest *2500* log): clear
               only when lean is false, pattern "normal" and confidence not "low". "rich" blocks too (a rich
               mixture overheats and fouls a converter) and goes to /check-engine's rich branch. No test B
               log = not tested = blocked.
   Fix first: misfires before lean (a misfire dumps raw fuel into the converter), except a spread misfire,
   which is the lean path itself. Routes: /misfire, /lean-vacuum, /check-engine (rich).
5. Converter (only when the gate is clear, a bank is failing, and that bank's Mode 06 test failed in
   CAT_FAILS (2) separate monitor runs at or after the test B log's start, a fail counting only when it is
   provably new (a different value from the result before it, or a since-clear counter drop between two
   scans after test B; a first fail with
   nothing earlier to compare is only the baseline): /parts' repeat-fail rule, from
   converter_gate.catalyst_fails): where it is, from profile.md (the
   "Bank N = ..." line for the bank's position, the line that mentions the converter/catalyst for the
   location), and whether the part is typically dealer-only (a profile line that says so wins; otherwise a
   rule by location: built into the manifold -> OEM usually dealer-only, aftermarket direct-fit often
   exists). Part lookups go through /parts.

Catalyst temps (obd_log cat_b1_C / cat_b2_C, PIDs 3C/3D) are never a verdict input. Cars without catalyst
temperature sensors report a PCM model, and on some it is one value for both banks (#83). Only a profile line carrying
the typed marker [cat_temp:shared checked YYYY-MM-DD] (CAT_TEMP_TAG) says "one shared value" (shown as a note,
cat_temp.shared = true); free text about catalyst temps is never parsed. With no marker, columns identical in
every row of the log are flagged as unexplained, not evidence (shared = null). A marker that the analysed log
clearly contradicts (median bank difference over CAT_TEMP_DIFF_C, 10 C) is reported as a conflict (shared =
null, source "conflict") with a re-check via cat_temp_capture.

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
   "cat_temp": {"shared": true | null | false, "source": "profile" | "conflict" | "log", "profile_line", "checked", "note"}
               | null,
   "banks": [{"bank", "position", "verdict", "evidence": [str]}],
   "gate": {"clear": bool, "fix_first": "/misfire" | "/lean-vacuum" | "/check-engine" | null, "order": [...],
            "misfire": {"status": "clear" | "caution" | "blocked", "verdict", "summary", "route", "reasons", ...},
            "lean": {"status": "clear" | "blocked", "pattern", "confidence", "log", "summary", "route", ...},
            "reasons", "evidence", "cautions", "test_b", "since"},
   "converter": {"recommend": bool, "banks": [int], "text", "location", "location_kind",
                 "profile_lines": [str], "dealer", "confirmed_fails": {bank: int}, "need_fails": int,
                 "since": test B start | null},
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
from scan_data import load_scan, not_read, scan_files, unreadable  # noqa: E402
from scorecard import is_cruise, load_log  # noqa: E402
import converter_gate  # noqa: E402  (the one converter gate, shared with parts / /parts)
from converter_gate import CAT_FAILS  # noqa: E402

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


def converter_location(d):
    """'manifold' / 'underbody' / None: where profile.md says the converter sits. parts.category() uses this
    to gate an exhaust manifold as a converter only when the converter is built into it."""
    return location_kind(converter_lines(profile_text(Path(d))))


# Typed marker, read exactly (like repair-log's [maint:<item>] / [clear] tags; prose is never parsed for it):
# a profile line carrying "[cat_temp:shared checked YYYY-MM-DD]" = bank 1 and bank 2 catalyst temps were
# checked on the car (tests/fixtures/cat_temp/README.md) and are one shared PCM value. The date is required.
CAT_TEMP_TAG = re.compile(r"\[cat_temp:shared checked (\d{4}-\d{2}-\d{2})\]")
CAT_TEMP_COLS = ("cat_b1_C", "cat_b2_C")
CAT_TEMP_DIFF_C = 10.0  # median |bank 1 - bank 2| over a log above this = the banks clearly differ in that log


def cat_temp_note_line(text):
    """(line, date) for the profile line carrying a valid [cat_temp:shared checked YYYY-MM-DD] marker, else
    None. Anything else ("not shared", "shared? not checked") stays None: no claim either way."""
    import datetime as dt
    for line in text.splitlines():
        m = CAT_TEMP_TAG.search(line)
        if not m:
            continue
        try:
            dt.date.fromisoformat(m.group(1))
        except ValueError:
            continue
        return re.sub(r"[*`]", "", line).lstrip("-• ").strip(), m.group(1)  # keep the marker's "_" intact
    return None


def cat_temp_part(text, log):
    """What the logged catalyst temps (cat_b1_C / cat_b2_C, PIDs 3C/3D) may be used for. Never a verdict input.
    shared True: the profile marker says one shared PCM value (checked on the car) and this log doesn't clearly
    disagree. None, source "conflict": the marker is there but this log's banks differ by a median over
    CAT_TEMP_DIFF_C: re-check. None, source "log": identical in every row of this log but not checked on the
    car (#83). False: they differ in this log. None overall: no marker and no cat temp columns."""
    hit = cat_temp_note_line(text)
    pairs = []
    if log:
        cols, rows = load_log(log)
        if all(c in cols for c in CAT_TEMP_COLS):
            pairs = [(r.get("cat_b1_C"), r.get("cat_b2_C")) for r in rows]
            pairs = [(a, b) for a, b in pairs if a is not None and b is not None]
    if hit:
        line, date = hit
        tag = f"[cat_temp:shared checked {date}]"
        if pairs and statistics.median(abs(a - b) for a, b in pairs) > CAT_TEMP_DIFF_C:
            med = statistics.median(abs(a - b) for a, b in pairs)
            return {"shared": None, "source": "conflict", "profile_line": line, "checked": date,
                    "note": f"{Path(log).name} contradicts the profile marker {tag}: bank 1 and bank 2 catalyst "
                            f"temps differ by a median {med:.0f} °C (over {CAT_TEMP_DIFF_C:.0f}). Re-check on the "
                            "car with ./diag <vehicle> cat_temp_capture; not evidence either way until then."}
        return {"shared": True, "source": "profile", "profile_line": line, "checked": date,
                "note": f"bank 1 and bank 2 catalyst temps are one shared PCM value on this car (checked {date}), "
                        "so a bank difference, or none, is not evidence."}
    if not pairs:
        return None
    if all(a == b for a, b in pairs):
        return {"shared": None, "source": "log", "profile_line": None, "checked": None,
                "note": f"bank 1 and bank 2 catalyst temps are identical in all {len(pairs)} rows of "
                        f"{Path(log).name}. Why (one PCM value for both banks, or the logger) isn't checked on "
                        "this car yet (tests/fixtures/cat_temp/README.md), so they're not evidence either way."}
    return {"shared": False, "source": "log", "profile_line": None, "checked": None, "note": None}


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
    # One result per bank over every TID of its MID (converter_gate.mid_result, as /parts judges it): any TID
    # failing fails the bank, and that failing TID is the one shown.
    for mid, b in sorted(CAT_MIDS.items()):
        t = converter_gate.mid_result(rec, mid)
        if t is None:
            continue
        lim = t.get("max")
        m06.append({"bank": b, "mid": mid, "tid": t.get("tid"), "index": (t.get("indexes") or [None])[0] or 0,
                    "value": t.get("value"), "limit": lim,
                    "status": t.get("status"),
                    "used_pct": round(100 * t["value"] / lim) if lim and t.get("value") is not None else None})
    return {"rec": rec, "codes": codes, "codes_unreadable": sorted(unreadable(rec)), "m06": m06,
            "readiness": {"catalyst": ready.get("CATALYST_MONITORING"), "o2": ready.get("OXYGEN_SENSOR_MONITORING")}}


def trend_part(d, scan=None):
    """One trend row per bank: the measure (trend keys them per MID and row index) of the test the newest scan's
    mid_result picked for that bank (scan_part's "index"), else the MID's first index."""
    data, _ = run_json([TOOLS / "trend.py", d, "--json"])
    want = {x["bank"]: x.get("index", 0) for x in (scan or {}).get("m06", [])}
    picked = {}
    for m in (data or {}).get("measures", []):
        b = CAT_MIDS.get(m.get("mid"))
        if b is None or m.get("kind") != "mode06" or not m.get("points"):
            continue
        key = (m.get("index") != want.get(b), m.get("index") or 0)  # the scan's test first, then lowest index
        if b not in picked or key < picked[b][0]:
            picked[b] = (key, m)
    out = []
    for b, (_, m) in picked.items():
        last = m["points"][-1]
        lim = ((m.get("limit") or {}).get("active") or {}).get("max")
        out.append({"bank": b, "id": m["id"], "latest": last["value"], "limit": lim,
                    "points": [{k: p.get(k) for k in ("date", "value", "status", "source")} for p in m["points"]],
                    "headroom": last.get("headroom"),
                    "used_pct": round(100 * last["value"] / lim) if lim else None,
                    "verdict": (m.get("change") or {}).get("verdict"), "flag": m.get("flag")})
    return sorted(out, key=lambda x: x["bank"])


# ----------------------------------------------------------------------------- gate
def gate(d, test_b=None):
    """converter_gate.gate (the same gate /parts uses), with the loaded scans kept aside for the repeat-fail
    count. Returns (public gate dict, the full gate)."""
    full = converter_gate.gate(d, trims=test_b)
    pub = {k: v for k, v in full.items() if k != "scans"}
    return pub, full


# ----------------------------------------------------------------------------- verdicts
def bank_verdicts(scan, trend, o2, positions):
    banks = sorted({x["bank"] for x in (scan or {}).get("m06", [])} | {x["bank"] for x in trend}
                   | {x["bank"] for x in (o2 or {}).get("banks", [])}
                   | {cat_bank(c) for k in ("stored", "pending") for c in (scan or {}).get("codes", {}).get(k, [])})
    out = []
    m06_unread = "mode06" in not_read((scan or {}).get("rec"))
    for b in banks:
        ev, verdict = [], "unknown"
        m = next((x for x in (scan or {}).get("m06", []) if x["bank"] == b), None)
        o = next((x for x in (o2 or {}).get("banks", []) if x["bank"] == b), None)
        codes = [c for k in ("stored", "pending") for c in (scan or {}).get("codes", {}).get(k, []) if cat_bank(c) == b]
        fail = m and m["status"] == "FAIL"
        near = m and m["status"] == "PASS" and m["used_pct"] is not None and m["used_pct"] >= NEAR_LIMIT * 100
        if m and m["status"] != "NOT RUN":
            tid = f" TID 0x{m['tid']:02X}" if isinstance(m.get("tid"), int) else ""
            ev.append(f"Mode 06{tid} {fmt_ratio(m['value'])} vs limit {fmt_ratio(m['limit'])} ({m['status']})")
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
        elif {"stored", "pending"} & set((scan or {}).get("codes_unreadable") or []):
            verdict = "unknown"  # a catalyst code would make it weak: unknown codes never read as ok (#39)
            ev.append("codes unreadable in the newest scan")
        elif m is None and m06_unread:
            verdict = "unknown"  # the PCM's own test wasn't read: O2 alone never calls a converter ok (#80)
            ev.append("newest scan couldn't read Mode 06 (adapter/read failure)")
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
        why = " ".join(g["lean"].get("reasons") or [])
        if "rich code" in why and p != "rich":
            return "Fix the rich mixture (rich code on the newest scan)"
        if "lean code" in why and p in ("normal", "rich"):
            return "Fix the lean running (lean code on the newest scan)"
        if converter_gate.UNDATED in why and p == "normal":
            return "Re-run test B with a dated log name"
        return {"vacuum_leak": "Fix the vacuum leak", "fuel_or_maf": "Fix the lean running (fuel delivery or MAF)",
                "lambda_only_lean": "Find why one bank reads lean on λ (exhaust leak ahead of the sensor, the sensor)",
                "rich": "Fix the rich mixture", "not_tested": "Rule out lean running (test B)"}.get(
                    p, "Rule out lean running (a clear, warm test B)")
    return "Fix the root cause"


def bank_label(b, pos):
    return f"bank {b}" + (f", the {pos[b]}" if pos.get(b) else "")


def converter_part(d, text, banks, g, full):
    failing = [x["bank"] for x in banks if x["verdict"] == "failing"]
    lines = converter_lines(text)
    kind = location_kind(lines)
    pos = bank_positions(text)
    conv = {"recommend": False, "banks": failing, "location": lines[0] if lines else None, "location_kind": kind,
            "profile_lines": lines, "dealer": None, "confirmed_fails": {}, "need_fails": CAT_FAILS,
            "since": g.get("since") or None, "text": ""}
    if not failing:
        conv["text"] = "No converter needed: no bank is failing."
        return conv
    names = "; ".join(bank_label(b, pos) for b in failing)
    if not g["clear"]:
        conv["text"] = (f"NOT YET for {names}. {blocker(g)} first ({g['fix_first']}). Misfires and a wrong "
                        "mixture can fail the catalyst test on a good converter, and they ruin a new one.")
        return conv
    # /parts' repeat-fail rule, from the same function: the fail must repeat in CAT_FAILS separate monitor runs
    # at or after the test B log that proved the mixture right.
    for b in failing:
        conv["confirmed_fails"][b] = len(converter_gate.bank_fails(full, b)) if b in converter_gate.CAT_MID else 0
    short = [b for b, n in conv["confirmed_fails"].items() if n < CAT_FAILS]
    if short:
        since = f" since test B ({g['since']})" if g.get("since") else ""
        conv["text"] = (f"NOT YET for {names}: the root causes are clear, but Mode 06 failed in "
                        + ", ".join(f"{conv['confirmed_fails'][b]} run(s) on bank {b}" for b in short)
                        + f"{since}; it needs {CAT_FAILS} separate runs (each a new Mode 06 value; a first fail with no earlier "
                        "scan to compare is only the baseline).")
        return conv
    conv["recommend"] = True
    conv["dealer"] = dealer_note(lines, text, kind)
    conv["text"] = f"Replace the converter on {names}."
    return conv


# ----------------------------------------------------------------------------- main analysis
def analyse(d, log=None, test_b=None):
    d = Path(d)
    text = profile_text(d)
    positions = bank_positions(text)
    scan = scan_part(d)
    trend = trend_part(d, scan)
    log = Path(log) if log else pick_cruise_log(d)
    if log and not log.exists() and (d / "logs" / log.name).exists():
        log = d / "logs" / log.name
    o2 = o2_switching(log) if log else None
    cat_temp = cat_temp_part(text, log)
    banks = bank_verdicts(scan, trend, o2, positions)
    g, full = gate(d, test_b)
    conv = converter_part(d, text, banks, g, full)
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
    elif failing and not conv["recommend"]:
        nxt = ("Confirm it: drive 2+ warm drives (5+ min at 40–60 mph) on separate days, rescan each time, "
               "re-run cat_check.")
        after = "When Mode 06 has failed in 2 separate runs: look up the exact part with /parts."
    elif failing:
        nxt = "Look up the exact part with /parts (fitment, stock near you, dealer-only or not)."
        after = "After the new converter: /fix-check on the catalyst code."
    elif not g["clear"]:
        nxt = f"Converters look OK, but {g['fix_first']} has work to do first."
        after = "Re-run cat_check after that fix."
    else:
        nxt, after = "Nothing to replace. Watch the trend after each scan.", "Re-run cat_check after the next scan."
    rec = (scan or {}).get("rec") or {}
    return {"schema": SCHEMA, "tool": "cat_check", "vehicle": d.name, "scan": rec.get("file"),
            "taken_at": rec.get("taken_at"), "codes": (scan or {}).get("codes"),
            "codes_unreadable": (scan or {}).get("codes_unreadable") or [],
            "readiness": (scan or {}).get("readiness"), "mode06": (scan or {}).get("m06", []), "trend": trend,
            "mode06_not_read": "mode06" in not_read(rec), "readiness_not_read": "readiness" in not_read(rec),
            "o2": o2, "cat_temp": cat_temp, "banks": banks, "gate": g, "converter": conv, "summary": summary, "next": nxt, "after": after}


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
    if r.get("codes_unreadable"):
        out.append("Codes: " + ", ".join(r["codes_unreadable"]) + " codes unreadable (the scan couldn't decode "
                   "the reply), so catalyst codes can't be ruled out.")
    elif not codes:
        out.append("Codes: no catalyst codes.")
    rd = r.get("readiness") or {}
    if r.get("readiness_not_read"):
        out.append("Catalyst monitor: couldn't read readiness in the newest scan (adapter/read failure); re-scan.")
    elif rd.get("catalyst") and rd["catalyst"] != "complete":
        out.append(f"Catalyst monitor {rd['catalyst']}: Mode 06 may be old or not run (/fix-check has the drive).")
    out.append("")
    out.append("Mode 06 catalyst (lower is better; over the limit = FAIL):")
    now = {m["bank"]: m for m in r["mode06"]}
    for t in r["trend"] or []:
        pts = t["points"]
        hist = " → ".join(f"{p['value']:.3f}" for p in pts[-4:])
        m = now.get(t["bank"])
        tid = f" TID 0x{m['tid']:02X}" if m and isinstance(m.get("tid"), int) else ""
        out.append(f"  {bank_name(r, t['bank'])}: {t['latest']:.3f} vs limit {fmt_ratio(t['limit'])}"
                   + (f" = {t['used_pct']}% of the limit" if t["used_pct"] is not None else "")
                   + (f" (newest scan{tid}: {fmt_ratio(m['value'])} {m['status']})" if m else "")
                   + (f", {abs(t['headroom']):.3f} over" if t["headroom"] is not None and t["headroom"] < 0 else
                      (f", {t['headroom']:.3f} headroom" if t["headroom"] is not None else ""))
                   + f". Trend {t['verdict']}" + (f": {hist} ({pts[0]['date']} → {pts[-1]['date']})" if len(pts) > 1 else ""))
    for m in r["mode06"]:
        if m["bank"] not in {t["bank"] for t in r["trend"] or []}:
            out.append(f"  {bank_name(r, m['bank'])}: {fmt_ratio(m['value'])} vs limit {fmt_ratio(m['limit'])} {m['status']}")
    if not r["trend"]:
        if not r["mode06"] and r.get("mode06_not_read"):
            out.append("  newest scan couldn't read Mode 06 (adapter/read failure): unknown, re-scan with the key on.")
        elif not r["mode06"]:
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
    if (r.get("cat_temp") or {}).get("note"):
        out += ["Catalyst temp: " + r["cat_temp"]["note"], ""]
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
    if ln["status"] != "clear" and ln.get("pattern") == "normal":  # blocked by the gate's extra rules
        lean_txt += " " + "; ".join(r[0].upper() + r[1:] for r in ln.get("reasons") or []) + "."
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
