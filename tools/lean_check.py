#!/usr/bin/env python3
"""Lean / vacuum-leak verdicts from saved logs. Read-only: never talks to the adapter, never speaks.

    ./diag run lean_check trims <dir> [log.csv] [--json]
    ./diag run lean_check spray <dir> [log.csv] [--marks FILE ...] [--json]
    ./diag <vehicle> lean_check mark "LABEL" [--at HH:MM:SS]

<dir> is a vehicle directory (vehicles/<slug>, a name under vehicles/, examples/2012-ford-fusion, or
omitted when run from inside it). Safe to run on a log that is still being written.

trims   Test B (warm idle → ~2,500 RPM → idle, from `obd_log warm_idle_2500`). Default log: the newest
        logs/*2500*.csv. Splits the log into idle before / 2,500 hold / idle after, takes medians per bank
        (total trim = STFT + LTFT, wideband λ when logged) and classifies:
          vacuum_leak    lean at idle (total > +15% or λ > 1.05), near normal at 2,500 (within ±10%)
          fuel_or_maf    lean (> +15% or λ > 1.05) at 2,500 too (fuel delivery, MAF under-reading)
          lambda_only_lean  λ > 1.05 on a bank whose trims stay small (exhaust leak ahead of the sensor, the
                         sensor, then a lean bank); medium confidence, scope = the λ-lean bank(s)
          rich           total below −10% or λ below 0.97, at idle or at 2,500
          borderline     +10 to +15% or λ 1.03–1.05 at idle or 2,500, nothing past the lean line, or the banks'
                         λ 0.05+ apart (low confidence, lean = null)
          normal         within ±10% and λ ≤ 1.03 at idle and at 2,500 (a bank with no usable trim at idle or
                         2,500: low confidence, lean = null)
          inconclusive   coolant below 80 °C, no warm idle, neither a 2,500 hold nor a steady cruise, or (fuel_sys
                         logged) no closed-loop row at idle or in the load phase
        A log with no parked hold but 30+ rows of steady driving (≥ 60 km/h, a test C cruise or test drive)
        uses the cruise as the load phase (verdict.load_phase = "cruise").
        scope: both_banks / bank_1 / bank_2 (one bank ≥ 10 points leaner, or the only lean bank) / one_bank_engine.
        λ counts only on closed-loop rows when the log has fuel_sys (PID 0x03: 2, or 16 = closed loop with an O2
        sensor fault), and not on rows whose commanded λ (cmd_lambda, PID 0x44) is off 1.00 by more than 0.03.
        A bank whose logged λ is all filtered out in a phase is blind there: lean null, confidence low.
        Thresholds compare unrounded medians.
        Idle rows below 80 °C coolant are left out when a side (before/after the hold) has 20+ warm rows;
        each side needs 20+ rows to be pooled or compared. No side warm → cold → inconclusive.
        `verdict.warm`: true / false / null (no coolant reading). `verdict.lean`: true (a warm log lean at idle
        or under load), false (warm, with a load phase, no lean), null (can't tell: cold log, warmth unknown
        and not lean, borderline, or no load phase with idle not lean). Consumers (/catalyst) must check
        `pattern` and `confidence` too, never `lean` alone.

spray   Carb-cleaner spray test at warm idle. Default log: the newest logs/*leak_hunt*.csv or
        logs/*spray*.csv. Works on leak_hunt logs and plain obd_log logs (e.g. `obd_log spray_hunt`).
        A hit = the mixture goes rich (wideband λ drops ≥ 0.035, or with no wideband on that bank,
        short-term trim drops ≥ 8 points) for 2+ rows in a row, starting from its normal level, while MAF
        holds steady (no fan or idle-up cycle in the 3 s before). Bad λ readings (0, adapter dropouts) are
        skipped, and after a dropout, an STFT reset to 0 or a gap (and, without wideband, a fan cycle) the bank
        sits out until its λ and STFT are back at their earlier level. A λ dip while an unpinned STFT rises is
        that recovery, not a hit. A drop longer than 12 s (λ) or 30 s (STFT) is the level moving: its window
        reads MASKED. A second drop after the trim came back a full threshold is a separate event (repeat
        spray). Each event belongs to one mark: a hit after the mark first, else an unclaimed
        hit up to 30 s before it. With marks (`HH:MM:SS label` per line, any order; default: logs/<log date>_*marks*.txt),
        each spray gets HIT / no response / MASKED (an airflow jump covered it: spray again).

mark    Appends `HH:MM:SS LABEL` to logs/YYYY-MM-DD_spray_marks.txt (now, or --at). Run it right after
        each SPRAY cue so `spray` can line the sprays up with the data.

--json prints a machine-readable result: {"kind": "lean_check.trims"|"lean_check.spray", "version": 1,
"verdict": {...}, ...}. Thresholds follow CLAUDE.md "Analysis rules" and the /lean-vacuum skill. Stdlib only.
"""
import argparse
import datetime as dt
import json
import re
import statistics
import sys
from collections import deque
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from cold_check import load_rows, med, round_floats  # noqa: E402  (stdlib-only modules, same folder)
from scorecard import resolve_dir  # noqa: E402

# trims (test B)
LEAN = 15.0           # % total trim: significant lean correction
NORMAL = 10.0         # ±% total trim: normal
RICH = -10.0
BANK_GAP = 10.0       # % points between banks at idle = bank-specific
LOAD_DROP = 10.0      # idle total − 2,500 total ≥ this = "much better at 2,500"
STFT_PINNED = 45.0
LAMBDA_LEAN, LAMBDA_RICH = 1.05, 0.97
LAMBDA_HI = 1.03      # closed loop hovers 0.97–1.03: 1.03–1.05 is borderline lean
LAMBDA_GAP = 0.05     # λ between banks: this far apart = one bank is off, never "normal"
WARM_C = 80           # °C coolant: warm enough for test B (85 is the target)
IDLE_RPM = (450, 1100)
HOLD_RPM = (1900, 3300)
CRUISE_KPH = 60       # km/h (37 mph): steady driving counts as the load phase when there's no parked hold
EDGE_S = 5.0          # s trimmed from each phase edge (throttle transitions)
MIN_IDLE = 20         # rows an idle side (before / after the load phase) needs to be pooled or compared

# spray
LDROP = 0.035         # λ drop below baseline (leak_hunt's threshold)
SDROP = 8.0           # STFT points below baseline
MAF_JUMP = 0.20       # MAF more than 20% off its recent median = fan / idle-up cycle or throttle
SETTLE_S = 3.0        # s after an airflow jump before rows count again
BASE_S = 15.0         # s of clean rows behind each row form the baseline
ONSET_S = 4.0         # a drop must start from near-normal within this many seconds
MERGE_S = 4.0         # hit rows closer than this are one event
RECOVER_S = 25.0      # s after a hit row kept out of the baseline (the trim overshoots lean while it recovers)
MAX_HIT_S = 12.0      # a λ "drop" longer than this is the level moving, not a spray
MAX_HIT_STFT_S = 30.0 # same for a short-term trim: it pulls down and decays back over ~10–15 s, longer when
                      # the spray is long or a second one follows
GAP_S = 1.5           # s without a bank's STFT reading = a gap (obd_log reads it every ~0.5 s)
RECOVER_MAX_S = 30.0  # s a bank may take to come back to its level after a dropout/reset before the baseline restarts
MIN_BASE = 16       # rows needed to form a baseline
MASK_OK = 0.8         # a mark's window needs this share of usable rows, else MASKED
MARK_S = 30.0         # an event within this many seconds of a mark belongs to it
MARK_AFTER_S = 15.0   # a mark's own window for "no response" vs "masked"
MAX_RPM = 1200        # spray tests are at idle

TIME_RE = re.compile(r"\b(\d{1,2}):(\d{2}):(\d{2})\b")


# ------------------------------------------------------------------------------------- shared
def secs(wall):
    m = TIME_RE.search(wall or "")
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3)) if m else None



def pct(v):
    return "n/a" if v is None else f"{v:+.0f}%"


def lam_ok(x):
    return x is not None and 0.5 < x < 1.9


# obd_log names first, then leak_hunt names
ALIASES = {"stft1": ("stft1_pct", "stft1"), "stft2": ("stft2_pct", "stft2"),
           "ltft1": ("ltft1_pct", "ltft1"), "ltft2": ("ltft2_pct", "ltft2"),
           "lam1": ("b1s1_lambda", "lam1"), "lam2": ("b2s1_lambda", "lam2"),
           "maf": ("maf_gps",), "rpm": ("rpm",), "coolant": ("coolant_C",), "map": ("map_kPa",),
           "baro": ("baro_kPa",), "speed": ("speed_kph",), "t": ("t_s",),
           "fuel_sys": ("fuel_sys",), "cmd_lam": ("cmd_lambda",)}
CLOSED_BITS = 2 | 16  # PID 0x03: 2 = closed loop, 16 = closed loop with a fault in at least one O2 sensor
CMD_LAM_TOL = 0.03    # commanded λ (PID 0x44) this far from 1.00 = enrichment or decel: its λ isn't closed loop


def normalize(cols, rows):
    """Map either log format onto short names; wideband dropouts (λ ≤ 0.5) blank that bank's λ and STFT."""
    pick = {k: next((c for c in names if c in cols), None) for k, names in ALIASES.items()}
    out, last, day, prev = [], {"1": None, "2": None}, 0, None
    for r in rows:
        x = {k: (r.get(c) if c else None) for k, c in pick.items()}
        x["wall"] = r.get("wall")
        x["s"] = secs(x["wall"])
        if x["s"] is not None:                      # past midnight: keep counting up (00:00:10 = 86410)
            if prev is not None and x["s"] + day < prev - 43200:
                day += 86400
            x["s"] += day
            prev = x["s"]
        x["event"] = r.get("event")
        # open loop (PID 0x03 with neither closed-loop bit: cold, load/decel fuel cut, system fault; 16 = closed
        # loop with an O2 sensor fault still counts as closed) or a commanded λ away from 1.00 (PID 0x44:
        # enrichment, decel): λ there isn't the closed-loop mixture, so trims analysis skips it. Logs without
        # these PIDs (fuel_sys/cmd_lambda forward-filled by load_rows) are judged as before.
        fs, cl = x["fuel_sys"], x["cmd_lam"]
        x["closed"] = None if fs is None else bool(int(fs) & CLOSED_BITS)
        x["cmd_off"] = cl is not None and abs(cl - 1.0) > CMD_LAM_TOL
        x["open_loop"] = x["closed"] is False or x["cmd_off"]
        for b in "12":
            lam = x[f"lam{b}"]
            if lam is not None and not lam_ok(lam):
                x[f"lam{b}"] = None
                if lam <= 0.5:                       # adapter dropout: the trims on that row are junk too
                    x[f"stft{b}"] = None
            # leak_hunt writes a failed read as 0.0; without λ to flag it, an exact 0.0 right after a reading
            # SDROP+ away (the trim moves a few points per row) is that dropout, not a real trim
            s = x[f"stft{b}"]
            if s == 0.0 and last[b] is not None and abs(last[b]) >= SDROP:
                x[f"stft{b}"] = None
            elif s is not None:
                last[b] = s
        out.append(x)
    return [x for x in out if x["t"] is not None], pick


def load(path):
    # trims and λ are read every row: a blank cell is a failed read, not a slow PID to carry forward
    cols, rows = load_rows(path, no_fill={c for k in ("stft1", "stft2", "ltft1", "ltft2", "lam1", "lam2")
                                           for c in ALIASES[k]})
    rows, pick = normalize(cols, rows)
    return cols, rows, pick


def log_date(path):
    m = re.match(r"(\d{4}-\d{2}-\d{2})", Path(path).name)
    return m.group(1) if m else None


def newest(d, words):
    hits = [p for p in (d / "logs").glob("*.csv")
            if any(w in p.name.lower() for w in words) and not p.name.endswith("_annotated.csv")]
    return max(hits, key=lambda p: (p.stat().st_mtime, p.name)) if hits else None


def pick_log(paths, words, hint):
    """[dir] [file] in either order; dir defaults to the current directory."""
    d = f = None
    for p in paths:
        q = Path(p).expanduser()
        if q.is_file() or q.suffix == ".csv":
            f = q
        else:
            d = resolve_dir(p)
    d = d or (f.resolve().parent.parent if f is not None and f.exists() else Path.cwd())
    if f is not None and not f.exists() and (d / f).exists():
        f = d / f
    if f is None:
        if not (d / "logs").is_dir():
            sys.exit(f"{d}: not a vehicle dir (no logs/). Pass vehicles/<slug>, <slug> or a log.csv.")
        f = newest(d, words)
        if f is None:
            sys.exit(f"no logs/*{'* or *'.join(words)}*.csv in {d}: {hint}")
    if not f.exists():
        sys.exit(f"no such log: {f}")
    return f


# ------------------------------------------------------------------------------------- trims (test B)
def bank(rows, b):
    s = [r[f"stft{b}"] for r in rows]
    lt = [r[f"ltft{b}"] for r in rows]
    tot = [a + c for a, c in zip(s, lt) if a is not None and c is not None]
    logged = [r for r in rows if lam_ok(r[f"lam{b}"])]
    lam = [r[f"lam{b}"] for r in logged if not r.get("open_loop")]
    # λ was read but every reading was open loop / off-target commanded λ: that bank's λ is blind here
    blind = None if lam or not logged else ("commanded λ away from 1.00 (enrichment or decel, PID 0x44)"
                                            if any(r.get("cmd_off") for r in logged) else "open loop (PID 0x03)")
    has = any(v is not None for v in s)
    # unrounded medians: thresholds compare these (λ 1.034 is over 1.03); analyse_trims rounds its output
    return {"total_pct": med(tot, None) if tot else (med(s, None) if has else None), "stft_pct": med(s, None),
            "ltft_pct": med(lt, None), "stft_max": max((v for v in s if v is not None), default=None),
            "lambda": med(lam, None), "lambda_blind": blind} if has else None


def phase_stats(rows):
    out = {"rows": len(rows)}
    if rows:
        out["secs"] = round(rows[-1]["t"] - rows[0]["t"], 1)
        out["from_s"], out["to_s"] = rows[0]["t"], rows[-1]["t"]
        out["rpm"] = med(r["rpm"] for r in rows)
        out["maf_gps"] = med(r["maf"] for r in rows)
        out["map_kPa"] = med(r["map"] for r in rows)
        out["coolant_C"] = med(r["coolant"] for r in rows)
        for b in "12":
            out[f"B{b}"] = bank(rows, b)
    return out


def trim_edges(rows):
    if not rows:
        return rows
    lo, hi = rows[0]["t"] + EDGE_S, rows[-1]["t"] - EDGE_S
    inner = [r for r in rows if lo <= r["t"] <= hi]
    return inner if len(inner) >= 5 else rows


def analyse_trims(path):
    # thresholds compare unrounded medians; the result is rounded (2 decimals) for output only
    return round_floats(_analyse_trims(path))


def _analyse_trims(path):
    cols, rows, pick = load(path)
    r = {"kind": "lean_check.trims", "version": 1, "log": str(path), "rows": len(rows), "lines": [], "notes": []}
    L = r["lines"]
    v = r["verdict"] = {"pattern": "inconclusive", "scope": None, "lean": None, "lean_at_idle": None,
                        "lean_at_load": None, "load_phase": None, "warm": None, "confidence": "low", "summary": "",
                        "idle_total_pct": None, "load_total_pct": None, "idle_lambda": None}
    stationary = [x for x in rows if (x["speed"] or 0) < 2]
    idle = [x for x in stationary if x["rpm"] is not None and IDLE_RPM[0] <= x["rpm"] < IDLE_RPM[1]]
    hold = [x for x in stationary if x["rpm"] is not None and HOLD_RPM[0] <= x["rpm"] < HOLD_RPM[1]]
    load_key = "hold_2500"
    if len(hold) < 10:
        # no parked 2,500 hold: a steady cruise (test C) is the next best "more airflow" phase
        cruise = [x for x in rows if (x["speed"] or 0) >= CRUISE_KPH and (x["rpm"] or 0) >= 1200]
        if len(cruise) >= 30:
            hold, load_key = cruise, "cruise"
    if hold:
        h0, h1 = hold[0]["t"], hold[-1]["t"]
        before = trim_edges([x for x in idle if x["t"] < h0])
        after = trim_edges([x for x in idle if x["t"] > h1])
        hold = trim_edges(hold) if load_key == "hold_2500" else hold
    else:
        before, after = trim_edges(idle), []
    # idle rows below WARM_C carry cold enrichment: leave them out when a side has enough warm rows (a test
    # drive's first idle is often still warming up). Coolant is forward-filled by load_rows.
    has_cool = any(x["coolant"] is not None for x in rows)
    dropped = 0
    if has_cool:
        warm = [[x for x in s if x["coolant"] is not None and x["coolant"] >= WARM_C] for s in (before, after)]
        if any(len(w) >= MIN_IDLE for w in warm):      # else the log is cold: keep it all and say so below
            dropped = len(before) + len(after) - len(warm[0]) - len(warm[1])
            before, after = warm
    # a few idle rows at the very end (a cruise log that stops in the driveway) aren't a stable idle: pool or
    # compare only sides with MIN_IDLE rows, unless no side has that many
    full = [s for s in (before, after) if len(s) >= MIN_IDLE]
    idle_all = [x for s in full for x in s] if full else before + after
    if dropped:
        r["notes"].append(f"Left out {dropped} idle rows below {WARM_C} °C (engine still warming up).")
    ph = r["phases"] = {"idle_before": phase_stats(before), load_key: phase_stats(hold),
                        "idle_after": phase_stats(after), "idle": phase_stats(idle_all)}
    v["load_phase"] = load_key
    load_name = "2,500" if load_key == "hold_2500" else "cruise"
    banks = [b for b in "12" if pick[f"stft{b}"] and any(x[f"stft{b}"] is not None for x in rows)]
    r["banks"] = len(banks)
    if not banks:
        v["summary"] = "No short-term trim in this log: can't judge fuel trims."
        L.append(v["summary"])
        return r
    cool = ph["idle"].get("coolant_C")
    cold = cool is not None and cool < WARM_C
    v["warm"] = None if cool is None else not cold
    if cool is None:
        r["notes"].append("No coolant temperature in this log: can't confirm the engine was warm, so a normal "
                          "result is not trusted (log coolant_C, or run obd_log warm_idle_2500).")
    if cold:
        r["notes"].append(f"Coolant only {cool:.0f} °C at idle (test B wants ≥ 85 °C): cold enrichment may hide "
                          "a lean condition. Warm it up and run it again.")
    if len(idle_all) < MIN_IDLE:
        v["summary"] = f"Not enough warm idle in this log ({len(idle_all)} rows at {IDLE_RPM[0]}–{IDLE_RPM[1]} RPM)."
        L.append(v["summary"])
        return r
    if any(x["closed"] is not None for x in rows):
        # PID 0x03 logged: a phase with no closed-loop row has frozen trims and open-loop λ, nothing to judge
        no_cl = [w for w, s in (("idle", idle_all), (load_name, hold if len(hold) >= 10 else []))
                 if s and not any(x["closed"] for x in s)]
        if no_cl:
            v["summary"] = (f"No closed-loop rows at {' or '.join(no_cl)} (PID 0x03 says open loop the whole time): "
                            "the trims are frozen there, so no verdict. Re-run test B fully warm, steady idle and a "
                            "steady 2,500 hold.")
            L.append(v["summary"])
            return r
    idle_b = {b: ph["idle"][f"B{b}"] or {} for b in banks}   # {} = no STFT at idle (every row a dropout)
    for b in banks:
        if not idle_b[b]:
            r["notes"].append(f"B{b} has no usable short-term trim at idle (wideband dropouts blank it): bank {b} "
                              "is judged at idle as n/a. Re-run test B if its adapter reads keep failing.")
    ib = {b: idle_b[b].get("total_pct") for b in banks}
    il = {b: idle_b[b].get("lambda") for b in banks}
    lp = ph[load_key]
    hb = {b: (lp[f"B{b}"] or {}).get("total_pct") if lp["rows"] else None for b in banks}

    has_load = lp["rows"] >= 10
    hl_lam = {b: (lp[f"B{b}"] or {}).get("lambda") if lp["rows"] else None for b in banks}

    def lam_lean(x):
        return x is not None and x > LAMBDA_LEAN

    # lean = total trim over +15% OR wideband λ over 1.05 (CLAUDE.md: λ > 1.05 = really lean, whatever the
    # trims say), symmetric with the rich rule (< −10% or λ < 0.97); the same lines at idle and under load
    li = [b for b in banks if (ib[b] is not None and ib[b] > LEAN) or lam_lean(il[b])]
    lh = [b for b in banks if (hb[b] is not None and hb[b] > LEAN) or lam_lean(hl_lam[b])] if has_load else []
    lam_only = [b for b in sorted(set(li) | set(lh)) if not ((ib[b] or 0) > LEAN or (has_load and (hb[b] or 0) > LEAN))]
    # 10–15% total trim, or λ 1.03–1.05 (out of the closed-loop band), anywhere is "borderline", not a verdict
    border = [b for b in banks if (ib[b] is not None and NORMAL < ib[b] <= LEAN)
              or (has_load and hb[b] is not None and NORMAL < hb[b] <= LEAN)
              or (il[b] is not None and LAMBDA_HI < il[b] <= LAMBDA_LEAN)
              or (has_load and hl_lam[b] is not None and LAMBDA_HI < hl_lam[b] <= LAMBDA_LEAN)]
    rich = [b for b in banks if (ib[b] is not None and ib[b] < RICH) or (il[b] is not None and il[b] < LAMBDA_RICH)]
    rich_load = [b for b in banks if has_load and ((hb[b] is not None and hb[b] < RICH)
                                                   or (hl_lam[b] is not None and hl_lam[b] < LAMBDA_RICH))]
    v["lean_at_idle"] = bool(li)
    v["lean_at_load"] = bool(lh) if has_load else None
    # lean: True/False when the data decides it, None when it can't (no load phase and idle not lean)
    v["lean"] = True if (li or lh) else (False if has_load else None)
    v["idle_total_pct"] = {f"B{b}": ib[b] for b in banks}
    v["load_total_pct"] = {f"B{b}": hb[b] for b in banks}
    v["idle_lambda"] = {f"B{b}": il[b] for b in banks}

    # scope
    if len(banks) == 1:
        v["scope"] = "one_bank_engine"
    elif ib["1"] is not None and ib["2"] is not None and abs(ib["1"] - ib["2"]) >= BANK_GAP:
        v["scope"] = "bank_1" if ib["1"] > ib["2"] else "bank_2"
    else:
        v["scope"] = "both_banks"
    lam_gap = (len(banks) == 2 and il["1"] is not None and il["2"] is not None
               and abs(il["1"] - il["2"]) >= LAMBDA_GAP)
    if lam_gap and v["scope"] == "both_banks":
        v["scope"] = "bank_1" if il["1"] > il["2"] else "bank_2"
        r["notes"].append(f"Trims are close but λ isn't (B1 {il['1']:.2f}, B2 {il['2']:.2f}): bank "
                          f"{v['scope'][-1]} is running leaner than its trims show.")
    lean_banks = sorted(set(li) | set(lh))
    if len(banks) == 2 and lean_banks:
        # scope follows the lean bank(s): one lean bank names it; a λ-only lean bank the gaps point away from
        # (or both banks lean) is both banks
        if len(lean_banks) == 1:
            v["scope"] = f"bank_{lean_banks[0]}"
        elif any(b in lam_only for b in lean_banks):
            v["scope"] = "both_banks"
    lam_only_all = bool(lean_banks) and all(b in lam_only for b in lean_banks)

    def fmt(d):
        return ", ".join(f"B{b} {pct(d[b])}" for b in banks)

    lam_txt = ", ".join(f"B{b} {il[b]:.2f}" for b in banks if il[b] is not None)
    L.append(f"Warm idle: {fmt(ib)} total trim (extra fuel the computer adds)"
             + (f", λ {lam_txt}" if lam_txt else "") + f", MAF {ph['idle']['maf_gps']} g/s.")
    if lp["rows"] >= 10:
        hl = ", ".join(f"B{b} {hl_lam[b]:.2f}" for b in banks if hl_lam[b] is not None)
        where = f"At {lp['rpm']:.0f} RPM" if load_key == "hold_2500" else f"At cruise ({lp['rpm']:.0f} RPM)"
        L.append(f"{where}: {fmt(hb)}" + (f", λ {hl}" if hl else "") + ".")
    else:
        v["summary"] = ("No 2,500 RPM hold (10+ rows at 1,900–3,300 RPM, parked) and no steady cruise in this log, "
                        "so idle-only lean can't be told from lean everywhere. Run test B: 2 min idle, 60 s at "
                        "2,500, 2 min idle.")
        if li:
            v["summary"] = f"Lean at idle ({fmt(ib)}). " + v["summary"]
        L.insert(0, v["summary"])
        return r

    better = [b for b in li if hb[b] is not None and ib[b] - hb[b] >= LOAD_DROP and hb[b] <= NORMAL]
    if lam_only_all:
        # only λ says lean, the trims stay small: the leak-vs-fuel pattern of the trims doesn't apply
        v["pattern"] = "lambda_only_lean"
        v["confidence"] = "medium"
        where = "at idle and at " + load_name if li and lh else ("at idle" if li else f"at {load_name}")
        v["summary"] = (f"LEAN on wideband λ {where} on " + ", ".join(f"bank {b}" for b in lean_banks)
                        + " while the trims stay small: not normal. Check for an exhaust leak ahead of that upstream "
                        "sensor first, then the sensor itself, before treating it as a lean bank.")
    elif li and len(better) == len(li):
        v["pattern"] = "vacuum_leak"
        v["confidence"] = "high" if all(ib[b] > LEAN + 5 for b in li) else "medium"
        v["summary"] = (f"VACUUM LEAK pattern: lean at idle, near normal at {load_name}. Unmetered air matters most "
                        "at low airflow.")
    elif lh:
        v["pattern"] = "fuel_or_maf"
        worse = [b for b in lh if ib[b] is not None and hb[b] >= ib[b] - 5]
        v["confidence"] = "high" if worse else "medium"
        v["summary"] = (f"FUEL DELIVERY or MAF pattern: still lean at {load_name}"
                        + (" (as lean or leaner than idle)" if worse else "") +
                        ". Think weak pump/filter/regulator or a MAF reading low; a big leak can add to it.")
        if li and not worse:
            r["notes"].append(f"Lean at idle AND at {load_name}, but much better at {load_name}: possibly a leak plus a "
                              "fuel or MAF problem. Fix or rule out the leak first, then re-test.")
    elif li:
        v["pattern"] = "vacuum_leak"
        v["confidence"] = "low"
        v["summary"] = (f"Lean at idle and only somewhat better at {load_name}: most likely a vacuum leak. "
                        "Confirm with a spray test.")
    elif rich or rich_load:
        rb = sorted(set(rich) | set(rich_load))
        v["pattern"] = "rich"
        v["scope"] = "both_banks" if len(rb) == 2 else ("one_bank_engine" if len(banks) == 1 else f"bank_{rb[0]}")
        v["confidence"] = "medium"
        where = ("at idle and at " + load_name if rich and rich_load else "at idle" if rich
                 else f"at {load_name} ({fmt(hb)}), not at idle")
        v["summary"] = (f"RICH {where}: think purge stuck open (→ /evap-leak), a leaking injector, the coolant "
                        "sensor reading cold, or the MAF over-reading"
                        + (", or high fuel pressure (regulator)." if rich_load and not rich else "."))
    elif border or lam_gap:
        v["pattern"] = "borderline"
        if border:
            v["scope"] = "both_banks" if len(border) == 2 else ("one_bank_engine" if len(banks) == 1
                                                                 else f"bank_{border[0]}")
        v["lean"] = None
        v["confidence"] = "low"
        lam_txt2 = ", ".join(f"B{b} {il[b]:.2f}" for b in banks if il[b] is not None)
        v["summary"] = (f"BORDERLINE: trims or λ just outside normal (idle {fmt(ib)}"
                        + (f", λ {lam_txt2}" if lam_txt2 else "") + f"; {load_name} {fmt(hb)}). Not normal, "
                        "not a clear lean condition. Re-test fully warm; if trims creep past +15% or λ past 1.05 "
                        "at idle, look for a leak.")
    else:
        v["pattern"] = "normal"
        v["scope"] = None
        v["confidence"] = "high" if all(abs(ib[b] or 0) <= NORMAL for b in banks) else "medium"
        v["summary"] = f"Trims normal at idle and at {load_name}: no lean running in this test."
        blind = {b: [w for w, x in (("idle", ib[b]), (load_name, hb[b])) if x is None] for b in banks}
        blind = {b: w for b, w in blind.items() if w}
        if blind:
            # a bank with no usable trim at idle or under load (wideband dropouts, a dead sensor) wasn't judged
            # there: lean isn't ruled out for that bank, so this can't clear the converter gate
            v["lean"], v["confidence"] = None, "low"
            v["summary"] += " But " + "; ".join(f"B{b} has no usable trim at {' or '.join(w)}" for b, w in
                                                 blind.items()) + ", so lean isn't ruled out there."
    lam_blind = {}
    for b in banks:
        for w, st in (("idle", idle_b[b]), (load_name, (lp[f"B{b}"] or {}) if has_load else {})):
            if st.get("lambda_blind"):
                lam_blind.setdefault(b, []).append((w, st["lambda_blind"]))
    for b, ws in lam_blind.items():
        r["notes"].append(f"B{b} wideband λ was logged but none of it is usable at " + " and ".join(
            f"{w} ({why})" for w, why in ws) + ": that bank's mixture isn't judged by λ there.")
    if lam_blind and v["lean"] is not True and v["pattern"] != "inconclusive":
        # λ can't rule lean out for that bank: never a confident "not lean"
        v["lean"], v["confidence"] = None, "low"
        v["summary"] += (" But " + " and ".join(f"B{b}" for b in lam_blind)
                         + (" have" if len(lam_blind) > 1 else " has") + " no closed-loop λ to check, so lean isn't "
                         "ruled out.")
    if v["pattern"] in ("vacuum_leak", "fuel_or_maf"):
        if v["scope"] == "both_banks" and len(banks) == 2:
            v["summary"] += " Both banks alike: a shared cause (plenum/intake gasket, PCV, brake booster, MAP seal)."
        elif v["scope"] in ("bank_1", "bank_2"):
            bn = v["scope"][-1]
            v["summary"] += (f" Bank {bn} is leaner: a bank-{bn} cause (runner or port leak, injector, exhaust leak "
                             "ahead of its upstream O2 sensor).")
    if lam_only and v["pattern"] in ("vacuum_leak", "fuel_or_maf", "lambda_only_lean"):
        for b in lam_only:
            lams = ", ".join(f"{w} {x:.2f}" for w, x in (("idle", il[b]), (load_name, hl_lam[b])) if x is not None)
            r["notes"].append(f"B{b} reads lean on wideband λ ({lams}) while its trims stay small: that bank is "
                              "really lean, or air is getting in ahead of its upstream sensor (exhaust leak), or "
                              "the sensor reads lean. Check for an exhaust leak before that sensor first.")
    for b in banks:
        st = idle_b[b]
        if (st.get("stft_max") or 0) >= STFT_PINNED:
            lam = st["lambda"]
            r["notes"].append(f"B{b} short-term trim reaches {st['stft_max']:+.0f}% at idle, near its ceiling"
                              + (f"; λ {lam:.2f}: really lean, the correction has run out." if lam and lam > LAMBDA_LEAN
                                 else f"; λ {lam:.2f} says it still holds the mixture." if lam
                                 else " (no wideband λ to check)."))
    m, baro = ph["idle"].get("map_kPa"), med(x["baro"] for x in rows)
    if m is not None:
        r["notes"].append(f"Idle MAP {m:.0f} kPa" + (f" vs baro {baro:.0f} kPa" if baro else "")
                          + ((": good vacuum, so it's a small-to-medium leak, not a big one."
                              if v["pattern"] == "vacuum_leak" else ": good vacuum.") if m <= 40 else
                             ": weak vacuum at idle; a big leak, a stuck-open EGR/PCV, or a mechanical problem."))
    if li and rich:
        for b in rich:
            if b not in li:
                r["notes"].append(f"B{b} runs rich at idle ({pct(ib[b])}) while the other bank is lean: check that "
                                  "bank's injectors and upstream O2 sensor too.")
    if cold:
        found = v["pattern"]
        v["pattern"], v["confidence"] = "inconclusive", "low"
        v["lean"] = None          # a cold log decides nothing, lean or not; the summary says what it read
        v["summary"] = (f"Engine not warm (coolant {cool:.0f} °C at idle, needs ≥ {WARM_C} °C): no verdict. "
                        f"The trims read as '{found}', but cold enrichment changes the trims. Re-run test B warm.")
    elif cool is None and v["pattern"] != "inconclusive":
        # warmth unknown: a lean reading still stands (cold enrichment only hides lean), "not lean" doesn't
        if v["lean"] is False or v["pattern"] in ("normal", "borderline"):
            v["lean"], v["confidence"] = None, "low"
        elif v["confidence"] == "high":
            v["confidence"] = "medium"
        v["summary"] += " (No coolant reading: warmth not confirmed.)"
    if ph["idle_before"]["rows"] >= MIN_IDLE and ph["idle_after"]["rows"] >= MIN_IDLE:
        for b in banks:
            a, c = ((ph[k][f"B{b}"] or {}).get("total_pct") for k in ("idle_before", "idle_after"))
            if a is not None and c is not None and abs(a - c) >= 8:
                r["notes"].append(f"B{b} idle total changed from {pct(a)} before the hold to {pct(c)} after "
                                  "(the computer re-learned during the test); the verdict uses both.")
    L.insert(0, v["summary"])
    return r


# ------------------------------------------------------------------------------------- spray
def parse_marks(files):
    marks = []
    for f in files:
        for line in Path(f).read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            m = TIME_RE.search(line)
            if not m or line.upper().startswith("NOTE"):
                continue
            label = (line[:m.start()] + " " + line[m.end():]).strip(" -:\t") or "spray"
            marks.append({"wall": m.group(0) if len(m.group(1)) == 2 else "0" + m.group(0),
                          "s": secs(m.group(0)), "label": label, "file": Path(f).name})
    return sorted(marks, key=lambda x: x["s"])


def default_marks(log):
    d, day = Path(log).parent, log_date(log)
    return sorted(p for p in d.glob(f"{day}_*marks*.txt")) if day else []


def detect(rows, banks, wide):
    """Walk the rows in time order. Returns (per-row flags, hit events)."""
    maf_hist = deque()
    base = {f"{k}{b}": deque() for b in banks for k in ("lam", "stft")}
    recent = {k: deque() for k in base}          # clean rows in the last ONSET_S s: (t, drop)
    dist_until = last_dist = recover_until = -1e9
    run = {b: [] for b in banks}                 # rows of the current drop, per bank (since the last split)
    stretch = {b: [] for b in banks}             # every row since the drop last went under the threshold:
                                                 # the too-long limit counts from here, a split doesn't move it
    swing = {b: 0.0 for b in banks}              # the bank's normal peak-to-peak at rest (robust)
    # A bank "recovers" after a dropout (λ ≤ 0.5 or an STFT reset to 0, both blanked by normalize), a gap in
    # its readings, or (STFT-only) a fan/idle-up cycle: the trim restarts away from its level and drifts back
    # over ~10–15 s, which looks like a spray. The bank sits out until λ and STFT are back at (or cross) the
    # baseline they had before, or RECOVER_MAX_S passes (then the baseline starts over).
    rec = {b: None for b in banks}
    peak = {b: None for b in banks}             # deepest drop of the current run and the shallowest since
    long_drops = []                              # (t0, t1, bank) runs dropped as too long
    last_base = {b: {} for b in banks}
    seen = {b: None for b in banks}

    def start_rec(b, t):
        if rec[b] is None:
            rec[b] = {"t": t, "base": dict(last_base[b]), "sign": {}}
        else:
            rec[b]["t"] = t

    def recovered(b, x):
        st = rec[b]
        if x["t"] - st["t"] > RECOVER_MAX_S or not st["base"]:
            for k in (f"lam{b}", f"stft{b}"):
                base[k].clear()
            return True
        seen_any, ok = False, True
        for k, bk in st["base"].items():
            if x[k] is None:
                continue
            seen_any = True
            d = x[k] - bk
            sg = 1 if d > 0 else -1
            st["sign"].setdefault(k, sg)
            if abs(d) > (LDROP if k.startswith("lam") else SDROP) / 2 and sg == st["sign"][k]:
                ok = False
        return seen_any and ok

    for x in rows:
        t = x["t"]
        x["clean"] = False
        x["hit"] = []
        for b in banks:
            if x[f"stft{b}"] is None or (seen[b] is not None and t - seen[b] > GAP_S):
                start_rec(b, t)
            if x[f"stft{b}"] is not None:
                seen[b] = t
        if x["rpm"] is None or x["rpm"] > MAX_RPM or x["maf"] is None:
            dist_until, last_dist = t + SETTLE_S, t
            for b in banks:
                if not wide[b]:
                    start_rec(b, t)
            continue
        while maf_hist and maf_hist[0][0] < t - 20:
            maf_hist.popleft()
        ref = statistics.median(v for _, v in maf_hist) if len(maf_hist) >= 10 else None
        maf_hist.append((t, x["maf"]))
        if ref is not None and abs(x["maf"] - ref) > MAF_JUMP * ref:
            dist_until, last_dist = t + SETTLE_S, t
            for b in banks:
                if not wide[b]:
                    start_rec(b, t)      # wideband banks use the onset check below instead
        x["maf_ref"] = ref
        if t < dist_until or ref is None:
            run = {b: [] for b in banks}
            stretch = {b: [] for b in banks}
            continue
        x["clean"] = True
        x["base"] = {}
        resting = 0
        for b in banks:
            key = f"lam{b}" if wide[b] else f"stft{b}"
            thr = LDROP if wide[b] else SDROP
            if x[key] is None or (rec[b] is not None and not recovered(b, x)):
                run[b], stretch[b] = [], []
                resting += 1
                continue
            rec[b] = None
            for k in (f"lam{b}", f"stft{b}"):
                q = base[k]
                while q and q[0][0] < t - 4 * BASE_S:
                    q.popleft()
                near = [(tt, v) for tt, v in q if tt >= t - BASE_S]
                # the recent rows must span most of BASE_S: a few seconds of a trim that hunts slowly
                # (one cycle every ~6 s) give a median off by half its swing (λ on a wideband bank doesn't hunt so)
                full = len(near) >= MIN_BASE and (wide[b] or t - near[0][0] >= 0.75 * BASE_S)
                use = [v for _, v in near] if full else [v for _, v in q]
                x["base"][k] = statistics.median(use) if len(use) >= MIN_BASE else None
                if k == key and len(use) >= MIN_BASE:
                    srt = sorted(use)
                    swing[b] = srt[int(0.9 * (len(srt) - 1))] - srt[int(0.1 * (len(srt) - 1))]
                if x["base"][k] is not None and not run[b]:
                    last_base[b][k] = x["base"][k]
            bv, val = x["base"][key], x[key]
            drop = (bv - val) if bv is not None and val is not None else None
            rq = recent[key]
            while rq and rq[0][0] < t - ONSET_S:
                rq.popleft()
            is_hit = drop is not None and drop >= thr
            if is_hit and not run[b] and t - last_dist < SETTLE_S + ONSET_S:
                # just after an airflow jump, a drop must start from near-normal: a trim still recovering
                # from a fan cycle sits below its baseline without any spray
                is_hit = any(d < thr / 2 for _, d in rq)
            if drop is not None:
                rq.append((t, drop))
            if is_hit and stretch[b] and t - stretch[b][0]["t"] > (MAX_HIT_S if wide[b] else MAX_HIT_STFT_S):
                # too long for a spray: the level itself moved (λ wanders on some cars). Drop this "hit",
                # restart the baseline from here, and keep the window: a mark inside it reads MASKED, not
                # "no response" (a real response may be in there)
                for y in stretch[b]:
                    if b in y["hit"]:
                        y["hit"].remove(b)
                    y.pop("split", None)
                long_drops.append((stretch[b][0]["t"], t, b))
                for k in (f"lam{b}", f"stft{b}"):
                    base[k].clear()
                run[b], stretch[b], is_hit, recover_until = [], [], False, t
            # deepest drop of this bank's latest response and the shallowest since: it lives on a few seconds
            # past the run, so a repeat spray that starts just after the trim crossed back is still told apart
            pk = peak[b]
            if pk and t - pk["t"] > MERGE_S + 4:
                pk = peak[b] = None
            if is_hit:
                need = max(thr, 2 * swing[b])
                if pk and drop >= pk["low"] + need and pk["peak"] - pk["low"] >= need:
                    # recovered by a full threshold since its deepest point, then dropped again by as much:
                    # a second spray (a repeat 8–10 s later), even while the trim is still below its baseline.
                    # "As much" is at least twice the bank's normal swing at rest, so a trim that hunts ±5
                    # doesn't split one spray (or a level shift) into many
                    # The new spray starts at the recovery low, not at this row: the rows since then belong to it
                    new = [y for y in run[b] if y["t"] > pk["low_t"]]
                    (new or [x])[0]["split"] = True
                    run[b] = new or run[b][-1:]
                    pk = None
                if pk is None:
                    pk = peak[b] = {"peak": drop, "low": drop, "low_t": t, "t": t}
                if drop > pk["peak"]:
                    pk["peak"] = pk["low"] = drop
                    pk["low_t"] = t
                if drop < pk["low"]:
                    pk["low"], pk["low_t"] = drop, t
                pk["t"] = t
                run[b].append(x)
                stretch[b].append(x)
                if len(run[b]) >= 2:
                    x["hit"].append(b)
                recover_until = t + RECOVER_S
            else:
                run[b], stretch[b] = [], []
                if pk and drop is not None and drop < pk["low"]:
                    pk["low"], pk["low_t"] = drop, t
            if not is_hit and t >= recover_until:
                for k in (f"lam{b}", f"stft{b}"):
                    if x[k] is not None:
                        base[k].append((t, x[k]))
        if resting == len(banks):
            x["clean"] = False                       # every bank is recovering: nothing could show here
    # group hit rows into events
    events, cur, split_at, pending = [], None, None, False
    for x in rows:
        if x.get("split") and (split_at is None or x["t"] - split_at > MERGE_S):
            split_at, pending = x["t"], True     # one new event per repeat spray, not one per bank
        if not x["hit"]:
            continue
        if cur and x["t"] - cur["rows"][-1]["t"] <= MERGE_S and not pending:
            cur["rows"].append(x)
        else:
            cur = {"rows": [x]}
            events.append(cur)
        pending = False
    out = [summarize(e["rows"], rows, banks, wide) for e in events]
    # a small λ dip that the short-term trim didn't answer is sensor noise, not cleaner being drawn in;
    # λ falling while an unpinned STFT rises is the trim recovering, not a spray
    return [e for e in out if (e["grade"] != "small" or e["corroborated"]) and not e["contradicted"]], long_drops


def summarize(hits, rows, banks, wide):
    t0, t1 = hits[0]["t"], hits[-1]["t"]
    win = [x for x in rows if t0 - 1.5 <= x["t"] <= t1 + 2 and x.get("clean")]
    first = hits[0]
    ev = {"t_s": round(t0, 1), "wall": first["wall"], "s": first["s"], "secs": round(t1 - t0 + 0.4, 1),
          "banks": sorted({b for x in hits for b in x["hit"]}), "maf_ref_gps": round(first["maf_ref"], 2),
          "maf_range_gps": [min(x["maf"] for x in win), max(x["maf"] for x in win)],
          "rpm_base": med(x["rpm"] for x in rows if t0 - 10 <= x["t"] < t0 and x.get("clean")),
          "rpm_max": max(x["rpm"] for x in win)}
    strength = 0.0
    for b in banks:
        d = {}
        for k, thr in ((f"lam{b}", LDROP), (f"stft{b}", SDROP)):
            bv = first["base"].get(k)
            vals = [x[k] for x in win if x[k] is not None]
            if bv is None or not vals:
                continue
            lo = min(vals)
            d[k[:-1]] = {"base": round(bv, 3), "min": lo, "drop": round(bv - lo, 3)}
            if b in ev["banks"] and k.startswith("lam" if wide[b] else "stft"):
                strength = max(strength, (bv - lo) / thr)
        ev[f"B{b}"] = d
    b0 = ev["banks"][0]
    k0 = f"lam{b0}" if wide[b0] else f"stft{b0}"
    deep = min((x for x in win if x[k0] is not None), key=lambda x: x[k0], default=first)
    ev["peak_wall"] = deep["wall"]
    ev["strength"] = round(strength, 1)
    # the controller answers a real rich dip by pulling short-term trim down on a bank that dipped
    # (STFT-only banks: the hit itself is the trim's answer)
    ev["corroborated"] = any(not wide[b] or ev[f"B{b}"].get("stft", {}).get("drop", 0) >= SDROP / 2
                             for b in ev["banks"])

    def rising(b):
        s = ev[f"B{b}"].get("stft")
        return bool(wide[b] and s and s["base"] < STFT_PINNED and s["min"] >= s["base"] + 2)
    ev["contradicted"] = all(rising(b) for b in ev["banks"])
    ev["grade"] = "strong" if strength >= 2.5 else "clear" if strength >= 1.5 else "small"
    return ev


def ev_text(ev, banks, wide):
    parts = []
    for b in ev["banks"]:
        d = ev.get(f"B{b}", {})
        if "lam" in d:
            parts.append(f"λ{b} {d['lam']['base']:.2f} → {d['lam']['min']:.2f}")
        if "stft" in d:
            parts.append(f"STFT{b} {d['stft']['base']:+.0f} → {d['stft']['min']:+.0f}%")
    other = [b for b in banks if b not in ev["banks"]]
    for b in other:
        d = ev.get(f"B{b}", {})
        k = "lam" if wide[b] else "stft"
        if k in d and d[k]["drop"] > 0:
            parts.append(f"(B{b} {'λ' if k == 'lam' else 'STFT'} −{d[k]['drop']:.2f})" if k == "lam"
                         else f"(B{b} STFT −{d[k]['drop']:.0f})")
    rpm = ""
    if ev["rpm_base"] is not None:
        rpm = f", RPM {ev['rpm_max'] - ev['rpm_base']:+.0f}"
    deep = f" (deepest {ev['peak_wall']})" if ev.get("peak_wall") and (secs(ev["peak_wall"]) - (ev["s"] or 0)) % 86400 >= 3 else ""
    return (f"{ev['wall'] or ev['t_s']}{deep}: {ev['grade'].upper()} hit, bank {' and '.join(ev['banks'])}: "
            f"{', '.join(parts)}; MAF steady {ev['maf_range_gps'][0]:.2f}–{ev['maf_range_gps'][1]:.2f} g/s{rpm}.")


def analyse_spray(path, mark_files=None):
    cols, rows, pick = load(path)
    banks = [b for b in "12" if pick[f"stft{b}"] and sum(x[f"stft{b}"] is not None for x in rows) >= 10]
    wide = {b: bool(pick[f"lam{b}"]) and sum(lam_ok(x[f"lam{b}"]) for x in rows) >= len(rows) * 0.5 for b in banks}
    r = {"kind": "lean_check.spray", "version": 1, "log": str(path), "rows": len(rows), "lines": [], "notes": [],
         "banks": banks, "mode": "wideband" if banks and all(wide.values()) else
         "stft" if banks and not any(wide.values()) else "mixed"}
    v = r["verdict"] = {"hits": 0, "strongest": None, "summary": ""}
    L = r["lines"]
    if not banks or len(rows) < 30:
        v["summary"] = "No short-term trim (or under 30 rows) in this log: nothing to judge."
        L.append(v["summary"])
        return r
    if rows[-1]["t"] - rows[0]["t"] > 0:
        r["rate_hz"] = round(len(rows) / (rows[-1]["t"] - rows[0]["t"]), 1)
    events, long_drops = detect(rows, banks, wide)
    r["long_drops"] = [{"from_s": round(a, 1), "to_s": round(c, 1), "bank": b} for a, c, b in long_drops]
    clean = sum(1 for x in rows if x.get("clean"))
    r["clean_pct"] = round(100 * clean / len(rows))
    r["events"] = events
    v["hits"] = len(events)
    if events:
        best = max(events, key=lambda e: e["strength"])
        v["strongest"] = {"wall": best["wall"], "t_s": best["t_s"], "banks": best["banks"], "grade": best["grade"]}
    how = ("wideband λ" if r["mode"] == "wideband" else "short-term trim (no wideband λ)" if r["mode"] == "stft"
           else "λ where the bank has it, short-term trim elsewhere")
    w0, w1 = rows[0]["wall"], rows[-1]["wall"]
    L.append(f"Spray test {w0}–{w1} ({(rows[-1]['t'] - rows[0]['t']) / 60:.1f} min), judged on {how}, "
             f"{len(banks)} bank{'s' if len(banks) > 1 else ''}; {r['clean_pct']}% of rows usable "
             "(the rest are fan/idle-up cycles, throttle or settling).")
    if r.get("rate_hz") is not None and r["rate_hz"] < 1.5:
        r["notes"].append(f"Only {r['rate_hz']} rows/s: a short spray response can fall between rows. "
                          "Hold each spray 2–3 s and wait 10 s between spots.")
    if r["mode"] != "wideband":
        r["notes"].append("Without wideband λ a pinned short-term trim (near +50%) can't move: a hit may only show "
                          "on the other bank, or not at all. Lower STFT drops (5–8 points) right after a spray "
                          "are worth a repeat spray.")

    # marks
    files = list(mark_files or []) or default_marks(path)
    marks = parse_marks(files) if files else []
    s0, s1 = rows[0]["s"], rows[-1]["s"]
    if s0 is not None and s1 is not None and s1 >= 86400:
        # the log runs past midnight: a mark before noon is on its second day
        marks = sorted(({**m, "s": m["s"] + 86400} if m["s"] < 43200 else m for m in marks), key=lambda m: m["s"])
    inside = [m for m in marks if s0 is not None and s1 is not None and s0 - 5 <= m["s"] <= s1 + 5]
    r["marks_files"] = sorted({m["file"] for m in inside})
    if mark_files and not inside:
        r["notes"].append(f"{len(marks)} marks in {', '.join(Path(f).name for f in files)}, none inside this "
                          "log's time range.")
    # Each event belongs to at most one mark, so an aim-away / neighbor spray can't borrow the hit of the spray
    # before it. Pass 1: hits a few seconds after a mark (in mark order). Pass 2, for marks still empty and not
    # masked by a fan cycle: an unclaimed hit up to 30 s before (hand-written marks are often late).
    def pick(cands, i):
        ev = next((e for e in cands if "mark_i" not in e), None)
        if ev:
            ev["mark_i"] = i
        return ev

    res_l, chosen = [], {}
    for i, m in enumerate(inside):
        win = [x for x in rows if x.get("s") is not None and m["s"] <= x["s"] <= m["s"] + MARK_AFTER_S]
        used = sum(1 for x in win if x.get("clean"))
        # a drop too long to call a spray covers the window: can't say "no response" there
        in_long = any(a <= x["t"] <= c for x in win for a, c, _ in long_drops)
        res_l.append({"wall": m["wall"], "label": m["label"],
                      "_masked": not win or used < len(win) * MASK_OK or in_long,
                      "_used": f"{used}/{len(win)}", "_long": in_long})
        chosen[i] = pick([e for e in events if e.get("s") is not None
                          and m["s"] - 3 <= e["s"] <= m["s"] + MARK_AFTER_S + 5], i)
    for i, m in enumerate(inside):
        if chosen[i] is None and not res_l[i]["_masked"]:
            chosen[i] = pick([e for e in reversed(events) if e.get("s") is not None
                              and m["s"] - MARK_S <= e["s"] < m["s"] - 3], i)
    r["marks"] = []
    for i, m in enumerate(inside):
        res, ev = res_l[i], chosen[i]
        masked, used, in_long = res.pop("_masked"), res.pop("_used"), res.pop("_long")
        if ev:
            ev["mark"] = m["label"]
            res.update(result="hit", grade=ev["grade"], event_wall=ev["wall"], lag_s=ev["s"] - m["s"])
        else:
            # still inside the previous hit (a repeat while the trim hasn't come back): can't be told apart
            inside_hit = any(e.get("s") is not None and e["s"] < m["s"] <= e["s"] + e["secs"] for e in events)
            res["result"] = "masked" if masked or inside_hit else "no_response"
            res["usable_rows"] = used
            if masked or inside_hit:
                res["why"] = "long_drop" if in_long else "airflow" if masked else "inside_hit"
        r["marks"].append(res)
    for e in events:
        e.pop("mark_i", None)

    for ev in events:
        L.append(ev_text(ev, banks, wide) + (f" [mark: {ev['mark']}]" if ev.get("mark") else ""))
    if r["marks"]:
        L.append("By mark:")
        for m in r["marks"]:
            if m["result"] == "hit":
                lag = m["lag_s"]
                when = f"{lag:+d} s" + (" (mark written late?)" if lag < -5 else "")
                L.append(f"  {m['wall']} {m['label']}: HIT ({m['grade']}) at {m['event_wall']}, {when}")
            elif m["result"] == "masked":
                why = {"long_drop": "the trim stayed low too long to judge: a level change, or sprays run together",
                       "inside_hit": "the trim was still down from the hit before; wait ~20 s between sprays",
                       }.get(m.get("why"), "fan/idle-up cycle or throttle covered it")
                L.append(f"  {m['wall']} {m['label']}: MASKED ({why}): spray again")
            else:
                L.append(f"  {m['wall']} {m['label']}: no response")
    if events:
        strong = [e for e in events if e["grade"] != "small"]
        v["summary"] = (f"{len(events)} hit{'s' if len(events) > 1 else ''} with MAF steady"
                        + (f", {len(strong)} clear or strong" if strong else ", all small")
                        + f". Strongest at {v['strongest']['wall']} (bank {' and '.join(v['strongest']['banks'])}). "
                        "Confirm each spot with a repeat spray, then rule out spray drift before naming a part.")
    else:
        v["summary"] = ("No hits: no rich dip with MAF steady anywhere in this log. Sprayed spots look sealed "
                        "(or a pinned trim hid it); next: other joints, or a shop smoke test.")
    L.insert(0, v["summary"])
    return r


# ------------------------------------------------------------------------------------- mark
def add_mark(label, at=None, d=None):
    d = Path(d or Path.cwd())
    now = dt.datetime.now()
    when = at or now.strftime("%H:%M:%S")
    if not TIME_RE.fullmatch(when):
        sys.exit(f"--at wants HH:MM:SS, got {when!r}")
    (d / "logs").mkdir(exist_ok=True)
    f = d / "logs" / f"{now:%Y-%m-%d}_spray_marks.txt"
    with f.open("a", encoding="utf-8") as fh:
        fh.write(f"{when} {label}\n")
    print(f"MARK {when} {label}  → {f.relative_to(d) if f.is_relative_to(d) else f}")
    return f


# ------------------------------------------------------------------------------------- output
def jdump(r):
    print(json.dumps(r, indent=2, default=str, ensure_ascii=False))


def print_trims(r):
    print(f"Fuel trims, idle vs {'cruise' if r['verdict'].get('load_phase') == 'cruise' else '2,500'} (test B): {Path(r['log']).name}")
    for line in r["lines"]:
        print(f"• {line}")
    v = r["verdict"]
    print(f"\nVerdict: {v['pattern']}  scope: {v['scope']}  lean: {v['lean']}  confidence: {v['confidence']}")
    ph = r.get("phases") or {}
    if ph:
        print(f"  {'phase':12s} {'rows':>4s} {'secs':>5s} {'rpm':>5s} {'maf':>5s} {'map':>4s} "
              f"{'B1 tot/st/lt %':>16s} {'B2 tot/st/lt %':>16s} {'λ B1/B2':>11s}")
        for k, s in ph.items():
            if not s["rows"]:
                continue

            def b(x):
                if not s.get(x):
                    return "-"
                return "/".join("-" if s[x][k2] is None else f"{s[x][k2]:+.0f}" for k2 in ("total_pct", "stft_pct", "ltft_pct"))

            lam = "/".join("-" if not s.get(x) or s[x]["lambda"] is None else f"{s[x]['lambda']:.2f}" for x in ("B1", "B2"))
            print(f"  {k:12s} {s['rows']:4d} {s.get('secs') or 0:5.0f} {s.get('rpm') or 0:5.0f} "
                  f"{s.get('maf_gps') or 0:5.1f} {s.get('map_kPa') or 0:4.0f} {b('B1'):>16s} {b('B2'):>16s} {lam:>11s}")
    for n in r["notes"]:
        print(f"  Note: {n}")


def print_spray(r):
    print(f"Spray test: {Path(r['log']).name}")
    for line in r["lines"]:
        print(line if line.startswith("  ") else f"• {line}")
    if r.get("marks_files"):
        print(f"  Marks: {', '.join(r['marks_files'])}")
    for n in r["notes"]:
        print(f"  Note: {n}")


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("trims", help="test B verdict (warm idle → 2,500 → idle)")
    t.add_argument("paths", nargs="*", help="[vehicle dir] [log.csv]")
    t.add_argument("--json", action="store_true")
    s = sub.add_parser("spray", help="spray-test hits (and per-mark results)")
    s.add_argument("paths", nargs="*", help="[vehicle dir] [log.csv]")
    s.add_argument("--marks", action="append", metavar="FILE", help="marks file(s): HH:MM:SS label per line")
    s.add_argument("--json", action="store_true")
    m = sub.add_parser("mark", help="append HH:MM:SS LABEL to logs/YYYY-MM-DD_spray_marks.txt")
    m.add_argument("label", nargs="+")
    m.add_argument("--at", metavar="HH:MM:SS")
    m.add_argument("--dir", help="vehicle dir (default: current dir)")
    a = ap.parse_args(argv)
    if a.cmd == "mark":
        add_mark(" ".join(a.label), a.at, resolve_dir(a.dir) if a.dir else None)
        return
    if a.cmd == "trims":
        f = pick_log(a.paths, ("2500",), "run test B first: `./diag <vehicle> obd_log warm_idle_2500 330`")
        r = analyse_trims(f)
        jdump(r) if a.json else print_trims(r)
    else:
        f = pick_log(a.paths, ("leak_hunt", "spray"),
                     "run `./diag <vehicle> leak_hunt 20` (wideband) or `obd_log spray_hunt 1200` first")
        marks = []
        for mf in a.marks or []:
            p = Path(mf).expanduser()
            if not p.exists() and (f.parent / p.name).exists():
                p = f.parent / p.name
            if not p.exists():
                sys.exit(f"no such marks file: {mf}")
            marks.append(p)
        r = analyse_spray(f, marks)
        jdump(r) if a.json else print_spray(r)


if __name__ == "__main__":
    main()
