#!/usr/bin/env python3
"""Charging system test: battery, alternator, overcharging and wiring verdicts. Guided by spoken cues.

  ./diag <vehicle> charging log [secs] [--wait S]     fast volts logger (background; owns the port)
  ./diag <vehicle> charging guide [--log GLOB]        spoken steps + step marks (reads the log only)
  ./diag run charging check <dir> [log.csv] [--marks FILE] [--json]
  ./diag <vehicle> charging check [log.csv] [--marks FILE] [--json]

log    Battery volts at the OBD port (ATRV, adapter only: works with the key OFF) every loop, plus RPM (0x0C)
       and control module volts (0x42) whenever the engine computer answers. About 5-10 rows a second, fast
       enough to catch the cranking dip (obd_log reads volts only every ~2 s). Read-only: ATRV and Mode 01.
       Writes logs/YYYY-MM-DD_charging.csv (adds _HHMM if it exists): t_s, wall, batt_V, module_V, rpm.
       --wait S: wait up to S s for the adapter to be plugged in (default: fail at once).
guide  The sequence, one spoken cue per step (same CUE lines and voice switch as `cue`). It writes each step's
       start to <log>_marks.txt in the marks format (`label HH:MM:SS`):
         rest     key off, hands off 30 s           resting volts
         key_on   key on, engine off                (waits until the computer answers)
         crank    start the engine                  cranking dip (waits until RPM ≥ 400)
         idle     idle 60 s, everything off         charging at idle
         loads    headlights high, blower full, rear defrost: 60 s     loaded idle
         rpm2000  loads still on, hold 2,000 RPM 30 s                   output at speed
                  (repeats the cue every 10 s; STOPPED after 90 s without 1,800 RPM or 15 s with no new log row)
         end      let go, everything off
check  Offline verdicts from a saved log (never opens the port). Uses the marks file when there is one
       (default <log>_marks.txt); without marks it infers rest (key-off rows; the whole log if the computer
       never answered), crank (cranking RPM, or a 1 V+ sag after key-on; says so when it didn't start), idle
       and ~2,000 RPM from the data (loads can't be inferred). Also reads plain obd_log CSVs (module_V, ~1 read in 4 rows): running volts
       and overcharging only, since the crank dip falls between reads. Battery-volts-only logs (no RPM, no
       module volts): hand marks are trusted as written; without marks each read is labelled running (13.2 V+
       held), crank (a dip of 1 V+ below the rest before it, 6 s or less) or rest, and the rest before the last
       crank that led to running is the rest (volts that never rise after a crank give CHECK).

Thresholds (plain, 12 V lead-acid, about 20 °C; tools apply the numbers in THRESHOLDS below):
  resting    ≥ 12.4 V OK · 12.2–12.4 V low (half charged: charge, retest) · < 12.2 V weak or flat
             > 12.9 V = surface charge (driven or charged in the last hour): reads high, retest later
  crank dip  ≥ 10.0 V OK · 9.6–10.0 V borderline · < 9.6 V weak battery (or cables / starter)
             judged on the lowest volts held 2 reads in a row: one low read is the starter's inrush spike
  idle       13.5–14.8 V OK · 13.2–13.5 V low side · < 13.2 V not charging enough
             (low idle but healthy loaded / 2,000 RPM volts = smart charging: CHECK, not BAD)
  loaded     ≥ 13.0 V OK · 12.6–13.0 V barely keeping up · < 12.6 V battery draining = weak alternator/belt
  2,000 RPM  ≥ 13.5 V OK · 13.0–13.5 V low side · < 13.0 V weak alternator
  overcharge median of any running step > 15.0 V (or 3+ reads over 15.5 V) = regulator; 14.8–15.0 V high side
  wiring     port volts vs module volts more than 0.5 V apart while running = a bad ground or connection
Stdlib only, except `log` (pyserial, via obd_tool).
"""
import argparse
import csv
import datetime as dt
import json
import re
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

THRESHOLDS = {
    "rest_ok": 12.4, "rest_low": 12.2, "surface": 12.9,
    "crank_ok": 10.0, "crank_bad": 9.6,
    "idle_ok": 13.5, "idle_low": 13.2, "idle_high": 14.8,
    "loaded_ok": 13.0, "loaded_bad": 12.6,
    "high_ok": 13.5, "high_bad": 13.0,
    "over_warn": 14.8, "over_bad": 15.0, "over_spike": 15.5,
    "no_charge_gap": 0.3,   # running volts within this of resting = not charging at all
    "wiring_gap": 0.5,
}
RUNNING = 400        # rpm: engine running
STALE_S = 15         # s without a new log row = the logger stopped
STEPS = ["rest", "key_on", "crank", "idle", "loads", "rpm2000", "end"]
SETTLE = {"idle": 10, "loads": 10, "rpm2000": 0}   # s skipped at the start of a step (owner switching things)
RPM2000 = (1700, 2600)
LABEL = {"idle": "idle", "loads": "loaded idle", "rpm2000": "2,000 RPM", "running": "running"}
ALIASES = {"rest": "rest", "resting": "rest", "key_off": "rest", "keyon": "key_on", "key_on": "key_on",
           "crank": "crank", "start": "crank", "idle": "idle", "loads": "loads", "load": "loads",
           "loaded": "loads", "rpm2000": "rpm2000", "2000": "rpm2000", "high": "rpm2000", "end": "end",
           "done": "end", "stop": "end"}


# ======================================================================================== log (hardware)
def log_cmd(secs=600, wait=0.0):
    from obd_tool import open_adapter, parse_volts
    from platform_util import find_ports

    if wait and not find_ports():
        print("Waiting for the OBD adapter to be plugged in...", flush=True)
        end = time.time() + wait
        while not find_ports():
            if time.time() > end:
                sys.exit(f"No adapter after {wait:.0f}s.")
            time.sleep(1)
        time.sleep(2)
    e = open_adapter(verbose=False)
    e.cmd("ATH1")
    Path("logs").mkdir(exist_ok=True)
    path = Path("logs") / f"{dt.date.today()}_charging.csv"
    if path.exists():  # never overwrite an earlier run
        path = path.with_name(f"{dt.datetime.now():%Y-%m-%d_%H%M}_charging.csv")
    print(f"Logging battery volts to {path} for {secs:.0f}s (Ctrl-C stops)", flush=True)

    single = [False]  # True once the multi-PID request fails but single PIDs work (most non-CAN cars)

    def ecu():
        """{'rpm': .., 'module_V': ..} or {} when the computer doesn't answer. Tries 01 0C 42 in one request
        (CAN), then 010C and 0142 one at a time (K-line / J1850 / cars that refuse multi-PID requests)."""
        if not single[0]:
            got = parse_mode01(e.cmd("010C42", wait=1.0))
            if got:
                return got
        got = {**parse_mode01(e.cmd("010C", wait=1.0)), **parse_mode01(e.cmd("0142", wait=1.0))}
        if got:
            single[0] = True
        return got

    t0, n, online, next_try, warned = time.time(), 0, False, 0.0, False
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["t_s", "wall", "batt_V", "module_V", "rpm"])
        w.writeheader()
        try:
            while time.time() - t0 < secs:
                row = {"batt_V": parse_volts(e.cmd("ATRV", wait=1.0))}
                if online or time.time() >= next_try:
                    answered = None
                    if not online:
                        # protocol search; key off = "UNABLE TO CONNECT", try again in 5 s
                        answered = mode01_answered(e.cmd("0100", wait=8))
                    got = ecu() if online or answered else {}  # key off: no extra requests (each can search)
                    if answered and not got and not warned:
                        print("\nThe engine computer answers but not with RPM or volts on this car's protocol: "
                              "only battery volts (ATRV) will be logged. The guide can't see key-on or the start; "
                              "mark the steps by hand (see /charging).", flush=True)
                        warned = True
                    if got and not online:
                        print("\nEngine computer answered (key on).", flush=True)
                    online = bool(got)
                    if not online:
                        next_try = time.time() + 5
                    row.update(got)
                row.update(t_s=round(time.time() - t0, 2), wall=dt.datetime.now().strftime("%H:%M:%S"))
                w.writerow(row)
                f.flush()
                n += 1
                if n == 1:
                    print(f"First row saved {row['wall']}.", flush=True)
                print(f"  {row['t_s']:6.0f}s  battery {row.get('batt_V') or '?'} V  module "
                      f"{row.get('module_V', '-')} V  rpm {row.get('rpm', '-')}   ", end="\r", flush=True)
        except KeyboardInterrupt:
            pass
    el = time.time() - t0
    print(f"\nSaved {path}: {n} rows in {el:.0f}s ({n / max(el, 1e-6):.1f} Hz)")
    e.close()


def _reply_bytes(line):
    """Hex bytes of one ELM reply line (ATS1 spaces), or None for status text. An 11-bit CAN header ("7E8")
    is dropped; 29-bit CAN ("18 DA F1 10") and non-CAN ("48 6B 10") headers stay as bytes (skipped by the
    0x41 search in parse_mode01)."""
    toks = line.replace(":", " ").split()
    if not toks or any(w in line.upper() for w in ("SEARCHING", "NO DATA", "ERROR", "STOPPED", "UNABLE",
                                                     "BUS INIT", "CAN ERROR", "?")):
        return None
    if len(toks[0]) == 3:
        toks = toks[1:]
    try:
        out = [int(x, 16) for x in toks if len(x) == 2]
    except ValueError:
        return None
    return out if len(out) == len([x for x in toks if x]) else None


def parse_mode01(lines, pids={0x0C: ("rpm", lambda a, b: (256 * a + b) / 4),
                              0x42: ("module_V", lambda a, b: (256 * a + b) / 1000)}):
    """{'rpm', 'module_V'} from Mode 01 reply lines in any of the ELM formats: CAN 11-bit with headers
    (`7E8 06 41 0C 0B B8 42 37 DC`), CAN 29-bit (`18 DA F1 10 06 41 0C ...`), non-CAN with header and checksum
    (`48 6B 10 41 0C 0B B8 C4`) or no headers (`41 0C 0B B8`). Every line is searched for 0x41 followed by
    known PIDs and their two data bytes; the first ECU that answers a PID wins."""
    out = {}
    for line in lines:
        b = _reply_bytes(line)
        if not b:
            continue
        for i in range(len(b) - 3):
            if b[i] != 0x41 or b[i + 1] not in pids:
                continue
            j = i + 1
            while j + 2 < len(b) and b[j] in pids:
                name, dec = pids[b[j]]
                out.setdefault(name, dec(b[j + 1], b[j + 2]))
                j += 3
            break
    return out


def mode01_answered(lines):
    """True when any ECU gave a positive Mode 01 reply (0x41) to 0100, in any reply format."""
    return any(b and any(b[i] == 0x41 and b[i + 1] == 0x00 for i in range(len(b) - 1))
               for b in (_reply_bytes(l) for l in lines))


# ======================================================================================== guide (cues)
GUIDE = [
    # label, cue text, how the step ends
    ("rest", "Key off. Everything off, doors shut. Hands off for 30 seconds.", {"hold": 30, "then": "Done"}),
    ("key_on", "Key on. Engine off.", {"until": "rpm>=0", "timeout": 120, "after": 5}),
    ("crank", "Start the engine now.", {"until": "rpm>=400", "timeout": 60, "after": 3}),
    ("idle", "Let it idle. Lights, fan and A C off.", {"hold": 60}),
    ("loads", "Headlights on high beam. Blower on full. Rear defrost on.", {"hold": 60}),
    ("rpm2000", "Keep them on. Hold 2,000 RPM.", {"confirm": "rpm>=1800", "timeout": 90, "hold": 30}),
    ("end", "Let go. Turn everything off. Test done.", {}),
]


def marks_path(log):
    log = Path(log)
    return log.with_name(log.stem + "_marks.txt")


def guide_cmd(glob="logs/*charging*.csv", speed=1.0, poll=0.5):
    import cue as cue_mod
    import diag

    print(f"Waiting for the charging logger ({glob})...", flush=True)
    if not cue_mod.wait_for(glob, [], True, time.time() + 300 / speed, poll):
        sys.exit("No charging log being written: start `./diag <vehicle> charging log` first (background).")
    log = diag.matches(Path.cwd(), glob)[0]
    mp = marks_path(log)
    print(f"Log {log.name}; marks → {mp.name}", flush=True)

    def mark(label):
        with mp.open("a", encoding="utf-8") as f:
            f.write(f"{label} {dt.datetime.now():%H:%M:%S}\n")

    def wait_cond(cond, timeout):
        return cue_mod.wait_for(str(log.resolve()), [diag.parse_cond(cond)], False,
                                time.time() + timeout / speed, poll)

    for label, text, how in GUIDE:
        mark(label)
        cue_mod.cue(text)
        if "until" in how:
            if not wait_cond(how["until"], how["timeout"]):
                print(f"STOPPED at {label}: no `{how['until']}` in the log after {how['timeout']} s. "
                      "Ask the owner what happened (no key-on? no start?). If the logger said the engine computer "
                      "doesn't give RPM on this protocol, mark the steps by hand instead.", flush=True)
                return 1
            time.sleep(how.get("after", 0) / speed)
        if "confirm" in how:
            last, deadline = time.time(), time.time() + how["timeout"] / speed
            while not wait_cond(how["confirm"], poll * speed):
                if time.time() > deadline:
                    print(f"STOPPED at {label}: no `{how['confirm']}` in the log after {how['timeout']} s. "
                          "Ask the owner what happened (couldn't hold the RPM? stalled?).", flush=True)
                    return 1
                if time.time() - log.stat().st_mtime > STALE_S / speed:
                    print(f"STOPPED at {label}: the log stopped updating (no new row for {STALE_S} s). "
                          "Is the logger still running? Is the adapter still plugged in?", flush=True)
                    return 1
                if time.time() - last >= 10 / speed:
                    cue_mod.cue(text)
                    last = time.time()
        if "hold" in how:
            cue_mod.countdown(how["hold"] / speed, how.get("then") or "Next")
    print(f"Marks saved: {mp}", flush=True)
    return 0


# ======================================================================================== check (offline)
def fnum(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def secs_of_day(hms):
    m = re.fullmatch(r"(\d{1,2}):(\d\d):(\d\d)", (hms or "").strip())
    return int(m[1]) * 3600 + int(m[2]) * 60 + int(m[3]) if m else None


def load(path):
    """Rows: t_s, wall, rpm (forward-filled), raw volts columns (not filled: a blank cell = not read)."""
    with open(path, newline="", encoding="utf-8", errors="replace") as f:
        rdr = csv.reader(f)
        cols = next(rdr, [])
        raw = [r for r in rdr if r]
    if raw and len(raw[-1]) < len(cols):
        raw = raw[:-1]  # partly written last line (log still running)
    rows, rpm, wall = [], None, None
    for r in raw:
        d = dict(zip(cols, r))
        t = fnum(d.get("t_s"))
        if t is None:
            continue
        x = fnum(d.get("rpm"))
        rpm = x if x is not None else rpm
        wall = d.get("wall") or wall
        rows.append({"t_s": t, "wall": wall, "rpm": rpm, "rpm_read": x is not None,
                     "batt_V": fnum(d.get("batt_V")), "module_V": fnum(d.get("module_V")),
                     "speed_kph": fnum(d.get("speed_kph"))})
    return cols, rows


def parse_marks(path):
    """[(label, secs_of_day)] from `label HH:MM:SS [note]` lines or `CUE HH:MM:SS text` lines (guide output)."""
    out = []
    for line in Path(path).read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        m = re.match(r"CUE\s+(\d{1,2}:\d\d:\d\d)\s+(.*)", line)
        if m:
            label = next((lab for lab, text, _ in GUIDE if text == m[2].strip()), None)
            if label:
                out.append((label, secs_of_day(m[1])))
            continue
        m = re.match(r"([A-Za-z0-9_\-]+)\s+(\d{1,2}:\d\d:\d\d)\b", line)
        if m and m[1].lower() in ALIASES:
            out.append((ALIASES[m[1].lower()], secs_of_day(m[2])))
    return sorted(out, key=lambda x: x[1])


def unwrapped_walls(rows):
    """Each row's wall clock as seconds on one timeline (None where unreadable): a clock that jumps back by
    more than 12 h crossed midnight, so +24 h from there on (a log from 23:59 → 00:03)."""
    out, days, prev = [], 0, None
    for r in rows:
        w = secs_of_day(r["wall"])
        if w is not None:
            if prev is not None and w + days * 86400 < prev - 43200:
                days += 1
            w = prev = w + days * 86400
        out.append(w)
    return out


def mark_time(sod, walls):
    """A mark's clock time (secs of day) on the log's timeline: the day (−1, 0, +1) that puts it in or nearest
    the log, so a mark at 00:00:50 lands in a log that started at 23:59:00."""
    known = [w for w in walls if w is not None]
    if not known:
        return sod
    a, b = known[0], known[-1]
    return min((sod + k * 86400 for k in (0, 1, -1)), key=lambda t: max(a - t, t - b, 0))


def t_at(rows, t, walls=None):
    """t_s of the first row at or after a wall-clock time (on the unwrapped_walls timeline)."""
    walls = unwrapped_walls(rows) if walls is None else walls
    for r, w in zip(rows, walls):
        if w is not None and w >= t:
            return r["t_s"]
    return rows[-1]["t_s"] + 1 if rows else None


def stats(vals):
    vals = [v for v in vals if v is not None]
    if not vals:
        return None
    return {"n": len(vals), "median": round(statistics.median(vals), 2), "min": round(min(vals), 2),
            "max": round(max(vals), 2)}


def windows_from_marks(rows, marks):
    walls = unwrapped_walls(rows)
    marks = sorted(((label, mark_time(sod, walls)) for label, sod in marks), key=lambda x: x[1])
    w = {}
    for i, (label, t) in enumerate(marks):
        t0 = t_at(rows, t, walls)
        t1 = t_at(rows, marks[i + 1][1], walls) if i + 1 < len(marks) else rows[-1]["t_s"] + 1
        if label != "end":
            w[label] = (t0, t1)
    return w


def infer_windows(rows, volts):
    """Steps from the data alone (volts(row) -> V or None).
    rest   = rows before the engine computer first answers (key off); the whole log if it never answers;
             else (key on from the first row) rpm-0 rows up to 3 s before the crank
    crank  = cranking RPM (0 < rpm < 400) and/or the 3 s before the first running row, to 0.5 s after it;
             with no RPM sign of cranking, a sag of 1 V+ below resting after key-on (a crank with no RPM reads)
    running/idle/rpm2000 = running rows (idle under 1,000 RPM, rpm2000 1,700–2,600 RPM)
    Returns (windows, rest_is_key_off)."""
    w = {}
    t = [r["t_s"] for r in rows]
    i_run = next((i for i, r in enumerate(rows) if (r["rpm"] or 0) >= RUNNING), None)
    i_on = next((i for i, r in enumerate(rows) if r["rpm_read"] or r["module_V"] is not None), None)
    end = i_run if i_run is not None else len(rows)
    cranking = [i for i in range(end) if rows[i]["rpm_read"] and 0 < rows[i]["rpm"] < RUNNING]
    i_crank = cranking[0] if cranking else i_run
    if i_on is None:
        vw = volts_steps(rows, volts)
        if vw:  # battery volts only (no RPM, no module volts): steps from the volts themselves
            return vw, True
        w["rest"] = (t[0], t[-1] + 1)
    elif i_on > 0:
        w["rest"] = (t[0], t[i_on])
    elif i_crank is not None:
        w["rest"] = (t[0], max(t[0], t[i_crank] - 3))
    else:
        # key on from the first row and the engine never turned over by RPM (the "won't crank" case): rest is the
        # key-on rows before any sag of 1 V+ below the log's median (the sag search below then finds the crank)
        vs = [v for v in (volts(r) for r in rows) if v is not None]
        if vs:
            base = statistics.median(vs)
            first_sag = next((i for i, r in enumerate(rows) if (volts(r) or 99) < base - 1.0), None)
            w["rest"] = (t[0], t[first_sag] if first_sag else t[-1] + 1)
    if i_run is not None and i_run > 0:
        a = min(t[i_run] - 3, t[i_crank] - 1)
        w["crank"] = (a, t[i_run] + 0.5)
    elif cranking:
        w["crank"] = (t[cranking[0]] - 1, t[cranking[-1]] + 0.5)
    elif i_on is not None and "rest" in w and i_run is None and w["rest"][1] > w["rest"][0]:
        rest = [v for v in (volts(r) for r in rows if w["rest"][0] <= r["t_s"] < w["rest"][1]) if v is not None]
        if rest:
            base = statistics.median(rest)
            sag = [i for i in range(i_on, len(rows)) if (volts(rows[i]) or 99) < base - 1.0]
            if sag:
                w["crank"] = (t[sag[0]] - 0.5, t[sag[-1]] + 0.5)
    if i_run is not None:
        w["running"] = (t[i_run], t[-1] + 1)
    return w, i_on is None or i_on > 0


RUN_V = 13.2      # V held for RUN_READS reads in a row = engine running (volts-only logs)
RUN_READS = 5


CRANK_MAX_S = 6.0  # a 1 V+ dip longer than this isn't a crank (volts-only logs)


def volts_segments(rows, volts):
    """Battery-volts-only reads split into states, in log order, as [(state, t_start, t_end, [(t, v)])]:
    running = part of RUN_READS+ reads in a row at RUN_V+; crank = a dip of 1 V+ below the rest just before it,
    CRANK_MAX_S or shorter; after = reads after a crank until running or the end (unknown: didn't start, or running
    without charging); rest = everything else. A key-off step from running down to rest is rest, not a crank."""
    rv = [(r["t_s"], volts(r)) for r in rows if volts(r) is not None]
    n = len(rv)
    run = [False] * n
    i = 0
    while i < n:
        j = i
        while j < n and rv[j][1] >= RUN_V:
            j += 1
        if j - i >= RUN_READS:
            run[i:j] = [True] * (j - i)
        i = max(j, i + 1)
    groups = []
    for i in range(n):
        if groups and groups[-1][0] == run[i]:
            groups[-1][1].append(i)
        else:
            groups.append((run[i], [i]))
    end_t = lambda k: rv[k + 1][0] if k + 1 < n else rows[-1]["t_s"] + 1  # noqa: E731
    segs = []

    def emit(state, idx):
        if idx:
            segs.append((state, rv[idx[0]][0], end_t(idx[-1]), [rv[k] for k in idx]))

    for is_run, idx in groups:
        if is_run:
            emit("running", idx)
            continue
        quiet, state, k = [], "rest", 0
        while k < len(idx):
            base = statistics.median(rv[m][1] for m in quiet[-10:]) if len(quiet) >= 3 else None
            if base is not None and rv[idx[k]][1] < base - 1.0:
                j = k
                while j < len(idx) and rv[idx[j]][1] < base - 1.0:
                    j += 1
                if end_t(idx[j - 1]) - rv[idx[k]][0] <= CRANK_MAX_S:
                    emit(state, quiet)
                    emit("crank", idx[k:j])
                    quiet, state, k = [], "after", j
                    continue
                quiet += idx[k:j]  # a long sag (a load, a drain) is not a crank
                k = j
                continue
            quiet.append(idx[k])
            k += 1
        emit(state, quiet)
    return segs


def volts_steps(rows, volts):
    """Steps for a log with battery volts only (older car, or the computer never answered), from volts_segments:
    crank = the last crank followed by running (else the last crank); rest = the last rest segment before it (no
    crank: the longest rest); running = the running segment after that crank (else the first one).
    None when the log is all rest (then the whole log is a key-off rest)."""
    segs = volts_segments(rows, volts)
    if not segs or all(sg[0] == "rest" for sg in segs):
        return None

    def next_step(i):  # the segment a crank leads to, skipping the after-crank reads
        j = i + 1
        while j < len(segs) and segs[j][0] == "after":
            j += 1
        return j if j < len(segs) else None

    cranks = [i for i, sg in enumerate(segs) if sg[0] == "crank"]
    started = [i for i in cranks if next_step(i) is not None and segs[next_step(i)][0] == "running"]
    ci = started[-1] if started else cranks[-1] if cranks else None
    rests = [i for i, sg in enumerate(segs) if sg[0] == "rest" and (ci is None or i < ci)]
    if ci is not None:
        rest_i = rests[-1] if rests else None
    else:
        rest_i = max(rests, key=lambda i: segs[i][2] - segs[i][1]) if rests else None
    w = {}
    if rest_i is not None:
        w["rest"] = (segs[rest_i][1], segs[rest_i][2])
    run_i = None
    if ci is not None:
        j = next_step(ci)
        run_i = j if started and ci == started[-1] else None
        w["crank"] = (segs[ci][1] - 0.5, (segs[j][1] if run_i is not None else segs[ci][2]) + 0.5)
    if run_i is None:
        run_i = next((i for i, sg in enumerate(segs) if sg[0] == "running"), None)
    if run_i is not None:
        w["running"] = (segs[run_i][1], segs[run_i][2])
    return w


def analyse(path, marks=None):
    T = THRESHOLDS
    cols, rows = load(path)
    r = {"log": str(path), "marks": str(marks) if marks else None, "rows": len(rows), "steps": {},
         "verdicts": {}, "verdict": [], "notes": [], "thresholds": T}
    if cols and "t_s" not in cols:
        r["verdict"].append("Not a logger CSV: no t_s column (use a `charging log` or `obd_log` file).")
        return r
    if len(rows) < 3:
        r["verdict"].append("Too few rows to judge (the logger may still be starting).")
        return r
    has_batt = "batt_V" in cols and any(x["batt_V"] is not None for x in rows)
    has_mod = "module_V" in cols and any(x["module_V"] is not None for x in rows)
    if not (has_batt or has_mod):
        r["verdict"].append("No volts in this log (no batt_V or module_V column with values).")
        return r
    vcol = "batt_V" if has_batt else "module_V"
    r["volts_column"] = vcol

    def V(x):
        return x[vcol] if vcol == "batt_V" or x[vcol] is not None else None

    mk = parse_marks(marks) if marks else []
    if mk:
        win, source = windows_from_marks(rows, mk), "marks"
        key_off_rest = True
    else:
        win, key_off_rest = infer_windows(rows, V)
        source = "inferred"
        if marks:
            r["notes"].append(f"Marks file {Path(marks).name} has no step labels; steps inferred from RPM "
                              "(no loaded-idle step).")
    r["step_source"] = source
    i_run = next((i for i, x in enumerate(rows) if (x["rpm"] or 0) >= RUNNING), None)
    t_run = rows[i_run]["t_s"] if i_run is not None else None
    no_rpm = not any(x["rpm_read"] for x in rows)
    run_steps = [n for n in ("idle", "loads", "rpm2000") if n in win]
    if no_rpm:
        # battery volts only: the engine ran from the first running-step mark, or from where the volts rose
        if source == "marks":
            t_run = min(win[n][0] for n in run_steps) if run_steps else None
            r["notes"].append("No RPM in this log (battery volts only): steps taken from the marks as written.")
        else:
            t_run = win["running"][0] if "running" in win else None
            r["notes"].append(f"No RPM in this log (battery volts only): a 1 V+ sag = crank, {RUN_V} V+ held "
                              "= running.")

    def in_win(name, settle=0):
        a, b = win[name]
        return [x for x in rows if a + settle <= x["t_s"] < b]

    S = r["steps"]
    # ------------------------------------------------ rest
    if "rest" in win:
        S["rest"] = stats(V(x) for x in in_win("rest"))
    if "key_on" in win:
        S["key_on"] = stats(V(x) for x in in_win("key_on"))
    # ------------------------------------------------ crank: from the crank mark to 1 s after the first running row
    if "crank" in win:
        a, b = win["crank"]
        if source == "marks" and t_run is not None and t_run >= a:
            b = min(b, t_run + 0.5)
        cv = [(x["t_s"], V(x)) for x in rows if a <= x["t_s"] < b and V(x) is not None]
        S["crank"] = stats(v for _, v in cv)
        if S["crank"] is not None:
            S["crank"]["started"] = t_run is not None and t_run >= a
            if no_rpm and source != "marks" and t_run is None:
                S["crank"]["started"] = None  # volts only, never rose: running-but-not-charging looks like key-on
            S["crank"]["dip"] = crank_dip(cv)
    # ------------------------------------------------ running steps
    if source == "marks":
        for name in ("idle", "loads", "rpm2000"):
            if name in win:
                xs = in_win(name, SETTLE[name] if not (no_rpm and name == "rpm2000") else 5)
                if name == "rpm2000" and not no_rpm:
                    xs = [x for x in xs if RPM2000[0] <= (x["rpm"] or 0) <= RPM2000[1]]
                S[name] = stats(V(x) for x in xs)
                rpms = [x["rpm"] for x in xs if x["rpm"] is not None]
                if S[name] and rpms:
                    S[name]["rpm"] = round(statistics.median(rpms))
    elif "running" in win and no_rpm:
        # every running stretch counts for alternator and overcharging (10 s settle after a start)
        t0 = rows[0]["t_s"]
        run_w = [(a + (0 if a <= t0 else 10), b) for st, a, b, _ in volts_segments(rows, V) if st == "running"]
        vonly_run = [x for x in rows if any(a <= x["t_s"] < b for a, b in run_w)]
        S["running"] = stats(V(x) for x in vonly_run)
    elif "running" in win:
        run = [x for x in in_win("running", 10) if (x["rpm"] or 0) >= RUNNING]
        parked = [x for x in run if not x["speed_kph"]]
        idle = [x for x in parked if x["rpm"] < 1000]
        high = [x for x in parked if RPM2000[0] <= x["rpm"] <= RPM2000[1]]
        S["idle"] = stats(V(x) for x in idle)
        S["rpm2000"] = stats(V(x) for x in high)
        for name, xs in (("idle", idle), ("rpm2000", high)):
            if S[name]:
                S[name]["rpm"] = round(statistics.median(x["rpm"] for x in xs))
        S["running"] = stats(V(x) for x in run)
    S = r["steps"] = {k: v for k, v in S.items() if v}
    if source == "marks":  # a marked step with no readings must not vanish from the verdict silently
        empty = [n for n in win if n not in S]
        if empty:
            r["notes"].append("Marked step(s) with no volts read in their window: " + ", ".join(empty)
                              + ". Check the marks' times against the log; those steps aren't judged.")
    running_rows = [x for x in rows if t_run is not None and x["t_s"] >= t_run + 10 and (x["rpm"] or 0) >= RUNNING]
    if no_rpm and source == "marks":
        running_rows = [x for n in run_steps for x in in_win(n, SETTLE[n])]
    elif no_rpm and "running" in win:
        running_rows = vonly_run

    verdicts = r["verdicts"]
    # ------------------------------------------------ battery
    b_status, b_txt = [], []
    rest = S.get("rest")
    if rest:
        v = rest["median"]
        kind = "key off" if key_off_rest else "key on, engine off (reads ~0.1–0.2 V lower than key off)"
        if v >= RUN_V:  # no battery rests this high: the engine (or a charger) was on
            b_txt.append(f"the rest step reads {v:.2f} V, too high for a resting battery: the engine was running "
                         "(or a charger was on). Retest after an hour parked, key off")
        elif v > T["surface"]:
            b_status.append("ok")
            b_txt.append(f"resting {v:.2f} V ({kind}): surface charge, it was driven or charged recently; "
                         "it reads high, so retest after an hour parked")
        elif v >= T["rest_ok"]:
            b_status.append("ok")
            b_txt.append(f"resting {v:.2f} V ({kind}): charged")
        elif v >= T["rest_low"]:
            b_status.append("warn")
            b_txt.append(f"resting {v:.2f} V ({kind}): only about half charged. Charge it, then retest")
        else:
            b_status.append("bad")
            b_txt.append(f"resting {v:.2f} V ({kind}): discharged or weak. Charge it and have it load-tested "
                         "(free at most parts stores)")
    crank = S.get("crank")
    if crank and crank.get("dip") is not None:
        v = crank["dip"]
        if crank.get("started") is None:
            r["notes"].append(f"Battery volts only and they never rose to {RUN_V} V after the crank: either the "
                              "engine didn't start, or it ran without charging. Mark the steps with "
                              "`charging guide` (or by hand) to tell which.")
        elif not crank.get("started"):
            r["notes"].append("The engine cranked (or the volts sagged) but didn't start in this log.")
            b_txt.append("it cranked but the engine didn't start")
        if v >= T["crank_ok"]:
            b_status.append("ok")
            b_txt.append(f"cranking dip {v:.1f} V: strong")
        elif v >= T["crank_bad"]:
            b_status.append("warn")
            b_txt.append(f"cranking dip {v:.1f} V: borderline (healthy stays above {T['crank_ok']:.0f} V)")
        else:
            b_status.append("bad")
            b_txt.append(f"cranking dip {v:.1f} V: too low. The battery sags under the starter's load "
                         f"(healthy stays above {T['crank_ok']:.0f} V)"
                         + ("; it rested fine, so also suspect the battery cables or the starter"
                            if rest and rest["median"] >= T["rest_ok"] else ""))
    elif "crank" in win or i_run:
        msg = ("cranking dip not measured: the logger read volts too slowly during the crank "
               f"({vcol}{', every ~2 s in obd_log' if vcol == 'module_V' else ''}). Use `charging log`, which "
               "reads volts ~5-10 times a second")
        r["notes"].append(msg[:1].upper() + msg[1:] + ".")
        if crank:
            b_txt.append(msg)
    verdicts["battery"] = worst(b_status, b_txt, "no key-off rest or crank in this log (was the engine already running?)")

    # ------------------------------------------------ alternator
    a_status, a_txt = [], []
    idle = S.get("idle") or S.get("running")
    i_idle = None
    if idle:
        v = idle["median"]
        what = "idle" if S.get("idle") else "running"
        flat = rest["median"] + T["no_charge_gap"] if rest else None
        if flat is not None and source == "inferred" and v <= flat:
            # an inferred idle window can include loaded-idle rows: call it NOT CHARGING only when the running volts
            # never get clear of resting (90th percentile, so the alternator's best moments count, at any RPM);
            # otherwise it's just low (judged below)
            run_v = sorted(V(x) for x in running_rows if V(x) is not None)
            if run_v and run_v[int(0.9 * (len(run_v) - 1))] > flat:
                flat = None
        if flat is not None and v <= flat:
            i_idle = len(a_status)
            a_status.append("bad")
            a_txt.append(f"{what} {v:.2f} V, no higher than resting {rest['median']:.2f} V: NOT CHARGING. "
                         "Check the belt, the alternator fuse and the alternator plug")
        elif v > T["idle_high"]:
            a_status.append("warn")
            a_txt.append(f"{what} {v:.1f} V: too high (see Overcharging)")
        elif v >= T["idle_ok"]:
            a_status.append("ok")
            a_txt.append(f"{what} {v:.1f} V: charging")
        elif v >= T["idle_low"]:
            i_idle = len(a_status)
            a_status.append("warn")
            a_txt.append(f"{what} {v:.1f} V: low side (some cars with smart charging idle here; recheck with loads)")
        else:
            i_idle = len(a_status)
            a_status.append("bad")
            a_txt.append(f"{what} {v:.1f} V: not charging enough (healthy {T['idle_ok']}–{T['idle_high']} V)")
    loads = S.get("loads")
    if loads:
        v = loads["median"]
        if v > T["over_warn"]:
            a_status.append("warn")
            a_txt.append(f"loaded idle {v:.1f} V: too high (see Overcharging)")
        elif v >= T["loaded_ok"]:
            a_status.append("ok")
            a_txt.append(f"loaded idle {v:.1f} V: keeps up")
        elif v >= T["loaded_bad"]:
            a_status.append("warn")
            a_txt.append(f"loaded idle {v:.1f} V: barely keeping up at idle")
        else:
            a_status.append("bad")
            a_txt.append(f"loaded idle {v:.1f} V: the battery is draining with the loads on "
                         f"(healthy ≥ {T['loaded_ok']:.1f} V)")
    high = S.get("rpm2000")
    if high:
        v = high["median"]
        lab = f"{high.get('rpm', 2000):,.0f} RPM{' with loads' if loads else ''}"
        if v > T["over_warn"]:
            a_status.append("warn")
            a_txt.append(f"{lab} {v:.1f} V: too high (see Overcharging)")
        elif v >= T["high_ok"]:
            a_status.append("ok")
            a_txt.append(f"{lab} {v:.1f} V: good output")
        elif v >= T["high_bad"]:
            a_status.append("warn")
            a_txt.append(f"{lab} {v:.1f} V: low side")
        else:
            a_status.append("bad")
            a_txt.append(f"{lab} {v:.1f} V: low even at speed (healthy ≥ {T['high_ok']:.1f} V)")
    good = [n for n, st in ((LABEL["loads"], loads), (LABEL["rpm2000"], high))
            if st and (T["loaded_ok"] if st is loads else T["high_ok"]) <= st["median"] <= T["over_warn"]]
    if i_idle is not None and good:
        # A low idle with healthy loaded / 2,000 RPM volts is smart charging (the computer lowers the target when
        # the battery is full), not a weak alternator: the alternator delivered as soon as it was asked to.
        a_status[i_idle] = "warn"
        a_txt[i_idle] = (f"{what} {idle['median']:.1f} V with no loads, but {' and '.join(good)} "
                         f"{'were' if len(good) > 1 else 'was'} healthy: "
                         "likely smart charging (the computer lowers idle volts when the battery is full; "
                         "normal on many newer cars), not a weak alternator")
    never = ("under 10 s of running data in this log (too short to judge)" if t_run is not None
             else "the engine never ran in this log")
    if crank and crank.get("started") is None and not a_status:
        a_status.append("warn")
        a_txt.append(f"not seen charging: the volts never rose above {RUN_V} V after the crank. If the engine "
                     "was running, the alternator isn't charging; if it didn't start, mark the steps and retest")
    verdicts["alternator"] = worst(a_status, a_txt, never)
    if "bad" in a_status:  # its own sentence, not one more "; " item
        verdicts["alternator"]["text"] += (". Next: check the belt (tension, glazing, squeal) and the battery and "
                                           "alternator cables, then a free alternator test at a parts store")

    # ------------------------------------------------ overcharging
    o_status, o_txt = [], []
    meds = {k: S[k]["median"] for k in ("idle", "loads", "rpm2000", "running") if S.get(k)}
    spikes = longest_run([V(x) for x in running_rows], T["over_spike"])
    if meds or running_rows:
        top_k = max(meds, key=meds.get) if meds else None
        top = meds.get(top_k)
        if (top is not None and top > T["over_bad"]) or spikes >= 3:
            o_status.append("bad")
            o_txt.append((f"{LABEL[top_k]} {top:.1f} V" if top and top > T["over_bad"] else
                          f"{spikes} reads in a row over {T['over_spike']} V")
                         + f" (healthy under {T['over_warn']} V). The voltage regulator (inside the alternator on "
                         "most cars) is failing. It cooks the battery and can damage electronics: don't drive far")
        elif top is not None and top > T["over_warn"]:
            o_status.append("warn")
            o_txt.append(f"{LABEL[top_k]} {top:.1f} V: high side. Normal for a few minutes after a start while the "
                         "battery recharges; recheck after 10 minutes of driving")
        else:
            rng = stats(V(x) for x in running_rows)
            o_status.append("ok")
            o_txt.append(f"running {rng['min']:.1f}–{rng['max']:.1f} V" if rng else "running volts normal")
    if crank and crank.get("started") is None:
        never = "not judged: the engine may not have been running (battery volts only, they never rose after the crank)"
    verdicts["overcharging"] = worst(o_status, o_txt, never)

    # ------------------------------------------------ wiring
    pairs = [(x["batt_V"], x["module_V"]) for x in running_rows
             if x["batt_V"] is not None and x["module_V"] is not None]
    if len(pairs) >= 5:
        gap = statistics.median(a - b for a, b in pairs)
        r["steps"]["port_minus_module_V"] = round(gap, 2)
        if abs(gap) > T["wiring_gap"]:
            verdicts["wiring"] = {"status": "warn", "text": (
                f"OBD-port volts and engine-computer volts differ by {gap:+.2f} V while running: suspect a bad "
                "ground or connection. A voltage-drop test with a multimeter finds it (reference §Wiring)")}
        else:
            verdicts["wiring"] = {"status": "ok", "text": f"port and computer volts agree ({gap:+.2f} V)"}
    else:
        verdicts["wiring"] = {"status": "na", "text": "not measured (needs both batt_V and module_V while running)"}
    if verdicts["battery"]["status"] == "bad" and rest and rest["median"] >= T["rest_ok"]:
        # On the Battery verdict: Wiring is "na" (and not printed) on logs without module_V.
        verdicts["battery"]["text"] += ("; resting volts were fine but the crank dip wasn't: clean and tighten "
                                        "both battery terminals before buying a battery")

    names = {"battery": "Battery", "alternator": "Alternator", "overcharging": "Overcharging", "wiring": "Wiring"}
    words = {"ok": "OK", "warn": "CHECK", "bad": "BAD", "na": "not measured"}
    for k in ("battery", "alternator", "overcharging", "wiring"):
        v = verdicts[k]
        if k == "wiring" and v["status"] == "na":
            continue
        word = "none" if (k == "overcharging" and v["status"] == "ok") else words[v["status"]]
        r["verdict"].append(f"{names[k]}: {word}. {v['text'][:1].upper() + v['text'][1:]}.")
    if source == "inferred" and not marks:
        r["notes"].append(f"No marks file: steps inferred from {'the volts' if no_rpm else 'RPM'} (no loaded-idle "
                          "step). For the full test run "
                          "`charging log` with `charging guide`.")
    return r


PAIR_GAP_S = 0.6     # s: two volts reads further apart than this aren't "in a row" for the crank dip


def crank_dip(reads):
    """Lowest volts held for 2 reads in a row, from [(t_s, volts)]: min over neighbouring pairs of the pair's max.
    A single low read is the starter's inrush spike (a few ms), which pulls even a healthy battery under 9.6 V;
    it isn't judged. Pairs count only when the reads are at most PAIR_GAP_S apart, so sparse data (obd_log's
    module_V every ~2 s) gives None (not measured) instead of hiding the dip behind a later, higher read."""
    reads = [(t, v) for t, v in reads if v is not None]
    pairs = [max(a[1], b[1]) for a, b in zip(reads, reads[1:]) if b[0] - a[0] <= PAIR_GAP_S]
    return round(min(pairs), 2) if pairs else None


def worst(statuses, texts, none="no step for it in this log"):
    if not statuses:
        return {"status": "na", "text": "; ".join(texts) or none}
    s = "bad" if "bad" in statuses else "warn" if "warn" in statuses else "ok"
    return {"status": s, "text": "; ".join(texts)}


def longest_run(vals, above):
    best = cur = 0
    for v in vals:
        if v is None:
            continue
        cur = cur + 1 if v > above else 0
        best = max(best, cur)
    return best


def print_report(r):
    print(f"Charging check: {Path(r['log']).name}"
          + (f"  (steps from {Path(r['marks']).name})" if r.get("step_source") == "marks" else ""))
    for v in r["verdict"]:
        print(f"• {v}")
    if r.get("steps"):
        print("\nDetails")
        print(f"  {'step':12s} {'reads':>5s} {'median V':>9s} {'min V':>6s} {'max V':>6s} {'rpm':>6s}")
        for k, s in r["steps"].items():
            if isinstance(s, dict):
                print(f"  {k:12s} {s['n']:5d} {s['median']:9.2f} {s['min']:6.2f} {s['max']:6.2f} "
                      f"{s.get('rpm', ''):>6}")
        print(f"  volts from {r.get('volts_column')}, steps {r.get('step_source')}")
    for n in r.get("notes", []):
        print(f"  Note: {n}")


def pick(paths):
    """[dir] [file] in either order; dir defaults to the current directory. Default log: newest *charging*.csv."""
    from scorecard import resolve_dir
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
        hits = [p for p in (d / "logs").glob("*charging*.csv") if not p.name.endswith("_annotated.csv")]
        if not hits:
            sys.exit(f"no logs/*charging*.csv in {d}: run `./diag <vehicle> charging log` and `charging guide` "
                     "first (see /charging), or pass a log.csv")
        f = max(hits, key=lambda p: (p.stat().st_mtime, p.name))
    if not f.exists():
        sys.exit(f"no such log: {f}")
    return f


def main(argv=None):
    ap = argparse.ArgumentParser(prog="charging", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    lg = sub.add_parser("log", help="fast volts logger (hardware)")
    lg.add_argument("secs", nargs="?", type=float, default=600)
    lg.add_argument("--wait", type=float, default=0, metavar="S")
    lg.add_argument("--port")
    gd = sub.add_parser("guide", help="spoken steps + marks file")
    gd.add_argument("--log", default="logs/*charging*.csv", metavar="GLOB")
    gd.add_argument("--speed", type=float, default=1.0, help=argparse.SUPPRESS)  # tests: run N times faster
    ck = sub.add_parser("check", help="offline verdicts from a saved log")
    ck.add_argument("paths", nargs="*", help="[vehicle dir] [log.csv]")
    ck.add_argument("--marks", metavar="FILE", help="step marks (default <log>_marks.txt beside the log)")
    ck.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    if a.cmd == "log":
        if a.port:
            import os
            os.environ["OBD_PORT"] = a.port
        return log_cmd(a.secs, a.wait)
    if a.cmd == "guide":
        return guide_cmd(a.log, a.speed)
    f = pick(a.paths)
    marks = Path(a.marks).expanduser() if a.marks else marks_path(f)
    if a.marks and not marks.exists():
        sys.exit(f"no such marks file: {a.marks}")
    r = analyse(f, marks if marks.exists() else None)
    if a.json:
        print(json.dumps(r, indent=2, default=str, ensure_ascii=False))
    else:
        print_report(r)
    return 0


if __name__ == "__main__":
    sys.exit(main())
