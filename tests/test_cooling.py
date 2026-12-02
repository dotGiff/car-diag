"""cooling_check: thermostat, fan, load and coolant-sensor verdicts from saved logs (no adapter).

Fixtures are in tests/fixtures/cooling/ (make_fixtures.py rebuilds them). healthy_drive_fusion.csv is real
(trimmed from the Fusion example); the *_synthetic.csv files are synthetic, labelled so.
Run: python -m unittest discover -s tests
"""
import contextlib
import csv
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import cold_check  # noqa: E402
import cooling_check as cc  # noqa: E402

FIX = ROOT / "tests" / "fixtures" / "cooling"
FUSION_FULL = ROOT / "examples" / "2012-ford-fusion" / "logs" / "2026-12-01_test_drive.csv"
COLS = ["t_s", "wall", "rpm", "maf_gps", "coolant_C", "iat_C", "speed_kph", "load_pct"]


def write_log(path, rows):
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(COLS)
        for r in rows:
            w.writerow([r.get(c, "") for c in COLS])
    return path


def series(coolants, rpm=700, kph=0, iat=15, dt=2.0, t0=1.0, key_on=None):
    """Rows at `dt` s: optional key-on rows (rpm 0) with coolant `key_on`, then one running row per coolant."""
    rows, t = [], t0
    for _ in range(10 if key_on is not None else 0):
        rows.append({"t_s": t, "rpm": 0, "maf_gps": 0, "coolant_C": key_on, "iat_C": iat, "speed_kph": 0})
        t += dt
    for c in coolants:
        rows.append({"t_s": t, "rpm": rpm, "maf_gps": 2.2, "coolant_C": c, "iat_C": iat, "speed_kph": kph,
                     "load_pct": 22})
        t += dt
    return rows


class Tmp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def log(self, rows, name="log.csv"):
        return write_log(self.d / name, rows)


class FusionHealthy(unittest.TestCase):
    """The real reference: warm 71 °C start, 85 °C after ~2 min, held high 90s, peak 103 °C."""

    def check(self, path):
        r = cc.analyse(path)
        self.assertEqual(r["sensor"]["verdict"], "ok")
        t = r["thermostat"]
        self.assertEqual(t["verdict"], "ok")
        self.assertAlmostEqual(t["curve"]["to_85C_s"] / 60, 2.0, delta=0.3)
        lo, hi = t["held_C"]
        self.assertGreaterEqual(lo, 95)
        self.assertLessEqual(hi, 102)
        self.assertEqual(r["load"]["verdict"], "ok")
        self.assertEqual(r["load"]["peak_C"], 103)
        self.assertEqual(r["load"]["over_105_s"], 0)
        self.assertEqual(r["fan"]["verdict"], "no_idle")      # only ~80 s parked warm: can't judge the fan
        self.assertIn("Not judged yet: fan", r["overall"])
        return r

    def test_trimmed_fixture(self):
        self.check(FIX / "healthy_drive_fusion.csv")

    @unittest.skipUnless(FUSION_FULL.exists(), "example log not present")
    def test_full_example_log(self):
        r = self.check(FUSION_FULL)
        self.assertEqual(r["start"]["kind"], "warm")


class Synthetic(unittest.TestCase):
    def test_healthy_cold_start_fan_cycles(self):
        r = cc.analyse(FIX / "healthy_cold_fan_synthetic.csv")
        self.assertEqual(r["sensor"]["verdict"], "ok")
        self.assertEqual(r["sensor"]["key_on"]["gap_C"], 1)
        self.assertEqual(r["thermostat"]["verdict"], "ok")
        self.assertGreater(r["thermostat"]["curve"]["rate_C_per_min"], 3)
        self.assertEqual(r["fan"]["verdict"], "cycles")
        self.assertEqual(len(r["fan"]["cycles"]), 3)
        self.assertGreaterEqual(r["fan"]["idle_ups"], 1)
        self.assertEqual(r["load"]["verdict"], "ok")
        self.assertTrue(r["overall"].startswith("Cooling system looks healthy"))

    def test_stuck_open_thermostat(self):
        r = cc.analyse(FIX / "stuck_open_synthetic.csv")
        t = r["thermostat"]
        self.assertEqual(t["verdict"], "stuck_open")
        self.assertTrue(t["confirmed"])
        self.assertEqual(t["curve"]["thermostat"], "levelled_low")   # cold_check's curve agrees
        self.assertLess(t["curve"]["max_C"], 80)
        self.assertIn("fell from 71", t["text"])
        self.assertTrue(r["overall"].startswith("Thermostat stuck open"))
        self.assertEqual(r["sensor"]["verdict"], "ok")              # a real fault, not the sensor

    def test_idle_plateau_only_is_likely_not_confirmed(self):
        rows = [x for x in cold_check.load_rows(FIX / "stuck_open_synthetic.csv")[1] if x["speed_kph"] == 0]
        with tempfile.TemporaryDirectory() as d:
            r = cc.analyse(write_log(Path(d) / "idle.csv", rows))
        self.assertEqual(r["thermostat"]["verdict"], "stuck_open")
        self.assertFalse(r["thermostat"]["confirmed"])
        self.assertIn("Confirm with 10 min at 40+ mph", r["overall"])

    def test_dead_fan(self):
        r = cc.analyse(FIX / "dead_fan_synthetic.csv")
        self.assertEqual(r["fan"]["verdict"], "not_cycling")
        self.assertEqual(r["fan"]["cycles"], [])
        self.assertEqual(r["fan"]["idle_ups"], 0)
        self.assertEqual(r["load"]["verdict"], "overheating")
        self.assertEqual(r["load"]["where"], "idle")
        self.assertGreater(r["load"]["over_110_s"], 0)
        self.assertEqual(r["thermostat"]["verdict"], "ok")           # held 93 °C at speed: it opens
        self.assertIn("fan", r["overall"])

    def test_bad_sensor_reads_cold_after_soak(self):
        r = cc.analyse(FIX / "bad_sensor_synthetic.csv", soak_hours=10)
        self.assertEqual(r["sensor"]["verdict"], "implausible")
        self.assertIn("colder than the intake air", r["sensor"]["text"])
        self.assertTrue(r["overall"].startswith("Coolant sensor first"))
        r = cc.analyse(FIX / "bad_sensor_synthetic.csv", ambient=13)
        self.assertEqual(r["sensor"]["verdict"], "implausible")
        self.assertIn("coolant sensor is the one", r["sensor"]["text"])

    def test_reads_cold_without_known_soak_is_only_a_check(self):
        # a sun-heated afternoon can make intake air read hot: no soak/ambient given → "check", not a verdict
        r = cc.analyse(FIX / "bad_sensor_synthetic.csv")
        self.assertEqual(r["sensor"]["verdict"], "check")
        self.assertIn("--soak-hours", r["sensor"]["text"])
        self.assertTrue(r["overall"].startswith("Coolant sensor may read cold"))


class SensorChecks(Tmp):
    def test_open_circuit_minus_40(self):
        r = cc.analyse(self.log(series([-40] * 200)))
        self.assertEqual(r["sensor"]["verdict"], "implausible")
        self.assertIn("open circuit", r["sensor"]["text"])

    def test_shorted_reads_very_hot(self):
        r = cc.analyse(self.log(series([60 + i * 0.2 for i in range(100)] + [140] * 20)))
        self.assertIn("shorted", r["sensor"]["text"])

    def test_jump(self):
        r = cc.analyse(self.log(series([70 + i * 0.1 for i in range(100)] + [90] + [80] * 50)))
        self.assertEqual(r["sensor"]["verdict"], "implausible")
        self.assertIn("jumped", r["sensor"]["text"])

    def test_stuck_reading(self):
        r = cc.analyse(self.log(series([20] * 200)))
        self.assertIn("reading is stuck", r["sensor"]["text"])

    def test_reads_hot_after_known_soak(self):
        rows = series([40 + i * 0.1 for i in range(100)], key_on=40, iat=12)
        r = cc.analyse(self.log(rows), soak_hours=10, ambient=11)
        self.assertEqual(r["sensor"]["verdict"], "implausible")
        self.assertIn("coolant sensor is the one", r["sensor"]["text"])
        r2 = cc.analyse(self.log(rows, "b.csv"))                        # no soak hours: partly warm, not a fault
        self.assertEqual(r2["sensor"]["verdict"], "ok")
        self.assertIn("--soak-hours", r2["sensor"]["text"])

    def test_ambient_says_intake_air_is_off(self):
        # coolant 20, intake air 35, outside 20: the IAT reads hot, the coolant sensor is fine
        rows = series([20 + i * 0.25 for i in range(300)], key_on=20, iat=35)
        for soak in (None, 10):
            r = cc.analyse(self.log(rows), soak_hours=soak, ambient=20)
            self.assertEqual(r["sensor"]["verdict"], "ok")
            self.assertTrue(r["sensor"].get("iat_suspect"))
            self.assertIn("intake-air sensor reads hot", r["sensor"]["text"])
            self.assertFalse(r["overall"].startswith("Coolant sensor"))

    def test_normal_rise_is_plausible(self):
        r = cc.analyse(self.log(series([15 + i * 0.15 for i in range(300)], key_on=15, iat=14)))
        self.assertEqual(r["sensor"]["verdict"], "ok")


class FanAndLoad(Tmp):
    def test_fan_not_needed_below_100(self):
        r = cc.analyse(self.log(series([94] * 200)))
        self.assertEqual(r["fan"]["verdict"], "not_needed")

    def test_thermostat_hunting_below_100_is_not_a_fan_cycle(self):
        hunt = ([93, 93, 92, 92, 91, 91, 92, 92, 93, 93] * 20)      # 93 ↔ 91 °C at parked idle
        r = cc.analyse(self.log(series([90] * 10 + hunt)))
        self.assertEqual(r["fan"]["cycles"], [])
        self.assertEqual(r["fan"]["verdict"], "not_needed")

    def test_fan_cycles_at_107_is_not_hot(self):
        # fan switches on at ~107.5 °C (some engines do): cycles 102 ↔ 107.5 parked, 95 °C at speed
        drive = series([95] * 150, rpm=2200, kph=100)
        cyc = []
        for _ in range(3):
            cyc += [102 + i * 0.25 for i in range(23)] + [107.5 - i * 0.5 for i in range(12)]
        rows = drive + series(cyc, t0=drive[-1]["t_s"] + 2)
        r = cc.analyse(self.log(rows))
        self.assertEqual(r["fan"]["verdict"], "cycles")
        self.assertEqual(r["load"]["verdict"], "ok")
        self.assertIn("fan cycled", r["load"]["text"])
        self.assertEqual(r["thermostat"]["verdict"], "ok")
        self.assertTrue(r["overall"].startswith("Cooling system looks healthy"))

    def test_sustained_over_105_parked_without_fan_is_hot(self):
        drive = series([94] * 150, rpm=2200, kph=100)
        rows = drive + series([96 + i * 0.08 for i in range(150)], t0=drive[-1]["t_s"] + 2)  # to 108 °C
        r = cc.analyse(self.log(rows))
        self.assertEqual(r["load"]["verdict"], "hot")
        self.assertEqual(r["load"]["where"], "idle")
        self.assertEqual(r["fan"]["verdict"], "not_cycling")

    def test_log_ends_just_over_105_is_not_judged(self):
        drive = series([95] * 150, rpm=2200, kph=100)
        idle = [96 + i * 0.1 for i in range(96)]                     # parked 96 → 105.5 °C, then the log ends
        r = cc.analyse(self.log(drive + series(idle, t0=drive[-1]["t_s"] + 2)))
        self.assertEqual(r["fan"]["verdict"], "not_judged")
        self.assertIn("Keep idling", r["fan"]["text"])
        self.assertEqual(r["load"]["verdict"], "ok")
        self.assertNotIn("fan", r["overall"].split(".")[0].lower())

    def test_parked_108_no_fall_is_not_cycling_even_if_brief(self):
        drive = series([95] * 150, rpm=2200, kph=100)
        idle = [96 + i * 0.25 for i in range(50)]                    # to 108.25 °C quickly
        r = cc.analyse(self.log(drive + series(idle, t0=drive[-1]["t_s"] + 2)))
        self.assertEqual(r["fan"]["verdict"], "not_cycling")

    def _cycles_then(self, tail):
        drive = series([95] * 150, rpm=2200, kph=100)
        hunt = ([100, 101, 102, 102.5, 101, 100.5, 100] * 6)           # fan cycles 102.5 → 100 a few times
        return cc.analyse(self.log(drive + series(hunt + tail, t0=drive[-1]["t_s"] + 2)))

    def test_cycles_then_climbs_and_stays_hot(self):
        r = self._cycles_then([100 + i * 0.5 for i in range(18)] + [109] * 150)   # then 109 °C for 5 min
        self.assertGreater(len(r["fan"]["cycles"]), 0)
        self.assertEqual(r["fan"]["verdict"], "not_cycling")
        self.assertIn("fan cycles earlier", r["fan"]["text"])
        self.assertEqual(r["load"]["verdict"], "hot")
        self.assertFalse(r["overall"].startswith("Cooling system looks healthy"))

    def test_cycles_then_climbs_to_112(self):
        r = self._cycles_then([100 + i * 0.5 for i in range(25)])                 # to 112 °C
        self.assertEqual(r["fan"]["verdict"], "not_cycling")
        self.assertEqual(r["load"]["verdict"], "overheating")
        self.assertIn("fan not cycling", r["overall"])

    def test_fan_still_rising(self):
        r = cc.analyse(self.log(series([95 + i * 0.05 for i in range(150)])))
        self.assertEqual(r["fan"]["verdict"], "not_judged")

    def test_hot_at_speed_only(self):
        rows = series([95] * 100) + series([95 + i * 0.1 for i in range(120)], rpm=2200, kph=100, t0=201)
        r = cc.analyse(self.log(rows))
        self.assertEqual(r["load"]["verdict"], "hot")
        self.assertEqual(r["load"]["where"], "speed")
        self.assertIn("water pump", r["overall"])

    def test_no_coolant_column(self):
        p = self.d / "lh.csv"
        p.write_text("t_s,wall,rpm,maf_gps\n1,07:00:00,700,2.1\n2,07:00:01,700,2.1\n", encoding="utf-8")
        r = cc.analyse(p)
        self.assertIn("No coolant column", r["verdict"][0])


def stitched(*parts):
    """Parts back to back: ("drive" | "idle" | (rpm, kph), [coolant °C per 2 s row])."""
    out, t = [], 1.0
    for kind, temps in parts:
        rpm, kph = (2200, 100) if kind == "drive" else (700, 0) if kind == "idle" else kind
        s = series(temps, rpm=rpm, kph=kph, t0=t)
        out, t = out + s, s[-1]["t_s"] + 2
    return out


class StopsJudgedOnTheirOwn(Tmp):
    """Each parked stop is judged by itself: a later good stop never hides an earlier dead one."""
    CYC = [101, 102, 103, 103.5, 103, 102, 101, 100.5] * 20
    DEAD_STOP = ("idle", [95 + i * 0.1 for i in range(140)] + [109] * 90)      # 3 min at 109 °C, no fall

    def check_intermittent_dead(self, r):
        self.assertEqual(r["fan"]["verdict"], "not_cycling")
        self.assertTrue(r["fan"]["intermittent"])
        self.assertEqual([st["dead"] for st in r["fan"]["stops"]], [True, False])
        self.assertIn("intermittent", r["fan"]["text"])
        self.assertEqual(r["load"]["verdict"], "hot")
        self.assertEqual(r["load"].get("where"), "idle")
        self.assertNotIn("normal", r["load"]["text"])
        self.assertTrue(r["overall"].startswith("Overheats parked, fine at speed, fan not cycling"))

    def test_early_dead_stop_then_good_stop(self):
        r = cc.analyse(self.log(stitched(("drive", [95] * 300), self.DEAD_STOP,
                                         ("drive", [109 - i * 0.1 for i in range(140)] + [95] * 100),
                                         ("idle", [95 + i * 0.1 for i in range(60)] + self.CYC))))
        self.check_intermittent_dead(r)
        self.assertIn("once the stop's heat cleared", r["load"]["text"])     # carried heat isn't "hot at speed"

    def test_early_dead_stop_then_good_stop_quick_cool(self):
        r = cc.analyse(self.log(stitched(("drive", [95] * 300), self.DEAD_STOP,
                                         ("drive", [104, 101, 99, 97] + [95] * 200),
                                         ("idle", [95 + i * 0.1 for i in range(60)] + self.CYC))))
        self.check_intermittent_dead(r)
        self.assertNotIn("Hot at speed", r["overall"])

    def test_good_stop_then_dead_stop(self):
        r = cc.analyse(self.log(stitched(("drive", [95] * 300), ("idle", [95 + i * 0.1 for i in range(60)] + self.CYC),
                                         ("drive", [95] * 100), self.DEAD_STOP)))
        self.assertEqual(r["fan"]["verdict"], "not_cycling")
        self.assertTrue(r["fan"]["intermittent"])
        self.assertEqual(r["load"]["verdict"], "hot")

    def test_cycling_stop_excuses_its_own_heat_only(self):
        cyc = [104, 104.5, 105, 105.5, 106, 106, 105, 104, 103.8] * 12               # fan switching at 106 °C
        r = cc.analyse(self.log(stitched(("drive", [95] * 300), ("idle", [95 + i * 0.1 for i in range(90)] + cyc))))
        self.assertEqual(r["fan"]["verdict"], "cycles")
        self.assertEqual(r["load"]["over_105_parked_unexcused_s"], 0)
        self.assertNotEqual(r["load"]["verdict"], "hot")


class Round5(Tmp):
    # fan switches on at 107 °C: rise 103 → 107 in 160 s, fan pulls it back to 103 in 30 s
    RISE = [103 + i * 0.05 for i in range(81)]
    CYCLE = RISE + [107 - i * 4 / 15 for i in range(1, 16)]
    DRIVE = [95] * 150 + [95 + i * 0.2 for i in range(40)]

    def test_oscillating_hot_at_speed_counts(self):
        # whole-degree PID 0x05 readings bouncing 106–109 °C at 100 km/h for 5 min, then a healthy stop
        osc = ([106, 107, 108, 109, 108, 107] * 30)[:150]
        cyc = [101, 102, 103, 103.5, 103, 102, 101, 100.5] * 20
        r = cc.analyse(self.log(stitched(("drive", [95] * 60 + [96 + i * 0.25 for i in range(40)]), ("drive", osc),
                                         ("idle", [105 - i * 0.25 for i in range(20)] + [100] * 30 + cyc))))
        self.assertGreater(r["load"]["over_105_speed_s"], 250)
        self.assertEqual(r["load"]["verdict"], "hot")
        self.assertEqual(r["load"].get("where"), "speed")
        self.assertFalse(r["overall"].startswith("Cooling system looks healthy"))

    def test_brief_peak_at_speed_is_not_called_parked(self):
        drive = [95] * 100 + [106, 107, 107, 106] + [95] * 100                  # 8 s over 105 °C at speed
        cyc = [101, 102, 103, 103.5, 103, 102, 101, 100.5] * 20
        r = cc.analyse(self.log(stitched(("drive", drive), ("idle", [95 + i * 0.1 for i in range(60)] + cyc))))
        self.assertEqual(r["load"]["verdict"], "ok")
        self.assertNotIn("107 °C parked", r["load"]["text"])
        self.assertIn("At speed it went over 105 °C (peak 107 °C)", r["load"]["text"])

    def test_log_ends_mid_rise_after_clean_cycles(self):
        r = cc.analyse(self.log(stitched(("drive", self.DRIVE), ("idle", self.CYCLE * 3 + self.RISE))))
        self.assertEqual(r["fan"]["verdict"], "cycles")
        self.assertTrue(r["fan"]["end_not_judged"])
        self.assertIn("not judged at the end", r["fan"]["text"])
        self.assertEqual(r["load"]["verdict"], "ok")

    def test_healthy_fixture_cut_partway_up_a_rise(self):
        with open(FIX / "healthy_cold_fan_synthetic.csv", encoding="utf-8") as fh:
            rows = list(csv.DictReader(fh))
        full = cc.analyse(FIX / "healthy_cold_fan_synthetic.csv")
        first_t = full["fan"]["cycles"][0]["t_s"]
        after = [i for i, x in enumerate(rows) if float(x["t_s"]) > first_t]
        trough = min(after, key=lambda i: float(rows[i]["coolant_C"]))
        low = float(rows[trough]["coolant_C"])
        cut = next(i for i in range(trough, len(rows)) if float(rows[i]["coolant_C"]) >= low + 2)   # partway up
        p = self.d / "cut.csv"
        with open(p, "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=list(rows[0]))
            w.writeheader()
            w.writerows(rows[:cut + 1])
        r = cc.analyse(p)
        self.assertNotEqual(r["fan"]["verdict"], "not_cycling")
        self.assertNotIn(r["load"]["verdict"], ("hot", "overheating"))

    def test_rev_blip_does_not_split_the_stop(self):
        rows = stitched(("drive", self.DRIVE), ("idle", self.CYCLE * 3 + self.RISE))
        n0 = len(rows) - len(self.RISE) - 40
        for k in range(n0, n0 + 3):
            rows[k]["rpm"] = 1500
        r = cc.analyse(self.log(rows))
        self.assertEqual(len(r["fan"]["stops"]), 1)
        self.assertEqual(r["fan"]["verdict"], "cycles")
        self.assertNotIn("intermittent", r["fan"])

    def test_adapter_gap_does_not_split_the_stop(self):
        rows = stitched(("drive", self.DRIVE), ("idle", self.CYCLE * 3 + self.RISE))
        for x in rows[len(rows) - len(self.RISE) - 40:]:
            x["t_s"] += 8
        r = cc.analyse(self.log(rows))
        self.assertEqual(len(r["fan"]["stops"]), 1)
        self.assertEqual(r["fan"]["verdict"], "cycles")

    def test_overheating_text_without_wall_column(self):
        rows = series([95 + i * 0.1 for i in range(200)], rpm=2500, kph=100)
        for x in rows:
            x.pop("wall", None)
        r = cc.analyse(self.log(rows))
        self.assertEqual(r["load"]["verdict"], "overheating")
        self.assertNotIn("at ,", r["load"]["text"])
        self.assertIn("115 °C (239 °F), over 110 °C", r["load"]["text"])


class PullAway(Tmp):
    """Leaving a stop near the top of a healthy fan cycle: the pull-away bump is carried heat, not hot at speed."""
    RISE = [103 + i * 0.05 for i in range(81)]
    CYCLE = RISE + [107 - i * 4 / 15 for i in range(1, 16)]
    DRIVE = [95] * 150 + [95 + i * 0.2 for i in range(40)]

    def assert_healthy(self, r):
        self.assertEqual(r["fan"]["verdict"], "cycles")
        self.assertEqual(r["load"]["verdict"], "ok")
        self.assertIsNone(r["load"].get("where"))
        self.assertTrue(r["overall"].startswith("Cooling system looks healthy"), r["overall"])

    def test_integer_pullaway_bump_to_107(self):
        icyc = [103] * 8 + [104] * 8 + [105] * 8 + [106] * 8 + [107] * 6 + [106, 105, 104, 103]
        r = cc.analyse(self.log(stitched(
            ("drive", self.DRIVE), ("idle", icyc * 4 + [103] * 8 + [104] * 8 + [105] * 4),
            ((1500, 25), [105, 106]),
            ("drive", [106] * 8 + [107] * 6 + [106] * 8 + [105] * 10 + [104] * 10 + [102] * 10 + [99] * 100))))
        self.assert_healthy(r)
        self.assertEqual(r["load"]["over_105_speed_s"], 0)

    def test_flat_pullaway_for_40s(self):
        r = cc.analyse(self.log(stitched(("drive", self.DRIVE), ("idle", self.CYCLE * 3 + self.RISE[:50]),
                                         ("drive", [106] * 20 + [105.5, 105, 104, 103] + [100] * 100))))
        self.assert_healthy(r)

    def test_no_speed_where_when_at_speed_peak_matches_idle_peak(self):
        # hot both parked and at speed at the same 107 °C (no fan cycles): not "hot only at speed"
        drive = series([95] * 60 + [107] * 120, rpm=2200, kph=100)
        r = cc.analyse(self.log(drive + series([107] * 10, t0=drive[-1]["t_s"] + 2)))   # 20 s parked
        self.assertEqual(r["load"]["verdict"], "hot")
        self.assertNotEqual(r["load"].get("where"), "speed")


class DeadFanThenPullAway(Tmp):
    """Textbook dead fan: parked past 110 °C, then driving cools it in seconds: fan, not 'more than the fan'."""
    CLIMB = [95 + i * 0.1 for i in range(181)]                                   # parked 95 → 113 °C

    def check(self, r):
        self.assertEqual(r["fan"]["verdict"], "not_cycling")
        self.assertEqual(r["load"]["verdict"], "overheating")
        self.assertEqual(r["load"].get("where"), "idle")
        self.assertTrue(r["overall"].startswith("Overheats parked, fine at speed, fan not cycling"), r["overall"])

    def test_pullaway_cools(self):
        pull = [113, 112.5, 112, 111.5, 111, 110, 109, 108, 106, 104, 102, 100, 98, 96] + [95] * 150
        self.check(cc.analyse(self.log(stitched(("drive", [95] * 200), ("idle", self.CLIMB),
                                                ((1500, 25), [113, 113]), ("drive", pull)))))

    def test_single_row_at_112_5_at_speed(self):
        self.check(cc.analyse(self.log(stitched(("drive", [95] * 200), ("idle", self.CLIMB),
                                                ("drive", [112.5, 111, 109, 106, 102, 98] + [95] * 150)))))


class SensorImplausible(Tmp):
    def test_open_circuit_sensor_does_not_judge_thermostat(self):
        r = cc.analyse(self.log(series([-40] * 400, key_on=-40)))
        self.assertEqual(r["sensor"]["verdict"], "implausible")
        self.assertEqual(r["thermostat"]["verdict"], "not_judged")
        self.assertNotIn("STUCK OPEN", r["thermostat"]["text"])


class OverallWhere(Tmp):
    def test_dead_fan_and_hot_at_speed_is_more_than_the_fan(self):
        drive = series([95 + i * 0.05 for i in range(300)] + [110] * 60, rpm=2200, kph=100)
        r = cc.analyse(self.log(drive + series([110 + i * 0.02 for i in range(200)], t0=drive[-1]["t_s"] + 2)))
        self.assertEqual(r["fan"]["verdict"], "not_cycling")
        self.assertNotIn("fine at speed", r["overall"])
        self.assertIn("hot at speed too", r["overall"])
        self.assertIn("radiator", r["overall"])
        self.assertIn("pump", r["overall"])

    def test_no_speed_column_says_speed_not_logged(self):
        rows = series([95 + i * 0.1 for i in range(200)])
        for x in rows:
            x.pop("speed_kph")
        r = cc.analyse(self.log(rows))
        self.assertEqual(r["fan"]["verdict"], "not_cycling")
        self.assertNotIn("fine at speed", r["overall"])
        self.assertIn("Speed wasn't logged", r["overall"])

    def test_parked_only_hot_keeps_fine_at_speed(self):
        drive = series([95] * 300, rpm=2200, kph=100)
        r = cc.analyse(self.log(drive + series([95 + i * 0.1 for i in range(120)] + [107] * 90,
                                               t0=drive[-1]["t_s"] + 2)))
        self.assertEqual(r["load"].get("where"), "idle")
        self.assertTrue(r["overall"].startswith("Overheats parked, fine at speed"))


class ThermostatText(Tmp):
    def test_already_running_below_80_is_not_started_warm(self):
        # like the 2026-12-01 Pi log: engine already running at 47 °C, 59 °C 2.3 min later
        rows = series([47 + i * 12 / 70 for i in range(70)], rpm=866, iat=20)
        r = cc.analyse(self.log(rows))
        txt = r["thermostat"]["text"]
        self.assertNotIn("started warm", txt)
        self.assertIn("47 → 59 °C in 2 min (engine already running at the first row)", txt)

    def test_started_warm_from_80(self):
        r = cc.analyse(self.log(series([95 + i * 0.01 for i in range(200)])))
        self.assertIn("started warm (95 °C)", r["thermostat"]["text"])


class Cli(Tmp):
    def test_default_log_and_json(self):
        (self.d / "logs").mkdir()
        write_log(self.d / "logs" / "2026-12-01_leak_hunt.csv", series([90] * 5))
        write_log(self.d / "logs" / "2026-12-01_cooling_drive_annotated.csv", series([90] * 5))
        want = write_log(self.d / "logs" / "2026-12-01_cooling_drive.csv", series([94] * 200))
        self.assertEqual(cc.default_log(self.d), want)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cc.main([str(self.d), "--json"])
        self.assertEqual(json.loads(out.getvalue())["fan"]["verdict"], "not_needed")

    def test_text_report(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cc.main([str(FIX / "dead_fan_synthetic.csv")])
        txt = out.getvalue()
        self.assertTrue(txt.startswith("Cooling check: dead_fan_synthetic.csv\nOverall: "))
        self.assertIn("FAN NOT CYCLING", txt)


class ReviewPR21(Tmp):
    """Review on PR #21: a parked plateau that the drive later disproves; the gap guard on time over 105 °C."""

    def test_parked_plateau_then_holds_92_at_cruise_is_ok(self):
        # 8 min warming 20 → 78 °C at idle, 6 min parked at 78 °C, then 10 min at 59 mph (95 km/h) holding 92 °C
        warm = [20 + i * 58 / 239 for i in range(240)]
        rows = stitched(("idle", warm + [78] * 180),
                        ((2200, 95), [78 + i for i in range(14)] + [92] * 286))
        t = cc.analyse(self.log(rows))["thermostat"]
        self.assertEqual(t["verdict"], "ok")
        self.assertNotIn("STUCK OPEN", t["text"])

    def test_plateau_without_recovery_is_still_likely_stuck_open(self):
        warm = [20 + i * 58 / 239 for i in range(240)]
        t = cc.analyse(self.log(stitched(("idle", warm + [78] * 180))))["thermostat"]
        self.assertEqual(t["verdict"], "stuck_open")

    def test_gap_while_hot_is_not_time_over_105(self):
        # parked idle up to 106 °C, then rows 25 s apart (adapter dropouts, short enough to stay one stop) while it
        # reads 106 °C: the missing time isn't time over 105 °C, so no "fan dead" from the gaps alone
        rows = stitched(("drive", [95] * 150), ("idle", [95 + i * 0.1 for i in range(110)] + [106] * 6))
        for k, x in enumerate(rows[-5:], 1):
            x["t_s"] += 23 * k
        r = cc.analyse(self.log(rows))
        self.assertLess(r["fan"]["over_105_s"], 30)
        self.assertEqual(r["fan"]["over_105_s"], r["load"]["over_105_s"])
        self.assertTrue(all(st["over_105_after_last_cycle_s"] < 30 for st in r["fan"]["stops"]))
        self.assertNotEqual(r["fan"]["verdict"], "not_cycling")


class ColdCheckShared(unittest.TestCase):
    """cold_check's warm-up curve is shared; its verdict codes must stay put."""

    def test_curve_codes(self):
        warm = [(t, min(20 + t / 10, 90)) for t in range(0, 900, 2)]
        self.assertEqual(cold_check.coolant_curve(warm)["thermostat"], "holds")
        low = [(t, min(20 + t / 10, 72)) for t in range(0, 900, 2)]
        self.assertEqual(cold_check.coolant_curve(low)["thermostat"], "levelled_low")
        rising = [(t, 20 + t / 20) for t in range(0, 600, 2)]
        self.assertEqual(cold_check.coolant_curve(rising)["thermostat"], "warming")
        hot = [(t, 90 + t / 20) for t in range(0, 600, 2)]
        self.assertEqual(cold_check.coolant_curve(hot)["thermostat"], "too_hot")
        self.assertIsNone(cold_check.coolant_curve([(0, 20), (10, 21)]))

    def test_cold_check_message_unchanged(self):
        r = cold_check.analyse(FIX / "stuck_open_synthetic.csv")
        line = next(v for v in r["verdict"] if v.startswith("Coolant "))
        self.assertIn("LEVELLED OFF at about 71 °C", line)


if __name__ == "__main__":
    unittest.main()
