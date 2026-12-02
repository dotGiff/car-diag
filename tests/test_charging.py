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


class Marks(unittest.TestCase):
    def test_marks_and_cue_lines(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "m.txt"
            p.write_text("REST 10:00:00\nCUE 10:00:40 Start the engine now.\nCUE 10:00:41 Done\n"
                         "loads 10:01:44 headlights + blower\nNOTE: nothing\nend 10:03:20\n")
            self.assertEqual(charging.parse_marks(p),
                             [("rest", 36000), ("crank", 36040), ("loads", 36104), ("end", 36200)])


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


if __name__ == "__main__":
    unittest.main()
