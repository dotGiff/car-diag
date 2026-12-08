"""#99: two clocks for a drive log. Logging can start long before the drive (key on, parked idle) and run on after
parking; drive time reported to the driver runs from the first moving row to the last (traffic stops count, parked
idle doesn't), with moving time beside it. Synthetic logs only; no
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
from unittest import mock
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
            lights = light if isinstance(light, list) else [light]
            kph = 50 if drive_s > 0 and 0 <= d < drive_s and not any(a <= d < b for a, b in lights) else 0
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
        self.assertEqual(c["moving_s"], 540.0)     # moving: 60 s stopped at the light don't count
        self.assertEqual(c["drive_s"], 600.0)      # drive time: first move to last, the light included
        d = drive_clock.describe(c)
        self.assertTrue(d.startswith("driving 10.0 min since the car first moved at 10:20:00 "
                                     "(9.0 min moving)"), d)
        self.assertIn("logging ran 30.0 min: 20.0 min before the drive", d)

    def test_idling_after_parking_is_not_drive_time(self):
        """3 min of driving, then 13 min parked with the logger running: 3 min, not 16."""
        idle_then_drive(self.p, idle_s=0, drive_s=180, park_s=780, light=(999, 999))
        c = drive_clock.clock(self.p)
        self.assertEqual((c["moving_s"], c["drive_s"], c["after_s"]), (180.0, 180.0, 780.0))
        self.assertEqual(c["last_move_wall"], "10:03:00")

    def test_forward_fill_between_slow_speed_reads(self):
        """Speed only every 4th row: a blank after a moving read is still moving (rows 1-3 after the first move)."""
        idle_then_drive(self.p, idle_s=10, drive_s=30, light=(99, 99), every=4)
        c = drive_clock.clock(self.p)
        self.assertEqual(c["move_t"], 10.0)
        self.assertEqual(c["moving_s"], 30.0)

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

    def test_owner_time_is_recorded_only(self):
        """The owner's "I'm driving" Enter is matched to the log's wall clock and kept, but the drive clock always
        starts at the first moving row: an Enter before (or after) the move changes no drive or moving time."""
        idle_then_drive(self.p)   # first move 10:20:00 = t 1200
        for said, said_t in (("10:19:00", 1140.0), ("10:00:10", 10.0), ("10:25:00", 1500.0)):
            c = drive_clock.clock(self.p, said_wall=said)
            self.assertEqual(c["said_t"], said_t)
            self.assertEqual((c["start"], c["start_t"], c["before_s"]), ("moving", 1200.0, 1200.0))
            self.assertEqual((c["drive_s"], c["moving_s"]), (600.0, 540.0))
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

    def test_logging_gap_while_moving_is_not_moving_time(self):
        """Moving rows with a 10-min hole between them (adapter dropped out): only intervals of 5 s or less count,
        and the hole, over 3 min, is left out of drive time too."""
        with open(self.p, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["t_s", "wall", "speed_kph"])
            for t in range(0, 61):                    # 60 s moving
                w.writerow([t, f"10:00:{t % 60:02d}" if t < 60 else "10:01:00", 50])
            for t in range(660, 721):                 # 600 s later, 60 s more moving
                w.writerow([t, f"10:{t // 60:02d}:{t % 60:02d}", 50])
        c = drive_clock.clock(self.p)
        self.assertEqual(c["moving_s"], 120.0)
        self.assertEqual((c["drive_s"], c["stops_parked_s"]), (120.0, 600.0))
        w = drive_watch.Watch(dict(drive_watch.DEFAULTS))
        with open(self.p, newline="", encoding="utf-8") as f, contextlib.redirect_stdout(io.StringIO()):
            for r in csv.DictReader(f):
                w.add(r)
        self.assertEqual((w.moving_s, w.drive_s()), (120.0, 120.0))

    def test_reposition_then_idle_then_drive(self):
        """15 s of creeping at 5 km/h (moving the car), 10 min of idle, then a 6-min drive: 6 min, not 16.3."""
        with open(self.p, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["t_s", "wall", "speed_kph"])
            for i in range(0, 2 * (15 + 600 + 360) + 1):
                t = i / 2
                kph = 5 if t < 15 else 0 if t < 615 else 50 if t < 975 else 0
                w.writerow([t, f"10:{int(t) // 60:02d}:{int(t) % 60:02d}", kph])
        c = drive_clock.clock(self.p)
        self.assertEqual((c["move_t"], c["drive_s"], c["moving_s"]), (615.0, 360.0, 360.0))
        w = drive_watch.Watch(dict(drive_watch.DEFAULTS), drive_cue=15)
        buf = io.StringIO()
        with open(self.p, newline="", encoding="utf-8") as f, contextlib.redirect_stdout(buf):
            for r in csv.DictReader(f):
                w.add(r)
        self.assertIn("MOVING 10:10:15 ", buf.getvalue())
        self.assertNotIn("CUE", buf.getvalue())
        self.assertEqual(w.drive_s(), 360.0)

    def test_one_row_speed_spike_is_not_a_drive(self):
        idle_then_drive(self.p, idle_s=1200, drive_s=0)
        rows = self.p.read_text().splitlines()
        rows[400] = rows[400].rsplit(",", 1)[0] + ",12"   # one stray speed read at t 199.5, then 0 again
        self.p.write_text("\n".join(rows) + "\n")
        c = drive_clock.clock(self.p)
        self.assertFalse(c["moved"])
        self.assertEqual(c["drive_s"], 0.0)
        self.assertIn("drive clock not started", drive_clock.describe(c))

    def test_4_min_stop_is_parked_2_min_light_counts(self):
        idle_then_drive(self.p, idle_s=0, drive_s=1200, light=[(200, 320), (600, 840)])   # 2-min light, 4-min stop
        c = drive_clock.clock(self.p)
        self.assertEqual((c["drive_s"], c["stops_parked_s"], c["moving_s"]), (960.0, 240.0, 840.0))
        self.assertIn("4.0 min parked mid-drive left out", drive_clock.describe(c))
        self.assertEqual(drive_clock.record(c)["stops_parked_s"], 240.0)
        w = drive_watch.Watch(dict(drive_watch.DEFAULTS))
        with open(self.p, newline="", encoding="utf-8") as f, contextlib.redirect_stdout(io.StringIO()):
            for r in csv.DictReader(f):
                w.add(r)
        self.assertEqual((w.drive_s(), w.trk.stops_parked_s), (960.0, 240.0))

    def test_upto_reads_only_rows_before_the_offset(self):
        idle_then_drive(self.p, idle_s=60, drive_s=600, light=(999, 999))
        size = self.p.stat().st_size
        with open(self.p, "a", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(["900.00", "10:15:00", 750, 0])
        c = drive_clock.clock(self.p, upto=size)
        self.assertEqual((c["last_t"], c["last_speed"]), (660.0, 0.0))
        self.assertEqual(drive_clock.clock(self.p)["last_t"], 900.0)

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

    def test_status_reports_drive_time_and_records_first_move(self):
        out = self.status()
        self.assertIn("Driving 10.0 min since the car first moved at 10:20:00 (9.0 min moving)", out)
        self.assertIn("logging ran 30.0 min", out)
        self.assertIn("Why it started: started by hand (manual, 2099-01-01 10:00:00)", out)
        rec = self.start_rec()
        self.assertEqual((rec["logging_started"], rec["first_moving_wall"], rec["first_moving_t_s"]),
                         ("2099-01-01 10:00:00", "10:20:00", 1200.0))
        self.assertEqual((rec["drive_s"], rec["moving_s"], rec["logging_before_drive_s"]), (600.0, 540.0, 1200.0))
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

    def test_owner_time_from_start_json_is_recorded_only(self):
        rec = self.start_rec()
        rec["owner_said_driving_at"] = "2099-01-01 10:19:00"
        self.sj.write_text(json.dumps(rec), encoding="utf-8")
        self.status()
        rec = self.start_rec()
        self.assertEqual((rec["owner_said_driving_t_s"], rec["first_moving_t_s"], rec["logging_before_drive_s"]),
                         (1140.0, 1200.0, 1200.0))
        self.assertNotIn("drive_clock_start", rec)
        self.assertEqual(rec["owner_said_driving_at"], "2099-01-01 10:19:00")

    def test_stop_summary_counts_drive_time(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            drive.stop(types.SimpleNamespace(no_notes=True, apply=False, model=None))
        self.assertIn("Driving 10.0 min since the car first moved at 10:20:00 (9.0 min moving)", buf.getvalue())
        self.assertEqual(self.start_rec()["first_moving_wall"], "10:20:00")

    def test_not_moving_yet(self):
        idle_then_drive(Path(self.log), idle_s=600, drive_s=0)
        self.assertIn("Drive clock not started: the car hasn't moved", self.status())
        self.assertIsNone(self.start_rec()["first_moving_wall"])


class Watcher(unittest.TestCase):
    def feed(self, path, seed=False, **kw):
        w = drive_watch.Watch(dict(drive_watch.DEFAULTS), **kw)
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

    def test_summary_and_ended_report_drive_time(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "x_test_drive.csv"
            idle_then_drive(p)
            out = self.feed(p)
        self.assertEqual(out.count("MOVING "), 1)
        self.assertIn("MOVING 10:20:00 the car first moved", out)
        self.assertIn(" drive 10min (9min moving), last 5min", out)
        self.assertIn("drive 10min (9min moving) from the first move at 10:20:00", out)

    def test_idle_after_parking_is_not_drive_time(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "x_test_drive.csv"
            idle_then_drive(p, idle_s=0, drive_s=180, park_s=780, light=(999, 999))
            out = self.feed(p)
        self.assertIn(" drive 3min (3min moving),", out)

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
        self.assertIn(" drive 10min (10min moving)", out)
        self.assertIn("from the first move at 10:01:00", out)

    def test_drive_cue_fires_once_at_15_min_of_drive_time_with_stops(self):
        """Two 2-min lights (4 min stopped, each under 3 min, so they count): one CUE, said once, at 15 min of drive
        time, not of moving time and not of logging time (10 min of parked idle first)."""
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "x_test_drive.csv"
            idle_then_drive(p, idle_s=600, drive_s=1200, light=[(300, 420), (540, 660)])
            spoken = []
            real = drive_watch.pu.say_cue
            with mock.patch("drive_watch.pu.say_cue", lambda m, **k: (spoken.append(m), real(m, **k))):
                out = self.feed(p, drive_cue=15, speak=True)
            quiet = self.feed(p, drive_cue=15)   # without --speak: the CUE line only, nothing spoken
        self.assertEqual(out.count("CUE "), 1, out)
        self.assertIn("CUE 10:25:00 15 minutes driven. Park when safe.", out)   # 10:10 first move + 15 min
        self.assertEqual(spoken, ["15 minutes driven. Park when safe."])
        self.assertEqual(quiet.count("CUE 10:25:00 15 minutes driven. Park when safe."), 1)

    def test_no_drive_cue_by_default(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "x_test_drive.csv"
            idle_then_drive(p, idle_s=0, drive_s=1200, light=(999, 999))
            self.assertNotIn("CUE ", self.feed(p))

    def test_seeded_watcher_past_the_cue_does_not_say_it_again(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "x_test_drive.csv"
            idle_then_drive(p, idle_s=0, drive_s=1000, light=(999, 999))
            w = drive_watch.Watch(dict(drive_watch.DEFAULTS), drive_cue=15)
            w.seed(drive_clock.clock(p))
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                w.add({"t_s": "1000.5", "wall": "10:16:41", "speed_kph": "50"})
        self.assertTrue(w.cue_said)
        self.assertNotIn("CUE", buf.getvalue())

    def test_seed_carries_last_row_so_the_first_new_interval_counts(self):
        """Re-armed mid-drive: the interval from the last saved row to the first new row is moving time, and the
        forward-filled speed carries over (a first new row with a blank speed is still moving)."""
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "x_test_drive.csv"
            idle_then_drive(p, idle_s=0, drive_s=1200, light=(999, 999), every=4)
            with open(p, "rb") as f:   # the tail starts mid-drive, after the row at t 600 (a moving read)
                upto = len(b"".join(f.readlines()[:1202]))
            c = drive_clock.clock(p, upto=upto)
            self.assertEqual((c["last_t"], c["last_speed"]), (600.0, 50.0))
            w = drive_watch.Watch(dict(drive_watch.DEFAULTS))
            w.seed(c)
            self.assertEqual((w.last_t, w.trk.last_speed), (c["last_t"], 50.0))
            with contextlib.redirect_stdout(io.StringIO()):
                w.add({"t_s": str(c["last_t"] + 0.5), "wall": "10:10:02", "speed_kph": ""})
        self.assertAlmostEqual(w.moving_s, c["moving_s"] + 0.5)
        self.assertEqual(w.last_move_t, c["last_t"] + 0.5)

    def run_watcher(self, p, extra, append_rows, wait=0.5):
        env = dict(os.environ, CAR_DIAG_VOICE="0", PYTHONPATH=str(TOOLS))
        proc = subprocess.Popen([sys.executable, str(TOOLS / "drive_watch.py"), str(p), "--every", "1",
                                 "--watch", "poll=0.05", "end=0.5", "stall=0.4"] + extra,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env)
        import time
        time.sleep(wait)
        with open(p, "a", newline="", encoding="utf-8") as f:
            csv.writer(f).writerows(append_rows)
        return proc.communicate(timeout=30)[0]

    def test_ready_cue_is_said_unless_no_ready_cue(self):
        rows = [["660.50", "10:11:00", 750, 0], ["661.00", "10:11:01", 750, ""]]
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "x_test_drive.csv"
            idle_then_drive(p, idle_s=660, drive_s=0)
            said = self.run_watcher(p, ["--speak"], rows)
            idle_then_drive(p, idle_s=660, drive_s=0)
            quiet = self.run_watcher(p, ["--speak", "--no-ready-cue"], rows)
        self.assertIn("Logging. Drive when ready.", said)
        self.assertNotIn("Drive when ready", quiet)
        self.assertIn("Data stopped", quiet)   # other spoken lines are unchanged


class DriveStartFlags(unittest.TestCase):
    """drive start passes --drive-cue / --no-ready-cue through to the watcher it spawns (car_checks uses both)."""

    def watch_argv(self, **flags):
        calls = []

        def fake_spawn(argv, out_path, stdin=False):
            calls.append(argv)
            if "--out" in argv:
                Path(argv[argv.index("--out") + 1]).write_text("t_s,wall\n" + "1,10:59:00\n" * 40)
            return 4242 + len(calls)
        with tempfile.TemporaryDirectory() as d:
            cwd = os.getcwd()
            os.chdir(d)
            try:
                Path("logs").mkdir()
                a = types.SimpleNamespace(mic=None, hours=0.01, no_watch=False, evap=False, enhanced=False, **flags)
                with mock.patch("drive.spawn", fake_spawn), mock.patch("drive.alive", return_value=True), \
                        mock.patch("drive.time.sleep"), mock.patch.dict(os.environ, {"OBD_PORT": "/dev/null-test"}), \
                        contextlib.redirect_stdout(io.StringIO()):
                    with contextlib.suppress(SystemExit):
                        drive.start(a)
            finally:
                os.chdir(cwd)
        return next(c for c in calls if any(str(x).endswith("drive_watch.py") for x in c))

    def test_flags_reach_the_watcher(self):
        argv = self.watch_argv(drive_cue=15.0, no_ready_cue=True)
        self.assertEqual(argv[argv.index("--drive-cue") + 1], "15.0")
        self.assertIn("--no-ready-cue", argv)

    def test_plain_drive_start_keeps_the_ready_cue(self):
        argv = self.watch_argv()
        self.assertNotIn("--drive-cue", argv)
        self.assertNotIn("--no-ready-cue", argv)


if __name__ == "__main__":
    unittest.main()
