"""auto_drive: randomized whole-day scenarios with an oracle (#85 review rounds 2 and 3).

Each seed builds one deterministic "day" for a parked car with a Pi watching it:
  - a battery resting at 12.1-13.1 V with surface charge that decays after every drive or charge (in 2-25 min,
    or 1-6 h on COLD_DAYS), read in ATRV's 0.1 V steps;
  - errands: key-on dips of 0.05-0.4 V held 2-20 s, cranks dipping to 9-10 V for 1-4 s, key on and no start;
  - per-run voltage traces: a conventional alternator stepping +-0.5 V between 13.5 and 14.8 V, or a smart
    alternator alternating low (12.6-13.1 V) and high (14.0-14.8 V) phases; start-stop cars auto-stop at
    lights for 10-120 s (key on, RPM 0, 12.0-12.5 V);
  - steady chargers, cycling maintainers (7-20 climbs an hour), bulk chargers ramping up 0.2-0.3 V every
    3-6 min, and a charger left on through a key on;
  - dome-light dips, hand `drive stop`s mid-drive, logger stalls, adapter I/O errors and service restarts;
  - a flat battery (10.4-10.9 V, under CRANK_V, bobbing 0.5 V over it) for 20-90 min: each fall looks like a crank.
Smart-alternator days run with probe_every_s = 300 (what `auto_drive status` advises for such a car).

The watcher runs against it through the same fakes as test_auto_drive.py, and the oracle checks:
  - every engine run gets a drive by the crank + START_BOUND_S (smart-alternator days: + probe_every_s; a
    charger pushing at key on: + charger_check_s + CHARGER_SLACK_S, the paced PCM check);
  - a run with no drive, or a later one, is never silent: a "Possible drive ... not logged" line about this run
    (from its key on - 30 s, never a maintainer's routine cycle, not one repeating since before it unless its
    leading voltage moved LEVEL_V or crossed start_v) before the late start, or by key off + MISS_TRACE_S. Two
    named exceptions (the documented limits), counted, not failed: a drive under a charger shorter than that
    bound, and a smart-alternator drive shorter than probe_every_s that no poll could see (see invisible());
  - no drive starts with the key off, and never again in a run the owner stopped by hand;
  - labels match the truth: key_on before the crank finished, engine_running with the engine turning,
    "restarted" only after a real logger stall in that run, never "Pi booted after engine start" (same boot);
  - a run with no stall or hand stop is one drive: no split at a start-stop light or a voltage step;
  - every drive is stopped by key off + no_answer_s + STOP_SLACK_S;
  - a logger that stalls mid-run (engine still running) is restarted: a drive stopped for no new rows during the
    stall gets a "stopped updating" drive within STALL_SLACK_S of the stop, or, when the hour's PCM checks are
    all used, a "Possible drive" line saying so and the drive within STALL_SLACK_S of the first free check;
  - silent PCM checks (0100s asking whether the car is on, unanswered) stay within confirm_cap_per_h in any
    hour, key-off 0100s within probe_cap_per_h + confirm_cap_per_h (+ 3600 / probe_every_s when it's
    set; the paced charger checks are inside the confirm cap), and answered 0100s while parked (checking whether the engine is off) about one per offcheck_every_s;
  - the watcher is never left disarmed: the day ends with a quiet hour and one more errand that must log.

  python tests/test_auto_drive_sim.py [first_seed] [count] [hours]   more seeds by hand (default 0 500 6)
"""
import json
import math
import os
import random
import re
import sys
import unittest
from pathlib import Path

os.environ["CAR_DIAG_VOICE"] = "0"
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import auto_drive as ad  # noqa: E402
import test_auto_drive as T  # noqa: E402

START_BOUND_S = 30   # crank -> drive running (key-on start, else the first >= start_v poll, plus error retries)
STOP_SLACK_S = 30
CHARGER_SLACK_S = 60  # the paced check's due time -> its poll, adapter errors and a held slot
MISS_TRACE_S = 600   # a run with no drive is recorded ("Possible drive ... not logged") by key off + this
STALL_SLACK_S = 60  # stall noticed (no_answer_s) -> PCM check -> restarted drive, plus error retries
SEEDS = int(os.environ.get("AUTO_DRIVE_SIM_SEEDS", "300"))
HOURS = float(os.environ.get("AUTO_DRIVE_SIM_HOURS", "6"))
SMART_PROBE_EVERY_S = 300
START_STOP_STOP_AFTER_S = 600
COLD_DAYS = 0.3  # share of days with a slow (1-6 h) surface-charge decay
# seeds that once failed (review rounds 4-6): a stall with the PCM checks used (9589, 9651), drives hidden by a
# charger (16, 8140, 8729, 9410, 9653, 9884), a smart-alternator drive seen only as surface charge (9326)
REGRESSION_SEEDS = (16, 8140, 8729, 9326, 9410, 9589, 9651, 9653, 9884,
                    # round 8: charger levels outliving the unplug (10078), "engine running" on a key on at surface
                    # level (5696, 10564), a smart-alternator drive under a surface-charged rest (4069)
                    4069, 5696, 10078, 10564,
                    # round 9: a start held behind the hour's PCM checks (18828, 21866, 25236, 28619, 33886), a key on
                    # under a charger labeled "engine running" (33067, 34960)
                    18828, 21866, 25236, 28619, 33067, 33886, 34960)


class Day:
    """The truth for one seeded day: volts, key and RPM at any second."""

    def __init__(self, seed, hours=HOURS):
        rng = self.rng = random.Random(seed)
        self.seed = seed
        self.rest = rng.uniform(12.1, 13.1)
        self.tau = rng.uniform(120, 1500)        # surface-charge decay time constant
        cold = random.Random(seed * 7 + 1)       # (its own stream: the other draws stay as they were)
        if cold.random() < COLD_DAYS:            # a cold battery: surface charge that takes 1-6 h to decay
            self.tau = cold.uniform(3600, 6 * 3600)
        self.surface = rng.uniform(13.1, 13.4)   # right after a drive / charge
        self.smart = rng.random() < 0.3          # smart alternator: running volts often under 13.2
        self.start_stop = rng.random() < 0.3
        self.settings = {"probe_every_s": SMART_PROBE_EVERY_S} if self.smart else {}
        if self.start_stop:  # the owner's setting for start-stop (docs): the 60 s default splits at long lights
            self.settings["stop_after_s"] = START_STOP_STOP_AFTER_S
        self.errands, self.chargers, self.domes, self.restarts, self.flats = [], [], [], [], []
        self.err_p = rng.choice([0.0, 0.0, 0.01, 0.03])
        end = hours * 3600
        t = rng.uniform(120, 1500)
        while t < end:
            kind = rng.choices(["errand", "nostart", "charger", "maintainer", "ramp", "flat"],
                               [6, 1, 1, 1, 0.5, 0.3])[0]
            if kind == "flat":  # a flat battery (left a light on): under CRANK_V on every poll
                b = t + rng.uniform(1200, 5400)
                lo = rng.uniform(10.4, 10.9)  # bobbing over CRANK_V as loads switch (a reading a minute)
                self.flats.append((t, b, [lo + rng.choice([0, 0, 0.5]) for _ in range(int((b - t) // 60) + 1)]))
                t = b + rng.uniform(600, 2400)
            elif kind in ("charger", "maintainer", "ramp"):
                c = {"a": t, "b": t + rng.uniform(600, 3 * 3600), "v": rng.uniform(13.5, 13.8)}
                if kind == "maintainer":  # 7-20 climbs an hour
                    c["period"] = rng.uniform(180, 500)
                    c["duty"] = rng.uniform(0.2, 0.6)
                if kind == "ramp":  # a bulk-stage charger: a new level 0.2-0.3 V higher every 3-6 min, up to v
                    c["v"] = rng.uniform(14.2, 14.7)
                    c["ramp"] = (rng.uniform(13.2, 13.4), rng.uniform(0.2, 0.3), rng.uniform(180, 360))
                self.chargers.append(c)
                if rng.random() < 0.3:  # the owner drives off with it still plugged in (it stays on)
                    self._errand(rng.uniform(c["a"] + 300, c["b"] - 100) if c["b"] - c["a"] > 500 else c["a"] + 300)
                    c["b"] = max(c["b"], self.errands[-1]["key_off"] + 60)
                t = c["b"] + rng.uniform(600, 2400)
            else:
                t = self._errand(t, start=kind == "errand") + rng.uniform(300, 3600)
        for _ in range(rng.randint(0, 12)):
            a = rng.uniform(0, end)
            self.domes.append((a, a + rng.uniform(10, 90), rng.uniform(0.15, 0.5)))
        self.restarts = sorted(rng.uniform(0, end) for _ in range(rng.randint(0, 3)))
        # a quiet hour, then one last errand that must log: the watcher is never left disarmed
        self.final = self._errand(max(t, end) + 3600, start=True, plain=True)
        self.end = self.final + 600

    def _errand(self, t, start=True, plain=False):
        rng = self.rng
        e = {"key_on": t, "dip": rng.uniform(0.05, 0.4), "pre": rng.uniform(2, 20)}
        if start:
            e["crank"] = t + e["pre"]
            e["crank_v"] = rng.uniform(9.0, 10.0)
            e["crank_end"] = e["crank"] + rng.uniform(1, 4)
            e["run_end"] = e["crank_end"] + rng.uniform(120, 2400)
            e["trace"] = self._trace(e["crank_end"], e["run_end"])
            e["key_off"] = e["run_end"] + (0 if rng.random() < 0.7 else rng.uniform(5, 120))
            run = e["run_end"] - e["crank"]
            if not plain and rng.random() < 0.15 and run > 200:
                e["hand_stop"] = rng.uniform(e["crank"] + 60, e["run_end"] - 30)
            if not plain and rng.random() < 0.2 and run > 400:
                a = rng.uniform(e["crank"] + 60, e["run_end"] - 300)
                e["stall"] = (a, a + rng.uniform(70, 280))
        else:
            e["key_off"] = t + rng.uniform(10, 150)
        self.errands.append(e)
        return e["key_off"]

    def _trace(self, a, b):
        """[(t0, t1, volts, rpm)] for one run: alternator steps or phases, plus start-stop auto-stops."""
        rng, out, t = self.rng, [], a
        if self.smart:
            low = rng.random() < 0.5
            while t < b:
                d = rng.uniform(30, 400)
                out.append((t, min(b, t + d), rng.uniform(12.6, 13.1) if low else rng.uniform(14.0, 14.8), 760))
                t, low = t + d, not low
        else:
            v = rng.uniform(13.7, 14.6)
            while t < b:
                d = rng.uniform(30, 300)
                out.append((t, min(b, t + d), v, 760))
                t, v = t + d, min(14.8, max(13.5, v + rng.choice([-0.5, -0.2, 0.2, 0.5])))
        if self.start_stop:  # auto-stops at lights, at least 60 s after the crank
            stops, t = [], a + rng.uniform(60, 300)
            while t + 10 < b:
                d = min(rng.uniform(10, 120), b - t)
                stops.append((t, t + d, rng.uniform(12.0, 12.5), 0))
                t += d + rng.uniform(120, 600)
            out = stops + out  # looked up first
        return out

    # ------------------------------------------------------------------ truth
    def _last_high_end(self, t):
        ends = [e["run_end"] for e in self.errands if "crank" in e and e["run_end"] <= t]
        ends += [c["b"] for c in self.chargers if c["b"] <= t]
        return max(ends) if ends else None

    def resting(self, t):
        v = self.rest
        h = self._last_high_end(t)
        if h is not None:
            v += (self.surface - self.rest) * math.exp(-(t - h) / self.tau)
        return v

    def charger_v(self, t):
        """The charger's level at t while one is plugged in and pushing, else None."""
        for c in self.chargers:
            if c["a"] <= t < c["b"]:
                if "ramp" in c:
                    v0, step, every = c["ramp"]
                    return min(c["v"], v0 + step * ((t - c["a"]) // every))
                if "period" not in c or (t - c["a"]) % c["period"] < c["duty"] * c["period"]:
                    return c["v"]
        return None

    def base(self, t):
        """Key-off battery voltage without dome lights: charger, maintainer off phase, or rest."""
        c = self.charger_v(t)
        if c is not None:
            return c
        for a, b, vs in self.flats:
            if a <= t < b:
                return vs[int((t - a) // 60)]
        for m in self.chargers:  # maintainer off phase: surface charge decaying (60 s) toward rest
            if m["a"] <= t < m["b"] and "period" in m:
                off = (t - m["a"]) % m["period"] - m["duty"] * m["period"]
                return self.rest + (self.surface - self.rest) * math.exp(-off / 60)
        return self.resting(t)

    def at(self, t):
        """(volts, key_on, rpm)."""
        for e in self.errands:
            if e["key_on"] <= t < e["key_off"]:
                if "crank" in e and e["crank"] <= t < e["crank_end"]:
                    return e["crank_v"], True, 220
                if "crank" in e and e["crank_end"] <= t < e["run_end"]:
                    for a, b, v, rpm in e["trace"]:
                        if a <= t < b:
                            c = self.charger_v(t)
                            return (v if c is None else max(v, c)), True, rpm
                return self.base(t) - e["dip"], True, 0
        v = self.base(t)
        for a, b, d in self.domes:
            if a <= t < b:
                v -= d
        return v, False, 0

    def run_of(self, t):
        for e in self.errands:
            if "crank" in e and e["key_on"] <= t < e["key_off"]:
                return e
        return None


class SimCar(T.Car):
    def __init__(self, clock, day):
        self.clock, self.day = clock, day

    def at(self, t=None):
        t = self.clock.t if t is None else t
        v, key, rpm = self.day.at(t)
        return (None, round(v, 1), key, rpm)  # ATRV reads in 0.1 V steps


class SimRig(T.Rig):
    def __init__(self, day):
        super().__init__([T.seg(1, T.OFF)], settings=day.settings)
        self.day = day
        self.confirms = []        # times of silent PCM checks (Watcher._confirm), across service restarts
        self.recorded = []        # (t, key, why) of each "Possible drive" line (Watcher._missed), across restarts
        self._watch_confirms()
        self.car = SimCar(self.clock, day)
        self.rng = random.Random(day.seed * 7919 + 1)
        self.drive_run = None     # the errand the current drive belongs to
        self.hand_stopped = set()
        self.timed = []           # (t, message) of every watcher log line, across service restarts
        self.w.log = self._log

    def excuses(self):
        """(t, key, reason) of each "Possible drive" line recorded (none is ever taken back)."""
        return list(self.recorded)

    def polls(self, a, b):
        """The ATRV readings the watcher got (answered polls) between a and b."""
        return [self.day.at(t)[0] for t, c, _on in self.sent if c == "ATRV" and a <= t <= b]

    def free_check_at(self, t):
        """The first second from t with a PCM check free (fewer silent checks than the cap in the trailing hour)."""
        cap = self.w.s["confirm_cap_per_h"]
        return next(x for x in range(int(t), int(t) + 7300) if sum(1 for c in self.confirms if x - 3600 < c <= x) < cap)

    def _log(self, m):
        self.timed.append((self.clock.t, m))
        self.lines.append(m)

    def open_adapter(self):
        assert not self.running, "watcher opened the port while a drive holds it"
        if self.rng.random() < self.day.err_p:
            raise OSError(5, "Input/output error (sim)")
        a = FlakyAdapter(self.car, self.sent, self.rng, self.day.err_p)
        self.adapters.append(a)
        return a

    def latest_row(self):
        e = self.day.run_of(self.clock.t)
        if self.running and e and "stall" in e and e["stall"][0] <= self.clock.t < e["stall"][1]:
            return {"t_s": f"stall{e['stall'][0]}", "rpm": "760", "module_V": "14.2"}
        return super().latest_row()

    def new_watcher(self, saved):
        self.w = ad.Watcher(self.w.s, open_adapter=self.open_adapter, drive=self, now=self.clock.now,
                            wall=self.clock.wall, sleep=self.clock.sleep, log=self._log,
                            port_busy=lambda: False, saved=saved)
        self._watch_confirms()

    def _watch_confirms(self):
        orig_missed = self.w._missed

        def missed(key, why, v=None):
            out = orig_missed(key, why, v)
            if self.w.last_entry is not None:
                self.recorded.append((self.clock.t, key, why))
            return out
        self.w._missed = missed
        orig = self.w._confirm

        def confirm(g, v, *a, **k):
            on = orig(g, v, *a, **k)
            if not on:  # silent checks: the key-off exposure the cap bounds
                self.confirms.append(self.clock.t)
            return on
        self.w._confirm = confirm


class FlakyAdapter(T.FakeAdapter):
    def __init__(self, car, log, rng, p):
        super().__init__(car, log)
        self.rng, self.p = rng, p

    def cmd(self, c, wait=5.0):
        if self.rng.random() < self.p:
            raise OSError(5, "Input/output error (sim)")
        return super().cmd(c, wait)


def run_day(seed, hours=HOURS, limits=None):
    """Simulate one day; returns a list of oracle violations (empty = pass). Runs missed within the documented
    short-drive-under-a-charger limit are appended to `limits` (when given) instead of failing."""
    day = Day(seed, hours)
    r = SimRig(day)
    bad = []
    restarts = list(day.restarts)
    s = r.w.s
    while r.clock.t < day.end:
        t = r.clock.t
        if restarts and t >= restarts[0]:
            restarts.pop(0)
            r.new_watcher(json.loads(json.dumps(r.w.status())))  # as written to logs/.auto_drive.json
        e = day.run_of(t)
        if e and "hand_stop" in e and t >= e["hand_stop"] and id(e) not in r.hand_stopped and r.running:
            r.hand_stopped.add(id(e))  # the owner's `drive stop`; only counts if a drive was running
            r.running = False
            r.events.append(("handstop", t))
        n_start = len(r.starts())
        r.clock.sleep(r.w.tick())
        if len(r.starts()) > n_start:  # judge the start against the truth at the moment it was made
            _, ts, reason, _at, note = r.starts()[-1]
            v, key, rpm = day.at(ts)
            run = day.run_of(ts)
            if not key:
                bad.append(f"start at {ts:.0f} with the key off ({reason})")
            elif run is None:
                if reason not in ("key_on", "car_on"):
                    bad.append(f"{reason} start at {ts:.0f} on a key-on-no-start")
            else:
                if id(run) in r.hand_stopped:
                    bad.append(f"start at {ts:.0f} in a run the owner stopped by hand")
                # a 2-poll drop that began before the crank can be answered just after it; on a smart alternator a
                # later drop (low phase, auto-stop) looks the same as key on: the documented labelling limit
                late = run["crank_end"] + (s["wake_polls"] + 1) * s["poll_s"]
                if reason == "key_on" and ts >= late and not day.smart:
                    bad.append(f"key_on label at {ts:.0f}, engine already running since {run['crank_end']:.0f} "
                               f"({'smart' if day.smart else 'conventional'}{', start-stop' if day.start_stop else ''})")
                # car_on (periodic probe, or a drop under a charger) claims only that the car was on
                if reason == "engine_running" and ts < run["crank"]:
                    bad.append(f"engine_running label at {ts:.0f} before the crank at {run['crank']:.0f}")
                if "stopped updating" in note and not ("stall" in run and ts >= run["stall"][0]):
                    bad.append(f"'restarted' label at {ts:.0f} with no logger stall in that run")
            if reason == "booted_running":
                bad.append(f"booted_running at {ts:.0f} in the same boot")
        # stops: a drive still running long after key off
        if r.running:
            last_off = max([x["key_off"] for x in day.errands if x["key_off"] <= t], default=None)
            if last_off is not None and not day.at(t)[1] and t > last_off + s["no_answer_s"] + STOP_SLACK_S \
                    and day.run_of(t) is None:
                bad.append(f"drive still running at {t:.0f}, key off since {last_off:.0f}")
                r.running = False
    # every run got a drive by crank + bound (smart alternator: the periodic probe's interval too), and a run with
    # no drive (or a late one) is never silent: a "Possible drive" line by key off + MISS_TRACE_S (or before it)
    starts = [x[1] for x in r.starts()]
    stops = [x[1] for x in r.stops()]
    lines = r.excuses()

    def vsplit(why):
        """(leading volts or None, the reason with its numbers masked)."""
        m = re.match(r"(\d+\.\d) V", why)
        return (float(m.group(1)) if m else None), re.sub(r"[0-9.:]+", "#", why[m.end() if m else 0:])

    def about(e, until):
        """Lines about this run: from its key on (-30 s), never a maintainer's routine cycle line, and not one
        repeating since before it (the same reason in the MISSED_EVERY_S + 60 s before, a dome-light probe cap, a
        charger's budget). A line with a leading voltage is a new event only when that voltage moved LEVEL_V or
        more from every earlier one with the same reason, or crossed start_v."""
        before = [vsplit(w) for t, k, w in lines
                  if e["key_on"] - 30 - ad.MISSED_EVERY_S - 60 <= t < e["key_on"] - 30]

        def new(w):
            v, rest = vsplit(w)
            same = [bv for bv, br in before if br == rest]
            return not same or v is not None and all(
                bv is not None and (abs(v - bv) >= ad.LEVEL_V - 1e-9 or (v >= s["start_v"]) != (bv >= s["start_v"]))
                for bv in same)
        return [t for t, k, w in lines if e["key_on"] - 30 <= t <= until and k not in ad.ROUTINE_KEYS and new(w)]

    def invisible(e):
        """THE SECOND NAMED LIMIT (docs/raspberry-pi.md): a smart-alternator drive shorter than probe_every_s that
        no poll could see. Every answered poll from key on to key off + MISS_TRACE_S read >= CRANK_V and under
        start_v (no crank, no charging level, no surface charge left over it), and no wake_polls polls in a row
        from key on to key off sat wake_drop_v under the reading before key on."""
        if not day.smart or e["run_end"] - e["crank"] >= s["probe_every_s"]:
            return False
        pre = r.polls(e["key_on"] - 120, e["key_on"] - 1e-6)
        seen = [round(v, 1) for v in r.polls(e["key_on"], e["key_off"] + MISS_TRACE_S)]
        if not pre or any(v < ad.CRANK_V or v >= s["start_v"] for v in seen):
            return False
        base, run = round(pre[-1], 1), 0
        for v in [round(v, 1) for v in r.polls(e["key_on"], e["key_off"])]:  # (a dome light after it isn't the run)
            run = run + 1 if base - v >= s["wake_drop_v"] - 1e-9 else 0
            if run >= s["wake_polls"]:
                return False
        return True

    bound = START_BOUND_S + s["probe_every_s"]
    for e in day.errands:
        if "crank" not in e:
            continue
        mine = [ts for ts in starts if e["key_on"] <= ts < e["key_off"]]
        # a charger still pushing at key on can hide the key-on drop and match the alternator's level: then the
        # paced PCM check (every charger_check_s) finds it, so the bound grows by that much
        on = [c for c in day.chargers if c["a"] <= e["key_on"] < c["b"]]
        b = bound + (s["charger_check_s"] + CHARGER_SLACK_S if on else 0)
        traced = bool(about(e, mine[0] if mine else e["key_off"] + MISS_TRACE_S))
        if mine and mine[0] <= e["crank"] + b:
            pass
        elif mine:
            if not traced:
                bad.append(f"run with crank at {e['crank']:.0f} started late ({mine[0] - e['crank']:+.0f} s, bound "
                           f"{b} s) with no 'Possible drive' line before it ({'charger, ' if on else ''}"
                           f"{'smart' if day.smart else 'conventional'} alternator)")
        elif traced:
            pass
        elif on and e["run_end"] - e["crank"] < b:
            # THE NAMED LIMIT (docs/raspberry-pi.md): a drive under a charger that hides its key on can be up to
            # charger_check_s old before the PCM is asked; one that ends sooner may be missed with nothing to show
            if limits is not None:
                limits.append((seed, round(e["crank"]), round(e["run_end"] - e["crank"]), "charger"))
        elif invisible(e):  # the second: a short smart-alternator drive no poll could see
            if limits is not None:
                limits.append((seed, round(e["crank"]), round(e["run_end"] - e["crank"]), "smart"))
        else:
            bad.append(f"run with crank at {e['crank']:.0f} ({e['run_end'] - e['crank']:.0f} s) got no drive and no "
                       f"'Possible drive' line by key off + {MISS_TRACE_S} s (dip {e['dip']:.2f} V, rest "
                       f"{day.resting(e['key_on']):.2f} V, {'charger, ' if on else ''}"
                       f"{'smart' if day.smart else 'conventional'} alternator)")
        if "stall" in e and "hand_stop" not in e:
            # a stalled logger with the engine still running: the rest of the run is logged (not taken as key off)
            a, z = e["stall"]
            # each stop during the stall (up to max_restarts in a row): restarted within STALL_SLACK_S
            for x in [x for x in r.stops() if a <= x[1] <= z][:s["max_restarts"]]:
                # the hour's PCM checks all used: it must say so, then ask as soon as one frees up
                free = r.free_check_at(x[1])
                due = free + STALL_SLACK_S
                if free > x[1] and not any(x[1] <= t <= x[1] + STALL_SLACK_S and "the drive log stopped" in w
                                           for t, _k, w in lines):
                    bad.append(f"logger stall at {a:.0f}: stopped at {x[1]:.0f} with the PCM checks used, no line")
                if e["run_end"] > due and not any(
                        x[1] <= y[1] <= due and "stopped updating" in y[4] for y in r.starts()):
                    bad.append(f"logger stall at {a:.0f}-{z:.0f} in run {e['crank']:.0f}-{e['run_end']:.0f}: "
                               f"stopped at {x[1]:.0f}, no restarted drive by {due:.0f}")
        if "stall" in e or "hand_stop" in e:
            continue
        split = [ts for ts in stops if e["crank_end"] <= ts < e["run_end"]]
        if len(mine) > 1 or split:  # one run, one drive: no split at a start-stop light or a voltage step
            bad.append(f"run {e['crank']:.0f}-{e['run_end']:.0f} split: starts {[round(x) for x in mine]}, "
                       f"stops {[round(x) for x in split]}")
    # PCM checks within confirm_cap_per_h in any hour; key-off 0100s within all the caps together
    if T.max_per_hour(r.confirms) > s["confirm_cap_per_h"]:
        bad.append(f"{T.max_per_hour(r.confirms)} silent PCM checks in one hour (cap {s['confirm_cap_per_h']})")
    # answered 0100s while parked (after a hand stop / RPM-0 stop, the engine still running): about one per
    # offcheck_every_s, never one per poll
    answered = [ts for ts, c, on in r.sent if c == "0100" and on]
    if T.max_per_hour(answered) > 3600 // s["offcheck_every_s"] + 6:
        bad.append(f"{T.max_per_hour(answered)} answered 0100s in one hour")
    periodic = math.ceil(3600 / s["probe_every_s"]) if s["probe_every_s"] else 0
    cap = s["probe_cap_per_h"] + s["confirm_cap_per_h"] + periodic
    n = T.max_per_hour([ts for ts, _c in r.obd_requests_with_key_off()])
    if n > cap:
        bad.append(f"{n} key-off 0100s in one hour (cap {cap})")
    return bad


class RandomDays(unittest.TestCase):
    def test_seeded_days_pass_the_oracle(self):
        failed = {}
        for seed in list(range(SEEDS)) + [x for x in REGRESSION_SEEDS if x >= SEEDS]:
            bad = run_day(seed)
            if bad:
                failed[seed] = bad
        self.assertEqual(failed, {}, f"{len(failed)} seeds failed, e.g. "
                         + "; ".join(f"seed {k}: {v[:2]}" for k, v in list(failed.items())[:5]))


if __name__ == "__main__":
    a = [float(x) for x in sys.argv[1:]]
    first, count, hours = int(a[0]) if a else 0, int(a[1]) if len(a) > 1 else 500, a[2] if len(a) > 2 else HOURS
    fails, limits = {}, []
    for seed in range(first, first + count):
        bad = run_day(seed, hours, limits)
        if bad:
            fails[seed] = bad
    for k, v in fails.items():
        print(f"seed {k}: {len(v)} problem(s): {v[:3]}")
    for x in limits:
        kind = "under a charger" if x[3] == "charger" else "on a smart alternator that no poll saw"
        print(f"seed {x[0]}: named limit: a {x[2]} s drive {kind} (crank at {x[1]}) missed, no trace")
    n_chg = sum(1 for x in limits if x[3] == "charger")
    print(f"{count - len(fails)}/{count} seeds passed ({hours:g} h days); named limits: {n_chg} short drives under "
          f"a charger, {len(limits) - n_chg} short smart-alternator drives no poll saw")
    sys.exit(1 if fails else 0)
