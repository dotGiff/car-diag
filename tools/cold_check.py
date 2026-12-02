#!/usr/bin/env python3
"""Cold-start verdict from a saved obd_log CSV. Read-only: never talks to the adapter, never speaks.

    ./diag run cold_check <dir> [log.csv] [--warm WARM.csv] [--json]
    ./diag <vehicle> cold_check [log.csv] [--warm WARM.csv] [--json]

<dir> is a vehicle directory (vehicles/2012-ford-fusion, a name under vehicles/, or omitted when run
from inside it). Default log: the newest logs/*cold*start*.csv (never *_annotated.csv). Safe to run on a
log that is still being written.

Plain-language verdict first, details below:
  start     was the start captured? key-on rows before the crank (best), or the engine was already running
            at the first row (then say so plainly; PID 0x1F run time, when logged, says for how long)
  soak      coolant vs intake air before the crank: within ~8 °C = truly cold
  crank     approximate crank time and any stall (rows are ~0.5 s apart, slow PIDs ~2 s)
  rpm       flare peak after the start and how long it took to settle
  coolant   warm-up rate, time to 80/85 °C, where it levelled off (stalls in the 70s °C = thermostat stuck
            open), still rising at the end (too short to judge), or too hot
  loop      time to closed loop: PID 0x03 when logged, else inferred from short-term trim starting to move
  trims/λ   per bank (total = STFT + LTFT) and wideband λ, by phase: cold (<60 °C), warming (60–80 °C),
            warm (≥80 °C), compared with --warm (a warm-idle log) when given. Lean = over +15% or λ over 1.05;
            borderline = +10 to +15% or λ 1.03–1.05; within normal = ±10% and λ in band
  volts     resting volts at key-on (before the crank) and charging volts running
Thresholds follow CLAUDE.md "Analysis rules" and the /cold-start skill. Stdlib only.
"""
import argparse
import csv
import json
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from scorecard import resolve_dir  # noqa: E402  (stdlib-only module, same folder)

RUNNING = 400        # rpm: engine running
CRANKING = 50        # rpm: starter turning
COLD_MAX = 40        # °C coolant at key-on: above this it's not a cold start in any sense
WARM_START = 60      # °C coolant at the first row: a warm restart, not a cold start
SOAK_GAP = 8         # °C coolant − intake air at key-on: within this = fully soaked
WARM = 80            # °C: warm phase
NORMAL = 85          # °C: normal operating temperature reached
HOT = 105            # °C
LEAN = 15.0          # % total trim
NORMAL_TRIM = 10.0
RICH = -10.0
STFT_PINNED = 45.0
BANK_GAP = 10.0      # % points between banks
LAMBDA_LEAN, LAMBDA_RICH = 1.05, 0.97
LAMBDA_HI = 1.03     # closed loop hovers 0.97–1.03: 1.03–1.05 is borderline lean
LOOP_OK, LOOP_SLOW = 60, 120   # s to closed loop


def fnum(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def cf(c):
    return f"{c:.0f} °C / {c * 9 / 5 + 32:.0f} °F"


def med(vals, digits=2):
    """Median of the non-None values, rounded to `digits` (None = unrounded: compare thresholds on that)."""
    vals = [v for v in vals if v is not None]
    if not vals:
        return None
    m = statistics.median(vals)
    return m if digits is None else round(m, digits)


def round_floats(x, digits=2):
    """A copy of a JSON-ish structure with every float rounded for output (thresholds use the raw values)."""
    if isinstance(x, float):
        return round(x, digits)
    if isinstance(x, dict):
        return {k: round_floats(v, digits) for k, v in x.items()}
    if isinstance(x, list):
        return [round_floats(v, digits) for v in x]
    return x


def pct(v):
    return "n/a" if v is None else f"{v:+.0f}%"


def load_rows(path, no_fill=()):
    """Rows as dicts of floats, slow PIDs forward-filled (read ~1 row in 4). A partly written last line
    (log still running) is dropped. Columns in `no_fill` are not carried forward: a blank cell reads None."""
    with open(path, newline="", encoding="utf-8", errors="replace") as f:
        rdr = csv.reader(f)
        cols = next(rdr, [])
        raw = [r for r in rdr if r]
    if raw and len(raw[-1]) < len(cols):
        raw = raw[:-1]
    rows, last = [], {}
    for r in raw:
        for c in no_fill:
            last.pop(c, None)                    # a short row leaves these unread, not carried forward
        for c, v in zip(cols, r):
            if c == "wall":
                if v:
                    last[c] = v
                continue
            x = fnum(v)
            if x is not None or c in no_fill:
                last[c] = x
        rows.append(dict(last))
    return cols, rows


def newest_cold_log(d):
    hits = [p for p in (d / "logs").glob("*.csv")
            if "cold" in p.name.lower() and "start" in p.name.lower() and not p.name.endswith("_annotated.csv")]
    return max(hits, key=lambda p: (p.stat().st_mtime, p.name)) if hits else None


def pick(paths, finder=None, missing=None):
    """[dir] [file] in either order; dir defaults to the current directory. With no file, `finder(dir)`
    picks the log (default: the newest cold-start log); `missing` is the error text ({d} = the dir)."""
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
        f = (finder or newest_cold_log)(d)
        if f is None:
            sys.exit(missing.format(d=d) if missing else f"no logs/*cold*start*.csv in {d}: run `./diag <vehicle> obd_log cold_start 900 --wait "
                     f"--cue \"Logging. Start the engine.\"` first (see /cold-start)")
    if not f.exists():
        sys.exit(f"no such log: {f}")
    return f


def bank_stats(rows, closed_only=False):
    """Medians per bank over rows: total trim, STFT, LTFT, λ (only plausible wideband values)."""
    out = {"rows": len(rows)}
    if rows:
        out["secs"] = round(rows[-1]["t_s"] - rows[0]["t_s"], 1)
        out["rpm"] = med(r.get("rpm") for r in rows)
        out["maf_gps"] = med(r.get("maf_gps") for r in rows)
        out["coolant_C"] = [rows[0].get("coolant_C"), rows[-1].get("coolant_C")]
    for b in ("1", "2"):
        s = [r.get(f"stft{b}_pct") for r in rows]
        lt = [r.get(f"ltft{b}_pct") for r in rows]
        tot = [a + c for a, c in zip(s, lt) if a is not None and c is not None]
        lam = [r.get(f"b{b}s1_lambda") for r in rows]
        lam = [x for x in lam if x is not None and 0.5 < x < 1.9]
        # unrounded: the trim/λ thresholds compare these; analyse rounds r["phases"] for output
        out[f"B{b}"] = {"total_pct": med(tot, None), "stft_pct": med(s, None), "ltft_pct": med(lt, None),
                        "stft_max": max((x for x in s if x is not None), default=None),
                        "lambda": med(lam, None)}
    return out


def coolant_curve(cl):
    """Warm-up curve from [(seconds since start, coolant °C), ...] (running rows only). None when there
    are under 30 s of data. `thermostat` is the verdict code that cooling_check shares:
    too_hot (peak over HOT), holds (reached 85 °C and held within 3 °C over the last 3 min),
    levelled_low (levelled off under 80 °C after 8+ min: stuck open), warming (still rising), unclear."""
    if not cl or cl[-1][0] - cl[0][0] < 30:
        return None
    c_start, c_end = cl[0][1], cl[-1][1]
    c_max = max(c for _, c in cl)
    span = cl[-1][0] - cl[0][0]
    cut = next((t for t, c in cl if c >= WARM), None)
    t5 = min(300.0, cut if cut is not None else span, span)
    c5 = next((c for t, c in cl if t >= t5), c_end)
    rate = (c5 - c_start) / (t5 / 60) if t5 >= 60 else None
    last3 = [c for t, c in cl if t >= cl[-1][0] - 180]
    rise3 = (last3[-1] - last3[0]) if len(last3) > 1 else None
    to80 = next((t for t, c in cl if c >= WARM), None)
    to85 = next((t for t, c in cl if c >= NORMAL), None)
    if c_max > HOT:
        th = "too_hot"
    elif c_max >= NORMAL and rise3 is not None and abs(rise3) <= 3 and span >= 240 and c_end >= NORMAL - 3:
        th = "holds"
    elif c_max < WARM and span >= 480 and rise3 is not None and rise3 <= 1:
        th = "levelled_low"
    elif rise3 is not None and rise3 > 1:
        th = "warming"
    else:
        th = "unclear"
    slow = rate is not None and rate < 1.5 and c_max < WARM and span >= 300
    return {"start_C": c_start, "end_C": c_end, "max_C": c_max, "rate_C_per_min": rate and round(rate, 1),
            "to_80C_s": to80, "to_85C_s": to85, "rise_last_3min_C": rise3, "minutes": round(span / 60, 1),
            "thermostat": th, "slow_warmup": slow}


def coolant_message(c):
    """The plain-language coolant line for a coolant_curve() result."""
    c_start, c_end, c_max, rate = c["start_C"], c["end_C"], c["max_C"], c["rate_C_per_min"]
    msg = (f"Coolant {c_start:.0f} → {c_end:.0f} °C ({c_start * 9 / 5 + 32:.0f} → {c_end * 9 / 5 + 32:.0f} °F) "
           f"in {c['minutes']:.1f} min")
    if rate is not None:
        msg += f", {rate:.1f} °C/min early on"
    if c["to_85C_s"] is not None and c_start < NORMAL:
        msg += f"; reached 85 °C at {c['to_85C_s'] / 60:.1f} min"
    th = c["thermostat"]
    if th == "too_hot":
        msg += f". TOO HOT: peaked at {cf(c_max)}. Shut it off and let it cool; never open a hot radiator cap."
    elif th == "holds":
        msg += f" and held about {c_end:.0f} °C: the thermostat opens and holds normally."
    elif th == "levelled_low":
        msg += (f". LEVELLED OFF at about {c_max:.0f} °C, below normal (85–95 °C): thermostat likely stuck "
                "open (P0128 territory). Confirm on a 10+ min drive (/cooling): a stuck-open one drops further at "
                "cruise.")
    elif th == "warming":
        msg += (f"; still warming when the log ended, so the thermostat can't be judged yet "
                "(at idle it can take 10–20 min to reach 85 °C; a short drive is faster).")
    else:
        msg += "."
    if c["slow_warmup"]:
        msg += (" Warm-up is slow (under 1.5 °C/min at idle): a cold day, or the thermostat open too early "
                "(/cooling).")
    return msg


def is_closed(r):
    v = r.get("fuel_sys")
    return v is not None and bool(int(v) & (2 | 16))   # 16 = closed loop with an O2 sensor fault


def analyse(path, warm_path=None):
    cols, rows = load_rows(path)
    r = {"log": str(path), "columns": cols, "rows": len(rows), "verdict": [], "notes": []}
    rows = [x for x in rows if x.get("t_s") is not None]
    if len(rows) < 3:
        r["verdict"].append("Too few rows to judge (the logger may still be starting).")
        return r
    V = r["verdict"]
    has = {c: any(x.get(c) is not None for x in rows) for c in
           ("fuel_sys", "run_s", "iat_C", "module_V", "speed_kph", "b1s1_lambda", "stft2_pct")}
    r["has"] = has
    first = rows[0]
    t0 = first["t_s"]
    i_run = next((i for i, x in enumerate(rows) if (x.get("rpm") or 0) >= RUNNING), None)
    r["duration_s"] = round(rows[-1]["t_s"] - t0, 1)

    # ---------------------------------------------------------------- start / soak
    pre = rows[:i_run] if i_run else []
    base = pre[-1] if pre else first
    cool0, iat0 = base.get("coolant_C"), base.get("iat_C")
    st = r["start"] = {"first_row_wall": first.get("wall"), "first_rpm": first.get("rpm"),
                       "coolant_C": cool0, "iat_C": iat0}
    if i_run is None:
        st["kind"] = "no_start"
        V.append(f"No start in this log: RPM never reached {RUNNING} ({r['duration_s']:.0f} s of key-on data). "
                 "Crank only after the logger's cue; if it cranked and didn't start, that's the finding.")
    elif i_run == 0:
        st["kind"] = "already_running"
        run_s = next((x.get("run_s") for x in rows[:6] if x.get("run_s") is not None), None)
        ago = ""
        if run_s is not None and run_s > 0:
            st["running_for_s"] = run_s
            ago = f" It had been running about {run_s:.0f} s (PID 0x1F)."
        if cool0 is not None and cool0 >= WARM_START:
            st["kind"] = "warm"
            V.append(f"NOT A COLD START: the engine was running and already warm at the first row "
                     f"(coolant {cf(cool0)}).{ago} Use this log for warm-idle numbers, not the cold start.")
        else:
            V.append(f"START NOT CAPTURED: the engine was already running at the first row "
                     f"({first.get('rpm', 0):.0f} RPM, coolant {cf(cool0) if cool0 is not None else '?'}"
                     f"{f' vs intake air {cf(iat0)}' if iat0 is not None else ''}).{ago} The logger started after "
                     "the engine, so cranking, flare and time to closed loop can't be judged; the warm-up "
                     "and trims below still count.")
    else:
        st["kind"] = "captured"
        st["start_t_s"] = round(rows[i_run]["t_s"] - t0, 1)
        st["start_wall"] = rows[i_run].get("wall")
        i_crank = next((i for i in range(i_run) if (rows[i].get("rpm") or 0) >= CRANKING), i_run)
        crank = rows[i_run]["t_s"] - rows[i_crank]["t_s"]
        st["crank_s"] = round(crank, 1)
        soak = ""
        if cool0 is not None and iat0 is not None:
            gap = cool0 - iat0
            st["soak_gap_C"] = gap
            if cool0 >= WARM_START:
                st["kind"] = "warm"
                soak = f"NOT A COLD START: coolant was already {cf(cool0)} at key-on."
            elif cool0 > COLD_MAX or gap > SOAK_GAP:
                st["soaked"] = False
                soak = (f"Partly warm: coolant {cf(cool0)} vs intake air {cf(iat0)} at key-on (more than "
                        f"{SOAK_GAP} °C apart), so the engine hadn't fully cooled. A 6+ h soak gives a truer test.")
            else:
                st["soaked"] = True
                soak = f"Truly cold: coolant {cf(cool0)} ≈ intake air {cf(iat0)} at key-on."
        crank_txt = (f"cranked about {crank:.1f} s" if crank >= 0.5 else "started within one sample (< 1 s crank)")
        long = crank > 3
        V.append(f"Start captured at {st['start_wall'] or st['start_t_s']}: {crank_txt}"
                 f"{' (LONG crank: over 3 s)' if long else ''}. {soak}".strip())
        if pre and has["module_V"]:
            rest = med(x.get("module_V") for x in pre)
            st["rest_V"] = rest
            if rest is not None:
                ok = "good" if rest >= 12.4 else "OK" if rest >= 12.2 else "LOW: charge or test the battery"
                r["notes"].append(f"Key-on battery {rest:.2f} V before the crank ({ok}; key-on reads a little "
                                  "under true rest). The cranking dip is between volt reads (every ~4th row), "
                                  "so it isn't measured.")

    run = rows[i_run:] if i_run is not None else []
    if not run:
        return r
    ts = run[0]["t_s"]
    for x in run:
        x["since"] = x["t_s"] - ts

    # stalls / shut-off
    off = [i for i, x in enumerate(run) if (x.get("rpm") or 0) < CRANKING]
    if off:
        i = off[0]
        tail_off = all((x.get("rpm") or 0) < CRANKING for x in run[i:])
        if tail_off:
            r["notes"].append(f"Engine shut off {run[i]['since']:.0f} s after the start; rows after that are key-on only.")
            run = run[:i]
        else:
            r["stall_s"] = round(run[i]["since"], 1)
            V.append(f"STALLED {run[i]['since']:.0f} s after the start (RPM fell to {run[i].get('rpm', 0):.0f}) "
                     "and restarted. Cold stalling points to a vacuum leak, idle air control, or purge stuck open.")
            run = [x for x in run if (x.get("rpm") or 0) >= RUNNING]
    if not run:
        return r
    r["running_s"] = round(run[-1]["since"], 1)
    if r["running_s"] < 180:
        r["notes"].append(f"Short log: only {r['running_s']:.0f} s of running. 10–15 min at idle shows the "
                          "warm-up curve and the thermostat; 3 min is the minimum for trims.")
    idle = [x for x in run if (x.get("speed_kph") or 0) < 2] if has["speed_kph"] else run
    if len(idle) < len(run) * 0.8:
        r["notes"].append(f"The car moved during this log ({len(run) - len(idle)} rows above 0 mph); phases below "
                          "use the stationary rows only.")

    # ---------------------------------------------------------------- rpm
    if st["kind"] == "captured":
        early = [x for x in run if x["since"] <= 20]
        peak = max(early, key=lambda x: x.get("rpm") or 0)
        tail = [x.get("rpm") for x in idle if x["since"] >= run[-1]["since"] - 60]
        settle_to = med(tail)
        settled = None
        if settle_to:
            for i, x in enumerate(idle):
                if x["since"] < peak["since"]:
                    continue
                w = [y.get("rpm") or 0 for y in idle[i:i + 5]]
                if len(w) == 5 and statistics.median(w) <= settle_to + 100:
                    settled = x["since"]
                    break
        r["rpm"] = {"peak": peak.get("rpm"), "peak_at_s": round(peak["since"], 1), "end_idle": settle_to,
                    "settled_s": settled}
        txt = f"Idle flare to {peak.get('rpm', 0):.0f} RPM"
        if r["running_s"] < 120:
            settled = r["rpm"]["settled_s"] = None
            txt += f", {run[-1].get('rpm', 0):.0f} RPM when the log ended ({r['running_s']:.0f} s: too short to see it settle)."
        elif settled is not None:
            txt += f", settled to about {settle_to:.0f} RPM after {settled:.0f} s."
        else:
            txt += (f", still above the {settle_to:.0f} RPM end-of-log idle." if settle_to else ".")
        if (peak.get("rpm") or 0) > 2000:
            txt += " A flare over 2,000 RPM is high for most engines."
        V.append(txt)
    later = [x.get("rpm") for x in idle if x["since"] >= 30]
    if len(later) >= 20:
        q = statistics.quantiles(later, n=10)
        r.setdefault("rpm", {})["p10_p90_after_30s"] = [round(q[0]), round(q[-1])]

    # ---------------------------------------------------------------- coolant
    cl = [(x["since"], x.get("coolant_C")) for x in run if x.get("coolant_C") is not None]
    curve = coolant_curve(cl)
    if curve:
        r["coolant"] = curve
        V.append(coolant_message(curve))

    # ---------------------------------------------------------------- closed loop
    loop = r["loop"] = {"source": None}
    if has["fuel_sys"]:
        loop["source"] = "PID 0x03"
        c = next((x for x in run if is_closed(x)), None)
        if c is None:
            loop["closed_at_s"] = None
        else:
            loop["closed_at_s"] = round(c["since"], 1)
        open_rows = [x for x in run if x.get("fuel_sys") is not None and not is_closed(x)]
        loop["open_rows"] = len(open_rows)
    else:
        loop["source"] = "STFT inferred"
        c = next((x for x in run if any(abs(x.get(k) or 0) > 1.5 for k in ("stft1_pct", "stft2_pct"))), None)
        loop["closed_at_s"] = round(c["since"], 1) if c else None
    how = "PID 0x03" if has["fuel_sys"] else "inferred from short-term trim starting to move; PID 0x03 not in this log"
    if st["kind"] == "captured":
        t = loop["closed_at_s"]
        if t is None and r["running_s"] < LOOP_SLOW:
            V.append(f"Not in closed loop yet ({r['running_s']:.0f} s running; usually 15–60 s).")
        elif t is None:
            V.append(f"NEVER reached closed loop in {r['running_s']:.0f} s ({how}): suspect an upstream O2 sensor "
                     "heater, the coolant sensor, or a fault code; re-scan.")
        else:
            judge = ("normal" if t <= LOOP_OK else "a little slow" if t <= LOOP_SLOW
                     else "SLOW: check O2 heater codes (P0135/P0155) and the coolant sensor reading")
            V.append(f"Closed loop {t:.0f} s after the start ({judge}; {how}).")
        ol = [x for x in run if (loop["closed_at_s"] is None or x["since"] < loop["closed_at_s"])]
        lam = med(x.get("b1s1_lambda") for x in ol if x.get("b1s1_lambda") and 0.5 < x["b1s1_lambda"] < 1.9)
        if lam is not None and len(ol) >= 3:
            loop["open_loop_lambda_B1"] = lam
            r["notes"].append(f"Open-loop (cold enrichment) λ B1 {lam:.2f}: below 1.00 is the normal extra fuel "
                              "while cold.")
    elif st["kind"] == "already_running":
        t = loop["closed_at_s"]
        V.append("Closed loop: already in closed loop at the first row." if t is not None and t <= 2
                 else f"Closed loop: {t:.0f} s into the log ({how}); time since the real start unknown."
                 if t is not None else "Closed loop never seen in this log.")

    # ---------------------------------------------------------------- trims and λ by phase
    closed_from = loop.get("closed_at_s")
    cl_rows = [x for x in idle if closed_from is not None and x["since"] >= closed_from]
    if has["fuel_sys"]:
        cl_rows = [x for x in cl_rows if is_closed(x)]

    def phase(lo, hi):
        return [x for x in cl_rows if x.get("coolant_C") is not None and lo <= x["coolant_C"] < hi]

    ph = r["phases"] = {"cold (<60 °C)": bank_stats(phase(-50, 60)),
                        "warming (60–80 °C)": bank_stats(phase(60, WARM)),
                        "warm (≥80 °C)": bank_stats(phase(WARM, 200))}
    if warm_path:
        wc, wr = load_rows(warm_path)
        wi = [x for x in wr if (x.get("coolant_C") or 0) >= WARM and (x.get("rpm") or 0) >= RUNNING
              and (x.get("rpm") or 0) < 1000 and (x.get("speed_kph") or 0) < 2]
        ph[f"warm idle from {Path(warm_path).name}"] = bank_stats(wi)
    cold_key = next((k for k in ph if ph[k]["rows"] >= 10), None)
    warm_key = next((k for k in reversed(list(ph)) if ph[k]["rows"] >= 10 and "warm" in k
                     and not k.startswith("warming")), None)
    if st["kind"] != "warm" and cold_key and cold_key.startswith(("cold", "warming")):
        c = ph[cold_key]
        b1, b2 = c["B1"]["total_pct"], c["B2"]["total_pct"]
        tot = [v for v in (b1, b2) if v is not None]
        lams = [v for v in (c["B1"]["lambda"], c["B2"]["lambda"]) if v is not None]
        label = cold_key.split(" (")[0]
        msg = (f"Trims at {label} idle (closed loop, extra fuel the computer adds): B1 {pct(b1)}, B2 {pct(b2)}"
               + (f"; λ {c['B1']['lambda']:.2f} / {c['B2']['lambda']:.2f}" if len(lams) == 2 else
                  f"; λ {lams[0]:.2f}" if lams else "") + ".")
        lam_b = {"B1": c["B1"]["lambda"], "B2": c["B2"]["lambda"]}
        tot_b = {"B1": b1, "B2": b2}
        # lean = total over +15% or λ over 1.05 (really lean whatever the trims say); borderline = +10 to +15%
        # or λ 1.03–1.05; only within ±10% and λ in band is "within normal" (CLAUDE.md analysis rules)
        lean = [b for b in tot_b if (tot_b[b] is not None and tot_b[b] > LEAN)
                or (lam_b[b] is not None and lam_b[b] > LAMBDA_LEAN)]
        rich = [b for b, v in tot_b.items() if v is not None and v < RICH] or \
               [b for b, v in lam_b.items() if v is not None and v < LAMBDA_RICH]
        border = [b for b in tot_b if b not in lean and ((tot_b[b] is not None and NORMAL_TRIM < tot_b[b] <= LEAN)
                  or (lam_b[b] is not None and LAMBDA_HI < lam_b[b] <= LAMBDA_LEAN))]
        if lean:
            lam_only = [b for b in lean if not (tot_b[b] is not None and tot_b[b] > LEAN)]
            msg += f" LEAN on {', '.join(lean)} (over +{LEAN:.0f}% total trim or λ over {LAMBDA_LEAN:.2f}; " \
                   f"±{NORMAL_TRIM:.0f}% is normal)."
            if lam_only:
                msg += (f" {', '.join(lam_only)} reads lean on wideband λ while its trims stay small: really lean, "
                        "or an exhaust leak ahead of that upstream sensor, or the sensor reads lean.")
            # the other bank rich (trim below −10% or λ below 0.97): say so, it doesn't hide behind the lean one
            for b in tot_b:
                if b not in lean and ((tot_b[b] is not None and tot_b[b] < RICH)
                                      or (lam_b[b] is not None and lam_b[b] < LAMBDA_RICH)):
                    msg += (f" {b} runs RICH ({pct(tot_b[b])}" + (f", λ {lam_b[b]:.2f}" if lam_b[b] is not None
                                                                  else "") + ") while the other bank is lean: check "
                            "that bank's injectors and upstream O2 sensor too.")
        elif rich:
            msg += (f" RICH on {', '.join(rich)}: think leaking injector, coolant sensor reading cold, or purge "
                    "stuck open.")
            other = [b for b in border if b not in rich]
            if other:
                msg += f" {', '.join(other)} is BORDERLINE lean (+10 to +15% or λ 1.03–1.05) at the same time."
        elif border:
            msg += (f" BORDERLINE on {', '.join(border)}: above +{NORMAL_TRIM:.0f}% total trim or λ above "
                    f"{LAMBDA_HI:.2f}, under the +{LEAN:.0f}% / λ {LAMBDA_LEAN:.2f} lean line. Not normal, not a clear "
                    "lean condition: compare with warm idle (test B).")
        elif tot:
            msg += " Within normal."
        pinned = [b for b in ("B1", "B2") if (c[b]["stft_max"] or 0) >= STFT_PINNED]
        for b in pinned:
            lam = c[b]["lambda"]
            msg += f" {b} short-term trim reached {c[b]['stft_max']:+.0f}%, near its ceiling"
            msg += (f", and λ {lam:.2f}: really lean, the correction has run out." if lam and lam > LAMBDA_LEAN
                    else f"; λ {lam:.2f} says the correction still holds the mixture." if lam
                    else " (no wideband λ to check whether it's really lean).")
        if len(tot) == 2 and abs(b1 - b2) >= BANK_GAP:
            msg += f" Bank {'1' if b1 > b2 else '2'} is {abs(b1 - b2):.0f} points leaner: a bank-specific cause."
        V.append(msg)
        if warm_key and warm_key != cold_key:
            w = ph[warm_key]
            wb1, wb2 = w["B1"]["total_pct"], w["B2"]["total_pct"]
            wl = [b for b, v in (("B1", wb1), ("B2", wb2)) if (v is not None and v > LEAN)
                  or (w[b]["lambda"] is not None and w[b]["lambda"] > LAMBDA_LEAN)]
            src = "later in this log" if warm_key.startswith("warm (") else f"in {warm_key.split('from ')[-1]}"
            txt = f"Warm idle {src}: B1 {pct(wb1)}, B2 {pct(wb2)}."
            if lean and wl:
                txt += (" Lean cold AND warm at idle: fits a vacuum leak (or fuel delivery). Test B (warm idle → "
                        "2,500) separates them: normal at 2,500 = leak.")
            elif lean and not wl:
                txt += (" Lean only when cold: a leak that seals once warm (intake gasket, PCV, hose), or "
                        "cold fueling. Repeat after the next soak before naming a part.")
            elif rich:
                txt += " Compare: rich only when cold points to a leaking injector or the coolant sensor."
            V.append(txt)
        elif lean:
            V.append("No warm-idle numbers to compare: run test B (warm idle → 2,500 → idle) or pass "
                     "--warm <warm idle log>. Lean at warm idle but normal at 2,500 = vacuum leak.")
    elif st["kind"] != "warm" and not cl_rows:
        V.append("No closed-loop idle rows yet: trims can't be judged from this log.")
    if st["kind"] == "warm" and warm_key:
        w = ph[warm_key]
        V.append(f"Warm idle in this log: B1 {pct(w['B1']['total_pct'])}, B2 {pct(w['B2']['total_pct'])} total trim"
                 + (f", λ {w['B1']['lambda']:.2f} / {w['B2']['lambda']:.2f}" if w['B1']['lambda'] and w['B2']['lambda']
                    else "") + ".")

    # ---------------------------------------------------------------- volts
    if has["module_V"]:
        vs = [x.get("module_V") for x in run if x["since"] >= 5 and x.get("module_V") is not None]
        if vs:
            vm, vmin, vmax = statistics.median(vs), min(vs), max(vs)
            r["volts"] = {"median": round(vm, 2), "min": vmin, "max": vmax}
            if vmax > 15.0:
                j = "TOO HIGH (over 15 V): voltage regulator"
            elif vm < 13.2:
                j = "LOW (under 13.2 V running): alternator, belt or cables"
            elif vm > 14.8:
                j = "on the high side; normal for a few minutes while a cold battery recharges"
            else:
                j = "normal"
            V.append(f"Charging {vm:.1f} V running (range {vmin:.1f}–{vmax:.1f} V): {j}.")
    r["notes"].append("Misfire can't be read from this log: re-scan after the test (Mode 06 per-cylinder counts, "
                      "pending P0300–P0306 / P0316).")
    if "phases" in r:
        r["phases"] = round_floats(r["phases"])
    return r


def jdump(r):
    print(json.dumps(r, indent=2, default=str, ensure_ascii=False))


def print_report(r):
    print(f"Cold start check: {Path(r['log']).name}")
    for v in r["verdict"]:
        print(f"• {v}")
    print("\nDetails")
    st = r.get("start") or {}
    if st:
        print(f"  Start: {st.get('kind')}  first row {st.get('first_row_wall')}  "
              f"logged {r.get('duration_s', 0):.0f} s, running {r.get('running_s', 0):.0f} s")
    missing = [c for c, ok in (r.get("has") or {}).items() if not ok]
    if missing:
        print(f"  Columns not in this log: {', '.join(missing)}")
    ph = r.get("phases") or {}
    if ph:
        print(f"  {'phase (closed-loop idle)':38s} {'rows':>4s} {'rpm':>5s} {'maf':>5s} "
              f"{'B1 tot/st/lt %':>16s} {'B2 tot/st/lt %':>16s} {'λ B1/B2':>11s}")
        for k, s in ph.items():
            if not s["rows"]:
                continue

            def b(x):
                return "/".join("-" if s[x][k2] is None else f"{s[x][k2]:+.0f}" for k2 in ("total_pct", "stft_pct", "ltft_pct"))

            lam = "/".join("-" if s[x]["lambda"] is None else f"{s[x]['lambda']:.2f}" for x in ("B1", "B2"))
            print(f"  {k[:38]:38s} {s['rows']:4d} {s.get('rpm') or 0:5.0f} {s.get('maf_gps') or 0:5.1f} "
                  f"{b('B1'):>16s} {b('B2'):>16s} {lam:>11s}")
    for n in r.get("notes", []):
        print(f"  Note: {n}")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("paths", nargs="*", help="[vehicle dir] [log.csv]")
    ap.add_argument("--warm", metavar="CSV", help="a warm-idle log to compare trims with (e.g. test B)")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    f = pick(a.paths)
    warm = None
    if a.warm:
        warm = Path(a.warm).expanduser()
        if not warm.exists() and (f.parent / warm.name).exists():
            warm = f.parent / warm.name
        if not warm.exists():
            sys.exit(f"no such warm log: {a.warm}")
    r = analyse(f, warm)
    jdump(r) if a.json else print_report(r)


if __name__ == "__main__":
    main()
