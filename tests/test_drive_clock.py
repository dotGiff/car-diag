"""#99: two clocks for a drive log. Logging can start long before the drive (key on, parked idle) and run on after
parking; drive time reported to the driver is moving time from the first moving row. Synthetic logs only; no
adapter, no port."""
import contextlib
import csv
import io
import json
import os
import subprocess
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


def idle_then_drive(path, idle_s=1200, drive_s=600, park_s=0, rate=2.0, every=4, light=(300, 360),
                    speed_col=True):
    """A drive log: idle_s parked at idle (speed 0), drive_s of driving with a stop at a light (`light`, seconds
    after the first move), then park_s parked with the logger still running. Speed is read every `every`th row
    and blank between (the forward-fill case). Wall clock 10:00:00 at t_s 0."""
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["t_s", "wall", "rpm"] + (["speed_kph"] if speed_col else []))
        n = int((idle_s + drive_s + park_s) * rate) + 1
        for i in range(n):
            t = i / rate
            d = t - idle_s
            kph = 50 if drive_s > 0 and 0 <= d < drive_s and not light[0] <= d < light[1] else 0
            hh, rem = divmod(int(36000 + t), 3600)
            row = [f"{t:.2f}", f"{hh:02d}:{rem // 60:02d}:{rem % 60:02d}", 750 if kph == 0 else 2000]
            if speed_col:
                row.append(kph if i % every == 0 else "")
            w.writerow(row)


class Clock(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = Path(self.tmp.name) / "2099-01-01_test_drive_1000.csv"

    def tearDown(self):
        self.tmp.cleanup()

    def test_20_min_idle_counts_moving_time_from_first_moving_row(self):
        idle_then_drive(self.p)
        c = drive_clock.clock(self.p)
        self.assertEqual((c["start"], c["move_t"], c["move_wall"]), ("moving", 1200.0, "10:20:00"))
        self.assertEqual(c["capture_s"], 1800.0)
        self.assertEqual(c["before_s"], 1200.0)
        self.assertEqual(c["moving_s"], 540.0)     # drive time: 60 s stopped at the light don't count
        self.assertEqual(c["drive_s"], 600.0)      # the span with stops
        d = drive_clock.describe(c)
        self.assertTrue(d.startswith("driving 9.0 min moving since the car first moved at 10:20:00 "
                                     "(10.0 min with stops)"), d)
        self.assertIn("logging ran 30.0 min: 20.0 min before the drive", d)

    def test_idling_after_parking_is_not_drive_time(self):
        """3 min of driving, then 13 min parked with the logger running: 3 min, not 16."""
        idle_then_drive(self.p, idle_s=0, drive_s=180, park_s=780, light=(999, 999))
        c = drive_clock.clock(self.p)
        self.assertEqual((c["moving_s"], c["drive_s"], c["after_s"]), (180.0, 180.0, 780.0))
        self.assertEqual(c["last_move_wall"], "10:03:00")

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
        self.assertEqual((c["moving_s"], c["drive_s"]), (0.0, 0.0))
        self.assertIn("drive clock not started", drive_clock.describe(c))

    def test_owner_said_driving_without_moving_is_no_drive(self):
        idle_then_drive(self.p, idle_s=1800, drive_s=0)
        c = drive_clock.clock(self.p, said_wall="10:00:30")
        self.assertEqual(c["said_t"], 30.0)
        self.assertFalse(c["moved"])
        self.assertIsNone(c["start"])
        self.assertEqual(c["moving_s"], 0.0)

    def test_owner_lead_matched_on_wall_and_capped(self):
        idle_then_drive(self.p)   # first move 10:20:00 = t 1200
        c = drive_clock.clock(self.p, said_wall="10:19:00")   # 1 min before: counts from then
        self.assertEqual((c["start"], c["start_t"], c["said_t"]), ("owner", 1140.0, 1140.0))
        c = drive_clock.clock(self.p, said_wall="10:00:10")   # 20 min before: at most 2 min of lead
        self.assertEqual((c["start"], c["start_t"], c["drive_s"]), ("owner", 1080.0, 720.0))
        self.assertEqual(c["moving_s"], 540.0)                # moving time is never padded by the lead
        c = drive_clock.clock(self.p, said_wall="10:25:00")   # a late "I'm driving" changes nothing
        self.assertEqual((c["start"], c["start_t"]), ("moving", 1200.0))
        c = drive_clock.clock(self.p, said_wall="09:59:00")   # before the first row (logger connecting)
        self.assertEqual(c["said_t"], 0.0)

    def test_owner_time_across_midnight(self):
        with open(self.p, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["t_s", "wall", "speed_kph"])
            for i, wall in enumerate(("23:59:58", "23:59:59", "00:00:00", "00:00:01", "00:00:02")):
                w.writerow([i, wall, 0 if i < 4 else 30])
        c = drive_clock.clock(self.p, said_wall="00:00:01")
        self.assertEqual(c["said_t"], 3.0)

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
    """drive status / stop report moving time from the first move and record it in <drive>_start.json."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cwd = os.getcwd()
        os.chdir(self.tmp.name)
        Path("logs").mkdir()
        self.log = "logs/2099-01-01_test_drive_1000.csv"
        self.sj = Path("logs/2099-01-01_test_drive_1000_start.json")
        idle_then_drive(Path(self.log))
        self.sj.write_text(json.dumps(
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
        return json.loads(self.sj.read_text())

    def status(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            drive.status(None)
        return buf.getvalue()

    def test_status_reports_moving_time_and_records_first_move(self):
        out = self.status()
        self.assertIn("Driving 9.0 min moving since the car first moved at 10:20:00", out)
        self.assertIn("logging ran 30.0 min", out)
        self.assertIn("Why it started: started by hand (manual, 2099-01-01 10:00:00)", out)
        rec = self.start_rec()
        self.assertEqual((rec["logging_started"], rec["first_moving_wall"], rec["first_moving_t_s"]),
                         ("2099-01-01 10:00:00", "10:20:00", 1200.0))
        self.assertEqual((rec["moving_s"], rec["logging_before_drive_s"]), (540.0, 1200.0))
        self.assertEqual(rec["reason"], "manual")   # why it started is kept

    def test_status_rewrites_start_json_only_when_it_changes(self):
        self.status()
        os.utime(self.sj, (1_000_000, 1_000_000))
        self.status()
        self.assertEqual(self.sj.stat().st_mtime, 1_000_000)   # same log, same values: not rewritten
        idle_then_drive(Path(self.log), drive_s=900, light=(999, 999))   # the drive went on
        self.status()
        self.assertNotEqual(self.sj.stat().st_mtime, 1_000_000)
        self.assertEqual(self.start_rec()["moving_s"], 900.0)

    def test_owner_time_from_start_json_is_used(self):
        rec = self.start_rec()
        rec["owner_said_driving_at"] = "2099-01-01 10:19:00"
        self.sj.write_text(json.dumps(rec), encoding="utf-8")
        self.status()
        rec = self.start_rec()
        self.assertEqual((rec["drive_clock_start"], rec["logging_before_drive_s"]), ("owner", 1140.0))
        self.assertEqual(rec["owner_said_driving_at"], "2099-01-01 10:19:00")

    def test_stop_summary_counts_moving_time(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            drive.stop(types.SimpleNamespace(no_notes=True, apply=False, model=None))
        self.assertIn("Driving 9.0 min moving since the car first moved at 10:20:00", buf.getvalue())
        self.assertEqual(self.start_rec()["first_moving_wall"], "10:20:00")

    def test_not_moving_yet(self):
        idle_then_drive(Path(self.log), idle_s=600, drive_s=0)
        self.assertIn("Drive clock not started: the car hasn't moved", self.status())
        self.assertIsNone(self.start_rec()["first_moving_wall"])


class Watcher(unittest.TestCase):
    def feed(self, path, seed=False):
        w = drive_watch.Watch(dict(drive_watch.DEFAULTS))
        with open(path, newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            if seed:
                w.seed(drive_clock.clock(path))
            for r in rows:
                w.add(r)
            w.summary(300)
            print(w.ended(180))
        return buf.getvalue()

    def test_summary_and_ended_report_moving_time(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "x_test_drive.csv"
            idle_then_drive(p)
            out = self.feed(p)
        self.assertEqual(out.count("MOVING "), 1)
        self.assertIn("MOVING 10:20:00 the car first moved", out)
        self.assertIn(" drive 9min moving, last 5min", out)
        self.assertIn("drive 9min moving from the first move at 10:20:00", out)

    def test_idle_after_parking_is_not_drive_time(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "x_test_drive.csv"
            idle_then_drive(p, idle_s=0, drive_s=180, park_s=780, light=(999, 999))
            out = self.feed(p)
        self.assertIn(" drive 3min moving,", out)

    def test_parked_idle_is_not_drive_time(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "x_test_drive.csv"
            idle_then_drive(p, idle_s=1200, drive_s=0)
            out = self.feed(p)
        self.assertNotIn("MOVING", out)
        self.assertIn("not moving yet", out)
        self.assertIn("never moved", out)

    def test_rearmed_watcher_keeps_the_drive_clock(self):
        """A watcher re-armed at the end of a log that already moved (the 30-min Monitor re-arm): no second MOVING,
        drive time carries on from the saved rows instead of restarting at 0."""
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "x_test_drive.csv"
            idle_then_drive(p, idle_s=60, drive_s=600, light=(999, 999))
            env = dict(os.environ, CAR_DIAG_VOICE="0", PYTHONPATH=str(TOOLS))
            proc = subprocess.Popen([sys.executable, str(TOOLS / "drive_watch.py"), str(p), "--every", "1",
                                     "--watch", "poll=0.05", "end=0.5", "stall=0.4"],
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env)
            import time
            time.sleep(0.5)
            with open(p, "a", newline="", encoding="utf-8") as f:   # two more moving rows after the re-arm
                csv.writer(f).writerows([["660.50", "10:11:00", 2000, 50], ["661.00", "10:11:01", 2000, ""]])
            out = proc.communicate(timeout=30)[0]
        self.assertTrue(out.startswith("WATCHING"), out)
        self.assertIn("from current end", out)
        self.assertNotIn("MOVING", out)
        self.assertIn(" drive 10min moving", out)
        self.assertIn("from the first move at 10:01:00", out)


if __name__ == "__main__":
    unittest.main()
