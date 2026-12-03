"""auto_drive: randomized whole-day scenarios with an oracle (#85 review round 2).

Each seed builds one deterministic "day" for a parked car with a Pi watching it: a battery resting at
12.4-13.1 V with surface charge that decays after every drive or charge, errands (key-on dips of 0.05-0.4 V,
held 2-20 s before the crank, at random offsets from the 5 s poll), key-on-and-no-start, a battery charger,
dome-light dips, hand `drive stop`s mid-drive, logger stalls, adapter I/O errors and service restarts. The
watcher runs against it through the same fakes as test_auto_drive.py, and the oracle checks:

  - every engine run gets a drive started by the crank + START_BOUND_S (and started while the key was on);
  - no drive starts with the key off, and never again in a run the owner stopped by hand;
  - labels match the truth: key_on before the crank finished, engine_running with the engine turning,
    "restarted" only after a real logger stall in that run, never "Pi booted after engine start" (same boot);
  - every drive is stopped by key off + no_answer_s + STOP_SLACK_S;
  - key-off 0100 requests per clock hour stay within the documented caps: probe_cap_per_h (4) on voltage
    drops, plus one per episode of key-off voltage at or above start_v (charger, surface charge), at most
    confirm_cap_per_h (6);
  - the watcher is never left disarmed: the day ends with a quiet hour and one more errand that must log.

  python tests/test_auto_drive_sim.py [first_seed] [count] [hours]   more seeds by hand (default 0 500 8)
"""
import json
import math
import os
import random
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
SEEDS = int(os.environ.get("AUTO_DRIVE_SIM_SEEDS", "300"))
HOURS = float(os.environ.get("AUTO_DRIVE_SIM_HOURS", "6"))


class Day:
    """The truth for one seeded day: volts, key and RPM at any second."""

    def __init__(self, seed, hours=HOURS):
        rng = self.rng = random.Random(seed)
        self.seed = seed
        self.rest = rng.uniform(12.4, 13.1)
        self.tau = rng.uniform(120, 1500)        # surface-charge decay time constant
        self.surface = rng.uniform(13.1, 13.4)   # right after a drive / charge
        self.errands, self.chargers, self.domes, self.restarts = [], [], [], []
        self.err_p = rng.choice([0.0, 0.0, 0.01, 0.03])
        end = hours * 3600
        t = rng.uniform(120, 1500)
        while t < end:
            kind = rng.choices(["errand", "nostart", "charger"], [6, 1, 1])[0]
            if kind == "charger":
                c = (t, t + rng.uniform(600, 3 * 3600), rng.uniform(13.5, 13.8))
                self.chargers.append(c)
                t = c[1] + rng.uniform(600, 2400)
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
            e["run_end"] = e["crank"] + 2 + rng.uniform(120, 2400)
            e["run_v"] = rng.uniform(13.7, 14.5)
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

    # ------------------------------------------------------------------ truth
    def _last_high_end(self, t):
        ends = [e["run_end"] for e in self.errands if "crank" in e and e["run_end"] <= t]
        ends += [c[1] for c in self.chargers if c[1] <= t]
        return max(ends) if ends else None

    def resting(self, t):
        v = self.rest
        h = self._last_high_end(t)
        if h is not None:
            v += (self.surface - self.rest) * math.exp(-(t - h) / self.tau)
        return v

    def at(self, t):
        """(volts, key_on, rpm)."""
        for e in self.errands:
            if e["key_on"] <= t < e["key_off"]:
                if "crank" in e and e["crank"] <= t < e["crank"] + 2:
                    return 10.5, True, 220
                if "crank" in e and e["crank"] + 2 <= t < e["run_end"]:
                    return e["run_v"], True, 760
                return self.resting(t) - e["dip"], True, 0
        for a, b, v in self.chargers:
            if a <= t < b:
                return v, False, 0
        v = self.resting(t)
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
        return (None, round(v, 2), key, rpm)


class SimRig(T.Rig):
    def __init__(self, day):
        super().__init__([T.seg(1, T.OFF)])
        self.day = day
        self.car = SimCar(self.clock, day)
        self.rng = random.Random(day.seed * 7919 + 1)
        self.drive_run = None     # the errand the current drive belongs to
        self.hand_stopped = set()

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
                            wall=self.clock.wall, sleep=self.clock.sleep, log=self.lines.append,
                            port_busy=lambda: False, saved=saved)


class FlakyAdapter(T.FakeAdapter):
    def __init__(self, car, log, rng, p):
        super().__init__(car, log)
        self.rng, self.p = rng, p

    def cmd(self, c, wait=5.0):
        if self.rng.random() < self.p:
            raise OSError(5, "Input/output error (sim)")
        return super().cmd(c, wait)


def run_day(seed, hours=HOURS):
    """Simulate one day; returns a list of oracle violations (empty = pass)."""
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
                if reason != "key_on":
                    bad.append(f"{reason} start at {ts:.0f} on a key-on-no-start")
            else:
                if id(run) in r.hand_stopped:
                    bad.append(f"start at {ts:.0f} in a run the owner stopped by hand")
                if reason == "key_on" and ts >= run["crank"] + 2:
                    bad.append(f"key_on label at {ts:.0f}, engine already running since {run['crank'] + 2:.0f}")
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
    # every run got a drive by crank + bound
    starts = [x[1] for x in r.starts()]
    for e in day.errands:
        if "crank" not in e:
            continue
        ok = any(e["key_on"] <= ts <= e["crank"] + START_BOUND_S for ts in starts)
        if not ok:
            bad.append(f"run with crank at {e['crank']:.0f} got no drive by +{START_BOUND_S} s "
                       f"(dip {e['dip']:.2f} V, rest {day.resting(e['key_on']):.2f} V)")
    # key-off 0100s per clock hour
    allowed = {}
    prev = False
    for sec in range(int(day.end)):
        v, key, _ = day.at(sec)
        high = not key and round(v, 1) >= s["start_v"]  # as ATRV reads it (0.1 V)
        if high and not prev:
            allowed[sec // 3600] = allowed.get(sec // 3600, 0) + 1
        prev = high
    per_hour = {}
    for ts, c in r.obd_requests_with_key_off():
        per_hour[int(ts // 3600)] = per_hour.get(int(ts // 3600), 0) + 1
    for h, n in per_hour.items():
        cap = s["probe_cap_per_h"] + min(s["confirm_cap_per_h"], allowed.get(h, 0))
        if n > cap:
            bad.append(f"{n} key-off 0100s in hour {h} (cap {cap})")
    return bad


class RandomDays(unittest.TestCase):
    def test_seeded_days_pass_the_oracle(self):
        failed = {}
        for seed in range(SEEDS):
            bad = run_day(seed)
            if bad:
                failed[seed] = bad
        self.assertEqual(failed, {}, f"{len(failed)}/{SEEDS} seeds failed, e.g. "
                         + "; ".join(f"seed {k}: {v[:2]}" for k, v in list(failed.items())[:5]))


if __name__ == "__main__":
    a = [float(x) for x in sys.argv[1:]]
    first, count, hours = int(a[0]) if a else 0, int(a[1]) if len(a) > 1 else 500, a[2] if len(a) > 2 else HOURS
    fails = {}
    for seed in range(first, first + count):
        bad = run_day(seed, hours)
        if bad:
            fails[seed] = bad
    for k, v in fails.items():
        print(f"seed {k}: {len(v)} problem(s): {v[:3]}")
    print(f"{count - len(fails)}/{count} seeds passed ({hours:g} h days)")
    sys.exit(1 if fails else 0)
