#!/usr/bin/env python3
"""Cooling-system verdict from a saved obd_log CSV: sensor, thermostat, fan, temperature under load.
Read-only: never talks to the adapter, never speaks. Safe to run on a log that is still being written.

    ./diag run cooling_check <dir> [log.csv] [--soak-hours H] [--ambient C] [--json]
    ./diag <vehicle> cooling_check [log.csv] [--soak-hours H] [--ambient C] [--json]

<dir> is a vehicle directory (vehicles/2012-ford-fusion, a name under vehicles/, examples/...). Default log:
the newest logs/*.csv whose name has cool, cold, drive or warm in it (never *_annotated.csv). Best input:
one log that starts key-on after a 6+ h soak, warms up, drives 10+ min with 5 min at 40+ mph, then idles
parked 10 min (`obd_log cooling_drive 2400 --wait 300 --cue ...`, see /cooling).

Plain-language verdict first, details below:
  sensor      is the coolant reading believable? key-on coolant vs intake air after a soak (a parked engine
              can't be colder than the air), -40 °C / 130 °C+ (circuit values), jumps of 10 °C+ within 3 s,
              a reading that never moves while the engine runs. If it isn't, the rest can't be trusted.
  thermostat  warm-up rate and plateau from cold_check's warm-up curve, plus the drive: holds 85–105 °C = OK;
              levels off under 80 °C, drops at cruise, or never warms on a drive = stuck open (P0128)
  fan         parked warm idle: coolant rising to ~100–108 °C and falling back 2 °C+ = the fan cycling;
              over 105 °C at idle for 60 s+, or 108 °C+, with no drop = fan not cycling; idle-ups (MAF up
              25%+ for a few seconds, as in leak_hunt's fan-cycle event) are listed as supporting evidence
  load        coolant at speed (30+ mph) and under load (40%+): peak, time over 105 °C (hot) and 110 °C
              (overheating), and whether it's hot at idle only (fan) or at speed only (radiator, pump, coolant)
Thresholds are in /cooling reference.md; the warm-up curve is tools/cold_check.py's. Stdlib only.
"""
import argparse
import json
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cold_check as cc  # noqa: E402  (stdlib-only module, same folder)
from cold_check import CRANKING, HOT, NORMAL, RUNNING, SOAK_GAP, WARM, cf, load_rows  # noqa: E402

OVERHEAT = 110        # °C: overheating, stop (P0217 territory on many cars)
FAN_DROP = 2.0        # °C fall at parked idle = the fan switched on
FAN_SUSPECT = HOT     # °C: parked idle over this for HOT_IDLE_S with no fall = fan not cycling
FAN_DEAD = 108        # °C: parked idle this hot with no fall = fan not cycling, however brief
FAN_ON_LOW = 100      # °C: below this most fans haven't been asked to run yet (a fall from a lower peak is
                      #     the thermostat hunting, not the fan)
HOT_SPEED_S = 30      # s over HOT at speed = running hot
HOT_IDLE_S = 60       # s over HOT parked, with no fan cycle seen = running hot
IDLE_RPM = 1200       # rpm: idle ceiling
PARKED_KPH = 2
MIN_IDLE_S = 120      # s of warm parked idle needed to judge the fan
SPEED_KPH = 48        # 30 mph: "at speed"
CRUISE_KPH = 64       # 40 mph: cruise (ram air through the radiator)
MIN_CRUISE_S = 120
LOAD_PCT = 40         # calculated load: "under load"
PULL_AWAY_S = 90      # s after leaving a stop when heat up to the stop's peak is carry-over
IDLE_UP = 1.25        # MAF over 1.25 × the idle median = idle-up (fan, A/C), as leak_hunt
SENSOR_MIN = -39      # °C: -40 is the lowest PID 0x05 value = open circuit
SENSOR_MAX = 130      # °C: a running engine at 130 °C+ would be boiling over: shorted circuit
JUMP_C, JUMP_S = 10, 3.0
STEADY = 1.0          # °C: "didn't move"


def f_(c):
    return f"{c * 9 / 5 + 32:.0f} °F"


def crange(lo, hi):
    """'96–102 °C (205–216 °F)', or one value when they're equal."""
    if lo == hi:
        return f"{lo} °C ({f_(lo)})"
    return f"{lo}–{hi} °C ({lo * 9 / 5 + 32:.0f}–{hi * 9 / 5 + 32:.0f} °F)"


def rng(vals):
    """5th–95th percentile range, rounded (ignores one-off spikes)."""
    vals = sorted(v for v in vals if v is not None)
    if not vals:
        return None
    if len(vals) < 20:
        return [vals[0], vals[-1]]
    q = statistics.quantiles(vals, n=20)
    return [round(q[0]), round(q[-1])]


def parked(x, has_speed):
    return (x.get("speed_kph") or 0) < PARKED_KPH if has_speed else True


def segments(rows, gap=5.0):
    """Split rows into runs with no time gap over `gap` seconds."""
    out, cur = [], []
    for x in rows:
        if cur and x["t_s"] - cur[-1]["t_s"] > gap:
            out.append(cur)
            cur = []
        cur.append(x)
    if cur:
        out.append(cur)
    return out


def default_log(d):
    hits = [p for p in (d / "logs").glob("*.csv")
            if any(k in p.name.lower() for k in ("cool", "cold", "drive", "warm"))
            and not p.name.endswith("_annotated.csv")]
    return max(hits, key=lambda p: (p.stat().st_mtime, p.name)) if hits else None


# ------------------------------------------------------------------------------------------- sensor
def sensor_check(rows, run, soak_hours=None, ambient=None):
    """Is the coolant reading believable? verdict ok / check / implausible, with reasons."""
    s = {"verdict": "ok", "reasons": [], "notes": []}
    cool = [(x["t_s"], x["coolant_C"]) for x in rows if x.get("coolant_C") is not None]
    lo, hi = min(c for _, c in cool), max(c for _, c in cool)
    s["min_C"], s["max_C"] = lo, hi
    if lo <= SENSOR_MIN:
        s["reasons"].append(f"it reads {lo:.0f} °C, the lowest value OBD can report: an open circuit (unplugged "
                            "connector, broken wire or dead sensor; P0118-type)")
    if hi >= SENSOR_MAX:
        s["reasons"].append(f"it reads {hi:.0f} °C ({f_(hi)}): a running engine that hot would be boiling over. "
                            "Likely a shorted sensor or wire (P0117-type); check the dash gauge")
    jumps = [(t0, c0, t1, c1) for (t0, c0), (t1, c1) in zip(cool, cool[1:])
             if abs(c1 - c0) >= JUMP_C and t1 - t0 <= JUMP_S]
    if jumps:
        t0, c0, t1, c1 = jumps[0]
        s["jumps"] = len(jumps)
        s["reasons"].append(f"it jumped {c0:.0f} → {c1:.0f} °C in {t1 - t0:.1f} s ({len(jumps)}× in this log); "
                            "real coolant can't change that fast: connector, wiring or the sensor")
    rc = [x["coolant_C"] for x in run if x.get("coolant_C") is not None]
    if run and run[-1]["t_s"] - run[0]["t_s"] >= 300 and rc and max(rc) - min(rc) <= STEADY and max(rc) < WARM:
        s["reasons"].append(f"it stayed at {rc[0]:.0f} °C for {(run[-1]['t_s'] - run[0]['t_s']) / 60:.0f} min of "
                            "running: a running engine always warms up, so the reading is stuck")

    # key-on soak: rpm 0 rows before the start
    i_run = next((i for i, x in enumerate(rows) if (x.get("rpm") or 0) >= RUNNING), len(rows))
    pre = [x for x in rows[:i_run] if (x.get("rpm") or 0) < CRANKING
           and x.get("coolant_C") is not None and x.get("iat_C") is not None]
    if pre:
        c0, a0 = pre[-1]["coolant_C"], pre[-1]["iat_C"]
        gap = c0 - a0
        s["key_on"] = {"coolant_C": c0, "iat_C": a0, "gap_C": gap, "soak_hours": soak_hours, "ambient_C": ambient}
        soaked = soak_hours is not None and soak_hours >= 6
        which, off = "", None
        if ambient is not None and abs(gap) > SOAK_GAP:
            off = "coolant" if abs(c0 - ambient) > abs(a0 - ambient) else "intake-air"
            which = (f" Outside air was about {ambient:.0f} °C, so the {off} sensor is the one that's off.")
        if off == "intake-air" and (gap < -SOAK_GAP or soaked):
            # the outside air sides with the coolant reading: the coolant sensor is fine, the cooling verdicts stand
            s["iat_suspect"] = True
            s["notes"].append(f"Key-on coolant {c0:.0f} °C vs intake air {a0:.0f} °C, outside air about "
                              f"{ambient:.0f} °C: the coolant reading matches outside air, so it's plausible. The "
                              "intake-air sensor reads " + ("hot" if a0 > c0 else "cold") + " (or the sun heated it): "
                              "worth a look on its own (P0110–P0114), not a cooling fault.")
        elif gap < -SOAK_GAP and not soaked and ambient is None:
            s["checks"] = [f"after sitting it read {c0:.0f} °C, {-gap:.0f} °C colder than the intake air "
                           f"({a0:.0f} °C). Either the coolant sensor reads cold, or the intake air was heated (sun "
                           "on the car, a hot afternoon). Rerun with --soak-hours and --ambient, or read it again "
                           "at key-on after a cool night"]
        elif gap < -SOAK_GAP:
            s["reasons"].append(f"after sitting it read {c0:.0f} °C, {-gap:.0f} °C colder than the intake air "
                                f"({a0:.0f} °C). A parked engine can't be colder than the air around it: the "
                                f"coolant sensor reads cold (or the intake-air sensor reads hot).{which}")
        elif gap > SOAK_GAP and soaked:
            s["reasons"].append(f"after a {soak_hours:g} h soak it still read {c0:.0f} °C, {gap:.0f} °C above the "
                                f"intake air ({a0:.0f} °C). After 6+ h they should match within {SOAK_GAP} °C: the "
                                f"coolant sensor reads hot (or the intake-air sensor reads cold).{which}")
        elif gap > SOAK_GAP:
            s["notes"].append(f"Key-on coolant {c0:.0f} °C vs intake air {a0:.0f} °C: the engine was still partly "
                              "warm, or the sensor reads hot. Pass --soak-hours (6+) to tell them apart.")
        else:
            s["notes"].append(f"Key-on coolant {cf(c0)} matched intake air {cf(a0)}: plausible.")
    else:
        s["notes"].append("No key-on rows before the start, so the soak check (coolant vs intake air) wasn't "
                          "possible; judged from the running data only.")
    if rc and max(rc) - min(rc) > STEADY and not jumps:
        s["notes"].append(f"Running reading moved smoothly ({min(rc):.0f}–{max(rc):.0f} °C).")
    if s["reasons"]:
        s["verdict"] = "implausible"
        why = "; ".join(x.rstrip(".") for x in s["reasons"])
        s["text"] = ("COOLANT SENSOR SUSPECT: " + why + ". The thermostat, fan and overheat "
                     "readings below use this number, so check the sensor before believing them.")
    elif s.get("checks"):
        s["verdict"] = "check"
        s["text"] = "CHECK the coolant sensor: " + s["checks"][0] + "."
    else:
        s["text"] = "Coolant sensor plausible. " + " ".join(s["notes"])
    return s


# ------------------------------------------------------------------------------------------- thermostat
def thermostat_check(curve, start_kind, run, has_speed):
    """Thermostat verdict: ok / stuck_open / not_judged, from cold_check's curve plus the drive."""
    t = {"verdict": "not_judged", "curve": curve}
    if not curve:
        t["text"] = "Thermostat not judged: under 30 s of running coolant data."
        return t
    t0 = run[0]["t_s"]
    cl = [(x["t_s"] - t0, x["coolant_C"], x) for x in run if x.get("coolant_C") is not None]
    warm_at = next((s for s, c, _ in cl if c >= NORMAL), None)
    span = cl[-1][0] - cl[0][0]
    # "held": after the first 85 °C plus 3 min to settle (when the log is long enough)
    settle = None if warm_at is None else (warm_at + 180 if span >= warm_at + 360 else warm_at)
    after = [(c, x) for s, c, x in cl if settle is not None and s >= settle]
    held = [c for c, _ in after]
    held_speed = [c for c, x in after if (x.get("speed_kph") or 0) >= SPEED_KPH] if has_speed else []
    t["held_C"] = rng(held)
    t["held_at_speed_C"] = rng(held_speed)
    # cruise: sustained 40+ mph
    cruise = [seg for seg in segments([x for _, _, x in cl if (x.get("speed_kph") or 0) >= CRUISE_KPH])
              if seg[-1]["t_s"] - seg[0]["t_s"] >= MIN_CRUISE_S] if has_speed else []
    cruise_s = sum(seg[-1]["t_s"] - seg[0]["t_s"] for seg in cruise)
    t["cruise_s"] = round(cruise_s)
    drops = []
    for seg in cruise:
        c_in = seg[0]["coolant_C"]
        c_min = min(x["coolant_C"] for x in seg)
        if c_min < WARM and c_in - c_min >= 3:
            drops.append((c_in, c_min))
    # a parked plateau under 80 °C anywhere after 8 min of running (not only at the end of the log)
    plateau = None
    for i, (s, c, x) in enumerate(cl):
        if s < 480 or c >= WARM or not parked(x, has_speed) or cl[-1][0] < s + 180:
            continue
        w = [c2 for s2, c2, x2 in cl[i:] if s2 <= s + 180 and parked(x2, has_speed)]
        if len(w) >= 10 and max(w) - min(w) <= STEADY:
            plateau = round(statistics.median(w))
            break
    t["plateau_low_C"] = plateau
    if plateau is not None and warm_at is not None and len(held) >= 10 and min(held) >= WARM:
        plateau = None      # it later reached 85 °C and held 80 °C+: a slow parked warm-up, not a stuck thermostat
    rate = curve.get("rate_C_per_min")
    if curve.get("to_85C_s") is not None and curve["start_C"] < NORMAL:
        how = f"warmed {curve['start_C']:.0f} → 85 °C in {curve['to_85C_s'] / 60:.1f} min"
        if rate is not None:
            how += f" ({rate:.1f} °C/min"
            how += "; the engine was already running at the first row)" if start_kind in ("warm", "already_running") \
                else ")"
    elif curve["start_C"] >= WARM:
        how = f"started warm ({curve['start_C']:.0f} °C)"
    else:
        how = f"{curve['start_C']:.0f} → {curve['end_C']:.0f} °C in {curve['minutes']:.0f} min"
        if start_kind in ("warm", "already_running"):
            how += " (engine already running at the first row)"
        elif rate is not None:
            how += f" ({rate:.1f} °C/min early on)"
    if drops:
        c_in, c_min = drops[0]
        t["verdict"], t["confirmed"] = "stuck_open", True
        t["text"] = (f"THERMOSTAT STUCK OPEN: at cruise the coolant fell from {c_in:.0f} to {c_min:.0f} °C "
                     f"({f_(c_min)}). A working thermostat holds 85–105 °C at speed. Fits P0128 and weak cabin "
                     "heat on the highway.")
    elif curve["thermostat"] == "levelled_low" or plateau is not None:
        lvl = plateau if plateau is not None else curve["max_C"]
        t["verdict"] = "stuck_open"
        t["confirmed"] = curve["max_C"] < WARM and cruise_s >= MIN_CRUISE_S   # never warm, even at cruise
        t["text"] = (f"THERMOSTAT STUCK OPEN (likely): coolant levelled off at about {lvl:.0f} °C ({f_(lvl)}) "
                     f"after 8+ min, below normal (85–105 °C). Confirm with 10 min at 40+ mph: a stuck-open "
                     f"one drops further at cruise.")
    elif curve["max_C"] < WARM and span >= 600 and cruise_s >= MIN_CRUISE_S:
        t["verdict"], t["confirmed"] = "stuck_open", True
        t["text"] = (f"THERMOSTAT STUCK OPEN: never reached 80 °C in {span / 60:.0f} min including "
                     f"{cruise_s / 60:.0f} min at 40+ mph (peak {curve['max_C']:.0f} °C).")
    elif curve["thermostat"] == "too_hot" and curve["max_C"] <= OVERHEAT and len(held) >= 10 \
            and min(held) >= WARM:
        lo, hi = t["held_C"]
        t["verdict"] = "ok"
        t["text"] = f"Thermostat OK: {how}, then held {crange(lo, hi)}."
    elif curve["thermostat"] == "too_hot":
        if len(held_speed) >= 10 and WARM <= min(held_speed) and max(held_speed) <= HOT:
            lo, hi = t["held_at_speed_C"]
            t["verdict"] = "ok"
            t["text"] = (f"Thermostat opens: {how}, and held {crange(lo, hi)} at speed. The extra "
                         "heat comes from elsewhere (see fan and load).")
        else:
            t["text"] = (f"Thermostat not judged: too hot (peak {curve['max_C']:.0f} °C) with no steady "
                         "plateau. A thermostat stuck shut is one cause; coolant level, fan and pump first.")
    elif warm_at is not None and len(held) >= 10 and (curve["thermostat"] == "holds" or min(held) >= WARM):
        lo, hi = t["held_C"]
        t["verdict"] = "ok"
        t["text"] = f"Thermostat OK: {how}, then held {crange(lo, hi)}."
    elif curve["thermostat"] == "warming":
        t["text"] = (f"Thermostat not judged yet: still warming when the log ended: {how}. "
                     "Idle 10–20 min more, or drive 10 min.")
        if curve.get("slow_warmup"):
            t["text"] += " Warm-up is slow (under 1.5 °C/min): a cold day, or the thermostat opening early."
    else:
        t["text"] = f"Thermostat not judged: {how}; peak {curve['max_C']:.0f} °C."
    return t


# ------------------------------------------------------------------------------------------- fan
MAX_STEP_S = 10       # s: a longer step between rows is missing data, not time spent at that temperature


def _over(rows, th=FAN_SUSPECT, keep=lambda x: True):
    """Seconds over `th` °C (judged at each step's later row, which must pass `keep`); steps of MAX_STEP_S+
    are gaps in the log and don't count. The one sum used by the fan, the per-stop and the load checks."""
    return sum(b["t_s"] - a["t_s"] for a, b in zip(rows, rows[1:])
               if b["t_s"] - a["t_s"] < MAX_STEP_S and b["coolant_C"] > th and keep(b))


def _judge_stop(seg, cycles):
    """One parked-idle stop on its own: the heat after its last fan cycle (all of it if none).
    No cycles in the stop: dead = reached FAN_DEAD, or HOT_IDLE_S over FAN_SUSPECT, with no fall.
    Cycles seen: the tail is dead only if it clearly goes past them (peak 1 °C+ above the highest cycle peak,
    or over FAN_SUSPECT more than twice as long as the longest earlier rise and HOT_IDLE_S+); a tail that just
    repeats an earlier rise when the log ends is `end_unclear`, not dead."""
    last_t = cycles[-1]["t_s"] if cycles else float("-inf")
    tail = [x for x in seg if x["t_s"] > last_t]
    top = max((x["coolant_C"] for x in tail), default=None)
    over = _over(tail)
    hot_tail = top is not None and (top >= FAN_DEAD or over >= HOT_IDLE_S)
    st = {"t0": seg[0]["t_s"], "t1": seg[-1]["t_s"], "cycles": len(cycles), "dead": hot_tail, "end_unclear": False,
          "top_after_C": top, "over_105_after_last_cycle_s": round(over)}
    if cycles and hot_tail:
        prev_peak = max(c["peak_C"] for c in cycles)
        bounds = [seg[0]["t_s"]] + [c["t_s"] for c in cycles]
        longest = max(_over([x for x in seg if a < x["t_s"] <= b]) for a, b in zip(bounds, bounds[1:]))
        st["dead"] = top >= prev_peak + 1 or over >= max(HOT_IDLE_S, 2 * longest)
        st["end_unclear"] = not st["dead"]
    return st


def _join_stops(segs, run, has_speed, gap=30.0):
    """Join idle runs split by a short gap or a rev blip with no driving in between: one stop, judged once."""
    out = []
    for sg in segs:
        if out:
            a, b = out[-1][-1]["t_s"], sg[0]["t_s"]
            moved = has_speed and any(a < x["t_s"] < b and (x.get("speed_kph") or 0) >= PARKED_KPH for x in run)
            if b - a <= gap and not moved:
                out[-1] = out[-1] + sg
                continue
        out.append(list(sg))
    return out


def fan_check(run, has_speed):
    """Fan verdict at parked warm idle: cycles / not_cycling / not_needed / not_judged / no_idle."""
    f = {"verdict": "no_idle"}
    idle = [x for x in run if parked(x, has_speed) and RUNNING <= (x.get("rpm") or 0) < IDLE_RPM
            and (x.get("coolant_C") or -99) >= NORMAL]
    segs = [s for s in _join_stops(segments(idle), run, has_speed) if s[-1]["t_s"] - s[0]["t_s"] >= 20]
    secs = sum(s[-1]["t_s"] - s[0]["t_s"] for s in segs)
    f["warm_idle_s"] = round(secs)
    cycles, idle_ups, stops = [], 0, []
    for seg in segs:
        first = len(cycles)
        state, peak, trough = "rising", seg[0]["coolant_C"], None
        for x in seg:
            c = x["coolant_C"]
            if state == "rising":
                peak = max(peak, c)
                if c <= peak - FAN_DROP and peak >= FAN_ON_LOW:
                    cycles.append({"peak_C": peak, "low_C": c, "t_s": x["t_s"], "wall": x.get("wall")})
                    state, trough = "falling", c
            else:
                trough = min(trough, c)
                cycles[-1]["low_C"] = trough
                if c >= trough + 1:
                    state, peak = "rising", c
        mafs = [x.get("maf_gps") for x in seg if x.get("maf_gps") is not None]
        if len(mafs) >= 10:
            m = statistics.median(mafs)
            run_len = 0
            for v in mafs:
                run_len = run_len + 1 if v > IDLE_UP * m else 0
                if run_len == 2:
                    idle_ups += 1
        stops.append(_judge_stop(seg, cycles[first:]))
    f["cycles"], f["idle_ups"], f["stops"] = cycles, idle_ups, stops
    # each parked stop is judged on its own: a dead stop is a fan fault whatever the other stops show
    dead_stops = [st for st in stops if st["dead"]]
    dead = bool(dead_stops)
    if not segs or (secs < MIN_IDLE_S and not dead):
        f["text"] = ("Fan not judged: " + (f"only {secs:.0f} s of" if secs else "no") + " parked idle at 85 °C+ "
                     "in this log. Idle parked "
                     "10 min after the drive (or switch the A/C on: on most cars that runs the fan).")
        return f
    allc = [x["coolant_C"] for s in segs for x in s]
    top, end = max(allc), segs[-1][-1]["coolant_C"]
    last = [x["coolant_C"] for x in segs[-1] if x["t_s"] >= segs[-1][-1]["t_s"] - 120]
    rise2 = last[-1] - last[0] if len(last) > 1 else 0
    over = sum(_over(seg) for seg in segs)
    f.update({"max_C": top, "end_C": end, "rise_last_2min_C": rise2, "over_105_s": round(over)})
    ups = f" Idle-ups (MAF up {IDLE_UP * 100 - 100:.0f}%+ for a moment, fan or A/C load): {idle_ups}."
    if dead:
        worst = max(dead_stops, key=lambda st: st["top_after_C"])
        top_after = worst["top_after_C"]
        f["verdict"] = "not_cycling"
        f["intermittent"] = any(st["cycles"] and not st["dead"] for st in stops)
        where = f"at {len(dead_stops)} of {len(stops)} idle stops" if len(stops) > 1 else "parked at idle"
        before = "after fan cycles earlier in that stop, " if worst["cycles"] else ""
        inter = (" It cycled normally at another stop, so the fault is intermittent (relay, connector, "
                 "temperature switch or a weak motor)." if f["intermittent"] else "")
        f["text"] = (f"FAN NOT CYCLING: {where}, {before}the coolant climbed to {top_after:.0f} °C "
                     f"({f_(top_after)}) and never came back down. A working fan pulls it back by about 100–108 °C."
                     + inter
                     + (" No idle-ups either (no fan load seen)." if idle_ups == 0 else ups)
                     + " Look and listen for the fan now; then its fuse, relay and connector.")
    elif cycles:
        pk = max(c["peak_C"] for c in cycles)
        lo = min(c["low_C"] for c in cycles)
        f["verdict"] = "cycles"
        f["text"] = (f"Fan OK: parked at idle the coolant rose to {pk:.0f} °C and fell back to {lo:.0f} °C "
                     f"{len(cycles)}× in {secs / 60:.0f} min: the fan switching on and off." + ups)
        if any(st["end_unclear"] for st in stops):
            f["end_not_judged"] = True
            f["text"] += (" The log ended partway up another rise, no higher than the earlier ones: "
                          "not judged at the end.")
    elif top < FAN_ON_LOW and rise2 <= STEADY:
        f["verdict"] = "not_needed"
        f["text"] = (f"Fan not needed yet: parked idle held {top:.0f} °C, below where most fans switch on "
                     "(about 100–108 °C), so it can't be judged. Switch the A/C on (runs the fan on most cars) or "
                     "idle longer on a warm day." + ups)
    else:
        f["verdict"] = "not_judged"
        f["text"] = (f"Fan not judged yet: parked idle reached {top:.0f} °C, {end:.0f} °C at the end and "
                     f"{'still rising' if rise2 > STEADY else 'steady'}. Keep idling: a working fan pulls it "
                     f"back by about {FAN_DEAD} °C; engine off at {OVERHEAT} °C." + ups)
    return f


# ------------------------------------------------------------------------------------------- load
def load_check(run, has_speed, fan=None):
    """Temperature at speed / under load and overheating thresholds: ok / hot / overheating / no_drive.
    `hot` needs time over 105 °C: 30 s at speed, or 60 s parked with no fan cycle seen (some fans switch on
    at 105–108 °C, so a parked peak there with the fan cycling is normal). 110 °C is always the stop line."""
    L = {"verdict": "no_drive"}
    cl = [x for x in run if x.get("coolant_C") is not None]
    if not cl:
        L["text"] = "No coolant data while running."
        return L
    peak = max(cl, key=lambda x: x["coolant_C"])
    pk = peak["coolant_C"]

    def secs_over(th, keep=lambda x: True):
        return round(_over(cl, th, keep))

    moving = [x for x in cl if (x.get("speed_kph") or 0) >= SPEED_KPH] if has_speed else []
    loaded = [x for x in moving if (x.get("load_pct") or 0) >= LOAD_PCT]
    idle = [x for x in cl if parked(x, has_speed) and (x.get("rpm") or 0) < IDLE_RPM]
    pk_speed = max((x["coolant_C"] for x in moving), default=None)
    pk_idle = max((x["coolant_C"] for x in idle), default=None)
    L.update({"peak_C": pk, "peak_wall": peak.get("wall"), "over_105_s": secs_over(HOT),
              "over_110_s": secs_over(OVERHEAT), "at_speed_C": rng(x["coolant_C"] for x in moving),
              "peak_at_speed_C": pk_speed, "peak_under_load_C": max((x["coolant_C"] for x in loaded), default=None),
              "peak_parked_idle_C": pk_idle, "moving_s": round(len(moving) / max(len(cl), 1) *
                                                                (cl[-1]["t_s"] - cl[0]["t_s"]))})
    fan_cycles = (fan or {}).get("verdict") == "cycles"
    ok_stops = [(st["t0"], st["t1"]) for st in (fan or {}).get("stops", []) if st["cycles"] and not st["dead"]]

    def excused(x):
        return any(a <= x["t_s"] <= b for a, b in ok_stops)

    # heat carried from a parked stop isn't "hot at speed". Exempt at speed: (a) for PULL_AWAY_S after leaving a
    # stop, rows no hotter than that stop's peak (pull-away bump while the radiator catches up), and (b) after
    # that, the falling stretch (no rise, below the stop's last reading; a 30 s plateau ends it). Every other
    # row over 105 °C at speed counts.
    carry, prev, in_carry, low_t, stop_c, stop_pk, left_t = set(), None, False, None, None, None, None
    for x in cl:
        c = x["coolant_C"]
        if parked(x, has_speed):
            if not in_carry or left_t is not None:     # a new stop
                stop_pk = c
            in_carry, low_t, stop_c, left_t = True, x["t_s"], c, None
            stop_pk = max(stop_pk, c)
        elif in_carry:
            left_t = x["t_s"] if left_t is None else left_t
            if x["t_s"] - left_t <= PULL_AWAY_S and c <= stop_pk:
                carry.add(id(x))
                low_t = x["t_s"] if c < prev else low_t
            elif c <= prev:
                if c < prev:
                    low_t = x["t_s"]
                if x["t_s"] - low_t > 30:
                    in_carry = False            # plateau: no longer carried heat
                elif c < stop_c:
                    carry.add(id(x))            # falling below the stop's last reading
            else:
                in_carry = False
        prev = c

    def hot_at_speed(x):
        return (x.get("speed_kph") or 0) >= SPEED_KPH and id(x) not in carry
    L["over_105_speed_s"] = secs_over(HOT, hot_at_speed) if has_speed else 0
    L["over_105_parked_s"] = secs_over(HOT, lambda x: parked(x, has_speed) and (x.get("rpm") or 0) < IDLE_RPM)
    # parked heat is excused only inside a stop where the fan was seen cycling (and that stop isn't dead)
    L["over_105_parked_unexcused_s"] = secs_over(
        HOT, lambda x: parked(x, has_speed) and (x.get("rpm") or 0) < IDLE_RPM and not excused(x))
    hot_speed = L["over_105_speed_s"] >= HOT_SPEED_S
    hot_idle = L["over_105_parked_unexcused_s"] >= HOT_IDLE_S
    where = ""
    # at-speed peak outside the carry-over stretches: "fine at speed" needs real driving beyond pull-aways
    pk_own = max((x["coolant_C"] for x in moving if id(x) not in carry), default=None)
    if pk > OVERHEAT and pk_speed is not None and pk_idle is not None:
        hot_idle = pk_idle > OVERHEAT or hot_idle
        hot_speed = (pk_own is not None and pk_own > OVERHEAT) or hot_speed
    L["peak_at_speed_own_C"] = pk_own
    # a drive stretch that was carry-over heat over 105 °C from start to end never showed the at-speed temperature
    unresolved, stretch = False, []
    for x in cl + [None]:
        if x is None or parked(x, has_speed):
            if any(id(y) in carry and y["coolant_C"] > HOT for y in stretch):
                last_hot = max(i for i, y in enumerate(stretch) if id(y) in carry and y["coolant_C"] > HOT)
                unresolved = unresolved or not any(
                    id(y) not in carry and y["coolant_C"] <= HOT and (y.get("speed_kph") or 0) >= SPEED_KPH
                    for y in stretch[last_hot + 1:])
            stretch = []
        else:
            stretch.append(x)
    if hot_idle and not hot_speed and pk_own is not None and pk_own <= HOT and not unresolved:
        at_speed = (f"at speed it held {pk_own:.0f} °C or less once the stop's heat cleared" if pk_speed > HOT
                    else f"at speed it peaked {pk_speed:.0f} °C")
        where = (f" Hot only parked at idle ({at_speed}): airflow is missing when stopped, so think fan first.")
        L["where"] = "idle"
    elif hot_speed and not hot_idle and pk_idle is not None and pk_speed > pk_idle:
        where = (f" Hot only at speed (idle peaked {pk_idle:.0f} °C): think low coolant, a clogged radiator "
                 "or a weak water pump.")
        L["where"] = "speed"
    if pk > OVERHEAT:
        L["verdict"] = "overheating"
        at = f" at {peak['wall']}" if peak.get("wall") else ""
        L["text"] = (f"OVERHEATING: coolant reached {pk:.0f} °C ({f_(pk)}){at}, over "
                     f"{OVERHEAT} °C for {L['over_110_s']} s. Stop and let it cool; never open a hot cap. Check the "
                     "coolant level cold before driving again." + where)
    elif hot_speed or hot_idle:
        L["verdict"] = "hot"
        L["text"] = (f"Running hot: peaked {pk:.0f} °C ({f_(pk)}), over {HOT} °C for {L['over_105_s']} s. Not "
                     f"boiling yet, but more than this engine should need." + where)
    elif not moving:
        L["text"] = (f"No driving at 30+ mph in this log, so temperature under load isn't tested (peak "
                     f"{pk:.0f} °C). Drive 10 min with 5 min at 40+ mph.")
    else:
        lo, hi = L["at_speed_C"]
        L["verdict"] = "ok"
        L["text"] = (f"No overheating: {crange(lo, hi)} at speed, peak {pk:.0f} °C ({f_(pk)}); normal is up to "
                     f"{HOT} °C.")
        if hi < WARM:
            L["text"] += " It runs cool at speed, though: see the thermostat."
    if L["verdict"] in ("ok", "no_drive") and pk > HOT:
        L["brief_over_105"] = True
        if pk_speed is not None and pk_speed > HOT and L["over_105_speed_s"] > 0:
            L["text"] += (f" At speed it went over {HOT} °C (peak {pk_speed:.0f} °C) for {L['over_105_speed_s']} s: "
                          "brief, but not fan behaviour; watch it on the next drive.")
        if pk_idle is not None and pk_idle > HOT:
            if (fan or {}).get("verdict") == "not_cycling":
                L["text"] += f" It touched {pk_idle:.0f} °C parked with no fan cycle after it: see the fan."
            else:
                L["text"] += (f" It touched {pk_idle:.0f} °C parked"
                              + (" while the fan cycled" if fan_cycles else " briefly")
                              + ": normal on engines whose fan switches on at 105–108 °C "
                              + f"(stop line {OVERHEAT} °C).")
    return L


# ------------------------------------------------------------------------------------------- overall
def overall(r):
    s, t, f, L = r["sensor"], r["thermostat"], r["fan"], r["load"]
    if s["verdict"] == "implausible":
        return ("Coolant sensor first: its reading isn't believable. Check its connector and wiring (engine "
                "cold), compare with the dash gauge, then retest. Don't replace the thermostat on these numbers.")
    if L["verdict"] == "overheating" or L["verdict"] == "hot":
        if f["verdict"] == "not_cycling":
            if L.get("where") == "idle":
                return ("Overheats parked, fine at speed, fan not cycling: the cooling fan (fuse, relay, connector, "
                        "motor). Check coolant level cold first.")
            if not r.get("has_speed", True):
                return ("Running hot and the fan isn't cycling at idle. Speed wasn't logged, so it isn't known "
                        "whether it also runs hot when driving. Check coolant level cold first, then the cooling fan "
                        "(fuse, relay, connector, motor).")
            if L.get("peak_at_speed_C") is None:
                return ("Running hot and the fan isn't cycling at idle; no driving at 30+ mph in this log, so "
                        "at-speed temperature isn't known. Check coolant level cold first, then the cooling fan "
                        "(fuse, relay, connector, motor).")
            return ("Fan not cycling at idle, and the engine runs hot at speed too, so it's more than the fan. Check "
                    "the coolant level cold first (and for leaks), then the radiator (clogged or blocked) and the "
                    "water pump, as well as the fan (fuse, relay, connector, motor).")
        if L.get("where") == "idle":
            return ("Hot only when parked: airflow is missing at a stop. Check coolant level cold, then watch the "
                    "fan at 100–108 °C (running? full speed?) and look for debris on the radiator.")
        if L.get("where") == "speed":
            return ("Hot at speed, fine at idle: low coolant, a clogged radiator or a weak water pump. Check the "
                    "coolant level cold first.")
        return ("Running hot: check the coolant level cold first (and for leaks), then the fan at idle and the "
                "upper/lower hose temperatures (shop: pressure test).")
    if s["verdict"] == "check":
        return ("Coolant sensor may read cold (colder than the intake air at key-on). Confirm it first (key-on "
                "after a cool night, --soak-hours/--ambient); until then treat a cool-running verdict below with care.")
    if t["verdict"] == "stuck_open" and not t.get("confirmed"):
        return ("Thermostat likely stuck open (levelled off too cool at idle). Confirm with 10 min at 40+ mph "
                "before buying one: a stuck-open thermostat drops further at cruise.")
    if t["verdict"] == "stuck_open":
        return ("Thermostat stuck open: the engine runs too cool, which explains P0128, weak heat and worse mpg. "
                "Check the coolant level (engine cold) first; then the thermostat is the part.")
    if f["verdict"] == "not_cycling":
        return "Fan not cycling at idle: check the fan, its fuse, relay and connector before it overheats."
    if t["verdict"] == "ok" and L["verdict"] == "ok" and f["verdict"] in ("cycles", "not_needed"):
        return "Cooling system looks healthy: the thermostat opens and holds, no overheating" + (
            ", and the fan cycles." if f["verdict"] == "cycles" else "; the fan wasn't needed.")
    left = [n for n, v in (("thermostat", t["verdict"]), ("fan", f["verdict"]), ("load", L["verdict"]))
            if v in ("not_judged", "no_idle", "no_drive")]
    return ("No fault seen so far. Not judged yet: " + ", ".join(left) +
            ". The full test is a warm-up, a 10 min drive with 5 min at 40+ mph, then 10 min parked at idle.")


def analyse(path, soak_hours=None, ambient=None):
    base = cc.analyse(path)          # start kind, soak, warm-up curve (rate, plateau)
    cols, rows = load_rows(path)
    rows = [x for x in rows if x.get("t_s") is not None]
    r = {"log": str(path), "rows": len(rows), "start": base.get("start"), "verdict": [], "notes": []}
    if not any(x.get("coolant_C") is not None for x in rows):
        r["verdict"].append("No coolant column (PID 0x05) in this log: log with obd_log, not leak_hunt.")
        return r
    run = [x for x in rows if (x.get("rpm") or 0) >= RUNNING]
    if len(run) < 3:
        r["verdict"].append("The engine never ran in this log: nothing to judge yet.")
        return r
    has_speed = any(x.get("speed_kph") is not None for x in rows)
    r["has_speed"] = has_speed
    if not has_speed:
        r["notes"].append("No speed column: every idle row is treated as parked.")
    r["running_s"] = round(run[-1]["t_s"] - run[0]["t_s"], 1)
    r["sensor"] = sensor_check(rows, run, soak_hours, ambient)
    r["thermostat"] = thermostat_check(base.get("coolant"), (base.get("start") or {}).get("kind"), run, has_speed)
    if r["sensor"]["verdict"] == "implausible":
        r["thermostat"] = {"verdict": "not_judged", "sensor_implausible": True,
                           "text": "Thermostat not judged: the coolant sensor reading isn't believable (see sensor)."}
    r["fan"] = fan_check(run, has_speed)
    r["load"] = load_check(run, has_speed, r["fan"])
    r["overall"] = overall(r)
    r["verdict"] = [r["overall"], r["sensor"]["text"], r["thermostat"]["text"], r["fan"]["text"], r["load"]["text"]]
    kind = (base.get("start") or {}).get("kind")
    if kind in ("warm", "already_running"):
        r["notes"].append("The engine was already running or warm at the first row: the cold warm-up rate and the "
                          "soak check need a log that starts key-on after a 6+ h soak (/cold-start).")
    return r


def print_report(r):
    print(f"Cooling check: {Path(r['log']).name}")
    v = r["verdict"]
    if v:
        print(f"Overall: {v[0]}")
        for line in v[1:]:
            print(f"• {line}")
    if "sensor" not in r:
        return
    print("\nDetails")
    c = (r["thermostat"].get("curve") or {})
    if c:
        rate = "-" if c["rate_C_per_min"] is None else c["rate_C_per_min"]
        to85 = "-" if c["to_85C_s"] is None else f"{c['to_85C_s'] / 60:.1f} min"
        print(f"  Warm-up: {c['start_C']:.0f} → {c['end_C']:.0f} °C, peak {c['max_C']:.0f} °C, {rate} °C/min "
              f"early, 85 °C at {to85}, curve: {c['thermostat']}")
    L, f = r["load"], r["fan"]
    sp = "–".join(map(str, L.get("at_speed_C") or ["-"]))
    print(f"  Running {r['running_s'] / 60:.1f} min; at speed {sp} °C; peak {L.get('peak_C')} °C; "
          f"over 105 °C {L.get('over_105_s', 0)} s, over 110 °C {L.get('over_110_s', 0)} s")
    print(f"  Parked warm idle {f.get('warm_idle_s', 0)} s, fan cycles {len(f.get('cycles') or [])}, "
          f"idle-ups {f.get('idle_ups', 0)}")
    for n in r["sensor"].get("notes", []) if r["sensor"]["verdict"] == "implausible" else []:
        print(f"  Note: {n}")
    for n in r.get("notes", []):
        print(f"  Note: {n}")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("paths", nargs="*", help="[vehicle dir] [log.csv]")
    ap.add_argument("--soak-hours", type=float, metavar="H", help="hours the car sat before key-on (owner)")
    ap.add_argument("--ambient", type=float, metavar="C",
                    help="outside air °C (owner or weather): names the sensor that's off")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    f = cc.pick(a.paths, finder=default_log,
                missing="no logs/*cool*, *cold*, *drive* or *warm* .csv in {d}: run `./diag <vehicle> obd_log "
                        "cooling_drive 2400 --wait 300 --cue \"Logging. Start the engine.\"` first (see /cooling)")
    r = analyse(f, a.soak_hours, a.ambient)
    if a.json:
        print(json.dumps(r, indent=2, default=str, ensure_ascii=False))
    else:
        print_report(r)


if __name__ == "__main__":
    main()
