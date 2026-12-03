"""tools/charging.py: offline verdicts from charging logs, marks parsing, and the guided sequence.

Fixtures in tests/fixtures/charging/ are SYNTHETIC (see make_fixtures.py there): no weak battery, weak
alternator or overcharging car has been logged yet. The healthy case reuses the Fusion's real running volts,
and one test reads the real Fusion test-drive log in examples/.
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import charging  # noqa: E402

FIX = ROOT / "tests" / "fixtures" / "charging"
FUSION_DRIVE = ROOT / "examples" / "2012-ford-fusion" / "logs" / "2026-12-01_test_drive.csv"


def check(case, marks=True):
    log = FIX / f"synthetic_{case}.csv"
    return charging.analyse(log, charging.marks_path(log) if marks else None)


def status(r):
    return {k: v["status"] for k, v in r["verdicts"].items()}


class Verdicts(unittest.TestCase):
    def test_healthy(self):
        r = check("healthy")
        self.assertEqual(r["step_source"], "marks")
        self.assertEqual(status(r), {"battery": "ok", "alternator": "ok", "overcharging": "ok", "wiring": "ok"})
        self.assertAlmostEqual(r["steps"]["rest"]["median"], 12.6, delta=0.05)
        self.assertAlmostEqual(r["steps"]["crank"]["min"], 10.6, delta=0.1)
        self.assertEqual(set(r["steps"]) >= {"rest", "crank", "idle", "loads", "rpm2000"}, True)

    def test_weak_battery(self):
        r = check("weak_battery")
        self.assertEqual(r["verdicts"]["battery"]["status"], "bad")
        self.assertIn("cranking dip 8.9 V: too low", r["verdicts"]["battery"]["text"])
        self.assertIn("discharged or weak", r["verdicts"]["battery"]["text"])
        self.assertEqual(r["verdicts"]["alternator"]["status"], "ok")
        self.assertEqual(r["verdicts"]["overcharging"]["status"], "ok")
        self.assertTrue(r["verdict"][0].startswith("Battery: BAD."))

    def test_weak_alternator(self):
        r = check("weak_alternator")
        self.assertEqual(r["verdicts"]["battery"]["status"], "ok")
        alt = r["verdicts"]["alternator"]
        self.assertEqual(alt["status"], "bad")
        self.assertIn("loaded idle 12.3 V", alt["text"])
        self.assertIn("low even at speed", alt["text"])
        self.assertEqual(r["verdicts"]["overcharging"]["status"], "ok")

    def test_overcharging(self):
        r = check("overcharging")
        self.assertEqual(r["verdicts"]["overcharging"]["status"], "bad")
        self.assertIn("regulator", r["verdicts"]["overcharging"]["text"])
        self.assertEqual(r["verdicts"]["battery"]["status"], "ok")

    def test_no_marks_infers_rest_crank_idle_2000(self):
        r = check("healthy", marks=False)
        self.assertEqual(r["step_source"], "inferred")
        self.assertIn("rest", r["steps"])
        self.assertIn("crank", r["steps"])
        self.assertNotIn("loads", r["steps"])  # can't be inferred
        self.assertEqual(r["verdicts"]["battery"]["status"], "ok")
        self.assertAlmostEqual(r["steps"]["rest"]["median"], 12.6, delta=0.05)  # key-off rows only
        b = check("weak_battery", marks=False)
        self.assertEqual(b["verdicts"]["battery"]["status"], "bad")
        a = check("weak_alternator", marks=False)
        self.assertEqual(a["verdicts"]["alternator"]["status"], "bad")

    @unittest.skipUnless(FUSION_DRIVE.exists(), "examples/ log missing")
    def test_real_fusion_drive_is_healthy_running(self):
        r = charging.analyse(FUSION_DRIVE)
        self.assertEqual(r["volts_column"], "module_V")
        self.assertEqual(r["verdicts"]["overcharging"]["status"], "ok")
        self.assertEqual(r["verdicts"]["alternator"]["status"], "ok")
        self.assertEqual(r["verdicts"]["battery"]["status"], "na")  # engine running at the first row
        run = r["steps"]["running"]
        self.assertGreaterEqual(run["min"], 14.2)
        self.assertLessEqual(run["max"], 14.8)
        self.assertIn("14.3–14.7 V", r["verdicts"]["overcharging"]["text"])

    def test_cli_json(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            charging.main(["check", str(FIX / "synthetic_weak_alternator.csv"), "--json"])
        j = json.loads(out.getvalue())
        self.assertEqual(j["verdicts"]["alternator"]["status"], "bad")
        self.assertTrue(j["marks"].endswith("synthetic_weak_alternator_marks.txt"))


def write_log(d, rows, name="log.csv"):
    """Tiny synthetic charging log: rows of (t_s, batt_V, module_V or None, rpm or None)."""
    p = Path(d) / name
    lines = ["t_s,wall,batt_V,module_V,rpm"]
    for t, v, m, rpm in rows:
        wall = f"10:{int(t) // 60:02d}:{int(t) % 60:02d}"
        lines.append(f"{t},{wall},{v},{'' if m is None else m},{'' if rpm is None else rpm}")
    p.write_text("\n".join(lines) + "\n")
    return p


def key_off(secs=20, v=12.5):
    return [(i / 2, v, None, None) for i in range(secs * 2)]


class ReviewRound1(unittest.TestCase):
    """Fixes from review round 1 (all SYNTHETIC data)."""

    def test_smart_charging_low_idle_is_not_bad(self):
        r = check("smart_charging")
        alt = r["verdicts"]["alternator"]
        self.assertEqual(alt["status"], "warn")
        self.assertIn("smart charging", alt["text"])
        self.assertNotIn("NOT CHARGING", alt["text"])
        self.assertNotIn("Next: check the belt", alt["text"])

    def test_low_idle_and_low_loaded_still_bad(self):
        self.assertEqual(check("weak_alternator")["verdicts"]["alternator"]["status"], "bad")

    def test_no_start_with_cranking_rpm(self):
        with tempfile.TemporaryDirectory() as d:
            rows = key_off() + [(20 + i / 2, 9.0, 12.2, 200) for i in range(20)]
            r = charging.analyse(write_log(d, rows))
        self.assertEqual(r["verdicts"]["battery"]["status"], "bad")
        self.assertIn("didn't start", r["verdicts"]["battery"]["text"])
        self.assertFalse(r["steps"]["crank"]["started"])
        self.assertEqual(r["steps"]["crank"]["dip"], 9.0)

    def test_no_start_sag_without_rpm(self):
        with tempfile.TemporaryDirectory() as d:
            rows = key_off() + [(20 + i / 2, 12.3, 12.2, 0) for i in range(6)] \
                + [(23 + i / 2, 9.2, 12.2, 0) for i in range(6)]
            r = charging.analyse(write_log(d, rows))
        self.assertIn("crank", r["steps"])
        self.assertEqual(r["verdicts"]["battery"]["status"], "bad")

    def test_key_off_only_log_gives_rest(self):
        with tempfile.TemporaryDirectory() as d:
            r = charging.analyse(write_log(d, key_off()))
        self.assertEqual(r["verdicts"]["battery"]["status"], "ok")
        self.assertIn("(key off)", r["verdicts"]["battery"]["text"])
        self.assertAlmostEqual(r["steps"]["rest"]["median"], 12.5)

    def test_single_inrush_read_is_not_judged(self):
        with tempfile.TemporaryDirectory() as d:
            crank = [(20 + i / 10, v, 12.0, 200) for i, v in enumerate([11.0, 8.5, 10.6, 10.4, 10.5, 10.8, 11.5])]
            run = [(21 + i / 2, 14.3, 14.2, 750) for i in range(60)]
            r = charging.analyse(write_log(d, key_off(v=12.6) + crank + run))
        self.assertEqual(r["steps"]["crank"]["min"], 8.5)
        self.assertGreaterEqual(r["steps"]["crank"]["dip"], 10.0)
        self.assertEqual(r["verdicts"]["battery"]["status"], "ok")
        tv = lambda vs: [(i / 10, v) for i, v in enumerate(vs)]  # noqa: E731  (10 reads a second)
        self.assertEqual(charging.crank_dip(tv([11.0, 8.5, 10.6, 10.4, 10.5])), 10.5)
        self.assertEqual(charging.crank_dip(tv([11.0, 9.0, 9.1, 10.5])), 9.1)


class ReviewRound2(unittest.TestCase):
    """Fixes from review round 2 (SYNTHETIC data and recorded-format reply strings)."""

    def test_sparse_module_v_crank_is_not_measured(self):
        # obd_log style: rpm every 0.5 s, module_V only every ~2 s (blank between). The true crank sag is 8.0 V
        # but only one read lands in it, next to a 12.3 V read 2 s later: it must not be called "strong".
        rows = []
        for i in range(40):
            t = i / 2
            rpm = 0 if t < 10 else 200 if t < 11.5 else 750
            v = {0.0: 12.4, 2.0: 12.4, 4.0: 12.4, 6.0: 12.4, 8.0: 12.4, 10.5: 8.0, 12.5: 12.3}.get(t)
            if t >= 14 and t % 2 == 0:
                v = 14.3
            rows.append((t, "", v, rpm))
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "obd_log.csv"
            p.write_text("t_s,wall,rpm,module_V\n" + "".join(
                f"{t},10:00:{int(t):02d},{rpm},{'' if v is None else v}\n" for t, _, v, rpm in rows))
            r = charging.analyse(p)
        self.assertEqual(r["volts_column"], "module_V")
        self.assertIsNone(r["steps"]["crank"]["dip"])
        bat = r["verdicts"]["battery"]["text"]
        self.assertNotIn("strong", bat)
        self.assertIn("not measured", bat)
        self.assertIn("charging log", bat)
        self.assertIsNone(charging.crank_dip([(10.5, 8.0), (12.5, 12.3)]))

    def test_alternator_never_calls_overcharge_good(self):
        r = check("overcharging")
        alt = r["verdicts"]["alternator"]["text"]
        self.assertNotIn("good output", alt)
        self.assertNotIn("keeps up", alt)
        self.assertEqual(alt.count("too high (see Overcharging)"), 3)
        self.assertEqual(r["verdicts"]["overcharging"]["status"], "bad")

    def test_parse_mode01_reply_formats(self):
        want = {"rpm": 750.0, "module_V": 14.3}
        cases = {
            "CAN 11-bit, multi-PID": ["7E8 06 41 0C 0B B8 42 37 DC"],
            "CAN 11-bit, two ECUs": ["7E9 04 41 0C 0B B8", "7E8 06 41 0C 0B B8 42 37 DC"],
            "CAN 29-bit, multi-PID": ["18 DA F1 10 06 41 0C 0B B8 42 37 DC"],
            "non-CAN, single PIDs, header + checksum": ["48 6B 10 41 0C 0B B8 E3", "48 6B 10 41 42 37 DC 42"],
            "no headers": ["41 0C 0B B8", "41 42 37 DC"],
            "search line first": ["SEARCHING...", "7E8 06 41 0C 0B B8 42 37 DC"],
        }
        for name, lines in cases.items():
            with self.subTest(name):
                self.assertEqual(charging.parse_mode01(lines), want)
        for dead in (["NO DATA"], ["UNABLE TO CONNECT"], ["BUS INIT: ...ERROR"], ["?"], []):
            self.assertEqual(charging.parse_mode01(dead), {})
        self.assertEqual(charging.parse_mode01(["48 6B 10 41 0C 0B B8 E3"]), {"rpm": 750.0})

    def test_mode01_answered(self):
        self.assertTrue(charging.mode01_answered(["7E8 06 41 00 BE 3F A8 13"]))
        self.assertTrue(charging.mode01_answered(["18 DA F1 10 06 41 00 BE 3F A8 13"]))
        self.assertTrue(charging.mode01_answered(["SEARCHING...", "48 6B 10 41 00 BE 3F A8 13 C2"]))
        self.assertFalse(charging.mode01_answered(["UNABLE TO CONNECT"]))


class FakeAdapter:
    """Scripted ELM replies for charging.log_cmd (no serial port). Records every command sent."""

    def __init__(self, replies):
        self.replies, self.sent = replies, []

    def cmd(self, c, wait=5.0):
        self.sent.append(c)
        return list(self.replies.get(c, ["NO DATA"]))

    def close(self):
        pass


class ReviewRound3(unittest.TestCase):
    """Fixes from review round 3 (SYNTHETIC data; FakeAdapter instead of a port)."""

    def test_key_on_from_row_0_no_start_sag(self):
        # won't-crank case: computer answers from the first row, rpm stays 0, volts sag to 9 V while cranking
        rows = [(i / 2, 12.4, 12.4, 0) for i in range(49)] + [(24.5 + i / 2, 9.0, 9.0, 0) for i in range(11)] \
            + [(30 + i / 2, 12.4, 12.4, 0) for i in range(40)]
        with tempfile.TemporaryDirectory() as d:
            r = charging.analyse(write_log(d, rows))
        bat = r["verdicts"]["battery"]
        self.assertEqual(bat["status"], "bad")
        self.assertIn("key on, engine off", bat["text"])
        self.assertIn("didn't start", bat["text"])
        self.assertAlmostEqual(r["steps"]["rest"]["median"], 12.4)

    def test_key_on_from_row_0_no_sag_is_key_on_rest(self):
        with tempfile.TemporaryDirectory() as d:
            r = charging.analyse(write_log(d, [(i, 12.5, 12.4, 0) for i in range(40)]))
        self.assertEqual(r["verdicts"]["battery"]["status"], "ok")
        self.assertIn("key on, engine off", r["verdicts"]["battery"]["text"])
        self.assertNotIn("crank", r["steps"])

    def test_no_marks_weak_alternator_is_low_not_not_charging(self):
        r = check("weak_alternator", marks=False)
        alt = r["verdicts"]["alternator"]
        self.assertEqual(alt["status"], "bad")
        self.assertNotIn("NOT CHARGING", alt["text"])
        self.assertIn("not charging enough", alt["text"])

    def test_no_marks_dead_alternator_still_not_charging(self):
        rows = key_off(v=12.5) + [(20 + i / 10, 10.5, 10.4, 200) for i in range(8)] \
            + [(21 + i / 2, 12.3, 12.2, 750 if i < 60 else 2000) for i in range(100)]
        with tempfile.TemporaryDirectory() as d:
            r = charging.analyse(write_log(d, rows))
        self.assertIn("NOT CHARGING", r["verdicts"]["alternator"]["text"])

    @unittest.skipUnless((ROOT / "examples/2012-ford-fusion/logs/2026-11-28_smoketest.csv").exists(), "example")
    def test_short_running_log_says_under_10_s(self):
        r = charging.analyse(ROOT / "examples/2012-ford-fusion/logs/2026-11-28_smoketest.csv")
        self.assertIn("under 10 s of running data", r["verdicts"]["alternator"]["text"])
        self.assertNotIn("never ran", " ".join(r["verdict"]))

    def test_unlabelled_marks_file_gives_one_note(self):
        with tempfile.TemporaryDirectory() as d:
            m = Path(d) / "m.txt"
            m.write_text("12:04:29\n12:12:19 parked\n")
            r = charging.analyse(FIX / "synthetic_healthy.csv", m)
        notes = [n for n in r["notes"] if "inferred" in n]
        self.assertEqual(len(notes), 1)
        self.assertIn("no step labels", notes[0])

    def test_not_a_logger_csv(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "x.csv"
            p.write_text("rpm,module_V\n700,14.1\n700,14.2\n700,14.0\n")
            r = charging.analyse(p)
        self.assertIn("no t_s column", r["verdict"][0])

    def _log_with(self, replies):
        import obd_tool
        fake, old = FakeAdapter(replies), obd_tool.open_adapter
        obd_tool.open_adapter = lambda verbose=True: fake
        with tempfile.TemporaryDirectory() as d:
            cwd = os.getcwd()
            try:
                os.chdir(d)
                with contextlib.redirect_stdout(io.StringIO()):
                    charging.log_cmd(secs=0.3)
                log = next(Path("logs").glob("*_charging.csv")).read_text().splitlines()
            finally:
                os.chdir(cwd)
                obd_tool.open_adapter = old
        return fake.sent, log

    def test_log_key_off_sends_no_ecu_requests(self):
        sent, log = self._log_with({"ATRV": ["12.6V"], "0100": ["SEARCHING...", "UNABLE TO CONNECT"]})
        self.assertEqual(sent.count("0100"), 1)          # retried only every 5 s
        self.assertFalse({"010C42", "010C", "0142"} & set(sent))
        self.assertGreater(len(log), 10)
        self.assertTrue(all(l.endswith(",12.6,,") for l in log[1:]))

    def test_log_key_on_reads_rpm_and_volts(self):
        sent, log = self._log_with({"ATRV": ["12.4V"], "0100": ["7E8 06 41 00 BE 3F A8 13"],
                                    "010C42": ["7E8 06 41 0C 00 00 42 30 D4"]})
        self.assertEqual(sent.count("0100"), 1)
        self.assertIn("010C42", sent)
        self.assertTrue(log[1].endswith(",12.4,12.5,0.0"), log[1])


def atrv_only(rest=12.6, crank=10.2, run=14.2):
    """SYNTHETIC battery-volts-only log (older car, or the computer never answered): no RPM, no module volts.
    40 s rest, 2 s crank, then 160 s running, at 5 reads a second (like the coordinator's probe)."""
    rows = [(round(i * 0.2, 1), rest, None, None) for i in range(200)]
    rows += [(round(40 + i * 0.2, 1), crank, None, None) for i in range(10)]
    rows += [(round(42 + i * 0.2, 1), run, None, None) for i in range(800)]
    return rows


ATRV_MARKS = "rest 10:00:00\ncrank 10:00:39\nidle 10:00:45\nloads 10:01:30\nrpm2000 10:02:20\nend 10:03:10\n"


class ReviewRound4(unittest.TestCase):
    """Battery-volts-only logs (no RPM, no module volts). All SYNTHETIC."""

    def test_hand_marks_are_trusted_without_rpm(self):
        with tempfile.TemporaryDirectory() as d:
            p = write_log(d, atrv_only())
            m = Path(d) / "log_marks.txt"
            m.write_text(ATRV_MARKS)
            r = charging.analyse(p, m)  # used to crash: StatisticsError on the rpm median
        self.assertTrue({"rest", "crank", "idle", "loads", "rpm2000"} <= set(r["steps"]))
        self.assertTrue(r["steps"]["crank"]["started"])
        self.assertAlmostEqual(r["steps"]["crank"]["dip"], 10.2, delta=0.05)
        self.assertNotIn("rpm", r["steps"]["idle"])
        self.assertAlmostEqual(r["steps"]["rpm2000"]["median"], 14.2, delta=0.05)
        self.assertEqual(r["verdicts"]["battery"]["status"], "ok")
        self.assertEqual(r["verdicts"]["alternator"]["status"], "ok")
        self.assertEqual(r["verdicts"]["overcharging"]["status"], "ok")
        self.assertIn("14.2", r["verdicts"]["overcharging"]["text"])  # judged on the running rows
        self.assertTrue(any("No RPM" in n for n in r["notes"]))

    def test_no_marks_infers_steps_from_the_volts(self):
        with tempfile.TemporaryDirectory() as d:
            r = charging.analyse(write_log(d, atrv_only()))
        self.assertAlmostEqual(r["steps"]["rest"]["median"], 12.6, delta=0.05)  # not 14.2
        self.assertAlmostEqual(r["steps"]["crank"]["dip"], 10.2, delta=0.05)
        self.assertTrue(r["steps"]["crank"]["started"])
        self.assertAlmostEqual(r["steps"]["running"]["median"], 14.2, delta=0.05)
        self.assertEqual(r["verdicts"]["alternator"]["status"], "ok")
        self.assertNotIn("never ran", r["verdicts"]["alternator"]["text"])
        self.assertNotIn("surface charge", r["verdicts"]["battery"]["text"])
        self.assertIn("14.2", r["verdicts"]["overcharging"]["text"])
        self.assertFalse(any("inferred from RPM" in n for n in r["notes"]))

    def test_no_marks_dead_alternator_volts_only(self):
        with tempfile.TemporaryDirectory() as d:  # runs at 12.3 V: never rises, so no running step can be seen
            r = charging.analyse(write_log(d, atrv_only(run=12.3)))
        self.assertAlmostEqual(r["steps"]["rest"]["median"], 12.6, delta=0.05)
        self.assertIsNone(r["steps"]["crank"]["started"])  # can't tell "didn't start" from "not charging"
        self.assertEqual(r["verdicts"]["alternator"]["status"], "warn")
        self.assertIn("isn't charging", r["verdicts"]["alternator"]["text"])
        self.assertFalse(any("didn't start in this log" in n for n in r["notes"]))

    def test_volts_only_running_from_row_0_healthy(self):
        with tempfile.TemporaryDirectory() as d:
            r = charging.analyse(write_log(d, key_off(120, 14.2)))  # SYNTHETIC: steady 14.2 V, no RPM
        self.assertNotIn("rest", r["steps"])
        self.assertAlmostEqual(r["steps"]["running"]["median"], 14.2, delta=0.05)
        self.assertEqual(r["verdicts"]["battery"]["status"], "na")
        self.assertNotIn("surface charge", r["verdicts"]["battery"]["text"])
        self.assertEqual(r["verdicts"]["alternator"]["status"], "ok")
        self.assertEqual(r["verdicts"]["overcharging"]["status"], "ok")

    def test_volts_only_running_from_row_0_overcharging(self):
        with tempfile.TemporaryDirectory() as d:
            r = charging.analyse(write_log(d, key_off(120, 15.6)))  # SYNTHETIC: steady 15.6 V, no RPM
        self.assertNotIn("rest", r["steps"])
        self.assertEqual(r["verdicts"]["overcharging"]["status"], "bad")
        self.assertIn("regulator", r["verdicts"]["overcharging"]["text"])
        self.assertNotIn("surface charge", r["verdicts"]["battery"]["text"])

    def test_rest_step_above_run_v_is_not_a_battery_rest(self):
        with tempfile.TemporaryDirectory() as d:  # SYNTHETIC: a hand "rest" mark while the engine ran
            p = write_log(d, key_off(60, 14.2))
            m = Path(d) / "log_marks.txt"
            m.write_text("rest 10:00:00\nend 10:00:50\n")
            r = charging.analyse(p, m)
        b = r["verdicts"]["battery"]
        self.assertEqual(b["status"], "na")
        self.assertIn("engine was running", b["text"])
        self.assertNotIn("surface charge", b["text"])

    @staticmethod
    def segs(*parts, dt=0.2):
        """SYNTHETIC volts-only rows from (volts, reads) parts, 5 reads a second."""
        rows, t = [], 0.0
        for v, n in parts:
            for _ in range(n):
                rows.append((round(t, 1), v, None, None))
                t += dt
        return rows

    def test_running_key_off_restart(self):
        with tempfile.TemporaryDirectory() as d:
            r = charging.analyse(write_log(d, self.segs((14.2, 300), (12.7, 150), (10.3, 10), (12.0, 5), (14.2, 400))))
        st = r["steps"]
        self.assertAlmostEqual(st["rest"]["median"], 12.7, delta=0.05)  # the key-off stretch, not the 14.2 V run
        self.assertAlmostEqual(st["crank"]["dip"], 10.3, delta=0.05)  # the restart, not the key-off step down
        self.assertTrue(st["crank"]["started"])
        self.assertAlmostEqual(st["running"]["median"], 14.2, delta=0.05)
        self.assertEqual(r["verdicts"]["alternator"]["status"], "ok")
        self.assertEqual(r["verdicts"]["overcharging"]["status"], "ok")
        self.assertNotIn("never", r["verdicts"]["alternator"]["text"] + r["verdicts"]["overcharging"]["text"])

    def test_running_then_key_off_is_not_a_crank(self):
        with tempfile.TemporaryDirectory() as d:
            r = charging.analyse(write_log(d, self.segs((14.2, 300), (12.7, 300))))
        self.assertNotIn("crank", r["steps"])
        self.assertNotIn("cranking", r["verdicts"]["battery"]["text"])
        self.assertAlmostEqual(r["steps"]["rest"]["median"], 12.7, delta=0.05)
        self.assertEqual(r["verdicts"]["alternator"]["status"], "ok")

    def test_crank_then_steady_13v_hedges_overcharging(self):
        with tempfile.TemporaryDirectory() as d:  # coordinator's vonly_weakalt_13
            r = charging.analyse(write_log(d, self.segs((12.6, 150), (10.2, 10), (12.0, 5), (13.0, 400))))
        self.assertAlmostEqual(r["steps"]["rest"]["median"], 12.6, delta=0.05)  # not the 13.0 V after the crank
        self.assertIsNone(r["steps"]["crank"]["started"])
        self.assertEqual(r["verdicts"]["alternator"]["status"], "warn")
        o = r["verdicts"]["overcharging"]["text"]
        self.assertIn("may not have been running", o)
        self.assertNotIn("never ran", o)

    def test_flat_volts_only_log_is_still_a_rest(self):
        with tempfile.TemporaryDirectory() as d:
            r = charging.analyse(write_log(d, key_off(60, 12.6)))
        self.assertEqual(set(r["steps"]), {"rest"})
        self.assertAlmostEqual(r["steps"]["rest"]["median"], 12.6, delta=0.05)


class Marks(unittest.TestCase):
    def test_marks_and_cue_lines(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "m.txt"
            p.write_text("REST 10:00:00\nCUE 10:00:40 Start the engine now.\nCUE 10:00:41 Done\n"
                         "loads 10:01:44 headlights + blower\nNOTE: nothing\nend 10:03:20\n")
            self.assertEqual(charging.parse_marks(p),
                             [("rest", 36000), ("crank", 36040), ("loads", 36104), ("end", 36200)])


class Midnight(unittest.TestCase):
    """#51: a charging test that crosses midnight keeps every step (the healthy fixture moved to 23:58:30)."""

    @staticmethod
    def shift(hms, by):
        h, m, s = map(int, hms.split(":"))
        t = (h * 3600 + m * 60 + s + by) % 86400
        return f"{t // 3600:02d}:{t // 60 % 60:02d}:{t % 60:02d}"

    def test_steps_survive_midnight(self):
        by = (23 * 3600 + 58 * 60 + 30) - 10 * 3600
        with tempfile.TemporaryDirectory() as d:
            log, marks = Path(d) / "log.csv", Path(d) / "log_marks.txt"
            lines = (FIX / "synthetic_healthy.csv").read_text().splitlines()
            out = [lines[0]]
            for ln in lines[1:]:
                c = ln.split(",")
                c[1] = self.shift(c[1], by)
                out.append(",".join(c))
            log.write_text("\n".join(out) + "\n")
            mk = [f"{lab} {self.shift(t, by)}" for lab, t in
                  (x.split() for x in (FIX / "synthetic_healthy_marks.txt").read_text().splitlines() if x.strip())]
            marks.write_text("\n".join(mk) + "\n")
            r = charging.analyse(log, marks)
        base = check("healthy")
        self.assertEqual(set(r["steps"]), set(base["steps"]))
        for k in ("idle", "loads", "rpm2000"):
            self.assertEqual(r["steps"][k]["median"], base["steps"][k]["median"], k)
        self.assertEqual(status(r), status(base))

    def test_marked_step_with_no_rows_is_named(self):
        with tempfile.TemporaryDirectory() as d:
            marks = Path(d) / "log_marks.txt"
            marks.write_text("rest 10:00:00\nloads 10:00:05\nrpm2000 10:00:05\nend 10:00:09\n")
            r = charging.analyse(write_log(d, key_off(5, 12.6)), marks)
        self.assertTrue(any("no volts read" in n and "loads" in n for n in r["notes"]), r["notes"])


class Guide(unittest.TestCase):
    """The guide runs end to end against a log whose last row already meets every wait (voice off, 100x speed)."""

    def test_guide_writes_marks_in_order(self):
        old_cwd, old_env = os.getcwd(), os.environ.get("CAR_DIAG_VOICE")
        os.environ["CAR_DIAG_VOICE"] = "0"
        with tempfile.TemporaryDirectory() as d:
            try:
                os.chdir(d)
                Path("logs").mkdir()
                log = Path("logs/2026-12-01_charging.csv")
                log.write_text("t_s,wall,batt_V,module_V,rpm\n0.0,10:00:00,12.6,,\n1.0,10:00:01,14.3,14.2,2000\n")
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc = charging.guide_cmd("logs/*charging*.csv", speed=100, poll=0.02)
                self.assertEqual(rc, 0)
                labels = [l.split()[0] for l in Path("logs/2026-12-01_charging_marks.txt").read_text().splitlines()]
                self.assertEqual(labels, charging.STEPS)
                self.assertIn("CUE", out.getvalue())
                self.assertIn("Start the engine now.", out.getvalue())
            finally:
                os.chdir(old_cwd)
                if old_env is None:
                    os.environ.pop("CAR_DIAG_VOICE", None)
                else:
                    os.environ["CAR_DIAG_VOICE"] = old_env


    def _run_guide(self, last_rpm, keep_fresh):
        """Guide at 100x speed against a log whose last row has rpm=last_rpm. keep_fresh: touch the log
        every 20 ms (a live logger); otherwise it goes stale. Returns (rc, output)."""
        import threading
        old_cwd, old_env = os.getcwd(), os.environ.get("CAR_DIAG_VOICE")
        os.environ["CAR_DIAG_VOICE"] = "0"
        stop = threading.Event()
        with tempfile.TemporaryDirectory() as d:
            try:
                os.chdir(d)
                Path("logs").mkdir()
                log = Path(d) / "logs" / "2026-12-01_charging.csv"
                log.write_text(f"t_s,wall,batt_V,module_V,rpm\n0.0,10:00:00,12.6,,\n1.0,10:00:01,14.3,14.2,{last_rpm}\n")

                def touch():
                    while not stop.is_set():
                        os.utime(log)
                        time.sleep(0.02)
                if keep_fresh:
                    threading.Thread(target=touch, daemon=True).start()
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc = charging.guide_cmd("logs/*charging*.csv", speed=100, poll=0.02)
                return rc, out.getvalue()
            finally:
                stop.set()
                os.chdir(old_cwd)
                if old_env is None:
                    os.environ.pop("CAR_DIAG_VOICE", None)
                else:
                    os.environ["CAR_DIAG_VOICE"] = old_env

    def test_rpm2000_confirm_times_out(self):
        rc, out = self._run_guide(750, keep_fresh=True)
        self.assertEqual(rc, 1)
        self.assertIn("STOPPED at rpm2000: no `rpm>=1800`", out)

    def test_rpm2000_confirm_stops_on_stale_log(self):
        rc, out = self._run_guide(750, keep_fresh=False)
        self.assertEqual(rc, 1)
        self.assertIn("STOPPED at rpm2000: the log stopped updating", out)



class ReviewPR20(unittest.TestCase):
    """Fixes from the PR #20 review (SYNTHETIC data)."""

    def test_terminal_advice_shows_without_module_v(self):  # review comment 4773167355
        # Good rest, bad crank dip, no module_V: wiring is "na" and not printed, so the advice must sit on Battery.
        with tempfile.TemporaryDirectory() as d:
            crank = [(20 + i / 10, v, None, 200) for i, v in enumerate([11.0, 8.6, 8.7, 8.8, 9.0, 11.5])]
            run = [(21 + i / 2, 14.3, None, 750) for i in range(60)]
            r = charging.analyse(write_log(d, key_off(v=12.6) + crank + run))
        self.assertEqual(r["verdicts"]["battery"]["status"], "bad")
        self.assertEqual(r["verdicts"]["wiring"]["status"], "na")
        self.assertIn("clean and tighten both battery terminals", r["verdicts"]["battery"]["text"])
        self.assertTrue(any("clean and tighten" in line for line in r["verdict"]))

    def test_alternator_next_step_is_its_own_sentence(self):  # review comment 4773167360
        alt = check("weak_alternator")["verdicts"]["alternator"]["text"]
        self.assertIn("Next: check the belt", alt)
        self.assertNotIn("; Next:", alt)
        self.assertIn(". Next: check the belt", alt)

if __name__ == "__main__":
    unittest.main()
