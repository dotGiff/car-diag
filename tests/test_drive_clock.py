"""#99: two clocks for a drive log. Logging can start long before the drive (key on, parked idle); drive time
reported to the driver counts from the first moving row. Synthetic logs only; no adapter, no port."""
import contextlib
import csv
import io
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path

os.environ["CAR_DIAG_VOICE"] = "0"
TOOLS = Path(__file__).resolve().parent.parent / "tools"
sys.path.insert(0, str(TOOLS))

import drive_clock  # noqa: E402
import drive  # noqa: E402
import drive_watch  # noqa: E402


def idle_then_drive(path, idle_s=1200, drive_s=600, rate=2.0, every=4, light=(300, 360), speed_col=True):
    """A drive log: idle_s parked at idle (speed 0), then drive_s of driving with a stop at a light (`light`, in
    seconds after the first move). Speed is read every `every`th row and blank between (the forward-fill case)."""
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["t_s", "wall", "rpm"] + (["speed_kph"] if speed_col else []))
        n = int((idle_s + drive_s) * rate) + 1
        for i in range(n):
            t = i / rate
            d = t - idle_s
            kph = 50 if drive_s > 0 and d >= 0 and not light[0] <= d < light[1] else 0
            hh, rem = divmod(int(36000 + t), 3600)
            wall = f"{hh:02d}:{rem // 60:02d}:{rem % 60:02d}"
            row = [f"{t:.2f}", wall, 750 if kph == 0 else 2000]
            if speed_col:
                row.append(kph if i % every == 0 else "")
            w.writerow(row)


class Clock(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = Path(self.tmp.name) / "2099-01-01_test_drive_1000.csv"

    def tearDown(self):
        self.tmp.cleanup()

    def test_20_min_idle_counts_drive_from_first_moving_row(self):
        idle_then_drive(self.p)
        c = drive_clock.clock(self.p)
        self.assertEqual(c["start"], "moving")
        self.assertEqual(c["move_t"], 1200.0)
        self.assertEqual(c["move_wall"], "10:20:00")
        self.assertEqual(c["capture_s"], 1800.0)
        self.assertEqual(c["before_s"], 1200.0)
        self.assertEqual(c["drive_s"], 600.0)      # stops at lights still count as drive time
        self.assertEqual(c["moving_s"], 540.0)     # 60 s stopped at the light
        d = drive_clock.describe(c)
        self.assertTrue(d.startswith("driving 10.0 min since the car first moved at 10:20:00 (9.0 min moving)"), d)
        self.assertIn("logging ran 30.0 min, 20.0 min of it before the drive", d)

    def test_forward_fill_between_slow_speed_reads(self):
        """Speed only every 4th row: a blank after a moving read is still moving (rows 1-3 after the first move)."""
        idle_then_drive(self.p, idle_s=10, drive_s=10, light=(99, 99), every=4)
        c = drive_clock.clock(self.p)
        self.assertEqual(c["move_t"], 10.0)
        self.assertEqual(c["moving_s"], 10.0)

    def test_never_moved(self):
        idle_then_drive(self.p, idle_s=1200, drive_s=0)
        c = drive_clock.clock(self.p)
        self.assertIsNone(c["start"])
        self.assertEqual(c["drive_s"], 0.0)
        self.assertIn("drive clock not started", drive_clock.describe(c))

    def test_owner_said_driving_first(self):
        idle_then_drive(self.p)
        c = drive_clock.clock(self.p, said_driving_s=1100)
        self.assertEqual((c["start"], c["start_t"], c["drive_s"]), ("owner", 1100.0, 700.0))
        c = drive_clock.clock(self.p, said_driving_s=1500)   # a late "I'm driving" can't shorten the drive
        self.assertEqual((c["start"], c["drive_s"]), ("moving", 600.0))

    def test_no_speed_column(self):
        idle_then_drive(self.p, speed_col=False)
        c = drive_clock.clock(self.p)
        self.assertFalse(c["has_speed"])
        self.assertIsNone(c["start"])
        self.assertIn("unknown (no speed column)", drive_clock.describe(c))

    def test_unreadable(self):
        self.assertIsNone(drive_clock.clock(self.p))
        self.assertEqual(drive_clock.record(None), {})


class DriveCommand(unittest.TestCase):
    """drive status / stop report drive time from the first move and record it in <drive>_start.json."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cwd = os.getcwd()
        os.chdir(self.tmp.name)
        Path("logs").mkdir()
        self.log = "logs/2099-01-01_test_drive_1000.csv"
        idle_then_drive(Path(self.log))
        Path("logs/2099-01-01_test_drive_1000_start.json").write_text(json.dumps(
            {"reason": "manual", "at": "2099-01-01 10:00:00", "note": "started by hand", "started": "2099-01-01 10:00:00",
             "logging_started": "2099-01-01 10:00:00", "log": self.log, "drive_clock": drive.DRIVE_CLOCK_RULE,
             "first_moving_wall": None}), encoding="utf-8")
        st = {"started": "2099-01-01 10:00:00", "log": self.log,
              "trigger": {"reason": "manual", "at": "2099-01-01 10:00:00", "note": "started by hand"}}
        Path("logs/.drive.json").write_text(json.dumps(st), encoding="utf-8")

    def tearDown(self):
        os.chdir(self.cwd)
        self.tmp.cleanup()

    def start_rec(self):
        return json.loads(Path("logs/2099-01-01_test_drive_1000_start.json").read_text())

    def test_status_reports_drive_time_and_records_first_move(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            drive.status(None)
        out = buf.getvalue()
        self.assertIn("Driving 10.0 min since the car first moved at 10:20:00", out)
        self.assertIn("logging ran 30.0 min", out)
        self.assertIn("Why it started: started by hand (manual, 2099-01-01 10:00:00)", out)
        rec = self.start_rec()
        self.assertEqual((rec["logging_started"], rec["first_moving_wall"], rec["first_moving_t_s"]),
                         ("2099-01-01 10:00:00", "10:20:00", 1200.0))
        self.assertEqual((rec["drive_s"], rec["logging_before_drive_s"]), (600.0, 1200.0))
        self.assertEqual(rec["reason"], "manual")   # why it started is kept

    def test_stop_summary_counts_from_first_move(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            drive.stop(types.SimpleNamespace(no_notes=True, apply=False, model=None))
        out = buf.getvalue()
        self.assertIn("Driving 10.0 min since the car first moved at 10:20:00", out)
        self.assertEqual(self.start_rec()["first_moving_wall"], "10:20:00")

    def test_not_moving_yet(self):
        idle_then_drive(Path(self.log), idle_s=600, drive_s=0)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            drive.status(None)
        self.assertIn("Drive clock not started: the car hasn't moved", buf.getvalue())
        self.assertIsNone(self.start_rec()["first_moving_wall"])


class Watcher(unittest.TestCase):
    def feed(self, path):
        w = drive_watch.Watch(dict(drive_watch.DEFAULTS))
        with open(path, newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            for r in rows:
                w.add(r)
            w.summary(300)
            print(w.ended(180))
        return buf.getvalue()

    def test_summary_and_ended_count_from_first_move(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "x_test_drive.csv"
            idle_then_drive(p)
            out = self.feed(p)
        self.assertEqual(out.count("MOVING "), 1)
        self.assertIn("MOVING 10:20:00 the car first moved", out)
        self.assertIn(" drive 10min, last 5min", out)
        self.assertIn("drive 10min from the first move at 10:20:00", out)

    def test_parked_idle_is_not_drive_time(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "x_test_drive.csv"
            idle_then_drive(p, idle_s=1200, drive_s=0)
            out = self.feed(p)
        self.assertNotIn("MOVING", out)
        self.assertIn("not moving yet", out)
        self.assertIn("never moved", out)


if __name__ == "__main__":
    unittest.main()
