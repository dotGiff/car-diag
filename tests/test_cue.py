"""#103: every spoken cue is also printed (so the session can write it in chat), whatever the voice does; and
`cue --stats` speaks a summary of the newest saved scan without touching the adapter."""
import contextlib
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

import cue  # noqa: E402
import drive_watch  # noqa: E402
import scan_data as sd  # noqa: E402

CUE_LINE = r"(?m)^CUE \d\d:\d\d:\d\d {}$"


def run(fn, *a, **kw):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = fn(*a, **kw)
    return rc, out.getvalue(), err.getvalue()


class CuePrintsAlways(unittest.TestCase):
    def test_voice_off_prints_only(self):
        with mock.patch.object(cue.pu, "voice_enabled", return_value=False), \
                mock.patch.object(cue.pu, "speak") as sp:
            _, out, _ = run(cue.main, ["Spray the purge hose now"])
        self.assertRegex(out, CUE_LINE.format(r"Spray the purge hose now"))
        sp.assert_not_called()

    def test_voice_on_prints_and_speaks(self):
        with mock.patch.object(cue.pu, "voice_enabled", return_value=True), \
                mock.patch.object(cue.pu, "speak") as sp:
            _, out, _ = run(cue.main, ["Let go"])
        self.assertRegex(out, CUE_LINE.format("Let go"))
        sp.assert_called_once_with("Let go", wait=True)

    def test_speech_failure_still_prints_and_carries_on(self):
        with mock.patch.object(cue.pu, "voice_enabled", return_value=True), \
                mock.patch.object(cue.pu, "speak", side_effect=OSError("no audio device")):
            rc, out, err = run(cue.main, ["Start the engine", "--then", "Done"])
        self.assertEqual(rc, 0)
        self.assertRegex(out, CUE_LINE.format("Start the engine"))
        self.assertRegex(out, CUE_LINE.format("Done"))      # the next cue still ran
        self.assertIn("not spoken", err)

    def test_countdown_every_mark_printed(self):
        with mock.patch.object(cue.pu, "voice_enabled", return_value=False), \
                mock.patch.object(cue.time, "sleep"):
            _, out, _ = run(cue.main, ["Hold 2,500", "--for", "3", "--then", "Let go"])
        lines = [l.split(" ", 2)[2] for l in out.splitlines() if l.startswith("CUE ")]
        self.assertEqual(lines, ["Hold 2,500", "2", "1", "Let go"])

    def test_drive_watch_voice_off_prints_once(self):
        """Review: with voice off, platform_util.speak prints `>> words` itself; say_cue never calls it then."""
        w = drive_watch.Watch(dict(drive_watch.DEFAULTS), speak=True)
        with mock.patch.dict(os.environ, {"CAR_DIAG_VOICE": "0"}):
            _, out, _ = run(w.alert, "12:00:00 coolant 112 °C", "Engine overheating.")
        self.assertEqual(out.count("Engine overheating."), 1)
        self.assertNotIn(">>", out)
        self.assertRegex(out, CUE_LINE.format(r"Engine overheating\."))

    def test_other_spoken_lines_print_cue(self):
        """Review: drive, clear_check, leak_hunt and obd_log's --cue speak only through say_cue."""
        root = Path(__file__).resolve().parent.parent / "tools"
        for name in ("drive.py", "clear_check.py", "leak_hunt.py", "obd_log.py", "drive_watch.py", "cue.py"):
            src = (root / name).read_text(encoding="utf-8")
            with self.subTest(name):
                self.assertNotRegex(src, r"(?<![\w.])speak\(|pu\.speak\(")   # say_cue only
        with mock.patch.dict(os.environ, {"CAR_DIAG_VOICE": "0"}):
            _, out, _ = run(cue.pu.say_cue, "Drive stopped.")
        self.assertRegex(out, CUE_LINE.format(r"Drive stopped\."))

    def test_drive_watch_speak_prints_the_spoken_words(self):
        w = drive_watch.Watch(dict(drive_watch.DEFAULTS), speak=True)
        with mock.patch("drive_watch.pu.voice_enabled", return_value=True), mock.patch("drive_watch.pu.speak") as sp:
            _, out, _ = run(w.say, "Data back.")
        sp.assert_called_once_with("Data back.")
        self.assertRegex(out, CUE_LINE.format(r"Data back\."))
        with mock.patch("drive_watch.pu.voice_enabled", return_value=True), \
                mock.patch("drive_watch.pu.speak", side_effect=OSError("x")):
            _, out, _ = run(w.say, "Logging. Drive when ready.")   # never stops the watch
        self.assertRegex(out, CUE_LINE.format(r"Logging\. Drive when ready\."))

    def test_drive_watch_without_speak_prints_no_cue(self):
        w = drive_watch.Watch(dict(drive_watch.DEFAULTS), speak=False)
        with mock.patch("drive_watch.pu.speak") as sp:
            _, out, _ = run(w.say, "Data back.")
        sp.assert_not_called()
        self.assertEqual(out, "")


class Stats(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.v = Path(self.tmp.name)
        (self.v / "scans").mkdir()
        self.cwd = os.getcwd()
        os.chdir(self.v)

    def tearDown(self):
        os.chdir(self.cwd)
        self.tmp.cleanup()

    def save(self, stamp, **kw):
        rec = sd.new_scan(stamp)
        rec.update(kw)
        sd.save(rec, self.v / "scans" / f"scan_{stamp}.json")

    def test_newest_scan_summary(self):
        self.save("2026-12-01_0900", mil=True, codes={"stored": ["P0300"], "pending": [], "permanent": []})
        self.save("2026-12-05_1014", mil=False, battery_v=12.43,
                  codes={"stored": ["P0456"], "pending": [], "permanent": ["P0456", "P0442"]},
                  readiness={"MISFIRE_MONITORING": "complete", "CATALYST_MONITORING": "incomplete",
                             "EVAPORATIVE_SYSTEM_MONITORING": "incomplete", "EGR_SYSTEM": "not_supported"})
        t = cue.stats_text(self.v)
        self.assertEqual(t, "Scan 12/05 at 10:14. Check engine light off. 1 stored code: P0456. "
                            "No pending codes. 2 permanent codes: P0456, P0442. 2 monitors not ready. "
                            "Battery 12.4 volts.")

    def test_prefers_newest_key_on_scan(self):
        self.save("2026-12-05_0900", mil=False, pids={"RPM": {"value": 0, "units": "rpm"}},
                  codes={"stored": ["P0456"], "pending": [], "permanent": []})
        self.save("2026-12-05_0930", mil=False, pids={"RPM": {"value": 780.0, "units": "rpm"}},
                  codes={"stored": [], "pending": [], "permanent": []})
        t = cue.stats_text(self.v)
        self.assertTrue(t.startswith("Key-on scan 12/05 at 09:00."), t)
        self.assertIn("1 stored code: P0456.", t)

    def test_falls_back_to_newest_when_no_key_on_scan(self):
        for stamp, rpm in (("2026-12-04_0900", 700.0), ("2026-12-05_0930", 780.0)):
            self.save(stamp, mil=False, pids={"RPM": {"value": rpm, "units": "rpm"}},
                      codes={"stored": [], "pending": [], "permanent": []})
        self.assertTrue(cue.stats_text(self.v).startswith("Scan 12/05 at 09:30."))

    def test_old_key_on_scan_not_preferred_over_newer_day(self):
        """Review 2: a key-on scan from an earlier day never stands in for today's hot scan."""
        self.save("2026-12-01_0800", mil=True, pids={"RPM": {"value": 0, "units": "rpm"}},
                  codes={"stored": ["P0300"], "pending": [], "permanent": []})
        self.save("2026-12-05_0930", mil=False, pids={"RPM": {"value": 780.0, "units": "rpm"}},
                  codes={"stored": [], "pending": [], "permanent": []})
        t = cue.stats_text(self.v)
        self.assertTrue(t.startswith("Scan 12/05 at 09:30."), t)
        self.assertNotIn("P0300", t)
        self.assertNotIn("Last scan", t)

    def test_rpm_not_read_is_not_key_on(self):
        self.save("2026-12-05_0900", mil=False, not_read=["pids"], codes={"stored": [], "pending": [], "permanent": []})
        self.save("2026-12-05_0930", mil=False, pids={"RPM": {"value": 780.0, "units": "rpm"}},
                  codes={"stored": [], "pending": [], "permanent": []})
        self.assertTrue(cue.stats_text(self.v).startswith("Scan 12/05 at 09:30."))

    def test_unknowns_are_never_none(self):
        self.save("2026-12-05_1014", mil=None, dtc_undecoded=["03"], not_read=["readiness", "pids"],
                  codes={"stored": [], "pending": [], "permanent": []})
        t = cue.stats_text(self.v)
        self.assertIn("Check engine light unknown.", t)
        self.assertIn("Stored codes unreadable.", t)
        self.assertNotIn("No stored codes", t)
        self.assertIn("Monitors not read.", t)
        self.assertNotIn("Battery", t)

    def test_cli_speaks_summary_read_only(self):
        self.save("2026-12-05_1014", mil=False, codes={"stored": [], "pending": [], "permanent": []})
        # read-only: importing the serial or adapter code during --stats would fail
        with mock.patch.dict(sys.modules, {"serial": None, "obd_tool": None, "make_profile": None}), \
                mock.patch.object(cue.pu, "voice_enabled", return_value=True), \
                mock.patch.object(cue.pu, "speak") as sp:
            rc, out, _ = run(cue.main, ["--stats"])
        self.assertEqual(rc, 0)
        said = sp.call_args[0][0]
        self.assertIn("Check engine light off. No stored codes.", said)
        self.assertRegex(out, CUE_LINE.format(r"Scan 12/05 at 10:14\..*"))
        self.assertIn(said, out)   # the spoken words are the printed words

    def test_cli_no_scans(self):
        for p in (self.v / "scans").glob("*"):
            p.unlink()
        with mock.patch.object(cue.pu, "speak") as sp:
            rc, out, err = run(cue.main, ["--stats"])
        self.assertEqual(rc, 1)
        self.assertIn("no scans", err)
        sp.assert_not_called()


if __name__ == "__main__":
    unittest.main()
