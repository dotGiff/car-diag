"""auto_drive: the key-on watcher that starts and stops `drive` by itself (#85).

Every test drives the watcher with a fake car + fake adapter (scripted voltage, key state and RPM over time)
and a fake `drive`. No serial port is opened, no service is installed, systemctl is never run.
Run: CAR_DIAG_VOICE=0 python -m unittest discover -s tests
"""
import contextlib
import io
import json
import math
import os
import random
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

os.environ["CAR_DIAG_VOICE"] = "0"
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import auto_drive as ad  # noqa: E402
import drive  # noqa: E402
import obd_log  # noqa: E402
import obd_tool  # noqa: E402
import serial  # noqa: E402


# ------------------------------------------------------------------------------------------- fakes
class Clock:
    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def wall(self):
        return datetime(2026, 12, 2, 7, 30, 0) + timedelta(seconds=self.t)

    def sleep(self, s):
        self.t += s


class Car:
    """Segments of (until_s, volts, key_on, rpm). After the last segment the last one holds."""

    def __init__(self, clock, segments):
        self.clock, self.segments = clock, segments

    def at(self, t=None):
        t = self.clock.t if t is None else t
        for seg in self.segments:
            if t < seg[0]:
                return seg
        return self.segments[-1]

    @property
    def volts(self):
        return self.at()[1]

    @property
    def key_on(self):
        return self.at()[2]

    @property
    def rpm(self):
        return self.at()[3]


NOPACE = {"charger_check_s": 0}  # tests of the charger budget itself, without the paced checks (ReviewRound5)


class FakeAdapter:
    """The OBDLink EX: ATRV always answers (it's powered from the OBD port); 0100 only with the key on."""

    def __init__(self, car, log):
        self.car, self.log, self.open = car, log, True

    def cmd(self, c, wait=5.0):
        assert self.open, "command on a closed adapter"
        self.log.append((self.car.clock.t, c, self.car.key_on))
        if c == "ATRV":
            return [f"{self.car.volts:.1f}V"]
        if c in ("ATI", "STI"):
            return ["ELM327 v1.4b"]
        if c == "0100":
            return ["7E8 06 41 00 BE 3E B8 13"] if self.car.key_on else ["NO DATA"]
        raise AssertionError(f"unexpected command {c}")

    def close(self):
        self.open = False


class Rig:
    """Watcher + fake car + fake adapter + fake drive, stepped tick by tick on a fake clock."""

    def __init__(self, segments, settings=None, busy=lambda: False, drive_running=False):
        self.clock = Clock()
        self.car = Car(self.clock, segments)
        self.sent, self.adapters, self.events, self.lines = [], [], [], []
        self.running = drive_running
        self.manual = drive_running
        self.rows = 0
        self.busy = busy
        self.w = ad.Watcher(ad.load_settings(settings or {}), open_adapter=self.open_adapter, drive=self,
                            now=self.clock.now, wall=self.clock.wall, sleep=self.clock.sleep, log=self.lines.append,
                            port_busy=lambda: self.busy())

    # adapter side
    def open_adapter(self):
        assert not self.running, "watcher opened the port while a drive holds it"
        a = FakeAdapter(self.car, self.sent)
        self.adapters.append(a)
        return a

    # drive side (the interface the watcher uses)
    def start(self, reason, at, note=""):
        assert all(not a.open for a in self.adapters), "drive start while the watcher still holds the port"
        self.events.append(("start", self.clock.t, reason, at, note))
        self.running, self.manual = True, False
        return True

    def stop(self, why=""):
        self.events.append(("stop", self.clock.t, why))
        self.running = False
        return True

    def is_running(self):
        return self.running

    def started_by_watcher(self):
        return self.running and not self.manual

    def latest_row(self):
        if not self.running:
            return None
        self.rows += 1  # the logger writes a row every ~0.5 s; a new one per tick is enough here
        rpm = self.car.rpm if self.car.key_on else ""
        return {"t_s": str(self.rows), "rpm": "" if rpm == "" else str(rpm),
                "module_V": f"{self.car.volts:.2f}" if self.car.key_on else ""}

    def run_until(self, t_end):
        while self.clock.t < t_end:
            self.clock.sleep(self.w.tick())

    def starts(self):
        return [e for e in self.events if e[0] == "start"]

    def stops(self):
        return [e for e in self.events if e[0] == "stop"]

    def obd_requests_with_key_off(self):
        return [(t, c) for t, c, key in self.sent if not c.startswith(("AT", "ST")) and not key]


OFF, ON, CRANK, RUN = (12.6, False, 0), (12.3, True, 0), (10.4, True, 220), (14.2, True, 760)


def seg(until, state):
    return (until, *state)


# ------------------------------------------------------------------------------------------- sequences
class Sequences(unittest.TestCase):
    def test_key_on_then_crank_starts_at_key_on_before_the_crank(self):
        r = Rig([seg(60, OFF), seg(75, ON), seg(77, CRANK), seg(300, RUN), seg(10**6, OFF)])
        r.run_until(500)
        (start,) = r.starts()
        _, t, reason, at, _note = start
        self.assertEqual(reason, "key_on")
        self.assertTrue(60 <= t < 75, f"started at {t}, crank at 75")
        self.assertEqual(at, datetime(2026, 12, 2, 7, 30, 0) + timedelta(seconds=t))  # wall time of the trigger
        (stop,) = r.stops()
        self.assertTrue(300 + 55 <= stop[1] <= 300 + 75, stop)
        self.assertEqual(r.obd_requests_with_key_off(), [])
        self.assertEqual(r.w.state, "parked")

    def test_engine_already_running_at_boot_starts_and_is_flagged(self):
        r = Rig([seg(200, RUN), seg(10**6, OFF)])
        r.run_until(100)
        (start,) = r.starts()
        self.assertEqual(start[2], "booted_running")
        self.assertIn("Pi booted after engine start", start[4])
        self.assertTrue(any("Pi booted after engine start" in l for l in r.lines))
        self.assertLess(start[1], 10)
        self.assertEqual([c for _, c, _ in r.sent].count("0100"), 1)  # one 0100 confirms it's the engine

    def test_short_key_on_with_no_start_stops_after_the_timeout(self):
        r = Rig([seg(30, OFF), seg(400, ON), seg(10**6, OFF)], settings={"stop_after_s": 60})
        r.run_until(400)
        (start,) = r.starts()
        self.assertEqual(start[2], "key_on")
        (stop,) = r.stops()
        self.assertTrue(start[1] + 60 <= stop[1] <= start[1] + 70, (start, stop))
        self.assertIn("engine off", stop[2])
        self.assertEqual(r.obd_requests_with_key_off(), [])

    def test_switch_off_stops_and_does_not_restart(self):
        r = Rig([seg(10, OFF), seg(14, ON), seg(16, CRANK), seg(120, RUN), seg(10**6, OFF)])
        r.run_until(600)
        self.assertEqual(len(r.starts()), 1)
        (stop,) = r.stops()
        self.assertTrue(120 + 55 <= stop[1] <= 120 + 75, stop)
        self.assertIn("no answer", stop[2])
        after = [c for t, c, _ in r.sent if t > stop[1]]
        self.assertTrue(after and set(after) <= {"ATRV", "ATI"}, set(after))  # parked again: volts only
        self.assertEqual(r.obd_requests_with_key_off(), [])

    def test_engine_off_key_still_on_stops_after_60s(self):
        r = Rig([seg(10, OFF), seg(14, ON), seg(16, CRANK), seg(120, RUN), seg(10**6, ON)],
                settings={"stop_after_s": 60})
        r.run_until(400)
        (stop,) = r.stops()
        self.assertTrue(120 + 55 <= stop[1] <= 120 + 75, stop)
        self.assertIn("engine off", stop[2])
        self.assertEqual(len(r.starts()), 1)  # key still on, volts steady: no new trigger

    def test_missed_key_on_falls_back_to_charging_voltage(self):
        # no voltage dip at key on (strong battery): only the alternator gives it away
        r = Rig([seg(30, OFF), seg(40, (12.6, True, 0)), seg(42, (12.6, True, 200)), seg(300, RUN)])
        r.run_until(100)
        (start,) = r.starts()
        self.assertEqual(start[2], "engine_running")
        self.assertTrue(42 <= start[1] < 50)
        self.assertIn("after the engine was already running", start[4])
        self.assertEqual(r.obd_requests_with_key_off(), [])


# ------------------------------------------------------------------------------------------- port & key-off
class PortAndRequests(unittest.TestCase):
    def test_key_off_for_an_hour_sends_only_adapter_commands(self):
        r = Rig([seg(10**6, OFF)])
        r.run_until(3600)
        sent = {c for _, c, _ in r.sent}
        self.assertIn("ATRV", sent)
        self.assertTrue(sent <= {"ATI", "STI", "ATRV"}, sent)
        self.assertEqual(r.events, [])

    def test_resting_battery_drift_and_jitter_never_probe_the_car(self):
        volts = [12.6, 12.5, 12.6, 12.6, 12.5, 12.5, 12.4, 12.5, 12.4, 12.4]  # 0.1 V jitter + slow decay
        r = Rig([seg(30 * (i + 1), (v, False, 0)) for i, v in enumerate(volts)])
        r.run_until(300)
        self.assertNotIn("0100", [c for _, c, _ in r.sent])

    def test_port_released_after_every_poll(self):
        r = Rig([seg(10**6, OFF)])
        r.run_until(60)
        self.assertTrue(r.adapters and all(not a.open for a in r.adapters))

    def test_never_opens_the_port_while_another_program_holds_it(self):
        busy = {"on": True}
        r = Rig([seg(10**6, OFF)], busy=lambda: busy["on"])
        r.run_until(60)
        self.assertEqual(r.adapters, [])
        busy["on"] = False
        r.run_until(120)
        self.assertTrue(r.adapters)

    def test_manual_drive_is_left_alone_and_not_restarted_while_engine_runs(self):
        r = Rig([seg(10**6, RUN)], drive_running=True)
        r.run_until(120)
        self.assertEqual(r.adapters, [])  # never touched the port
        self.assertEqual(r.events, [])  # never stopped someone else's drive
        r.running = False  # owner ran `drive stop` with the engine still running
        r.run_until(300)
        self.assertEqual(r.starts(), [])  # disarmed until the engine has been off

    def test_guard_refuses_anything_but_the_allow_list(self):
        g = ad.Guarded(FakeAdapter(Car(Clock(), [seg(1, ON)]), []))
        self.assertEqual(g.volts(), 12.3)
        for bad in ("04", "0101", "ATMA", "ATSH7E0", "22F190", "0100\r04", "STVR\r04"):
            with self.assertRaises(ad.Refused):
                g.cmd(bad)
        with self.assertRaises(ad.Refused):
            g.cmd("0100")  # 0100 only through key_on(), which needs a reason
        self.assertTrue(g.key_on())

    def test_probe_every_is_opt_in(self):
        r = Rig([seg(10**6, OFF)])
        r.run_until(600)
        self.assertNotIn("0100", [c for _, c, _ in r.sent])
        r2 = Rig([seg(100, OFF), seg(10**6, (12.6, True, 0))], settings={"probe_every_s": 60})  # no dip
        r2.run_until(200)
        self.assertEqual(r2.starts()[0][2], "car_on")  # key on or running: a periodic 0100 can't tell

    def test_a_periodic_probe_cut_off_by_an_adapter_error_is_retried(self):  # sim seed 376
        r = Rig([seg(100, OFF), seg(10**6, (12.9, True, 760))], settings={"probe_every_s": 300})
        r.run_until(50)  # the first periodic probe (key off) is done
        fail = {"n": 1}
        orig = FakeAdapter.cmd

        def cmd(a, c, wait=5.0):
            if c == "0100" and fail["n"]:
                fail["n"] -= 1
                raise OSError(5, "Input/output error (test)")
            return orig(a, c, wait)
        FakeAdapter.cmd = cmd
        try:
            r.run_until(400)
        finally:
            FakeAdapter.cmd = orig
        self.assertEqual(fail["n"], 0)
        self.assertTrue(r.starts() and r.starts()[0][1] <= 320, r.starts())  # not one probe_every_s later


# ------------------------------------------------------------------------------------------- settings
class Settings(unittest.TestCase):
    def test_defaults_match_the_issue(self):
        s = ad.load_settings({})
        self.assertEqual((s["start_v"], s["stop_v"], s["stop_after_s"], s["no_answer_s"], s["poll_s"]),
                         (13.2, 12.8, 60, 60, 5))  # stop_after_s: 60 as in #85; start-stop owners raise it

    def test_overrides_and_bad_values(self):
        s = ad.load_settings({"start_v": "13.4", "stop_after_s": 90})
        self.assertEqual((s["start_v"], s["stop_after_s"]), (13.4, 90))
        with self.assertRaises(ValueError):
            ad.load_settings({"stop_v": 14.0})  # stop_v must be under start_v
        with self.assertRaises(ValueError):
            ad.load_settings({"nonsense": 1})

    def test_settings_command_saves_under_auto_drive(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / ".car-diag.json"
            cfg.write_text(json.dumps({"voice": False}))
            with mock.patch.object(ad.pu, "CONFIG", cfg), contextlib.redirect_stdout(io.StringIO()):
                ad.main(["settings", "start_v=13.3", "drive_args=--mic plughw:2,0"])
            saved = json.loads(cfg.read_text())
            self.assertFalse(saved["voice"])
            self.assertEqual(saved["auto_drive"], {"start_v": 13.3, "drive_args": ["--mic", "plughw:2,0"]})


# ------------------------------------------------------------------------------------------- drive marks
class DriveMarks(unittest.TestCase):
    def setUp(self):
        self._old = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)
        Path("logs").mkdir()

    def tearDown(self):
        os.chdir(self._old)
        self._tmp.cleanup()

    def _start(self, **kw):
        def fake_spawn(argv, out_path, stdin=False):
            if "--out" in argv:
                Path(argv[argv.index("--out") + 1]).write_text("t_s,wall,rpm\n" + "1,07:31:00,0\n" * 40)
            return 4242

        a = types.SimpleNamespace(mic=None, hours=0.01, no_watch=True, evap=False,
                                  trigger=None, trigger_at=None, trigger_note=None)
        a.__dict__.update(kw)
        with mock.patch("drive.spawn", fake_spawn), mock.patch("drive.alive", return_value=True), \
                mock.patch("drive.time.sleep"), mock.patch.dict(os.environ, {"OBD_PORT": "/dev/null-test"}), \
                contextlib.redirect_stdout(io.StringIO()):
            try:
                drive.start(a)
            except SystemExit:
                pass
        return json.loads(drive.STATE.read_text())

    def test_drive_log_records_why_and_when_it_started(self):
        st = self._start(trigger="key_on", trigger_at="2026-12-02 07:31:05", trigger_note="started at key on")
        self.assertEqual(st["trigger"], {"reason": "key_on", "at": "2026-12-02 07:31:05",
                                         "note": "started at key on"})
        side = json.loads(Path(st["log"][:-4] + "_start.json").read_text())
        self.assertEqual(side["reason"], "key_on")
        self.assertEqual(side["at"], "2026-12-02 07:31:05")
        self.assertEqual(side["log"], st["log"])
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch("drive.ours", return_value=True):
            drive.status(None)
        self.assertIn("started at key on", out.getvalue())

    def test_manual_start_is_marked_manual(self):
        st = self._start()
        self.assertEqual(st["trigger"]["reason"], "manual")
        self.assertTrue(Path(st["log"][:-4] + "_start.json").exists())

    def test_free_stem_counts_the_start_mark(self):
        now = datetime(2026, 12, 2, 7, 31)
        Path("logs/2026-12-02_test_drive_0731_start.json").write_text("{}")
        self.assertEqual(drive.free_stem(now).name, "2026-12-02_test_drive_0731_2")

    def test_real_drive_control_passes_the_trigger_to_drive_start(self):
        calls = []
        with mock.patch.object(ad.subprocess, "call", lambda argv, **kw: calls.append(argv) or 0):
            dc = ad.DriveControl(Path.cwd(), ["--mic", "plughw:2,0"])
            self.assertTrue(dc.start("key_on", datetime(2026, 12, 2, 7, 31, 5), "started at key on"))
            dc.stop("engine off")
        start, stop = calls
        self.assertEqual(start[-10:], ["drive", "start", "--mic", "plughw:2,0", "--trigger", "key_on",
                                       "--trigger-at", "2026-12-02 07:31:05", "--trigger-note",
                                       "started at key on"][-10:])
        self.assertIn("stop", stop)
        self.assertNotIn("--apply", stop)


# ------------------------------------------------------------------------------------------- review round 1
def probes_with_key_off(r):
    return [t for t, c in r.obd_requests_with_key_off() if c == "0100"]


class ReviewFindings(unittest.TestCase):
    # 1. battery maintainer on a parked car: 13.6 V with the key off
    def test_battery_charger_never_starts_a_drive_and_probes_rarely(self):
        segs, t = [], 0
        while t < 6 * 3600:
            segs += [(t + 1200, 13.6, False, 0), (t + 1800, 12.7, False, 0)]
            t += 1800
        r = Rig(segs)
        r.run_until(6 * 3600)
        self.assertEqual(r.events, [])
        self.assertLessEqual(len(probes_with_key_off(r)), 6 * 4)
        self.assertTrue(any("battery charger" in l for l in r.lines))

    def test_charger_at_boot_is_not_booted_running(self):
        r = Rig([seg(10**6, (13.6, False, 0))])
        r.run_until(600)
        self.assertEqual(r.events, [])
        self.assertEqual(len(probes_with_key_off(r)), 1)  # then no voltage start at that level

    # 2. the logger stalls while the engine keeps running
    def test_stalled_log_with_engine_running_restarts_a_limited_number_of_times(self):
        class Hang(Rig):
            def latest_row(self):
                if self.clock.t > 200 and self.running:
                    return {"t_s": "frozen", "rpm": "760", "module_V": "14.2"}
                return super().latest_row()

        r = Hang([seg(60, OFF), seg(75, ON), seg(3000, RUN), seg(10**6, OFF)])
        r.run_until(3000)
        starts = r.starts()
        self.assertEqual(len(starts), 1 + r.w.s["max_restarts"])
        self.assertIn("stopped updating", starts[1][4])
        self.assertFalse(r.w.armed)  # gave up until the engine is off
        r.run_until(3300)  # engine off: armed again
        self.assertTrue(r.w.armed)

    def test_an_adapter_error_on_the_stall_check_still_restarts_as_a_stall(self):
        class HangErr(Rig):
            failed = False

            def latest_row(self):
                if 200 < self.clock.t < 600 and self.running:
                    return {"t_s": "frozen", "rpm": "760", "module_V": "14.2"}
                return super().latest_row()

            def open_adapter(self):
                a = super().open_adapter()
                rig, cmd = self, a.cmd

                def flaky(c, wait=5.0):
                    if c == "0100" and not rig.failed and rig.clock.t > 200:
                        rig.failed = True
                        raise OSError(5, "Input/output error")
                    return cmd(c, wait)
                a.cmd = flaky
                return a

        r = HangErr([seg(60, OFF), seg(75, ON), seg(1000, RUN), seg(10**6, OFF)])
        r.run_until(400)
        self.assertTrue(r.failed)
        self.assertGreaterEqual(len(r.starts()), 2, r.lines[-6:])
        self.assertIn("stopped updating", r.starts()[1][4])  # not "engine running": the stall check was kept

    def test_one_stall_then_the_log_recovers(self):
        class Once(Rig):
            def latest_row(self):
                if 200 < self.clock.t < 300 and self.running:
                    return {"t_s": "frozen", "rpm": "760", "module_V": "14.2"}
                return super().latest_row()

        r = Once([seg(60, OFF), seg(75, ON), seg(1000, RUN), seg(10**6, OFF)])
        r.run_until(1200)
        self.assertEqual([e[2] for e in r.starts()], ["key_on", "engine_running"])
        self.assertEqual(len(r.stops()), 2)
        self.assertEqual(r.w.restarts, 0)  # engine off seen: counter reset

    # 5. adapter errors mid-poll, and memory across a service restart
    def test_adapter_io_error_mid_poll_is_survived_and_the_port_closed(self):
        class Gone(FakeAdapter):
            def cmd(self, c, wait=5.0):
                raise OSError(5, "Input/output error")

        class R(Rig):
            def open_adapter(self):
                a = Gone(self.car, self.sent)
                self.adapters.append(a)
                return a

        r = R([seg(10**6, OFF)])
        r.run_until(30)
        self.assertTrue(r.adapters and all(not a.open for a in r.adapters))
        self.assertTrue(any("mid-poll" in l for l in r.lines))

    def test_serial_exception_on_open_and_mid_probe_are_survived(self):
        class Flaky(FakeAdapter):
            def cmd(self, c, wait=5.0):
                if c == "0100":
                    raise serial.SerialException("device reports readiness to read but returned no data")
                return super().cmd(c, wait)

        class R(Rig):
            n = 0

            def open_adapter(self):
                R.n += 1
                if R.n == 1:
                    raise serial.SerialException("Could not exclusively lock port")
                a = Flaky(self.car, self.sent)
                self.adapters.append(a)
                return a

        r = R([seg(30, OFF), seg(10**6, ON)])
        r.run_until(120)
        self.assertEqual(r.events, [])
        self.assertTrue(all(not a.open for a in r.adapters))

    def test_restart_after_a_hand_stop_with_engine_running_starts_nothing(self):
        r = Rig([seg(10**6, RUN)], drive_running=True)
        r.run_until(30)
        r.running = False  # owner: `drive stop`, engine still running
        r.run_until(60)
        saved = r.w.status()
        self.assertFalse(saved["armed"])
        r2 = Rig([seg(10**6, RUN)])  # service restart, same boot
        r2.clock.t = r.clock.t
        r2.w = ad.Watcher(r2.w.s, open_adapter=r2.open_adapter, drive=r2, now=r2.clock.now, wall=r2.clock.wall,
                          sleep=r2.clock.sleep, log=r2.lines.append, saved=saved)
        r2.run_until(600)
        self.assertEqual(r2.events, [])

    def test_restart_with_engine_running_is_not_relabelled_booted(self):
        r = Rig([seg(10**6, OFF)])
        r.run_until(30)
        saved = r.w.status()
        r2 = Rig([seg(10**6, RUN)])
        r2.w = ad.Watcher(r2.w.s, open_adapter=r2.open_adapter, drive=r2, now=r2.clock.now, wall=r2.clock.wall,
                          sleep=r2.clock.sleep, log=r2.lines.append, saved=saved)
        r2.run_until(20)
        self.assertEqual([e[2] for e in r2.starts()], ["engine_running"])

    def test_saved_backoffs_and_probe_count_survive_a_restart(self):
        r = Rig([seg(10**6, (13.6, False, 0))], settings=NOPACE)  # charger: backs off
        r.run_until(60)
        saved = json.loads(json.dumps(r.w.status()))  # as written to logs/.auto_drive.json
        r2 = Rig([seg(10**6, (13.6, False, 0))], settings=NOPACE)
        r2.clock.t = r.clock.t
        r2.w = ad.Watcher(r2.w.s, open_adapter=r2.open_adapter, drive=r2, now=r2.clock.now, wall=r2.clock.wall,
                          sleep=r2.clock.sleep, log=r2.lines.append, saved=saved)
        r2.run_until(1800)
        self.assertEqual(probes_with_key_off(r2), [])

    def test_saved_state_from_another_boot_is_ignored(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(ad, "STATE", Path(d) / ".auto_drive.json"):
            ad.STATE.write_text(json.dumps({"armed": False, "boot_id": "old", "missed": [["t", "why"]]}))
            # only the misses and the hour's 0100s by age (none saved here)
            self.assertEqual(ad.saved_state("new"), {"reboot": True, "missed": [["t", "why"]], "ages": None})
            self.assertEqual(ad.saved_state("old")["armed"], False)
            ad.STATE.write_text("[1]")
            self.assertIsNone(ad.saved_state("old"))

    # 6. key-off voltage dips
    def test_dome_light_dips_send_at_most_4_probes_an_hour(self):
        segs, t = [], 0
        while t < 7200:
            segs += [(t + 540, 12.6, False, 0), (t + 600, 12.3, False, 0)]
            t += 600
        r = Rig(segs)
        r.run_until(7200)
        probes = probes_with_key_off(r)
        self.assertLessEqual(max_per_hour(probes), 4)  # capped; lifts an hour later (review round 3)
        self.assertEqual(r.events, [])

    def test_a_one_poll_dip_never_probes(self):
        segs, t = [], 0
        while t < 3600:
            segs += [(t + 295, 12.6, False, 0), (t + 300, 12.2, False, 0)]  # 5 s dip every 5 min
            t += 300
        r = Rig(segs)
        r.run_until(3600)
        self.assertEqual(probes_with_key_off(r), [])

    def test_cap_lifts_when_the_engine_runs(self):
        segs, t = [], 0
        while t < 3600:
            segs += [(t + 540, 12.6, False, 0), (t + 600, 12.3, False, 0)]
            t += 600
        # key on and crank both fall between polls (3706-3709): only the alternator gives the drive away
        segs += [(3706, 12.6, False, 0), (3708, 12.3, True, 0), (3709, CRANK[0], True, 220), (4000, *RUN),
                 (10**6, *OFF)]
        r = Rig(segs)
        r.run_until(3600)
        self.assertTrue(r.w.capped)
        r.run_until(4200)
        self.assertEqual([e[2] for e in r.starts()], ["engine_running"])
        self.assertFalse(r.w.capped)


class HandStop(Rig):
    """The owner runs `drive stop` at `at` seconds while the engine still runs."""

    def __init__(self, segments, at, **kw):
        super().__init__(segments, **kw)
        self.hand_at, self.hand_done = at, False

    def is_running(self):
        if self.running and self.clock.t >= self.hand_at and not self.hand_done:
            self.hand_done, self.running = True, False
        return self.running


class ReviewRound2(unittest.TestCase):
    """Round-2 review: key off vs stalled log, re-arming without losing the key-on dip, bad saved state."""

    def test_several_drives_with_resting_voltage_above_stop_v(self):
        # AGM battery resting 13.0 V; key on drops 0.15 V (stays >= 12.8 V); each key off is a no-answer stop
        rest, on = (13.0, False, 0), (12.85, True, 0)
        segs, t = [], 0
        for _ in range(6):
            segs += [seg(t + 600, rest), seg(t + 611, on), seg(t + 613, CRANK), seg(t + 1200, RUN)]
            t += 1200
        segs.append(seg(10**7, rest))
        r = Rig(segs)
        r.run_until(t + 900)
        starts = r.starts()
        self.assertEqual(len(starts), 6)
        for i, e in enumerate(starts):
            self.assertLessEqual(e[1], i * 1200 + 613, e)  # at key on, before the crank
            self.assertEqual(e[2], "key_on")
        self.assertTrue(r.w.armed)
        self.assertEqual((r.w.restarts, r.w.stalled), (0, False))
        self.assertFalse([x for x in r.lines if "times in a row" in x])

    def test_a_missed_key_on_is_not_labelled_restarted(self):
        rest = (12.9, False, 0)
        segs = [seg(60, rest), seg(75, (12.5, True, 0)), seg(77, CRANK), seg(600, RUN),
                seg(1200, rest), seg(1210, (12.9, True, 0)), seg(1212, (12.9, True, 200)), seg(1800, RUN),
                seg(10**7, rest)]
        r = Rig(segs)
        r.run_until(2000)
        self.assertEqual([e[2] for e in r.starts()], ["key_on", "engine_running"])
        self.assertNotIn("stopped updating", r.starts()[1][4])
        self.assertIn("key on was missed", r.starts()[1][4])

    def test_hand_stop_then_key_on_with_rest_above_stop_v_starts_at_key_on(self):
        segs = [seg(60, (12.9, False, 0)), seg(75, (12.5, True, 0)), seg(77, CRANK), seg(600, RUN),
                seg(1900, (12.9, False, 0)), seg(1915, (12.6, True, 0)), seg(1917, CRANK),
                seg(2500, RUN), seg(10**7, (12.9, False, 0))]
        r = HandStop(segs, at=300)
        r.run_until(2600)
        self.assertEqual(len(r.starts()), 2)
        self.assertTrue(1900 <= r.starts()[1][1] <= 1915, r.starts())
        self.assertEqual(r.starts()[1][2], "key_on")

    def test_hand_stop_then_surface_charge_at_start_v_still_catches_the_next_run(self):
        # sim seed 408: after a hand stop the battery reads 13.2 V (surface charge) until the next key on,
        # and that key on is too short to land on a poll: the next reading is the alternator.
        segs = [seg(60, (12.9, False, 0)), seg(75, (12.5, True, 0)), seg(77, CRANK), seg(600, RUN),
                seg(1501, (13.2, False, 0)), seg(1502, (13.0, True, 0)), seg(1504, CRANK), seg(2500, RUN),
                seg(10**7, (12.9, False, 0))]
        r = HandStop(segs, at=300)
        r.run_until(2600)
        self.assertEqual(len(r.starts()), 2, r.lines)
        self.assertTrue(1501 <= r.starts()[1][1] <= 1534, r.starts())
        # one 0100 asks whether the 1 V fall at key off is really key off (PCM silent); the 13.2 V rest costs no more
        self.assertEqual(probes_with_key_off(r), [600.0])

    def test_charger_unplugged_then_key_on_starts_by_the_crank(self):
        for charge_min, rest_v, key_on_v in ((30, 13.1, 12.7), (180, 13.1, 12.7), (30, 13.1, 12.9),
                                             (180, 12.6, 12.3)):
            c = charge_min * 60
            segs = [seg(60, (12.6, False, 0)), seg(c, (13.6, False, 0)), seg(c + 300, (rest_v, False, 0)),
                    seg(c + 315, (key_on_v, True, 0)), seg(c + 317, CRANK), seg(c + 2100, RUN),
                    seg(10**7, (12.6, False, 0))]
            r = Rig(segs, settings=NOPACE)  # (paced checks under the charger: ReviewRound5)
            r.run_until(c + 2400)
            with self.subTest(charge_min=charge_min, rest_v=rest_v, key_on_v=key_on_v):
                self.assertEqual(len(r.starts()), 1, r.lines)
                self.assertTrue(c + 300 <= r.starts()[0][1] <= c + 317 + 10, r.starts())
                self.assertLessEqual(sum(1 for _t, cmd, key in r.sent if cmd == "0100" and not key), 1)

    def test_a_state_file_with_wrong_types_never_crashes(self):
        cases = {"list": [1, 2], "null restarts": {"restarts": None}, "str probe": {"probes": ["abc"]},
                 "str retry": {"retry_at": "soon"}, "nan": {"retry_at": float("nan")},
                 "huge": {"retry_at": 1e308, "quiet_until": 1e308, "next_probe": 1e308, "charger_until": 1e308},
                 "inf below": {"below": float("inf")}, "dict blocked": {"blocked_v": {"v": 1}},
                 "armed str": {"armed": "false"}, "str times": {"probes": "abc", "confirms": 5}}
        for name, body in cases.items():
            with self.subTest(name):
                saved = json.loads(json.dumps(body))  # NaN/inf survive json the way Python writes them
                r = Rig([seg(600, OFF), seg(611, ON), seg(613, CRANK), seg(10**6, RUN)])
                r.w = ad.Watcher(r.w.s, open_adapter=r.open_adapter, drive=r, now=r.clock.now, wall=r.clock.wall,
                                 sleep=r.clock.sleep, log=r.lines.append, saved=saved)
                self.assertIsInstance(r.w.armed, bool)
                if name == "armed str":
                    self.assertFalse(r.w.armed)  # "false" is not True; only a real bool is believed
                for k in ad.Watcher.DEADLINES:  # clamped: never further off than its setting
                    self.assertLessEqual(getattr(r.w, k), r.clock.t + r.w.s[ad.Watcher.DEADLINES[k]])
                r.run_until(700)
                self.assertEqual(len(r.starts()), 1, (name, r.lines))  # and it still catches the drive

    def test_a_corrupt_state_file_is_ignored(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(ad, "STATE", Path(d) / "s.json"):
            for body in ('{"state": "parked", "armed": fal', "[1,2]", "null", '"x"'):
                ad.STATE.write_text(body)
                st = ad.saved_state("B")
                self.assertTrue(st is None or isinstance(st, dict), body)


class VoltsCar(Car):
    """Key off all day; the voltage is any function of time (chargers, maintainers, dome lights)."""

    def __init__(self, clock, f):
        self.clock, self.f = clock, f

    def at(self, t=None):
        t = self.clock.t if t is None else t
        return (None, self.f(t), False, 0)


def max_per_hour(times):
    """Most events in any sliding 3600 s window."""
    times = sorted(times)
    return max((sum(1 for u in times if t <= u < t + 3600) for t in times), default=0)


class ReviewRound3(unittest.TestCase):
    """Round-3 review: the PCM confirms engine state; voltage only decides when it's worth asking."""

    PRE = [seg(60, OFF), seg(75, ON), seg(77, CRANK)]

    def hand(self, segs, until=1500, at=200, **kw):
        r = HandStop(segs, at=at, **kw)
        r.run_until(until)
        return r

    def assert_hand_stop_holds(self, r, until=1400):
        self.assertEqual(len(r.starts()), 1, r.lines)  # the owner's stop isn't undone while the engine runs
        # the PCM answers while the engine runs: about one check per offcheck_every_s, not one per poll
        answered = [t for t, c, on in r.sent if c == "0100" and on and r.hand_at <= t < until]
        self.assertLessEqual(len(answered), 2 + (until - r.hand_at) // r.w.s["offcheck_every_s"], answered)

    def test_hand_stop_holds_through_a_smart_alternator_at_12_9_v(self):  # handstop.py A
        r = self.hand(self.PRE + [seg(400, RUN), seg(700, (12.9, True, 760)), seg(1400, RUN), seg(10**7, OFF)])
        self.assert_hand_stop_holds(r)
        self.assertTrue(r.w.armed)  # key off at 1400: PCM silent -> ready for the next drive

    def test_hand_stop_holds_through_a_smart_alternator_wiggle(self):  # handstop.py B
        wiggle = [seg(400 + 20 * i + 20, ((12.9 if i % 2 == 0 else 12.7), True, 760)) for i in range(40)]
        r = self.hand(self.PRE + [seg(400, RUN)] + wiggle + [seg(10**7, OFF)])
        self.assert_hand_stop_holds(r)

    def test_hand_stop_holds_through_a_regulation_dip(self):  # handstop.py C
        r = self.hand(self.PRE + [seg(400, (14.6, True, 760)), seg(800, (14.0, True, 760)),
                                  seg(1400, (14.3, True, 760)), seg(10**7, OFF)])
        self.assert_hand_stop_holds(r)

    def test_hand_stop_holds_through_a_start_stop_auto_stop(self):  # handstop.py D
        r = self.hand(self.PRE + [seg(400, RUN), seg(440, (12.4, True, 0)), seg(1400, RUN), seg(10**7, OFF)])
        self.assert_hand_stop_holds(r)

    def test_hand_stop_then_key_off_then_a_new_drive_is_caught(self):
        r = self.hand(self.PRE + [seg(400, RUN), seg(700, (12.9, True, 760)), seg(1400, RUN),
                                  seg(2000, OFF), seg(2010, ON), seg(2012, CRANK), seg(2600, (12.9, True, 760)),
                                  seg(10**7, OFF)], until=2700)
        self.assertEqual(len(r.starts()), 2, r.lines)
        self.assertTrue(2000 <= r.starts()[1][1] <= 2012, r.starts())

    def test_start_stop_light_is_one_drive(self):  # misc.py E: a start-stop owner sets stop_after_s=600
        r = Rig(self.PRE + [seg(400, RUN), seg(475, (12.3, True, 0)), seg(1400, RUN), seg(10**7, OFF)],
                settings={"stop_after_s": 600})
        r.run_until(2000)
        self.assertEqual(len(r.starts()), 1, r.lines)
        self.assertEqual(len(r.stops()), 1)
        self.assertGreaterEqual(r.stops()[0][1], 1400)  # stopped by key off (no answer), not at the light
        self.assertIn("no answer", r.stops()[0][2])

    def test_rpm_0_stop_after_stop_after_s(self):
        self.assertEqual(ad.DEFAULTS["stop_after_s"], 60)
        r = Rig(self.PRE + [seg(400, RUN), seg(10**7, (12.3, True, 0))])  # stalled/stopped, key left on
        r.run_until(500)
        self.assertEqual(len(r.stops()), 1)
        self.assertTrue(460 <= r.stops()[0][1] <= 480, r.stops())
        r.run_until(3000)
        self.assertEqual(len(r.starts()), 1)  # key still on: the PCM answers, so no new drive
        self.assertFalse([l for l in r.lines if ad.START_STOP_ADVICE in l], r.lines)  # engine never ran again

    def test_a_start_stop_light_on_the_default_splits_and_says_so(self):
        r = Rig(self.PRE + [seg(400, RUN), seg(475, (12.3, True, 0)), seg(1400, RUN), seg(10**7, OFF)])
        r.run_until(2000)
        self.assertTrue(r.stops() and 460 <= r.stops()[0][1] <= 480, r.stops())  # the documented split
        self.assertEqual(len([l for l in r.lines if ad.START_STOP_ADVICE in l]), 1, r.lines)
        log = "\n".join(r.lines)
        self.assertIn("stop_after_s=600", ad.start_stop_advice(log, 60))
        self.assertIsNone(ad.start_stop_advice(log, 600))  # already raised
        self.assertIsNone(ad.start_stop_advice("2026-12-01 08:00:00 Stopping the drive log: key off.", 60))

    def test_status_prints_the_start_stop_advice(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(ad, "STATE", Path(d) / "s.json"), \
                mock.patch.object(ad, "LOG", Path(d) / "a.log"), mock.patch.object(ad, "alternator_advice", lambda: None):
            ad.LOG.write_text(f"2026-12-01 08:00:00 {ad.START_STOP_ADVICE}\n" + "x\n" * 10)
            for cfg, said in (({}, True), ({"auto_drive": {"stop_after_s": 600}}, False)):
                out = io.StringIO()
                with mock.patch.object(ad.pu, "load_config", lambda: cfg), contextlib.redirect_stdout(out):
                    ad.cmd_status()
                self.assertEqual("looks like start-stop" in out.getvalue(), said, out.getvalue())

    def test_smart_alternator_missed_key_on_is_caught_with_probe_every_s(self):  # misc.py F
        # the crank (346-348) falls between polls, so only key on (one poll) and a 13.0 V alternator are seen
        segs = [seg(300, (13.6, False, 0)), seg(330, (13.3, False, 0)), seg(346, (12.7, True, 0)),
                seg(348, (10.0, True, 220)), seg(1500, (13.0, True, 760)), seg(10**7, OFF)]
        r = Rig(segs)
        r.run_until(1600)
        self.assertEqual(r.starts(), [])  # the limit: no dip seen, never 13.2 V
        r = Rig(segs, settings={"probe_every_s": 300})
        r.run_until(1600)
        self.assertEqual(len(r.starts()), 1, r.lines)
        self.assertTrue(330 <= r.starts()[0][1] <= 348 + 300 + 5, r.starts())

    def test_a_poll_on_the_crank_starts_the_drive(self):
        # key on too short to see, then the poll lands on the starter's 10 V dip: one 0100, start at the crank
        r = Rig([seg(101, OFF), seg(104, ON), seg(108, CRANK), seg(600, (13.0, True, 760)), seg(10**7, OFF)])
        r.run_until(200)
        self.assertEqual([(e[1], e[2]) for e in r.starts()], [(105, "key_on")])
        self.assertIn("at the crank", r.starts()[0][4])

    def test_a_charger_left_on_through_key_on(self):  # misc.py H: key on drops 0.2 V under the charger level
        segs = [seg(300, (13.6, False, 0)), seg(320, (13.4, True, 0)), seg(322, (9.5, True, 220)),
                seg(1500, (13.8, True, 760)), seg(10**7, OFF)]
        r = Rig(segs)
        r.run_until(1600)
        self.assertEqual(len(r.starts()), 1, r.lines)
        self.assertTrue(300 <= r.starts()[0][1] <= 322, r.starts())
        self.assertEqual(r.starts()[0][2], "car_on")  # a drop under a charger: key on, or an alternator step

    def test_status_advises_probe_every_s_when_the_alternator_runs_low(self):
        with tempfile.TemporaryDirectory() as d:
            logs = Path(d) / "logs"
            logs.mkdir()
            rows = ["t_s,rpm,module_V"] + [f"{i},{760 if i > 2 else 0},{13.0 if i > 2 else 12.5}" for i in range(60)]
            (logs / "2026-12-01_test_drive_0800.csv").write_text("\n".join(rows) + "\n")
            self.assertIn("probe_every_s", ad.alternator_advice(logs))
            rows = ["t_s,rpm,module_V"] + [f"{i},760,14.2" for i in range(60)]
            (logs / "2026-12-02_test_drive_0800.csv").write_text("\n".join(rows) + "\n")
            self.assertIsNone(ad.alternator_advice(logs))  # the newest drive charges normally
            self.assertIsNone(ad.alternator_advice(Path(d) / "nothing"))

    def test_probe_cap_lifts_after_an_hour_without_13_2_v(self):
        segs, t = [], 0
        while t < 7200:
            segs += [(t + 540, 12.6, False, 0), (t + 600, 12.3, False, 0)]  # dome light every 10 min
            t += 600
        r = Rig(segs + [(10**6, *OFF)])
        r.run_until(3600)
        self.assertTrue(r.w.capped)
        r.run_until(7200)
        late = [t for t in probes_with_key_off(r) if t >= 3600]
        self.assertTrue(late, "the cap never lifted without 13.2 V")
        self.assertLessEqual(max_per_hour(probes_with_key_off(r)), 4)

    def test_cycling_maintainer_costs_at_most_6_confirms_an_hour(self):
        def maint(t):  # 13.6 V for 3 min, then 13.3 V decaying to 12.9 V over 3 min: 10 climbs an hour
            p = t % 360
            return 13.6 if p < 180 else max(12.9, 13.3 - (p - 180) / 180 * 0.4)
        r = Rig([seg(1, OFF)], settings=NOPACE)
        r.car = VoltsCar(r.clock, maint)
        r.run_until(6 * 3600)
        self.assertEqual(r.starts(), [])
        self.assertLessEqual(max_per_hour(probes_with_key_off(r)), 6)

    def test_a_no_data_stop_asks_the_pcm_even_on_a_smart_alternator(self):
        # the log stalls while the engine runs at 13.0 V: voltage can't tell, the PCM answers -> restart
        r = Rig(self.PRE + [seg(2000, (13.0, True, 760)), seg(10**7, OFF)])
        stall = [False]
        orig = r.latest_row
        r.latest_row = lambda: None if stall[0] else orig()
        r.run_until(400)
        stall[0] = True
        r.run_until(480)
        stall[0] = False
        r.run_until(600)
        self.assertEqual([e[2] for e in r.starts()], ["key_on", "engine_running"])
        self.assertIn("stopped updating", r.starts()[1][4])


    def test_a_stalled_log_at_key_off_is_not_restarted(self):
        # the logger hangs (no new rows) just as the key goes off: one 0100, silent -> key off, no restart
        r = Rig(self.PRE + [seg(400, RUN), seg(10**7, OFF)])
        orig = r.latest_row
        r.latest_row = lambda: None if r.clock.t >= 395 else orig()
        r.run_until(1200)
        self.assertEqual(len(r.starts()), 1, r.starts())
        self.assertEqual(len(probes_with_key_off(r)), 1)
        self.assertTrue(r.w.armed)

    def test_a_flat_battery_under_crank_volts_costs_at_most_6_pcm_checks_an_hour(self):
        r = Rig([seg(10**7, (10.6, False, 0))])  # every poll looks like a crank; the PCM stays silent
        r.run_until(3 * 3600)
        self.assertEqual(r.starts(), [])
        self.assertLessEqual(max_per_hour(probes_with_key_off(r)), r.w.s["confirm_cap_per_h"])

    def test_a_charger_ramping_up_in_0_2_v_steps_costs_at_most_6_pcm_checks_an_hour(self):
        r = Rig([seg(1, OFF)])
        r.car = VoltsCar(r.clock, lambda t: min(15.0, 13.3 + 0.25 * (t // 300)))  # a new level every 5 min
        r.run_until(2 * 3600)
        self.assertEqual(r.starts(), [])
        self.assertLessEqual(max_per_hour(probes_with_key_off(r)), r.w.s["confirm_cap_per_h"])

    def test_a_ramping_charger_leaves_pcm_checks_for_the_next_start(self):  # sim seed 680
        # a bulk charger 13.4 -> 14.6 V in 0.25 V steps every 264 s, unplugged; 15 min later a drive
        ramp = [seg(264 * (k + 1), (round(min(14.6, 13.4 + 0.25 * k), 2), False, 0)) for k in range(6)]
        r = Rig(ramp + [seg(2390, (12.7, False, 0)), seg(2392, (12.55, True, 0)), seg(2394, CRANK),
                        seg(10**7, RUN)])
        r.run_until(2500)
        self.assertEqual(len(r.starts()), 1, r.lines[-5:])
        self.assertLessEqual(r.starts()[0][1], 2410)  # not an hour later, when the charger's checks age out
        self.assertLessEqual(max_per_hour(probes_with_key_off(r)), r.w.s["confirm_cap_per_h"])

    def test_a_drive_soon_after_unplugging_a_charger_at_its_level_is_caught(self):  # sim seed 244
        # maintainer 13.7 V on 3 min / off 2 min, unplugged at 1800 s (12.9 V), 5 min later a drive at 13.7 V
        segs = []
        for k in range(6):
            segs += [seg(300 * k + 180, (13.7, False, 0)), seg(300 * k + 300, (12.9, False, 0))]
        segs += [seg(2100, (12.9, False, 0)), seg(2101, (12.8, True, 0)), seg(2103, CRANK), seg(10**7, (13.7, True, 760))]
        r = Rig(segs)
        r.run_until(2300)
        self.assertEqual(len(r.starts()), 1, r.lines[-6:])
        self.assertLessEqual(r.starts()[0][1], 2115)
        self.assertEqual(r.starts()[0][2], "car_on")  # at the charger's level: key on or running, can't tell
        self.assertLessEqual(max_per_hour(probes_with_key_off(r)), r.w.s["confirm_cap_per_h"])

    def test_a_key_on_under_a_charger_past_its_check_budget_is_caught(self):  # sim seed 670
        # 6 ramp levels: 4 checked, the rest taken as the charger; a key-on drop under 14.4 V still asks
        ramp = [seg(200 * (k + 1), (round(13.3 + 0.25 * k, 2), False, 0)) for k in range(6)]
        r = Rig(ramp + [seg(1502, (14.55, False, 0)), seg(1521, (14.15, True, 0)), seg(1524, CRANK),
                        seg(10**7, (14.6, True, 760))])  # no poll lands on the crank
        r.run_until(1700)
        self.assertEqual(len(r.starts()), 1, r.lines[-5:])
        self.assertLessEqual(r.starts()[0][1], 1521)
        self.assertLessEqual(max_per_hour(probes_with_key_off(r)), r.w.s["confirm_cap_per_h"])

    def test_a_start_from_under_start_v_may_use_the_reserved_checks(self):  # sim seed 1811
        # 4 charger levels used the charger's checks; unplugged 100 s, then a start at 14.6 V (crank between polls)
        ramp = [seg(200 * (k + 1), (round(13.3 + 0.25 * k, 2), False, 0)) for k in range(4)]
        r = Rig(ramp + [seg(902, (12.9, False, 0)), seg(906, (12.8, True, 0)), seg(909, CRANK),
                        seg(10**7, (14.6, True, 760))])
        r.run_until(1000)
        self.assertEqual(len(r.starts()), 1, r.lines[-5:])
        self.assertLessEqual(r.starts()[0][1], 915)

    def test_a_key_on_dip_under_a_charger_then_a_new_level_may_use_the_reserve(self):  # sim seed 120
        # 4 charger levels used the charger's checks; still plugged in, the key on dips 0.3 V under it, then
        # the engine runs 0.4 V over its top level (the crank between polls)
        ramp = [seg(200 * (k + 1), (round(13.3 + 0.25 * k, 2), False, 0)) for k in range(4)]
        r = Rig(ramp + [seg(911, (14.05, False, 0)), seg(916, (13.75, True, 0)), seg(919, CRANK),
                        seg(10**7, (14.45, True, 760))])
        r.run_until(1000)
        self.assertEqual(len(r.starts()), 1, r.lines[-5:])
        self.assertLessEqual(r.starts()[0][1], 925)

    def test_an_irregular_maintainer_is_held_to_6_pcm_checks_an_hour(self):
        def volts(t):  # on 180 s, off alternating 40 s and 400 s: no regular cycle to learn
            p = t % 800
            return 13.7 if p < 180 or 220 <= p < 400 else 12.9
        r = Rig([seg(1, OFF)])
        r.car = VoltsCar(r.clock, volts)
        r.run_until(4 * 3600)
        self.assertEqual(r.starts(), [])
        self.assertLessEqual(max_per_hour(probes_with_key_off(r)), r.w.s["confirm_cap_per_h"])

    def test_a_regular_maintainer_is_learned_once_not_rechecked_every_hour(self):
        r = Rig([seg(1, OFF)], settings=NOPACE)
        r.car = VoltsCar(r.clock, lambda t: 13.7 if t % 400 < 200 else 12.9)
        r.run_until(4 * 3600)
        self.assertEqual(r.starts(), [])
        self.assertLessEqual(len(probes_with_key_off(r)), 2, probes_with_key_off(r))

    def test_two_probe_tries_still_keep_the_hourly_probe_cap(self):
        def dips(t):  # a dome light every 3 minutes: a 0.3 V drop for 30 s
            return 12.3 if t % 180 < 30 else 12.6
        r = Rig([seg(1, OFF)], settings={"probe_tries": 2, "probe_gap_s": 1, "probe_cap_per_h": 3})
        r.car = VoltsCar(r.clock, dips)
        r.run_until(2 * 3600)
        self.assertLessEqual(max_per_hour(probes_with_key_off(r)), r.w.s["probe_cap_per_h"])

    def test_key_off_after_a_hand_stop_on_a_smart_alternator_costs_one_0100(self):
        # 12.9 V running, hand stop, key off to 12.4 V: the off-check finds it; no extra wake probe after
        r = self.hand(self.PRE + [seg(1400, (12.9, True, 760)), seg(10**7, (12.4, False, 0))], until=2400)
        self.assertEqual(len(r.starts()), 1)
        self.assertEqual(len(probes_with_key_off(r)), 1, probes_with_key_off(r))
        self.assertTrue(r.w.armed)


class ReviewRound4(unittest.TestCase):
    """Round-4 review: a missed drive is never silent; hand stop + surface charge; the charger budget counts
    checks; an unplugged maintainer's old level isn't taken for the charger coming back."""

    def missed(self, r):
        return [m for m in r.w.status()["missed"]]

    def test_hand_stop_then_surface_charge_at_13_2_v_still_checks_and_catches_the_next_drive(self):  # seed 7801
        offs = (13.22, False, 0)  # key off, surface charge reading 13.2 V for a long time: no fall, no 0.5 V drop
        r = Rig([seg(10, OFF), seg(14, ON), seg(16, CRANK), seg(300, (13.6, True, 760)), seg(2000, offs),
                 seg(2010, (12.8, True, 0)), seg(2013, CRANK), seg(3000, RUN), seg(10**6, OFF)])
        r.run_until(250)
        r.running = False  # the owner's `drive stop` with the engine running
        r.run_until(2900)
        self.assertEqual(len(r.starts()), 2, r.lines[-6:])
        self.assertTrue(2000 <= r.starts()[1][1] <= 2020, r.starts())
        self.assertTrue(r.w.s["offcheck_every_s"] + 250 <= probes_with_key_off(r)[0] <= 300 + 610,
                        probes_with_key_off(r))  # the first off-check comes on the timer, not on a voltage fall

    def test_hand_stop_then_a_fall_checks_at_once_not_on_the_timer(self):
        # hand stop at 250, key off at 300 (a 1.6 V fall), and a new drive at 330: well before the 300 s timer
        r = Rig([seg(10, OFF), seg(14, ON), seg(16, CRANK), seg(300, RUN), seg(330, OFF), seg(336, ON),
                 seg(338, CRANK), seg(10**6, RUN)])
        r.run_until(250)
        r.running = False
        r.run_until(500)
        self.assertEqual(len(r.starts()), 2, r.lines[-6:])
        self.assertLessEqual(r.starts()[1][1], 350)

    def test_disarmed_with_the_pcm_answering_records_a_possible_drive(self):
        r = HandStop(ReviewRound3.PRE + [seg(1400, RUN), seg(10**7, OFF)], at=200)
        r.run_until(1500)
        why = [m[1] for m in self.missed(r)]
        self.assertTrue(why and all("still answers" in w for w in why), why)
        self.assertTrue(any("not being logged" in l or "not logged" in l for l in r.lines), r.lines)

    def test_charger_budget_counts_real_checks_not_remembered_levels(self):  # seed 1114
        # a maintainer cycling for 2 h (its level learned, then no checks for over an hour), then key on and the
        # crank both between polls during an on phase: 14.3 V straight from 13.7 V is a start, not a stage
        segs, t = [], 0
        while t < 7200:
            segs += [seg(t + 200, (13.7, False, 0)), seg(t + 400, (12.9, False, 0))]
            t += 400
        segs += [seg(7351, (13.7, False, 0)), seg(7353, (13.6, True, 0)), seg(7354, CRANK),
                 seg(10**7, (14.3, True, 760))]
        r = Rig(segs)
        r.run_until(7300)
        r.w.silent += [(r.clock.t - 60 * i, 13.7) for i in range(1, 7)]  # levels remembered, checks long gone
        r.run_until(7500)
        self.assertEqual(len(r.starts()), 1, r.lines[-5:])
        self.assertLessEqual(r.starts()[0][1], 7365)

    def _charger_then(self, after):
        # a steady charger at 13.6 V and 4 PCM checks used this hour (the budget's limit), then `after`
        r = Rig([seg(600, (13.6, False, 0))] + after)
        r.run_until(590)
        r.w.confirms += [r.clock.t - 60 * i for i in range(1, 4)]  # + the check at 13.6 V = 4
        r.run_until(900)
        return r

    def test_an_engine_jumping_from_a_charger_level_uses_the_reserved_check(self):  # seed 7549
        r = self._charger_then([seg(601, (13.6, True, 0)), seg(10**7, (14.3, True, 760))])
        self.assertEqual(len(r.starts()), 1, r.lines[-4:])
        self.assertLessEqual(r.starts()[0][1], 615)

    def test_a_charger_stage_within_the_budget_is_not_checked_but_is_recorded(self):
        r = self._charger_then([seg(10**7, (13.9, False, 0))])
        self.assertEqual(r.starts(), [])
        self.assertEqual(len(probes_with_key_off(r)), 4 - 3)  # only the first check at 13.6 V was sent
        self.assertTrue(r.w.missed and any("not logged" in l for l in r.lines), r.lines[-3:])

    def test_a_fall_deeper_than_the_maintainers_low_point_then_its_level_is_checked(self):
        # maintainer 13.7 V / 13.0 V, 4 min each; its last off phase starts at 2160 s, then it's unplugged and the
        # battery falls to 12.6 V (deeper than its off phases); a drive within one usual off time, alternator at 13.7 V
        segs, t = [], 0
        while t < 2400:
            segs += [seg(t + 240, (13.7, False, 0)), seg(t + 480, (13.0, False, 0))]
            t += 480
        segs += [seg(2491, (12.6, False, 0)), seg(2493, (12.4, True, 0)), seg(2494, CRANK),
                 seg(10**7, (13.7, True, 760))]  # back at 13.7 V 335 s after the last climb: a usual off time
        r = Rig(segs)
        r.run_until(2700)
        self.assertTrue(r.starts() and r.starts()[0][1] <= 2510, r.lines[-6:])

    def test_a_dome_light_dip_on_a_charger_is_the_same_level(self):  # seed 595
        segs = [seg(300, (13.7, False, 0))]
        for t in range(300, 3000, 600):  # a 0.4 V dome-light dip (still over 13.2 V) every 10 min
            segs += [seg(t + 20, (13.3, False, 0)), seg(t + 600, (13.7, False, 0))]
        r = Rig(segs + [seg(10**7, (13.7, False, 0))], settings=NOPACE)
        r.run_until(3000)
        self.assertEqual(len(r.w.confirms), 1, r.lines[-4:])  # the first check only: no re-entry after each dip

    def test_a_restart_keeps_the_maintainers_cycle(self):
        segs, t = [], 0
        while t < 3600:
            segs += [seg(t + 200, (13.7, False, 0)), seg(t + 400, (12.9, False, 0))]
            t += 400
        r = Rig(segs, settings=NOPACE)
        r.run_until(1810)  # its cycle learned; now in an off phase
        saved = json.loads(json.dumps(r.w.status()))
        w = ad.Watcher(r.w.s, open_adapter=r.open_adapter, drive=r, now=r.clock.now, wall=r.clock.wall,
                       sleep=r.clock.sleep, log=r.lines.append, saved=saved)
        self.assertEqual((w.offs, w.low_point), (r.w.offs, r.w.low_point))
        self.assertAlmostEqual(w.away[0], r.w.away[0], places=1)
        n, r.w = len(probes_with_key_off(r)), w
        r.run_until(3600)
        self.assertEqual(len(probes_with_key_off(r)), n, r.lines[-4:])  # its next climbs cost no check

    def test_a_drop_with_the_probe_cap_used_is_recorded_not_reported_as_silent(self):
        segs, t = [], 0
        while t < 1200:  # 4 dome-light dips: the probe cap
            segs += [seg(t + 240, (12.6, False, 0)), seg(t + 300, (12.3, False, 0))]
            t += 300
        segs += [seg(1300, (12.6, False, 0)), seg(1320, (13.4, False, 0)),  # surface charge lifts the cap flag
                 seg(1600, (12.6, False, 0)), seg(1700, (12.3, False, 0)), seg(10**7, (12.6, False, 0))]
        r = Rig(segs)
        r.run_until(1595)
        n = len(r.lines)
        r.run_until(1720)
        self.assertFalse(any("didn't answer" in l for l in r.lines[n:]), r.lines[n:])
        self.assertTrue(any("probes this hour" in why for _t, why, *_ in r.w.missed), r.lines[n:])

    def test_a_charger_back_at_its_level_within_the_budget_is_not_checked_but_is_recorded(self):  # seed 1535
        r = self._charger_then([seg(700, (12.9, False, 0)), seg(10**7, (13.6, False, 0))])
        self.assertEqual(len(probes_with_key_off(r)), 1, r.lines[-4:])  # learning its cycle may not use the reserve
        self.assertTrue(any("back at a charger's level" in why for _t, why, *_ in r.w.missed), r.lines[-3:])

    def test_maintainer_unplugged_then_a_drive_at_its_old_level_is_checked(self):  # seed 5074
        # maintainer 13.7 V cycling 4 min / 4 min; unplugged at 2400 s; surface charge 13.3 V for 11 min (over
        # 13.2 V, so "under start_v" never lasts 10 min), then key on and a run at 13.7 V
        segs, t = [], 0
        while t < 2400:
            segs += [seg(t + 240, (13.7, False, 0)), seg(t + 480, (13.0, False, 0))]
            t += 480
        segs[-1] = seg(2400, (13.7, False, 0))
        segs += [seg(3060, (13.3, False, 0)), seg(3071, (13.22, True, 0)), seg(3074, CRANK),
                 seg(10**7, (13.7, True, 760))]
        r = Rig(segs)
        r.run_until(3300)
        self.assertEqual(len(r.starts()), 1, r.lines[-6:])
        self.assertLessEqual(r.starts()[0][1], 3110)

    def test_a_held_back_possible_start_is_shown_by_status(self):
        bob = [seg(60 * (i + 1), (10.6 if i % 2 else 11.3, False, 0)) for i in range(180)]
        r = Rig(bob + [seg(10**7, (10.6, False, 0))])  # a flat battery bobbing over CRANK_V: checks run out
        r.run_until(3 * 3600)
        st = r.w.status()
        self.assertTrue(st["missed"], r.lines[-3:])
        with tempfile.TemporaryDirectory() as d, mock.patch.object(ad, "STATE", Path(d) / "s.json"), \
                mock.patch.object(ad, "LOG", Path(d) / "a.log"), \
                mock.patch.object(ad, "alternator_advice", lambda: None):
            ad.STATE.write_text(json.dumps(st))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ad.cmd_status()
        self.assertIn("missed", out.getvalue())
        self.assertIn("not logged", out.getvalue())

    def test_a_steady_flat_battery_costs_one_pcm_check(self):
        r = Rig([seg(10**7, (10.6, False, 0))])
        r.run_until(3 * 3600)
        self.assertEqual(len(probes_with_key_off(r)), 1, r.lines[-3:])

    def test_a_flat_battery_bobbing_over_crank_v_leaves_checks_for_the_next_start(self):
        bob = [seg(60 * (i + 1), (10.6 if i % 2 else 11.3, False, 0)) for i in range(40)]
        r = Rig(bob + [seg(2500, (12.4, False, 0)), seg(2503, ON), seg(2506, CRANK), seg(10**7, (14.2, True, 760))])
        r.run_until(2600)
        self.assertTrue(r.starts() and 2500 <= r.starts()[0][1] <= 2530, r.lines[-6:])
        self.assertLessEqual(max_per_hour(r.w.confirms), 6)


class ReviewRound5(unittest.TestCase):
    """Round-5 review: a key on hidden by a charger is asked about on a 20-min timer (inside the 6/h cap); a dip
    under a charger's level is recorded; `missed` survives restarts and reboots; restarts keep probe pacing."""

    CHG = (13.6, False, 0)
    HIDDEN = (13.6, True, 760)  # the engine running at the charger's voltage: nothing on ATRV shows it

    def restart(self, r, saved=None):
        st = json.loads(json.dumps(r.w.status())) if saved is None else saved
        r.w = ad.Watcher(r.w.s, open_adapter=r.open_adapter, drive=r, now=r.clock.now, wall=r.clock.wall,
                         sleep=r.clock.sleep, log=r.lines.append, saved=st)

    def test_a_drive_hidden_by_a_charger_starts_within_the_paced_check(self):  # seeds 16, 8729, 9884, 6156
        for key_on in (1300, 2000, 3500):
            r = Rig([seg(key_on, self.CHG), seg(10**7, self.HIDDEN)])
            r.run_until(key_on + 1500)
            with self.subTest(key_on=key_on):
                self.assertEqual(len(r.starts()), 1, r.lines[-4:])
                self.assertLessEqual(r.starts()[0][1], key_on + ad.DEFAULTS["charger_check_s"] + 10)
                self.assertIn("paced PCM check", r.starts()[0][4])

    def test_paced_checks_stay_inside_the_hourly_cap(self):
        r = Rig([seg(10**7, self.CHG)])
        r.run_until(4 * 3600)
        self.assertEqual(r.starts(), [])
        self.assertLessEqual(max_per_hour(probes_with_key_off(r)), 1 + 3600 // ad.DEFAULTS["charger_check_s"])
        self.assertLessEqual(max_per_hour(r.w.confirms), ad.DEFAULTS["confirm_cap_per_h"])

    def test_paced_check_waits_for_a_free_slot_and_says_so(self):
        r = Rig([seg(10**7, self.CHG)])
        r.run_until(1000)
        r.w.confirms += [r.clock.t - i for i in range(1, 6)]  # the cap is used
        n = len(probes_with_key_off(r))
        r.run_until(1400)
        self.assertEqual(len(probes_with_key_off(r)), n)
        self.assertTrue(any("paced check waits" in why for _t, why, *_ in r.w.missed), r.lines[-3:])

    def test_a_single_poll_dip_under_a_charger_is_recorded(self):
        # key on under a charger: one poll at 13.3 V (the key-on load), then the engine at the charger's voltage
        r = Rig([seg(600, self.CHG), seg(605, (13.3, True, 0)), seg(10**7, self.HIDDEN)], settings=NOPACE)
        r.run_until(900)
        why = [w for _t, w, *_ in r.w.missed]
        self.assertTrue(any("dip under a charger" in w for w in why), r.lines[-4:])

    def test_a_short_drive_seen_only_as_surface_charge_is_recorded(self):  # seed 9326 (smart alternator)
        # key-on drop under wake_drop_v, crank between polls, 3.5 min at 12.9 V: only the surface charge after it shows
        r = Rig([seg(1000, OFF), seg(1002, (12.55, True, 0)), seg(1004, (12.55, True, 220)),
                 seg(1212, (12.9, True, 760)), seg(1800, (13.25, False, 0)), seg(10**7, OFF)])
        r.run_until(2000)
        self.assertEqual(r.starts(), [])
        self.assertTrue(any("surface charge after a short drive" in w for _t, w, *_ in r.w.missed), r.lines[-4:])

    def test_missed_keeps_the_last_20(self):  # mutation X5
        r = Rig([seg(10**7, OFF)])
        for i in range(30):
            r.w._missed(f"k{i}", f"why {i}")
        self.assertEqual(len(r.w.missed), ad.MISSED_KEEP)
        self.assertEqual(ad.MISSED_KEEP, 20)
        self.assertEqual(r.w.missed[-1][1], "why 29")
        st = json.loads(json.dumps(r.w.status()))
        st["missed"] = [["t", f"old {i}"] for i in range(30)]
        self.restart(r, st)
        self.assertEqual(len(r.w.missed), 20)
        self.assertEqual(r.w.missed[-1][1], "old 29")

    def test_missed_survives_a_restart(self):  # mutation X6
        r = Rig([seg(10**7, OFF)])
        r.w._missed("k", "a possible drive")
        before = list(r.w.missed)
        self.restart(r)
        self.assertEqual(r.w.missed, before)
        self.assertTrue(r.w.status()["missed"])

    def test_missed_and_the_hours_checks_survive_a_reboot_but_timing_does_not(self):
        r = Rig([seg(10**7, OFF)])
        r.w._missed("k", "a possible drive")
        r.w.confirms = [r.clock.t]
        r.w.armed = False
        with tempfile.TemporaryDirectory() as d, mock.patch.object(ad, "STATE", Path(d) / "s.json"):
            st = r.w.status()
            st["boot_id"] = "old"
            ad.STATE.write_text(json.dumps(st))
            self.restart(r, ad.saved_state("new"))
        self.assertEqual([m[1] for m in r.w.missed], ["a possible drive"])
        # a fresh start apart from the record and this hour's PCM check (by its age: the battery cap holds)
        self.assertEqual((r.w.confirms, r.w.armed), ([r.clock.t], True))

    def _restart_loop(self, settings, segs, every):
        r = Rig(segs, settings=settings)
        r.lines = []
        nxt = every
        while r.clock.t < 3 * 3600:
            if r.clock.t >= nxt:
                nxt += every
                self.restart(r)
            r.clock.sleep(r.w.tick())
        return r

    def test_a_restart_loop_keeps_the_hourly_bound(self):  # restartloop.py 300/120 and 300/30
        for every in (120, 30):
            r = self._restart_loop({"probe_every_s": 300}, [seg(1, OFF)], every)
            with self.subTest(every=every):
                self.assertLessEqual(max_per_hour([t for t, c in r.obd_requests_with_key_off()]), 4 + 6 + 12)

    def test_restarts_keep_the_paced_check_due(self):
        # restarted every 10 min: a fresh 20-min timer each time would never ask
        r = self._restart_loop({}, [seg(2000, self.CHG), seg(10**7, self.HIDDEN)], 600)
        self.assertTrue(r.starts() and r.starts()[0][1] <= 2000 + ad.DEFAULTS["charger_check_s"] + 10, r.lines[-4:])

    def test_a_restart_loop_under_a_charger_keeps_the_confirm_cap(self):
        for every in (120, 30):
            r = self._restart_loop({}, [seg(10**7, self.CHG)], every)
            with self.subTest(every=every):
                self.assertLessEqual(max_per_hour(probes_with_key_off(r)), ad.DEFAULTS["confirm_cap_per_h"])


class ReviewRound6(unittest.TestCase):
    """Round-6 review: no "surface charge" line after a logged drive; a charger's plug-in line is taken back; a
    stalled log waits for a free PCM check and says so; a charger's routine lines never push out a real miss."""

    def missed(self, r):
        return [m[1] for m in r.w.missed]

    def test_no_surface_line_after_a_logged_drive(self):  # surface_repro.py
        r = Rig([seg(60, OFF), seg(75, ON), seg(77, CRANK), seg(700, RUN), seg(10**6, (13.3, False, 0))])
        r.run_until(1200)
        self.assertEqual(len(r.starts()), 1)
        self.assertEqual(r.w.missed, [])

    def test_a_charger_plugged_in_keeps_its_surface_line_annotated(self):
        for name, segs in (("steady", [seg(600, OFF), seg(10**7, (13.6, False, 0))]),
                           ("maintainer", [seg(600, OFF)] + [seg(600 + 400 * i + d, v) for i in range(12)
                                                             for d, v in ((200, (13.7, False, 0)), (400, OFF))]),
                           ("ramp", [seg(600, OFF), seg(900, (13.3, False, 0)), seg(10**7, (13.6, False, 0))])):
            r = Rig(segs + [seg(10**7, OFF)])
            r.run_until(600 + ad.SURFACE_HOLD_S + 30)
            with self.subTest(name):
                line = [w for w in self.missed(r) if "surface charge" in w]
                # kept (round 7: never taken back); a maintainer's first cycle back is one more (round 8: a return
                # to a charger's level after a real fall, the PCM silent, may be a smart alternator's short drive)
                self.assertEqual(len(line), 2 if name == "maintainer" else 1, r.lines[-4:])
                # a maintainer coming back after a real fall, or a ramp rising: marked as probably a charger
                self.assertEqual("probably a battery charger" in line[0], name != "steady", line)

    def test_decaying_surface_charge_keeps_its_line(self):
        decay = [seg(1000 + 60 * i, (13.35 - 0.03 * i, False, 0)) for i in range(1, 16)]
        r = Rig([seg(1000, OFF)] + decay + [seg(10**7, (12.7, False, 0))])
        r.run_until(1000 + ad.SURFACE_HOLD_S + 60)
        self.assertTrue(any("surface charge" in w for w in self.missed(r)), r.lines[-4:])

    def _stall_with_cap_full(self):
        class Hang(Rig):
            def latest_row(self):
                if 1000 < self.clock.t < 4000 and self.running:
                    return {"t_s": "frozen", "rpm": "760", "module_V": "14.2"}
                return super().latest_row()
        r = Hang([seg(60, OFF), seg(75, ON), seg(4500, RUN), seg(10**6, OFF)])
        r.run_until(900)
        r.w.confirms = [r.clock.t - 3000 + 300 * i for i in range(6)]  # the cap is used; frees at 900 + 600
        return r

    def test_a_stalled_log_with_the_cap_full_says_so_and_restarts_when_a_check_frees(self):
        r = self._stall_with_cap_full()
        r.run_until(3000)
        frees = 900 + 600
        self.assertTrue(any("the drive log stopped" in w for w in self.missed(r)), r.lines[-4:])
        restarted = [e[1] for e in r.starts() if "stopped updating" in e[4]]
        self.assertTrue(restarted and frees <= restarted[0] <= frees + 60, (restarted, r.lines[-6:]))

    def test_charger_routine_lines_are_recorded_once_a_session(self):
        segs = [seg(300, OFF)] + [seg(300 + 400 * i + d, v) for i in range(18)
                                  for d, v in ((200, (13.7, False, 0)), (400, (12.9, False, 0)))]
        r = Rig(segs + [seg(10**7, OFF)])
        r.run_until(300 + 400 * 18)
        cycle = [w for w in self.missed(r) if "usual cycle" in w]
        self.assertLessEqual(len(cycle), 1, self.missed(r))

    def test_a_charger_never_pushes_a_real_miss_out(self):  # evict.py
        r = Rig([seg(10**7, OFF)])
        r.w._missed("disarmed", "a real possible drive")
        for i in range(40):  # a day of a maintainer's usual cycle (once per session: many sessions)
            r.clock.t += 400
            r.w.session.clear()
            r.w._missed("charger", f"charger line {i}")
        self.assertIn("a real possible drive", self.missed(r))
        self.assertEqual(len(r.w.missed), ad.MISSED_KEEP)
        with tempfile.TemporaryDirectory() as d, mock.patch.object(ad, "STATE", Path(d) / "s.json"), \
                mock.patch.object(ad, "LOG", Path(d) / "a.log"), mock.patch.object(ad, "alternator_advice", lambda: None):
            ad.STATE.write_text(json.dumps(r.w.status()))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ad.cmd_status()
        self.assertIn("a real possible drive", out.getvalue())
        self.assertIn("+ 19 of a battery maintainer's usual cycle", out.getvalue())


def quantized(v):
    return round(round(v / 0.1) * 0.1, 1)  # ATRV reads in 0.1 V steps


def decay(t0, v0, tau, rest=12.75):
    return lambda t: quantized(rest + (v0 - rest) * math.exp(-(t - t0) / tau))


class FnCar(Car):
    def __init__(self, clock, f):
        self.clock, self.f = clock, f

    def at(self, t=None):
        t = self.clock.t if t is None else t
        return (None, *self.f(t))


class ReviewRound7(unittest.TestCase):
    """Round-7 review: a surface-charge line is never taken back (only annotated); only a maintainer's usual
    cycle is folded in `status`; a restart keeps the previous poll."""

    def rig(self, f, busy=(100, 410)):
        r = Rig([seg(1, OFF)], busy=lambda: busy[0] <= r.clock.t < busy[1])
        r.car = FnCar(r.clock, f)
        return r

    def surface_lines(self, r):
        return [m[1] for m in r.w.missed if "surface charge" in m[1]]

    @staticmethod
    def missed_drive(then):  # a short drive while another program held the port (100-410 s), then `then`
        return lambda t: (12.6, False, 0) if t < 100 else (14.2, True, 760) if t < 400 else then(t)

    def test_a_second_drive_soon_after_keeps_the_first_drives_line(self):
        def then(t):
            if t < 1000:
                return decay(400, 13.4, 1200)(t), False, 0
            if t < 1003:
                return 12.3, True, 0
            if t < 1004:
                return 10.4, True, 220
            return (14.2, True, 760) if t < 1600 else (decay(1600, 13.4, 1200)(t), False, 0)
        r = self.rig(self.missed_drive(then))
        r.run_until(4000)
        self.assertEqual(len(r.starts()), 1)
        self.assertEqual(len(self.surface_lines(r)), 1, r.lines[-6:])
        self.assertNotIn("charger:", self.surface_lines(r)[0])  # the drive's 14.2 V isn't a charger's evidence

    def test_slow_cold_decay_and_atrv_jitter_keep_the_line(self):
        rnd = random.Random(1)
        noise = {}

        def jitter(t):
            if t not in noise:
                noise[t] = rnd.uniform(-0.06, 0.06)
            return quantized(12.7 + 0.6 * math.exp(-(t - 400) / 3600) + noise[t]), False, 0
        for name, then in (("cold", lambda t: (decay(400, 13.43, 6 * 3600, rest=12.7)(t), False, 0)),
                           ("jitter", jitter)):
            r = self.rig(self.missed_drive(then))
            r.run_until(4000)
            with self.subTest(name):
                self.assertEqual(len(self.surface_lines(r)), 1, r.lines[-6:])
                self.assertNotIn("probably a battery charger", self.surface_lines(r)[0])

    def test_a_charger_plugged_in_after_a_missed_drive_keeps_its_line_annotated(self):
        r = self.rig(self.missed_drive(lambda t: (decay(400, 13.4, 300)(t), False, 0) if t < 1000 else
                                       (13.6, False, 0)))
        r.run_until(4000)
        lines = self.surface_lines(r)
        self.assertTrue(lines, r.lines[-6:])
        self.assertIn("probably a battery charger", lines[0])

    def test_status_shows_every_possible_drive_under_a_charger(self):  # the reviewer's scenario
        r = Rig([seg(10**7, OFF)])
        r.clock.t = 1800  # 08:00
        r.w._missed("chg-back13.6", "13.6 V, back at a charger's level after 900 s away ...")
        r.clock.t = 2400  # 08:10
        r.w._missed("chg-dip", "a 5 s dip under a charger's 13.6 V (key on?) ...")
        r.clock.t = 3000
        r.w._missed("charger", "13.6 V, back at the charger's level after 300 s: taken as its usual cycle")
        with tempfile.TemporaryDirectory() as d, mock.patch.object(ad, "STATE", Path(d) / "s.json"), \
                mock.patch.object(ad, "LOG", Path(d) / "a.log"), mock.patch.object(ad, "alternator_advice", lambda: None):
            ad.STATE.write_text(json.dumps(r.w.status()))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ad.cmd_status()
        text = out.getvalue()
        self.assertIn("08:00  not logged: 13.6 V, back at a charger's level", text)
        self.assertIn("08:10  not logged: a 5 s dip under a charger's", text)
        self.assertIn("+ 1 of a battery maintainer's usual cycle (the PCM not asked), at 08:20", text)

    def test_a_restart_during_a_short_drive_still_records_its_surface_charge(self):  # restart_surface.py
        r = self.rig(self.missed_drive(lambda t: (decay(400, 13.4, 1800)(t), False, 0)), busy=(0, 0))
        r.run_until(100)
        st = json.loads(json.dumps(r.w.status()))
        r.clock.t = 420  # the service was down for the drive
        r.w = ad.Watcher(r.w.s, open_adapter=r.open_adapter, drive=r, now=r.clock.now, wall=r.clock.wall,
                         sleep=r.clock.sleep, log=r.lines.append, saved=st)
        r.run_until(3000)
        self.assertEqual(len(self.surface_lines(r)), 1, r.lines[-4:])


class ReviewRound8(unittest.TestCase):
    """Round-8 review: a charger's higher levels are forgotten when its top isn't seen; a PCM answer with no rise is
    "car_on"; a rise is noted as a charger's only when the PCM was asked; the hour's 0100s survive a reboot; noise
    never evicts an event line; `status` counts the earlier lines."""

    rig = ReviewRound7.rig

    def test_a_ramp_chargers_levels_go_when_surface_charge_sits_at_its_first_stage(self):  # tr2.py 10078
        stages = [13.3, 13.6, 13.9, 14.2, 14.4]

        def f(t):
            if t < 300:
                return 12.8, False, 0
            if t < 300 + 300 * len(stages):  # a bulk charger: a new level every 5 min
                return stages[int((t - 300) // 300)], False, 0
            if t < 4500:  # unplugged: surface charge sitting at its first stage
                return 13.3, False, 0
            if t < 4503:
                return 13.0, True, 0
            if t < 4505:
                return 9.8, True, 220
            return (14.3, True, 760) if t < 6000 else (13.3, False, 0)
        r = self.rig(f, busy=(0, 0))
        r.run_until(5000)
        self.assertEqual(len(r.starts()), 1, r.lines[-6:])
        self.assertLessEqual(r.starts()[0][1], 4505 + 30)  # the engine's 14.3 V asked about, not taken as the charger
        self.assertIn("taken as unplugged", "\n".join(r.lines))

    def test_a_key_on_with_no_rise_at_surface_level_is_car_on(self):  # seeds 5696, 10564
        r = self.rig(lambda t: (13.3, False, 0) if t < 4000 else (13.3, True, 0) if t < 4060 else (13.3, False, 0),
                     busy=(0, 0))
        r.run_until(3999)
        r.w.silent, r.w.blocked_v = [], None  # its silent level ages out just as the key goes on
        r.run_until(4100)
        self.assertEqual([x[2] for x in r.starts()], ["car_on"], r.lines[-4:])

    def test_a_rise_the_pcm_wasnt_asked_about_is_not_called_a_charger(self):  # annot_cap.py
        def f(t):
            if t < 100:
                return 12.6, False, 0
            if t < 600:
                return 13.4, False, 0
            if t < 604:
                return 10.0, True, 200
            return (14.4, True, 760) if t < 1500 else (13.4, False, 0)
        r = self.rig(f, busy=(0, 0))
        r.run_until(300)
        r.w.confirms = [r.clock.t - 10 * i for i in range(6)]  # the hour's checks are used
        r.run_until(1500)
        lines = ReviewRound7.surface_lines(self, r)
        self.assertEqual(len(lines), 1, r.lines[-4:])
        self.assertNotIn("probably a battery charger", lines[0])  # the PCM wasn't asked at 14.4 V

    def test_a_reboot_loop_keeps_the_hours_caps(self):  # rebootloop.py
        for kind, gap in (("charger", 60), ("dome", 300), ("dome", 60)):
            def f(t, kind=kind):
                if kind == "charger":
                    return 13.6, False, 0
                return (12.3 if t % 120 < 15 else 12.6), False, 0
            r = self.rig(f, busy=(0, 0))
            nxt = gap
            with tempfile.TemporaryDirectory() as d, mock.patch.object(ad, "STATE", Path(d) / "s.json"):
                while r.clock.t < 3 * 3600:
                    if r.clock.t >= nxt:  # the Pi reboots: the state file from the old boot, a new boot id
                        nxt += gap
                        ad.STATE.write_text(json.dumps({**r.w.status(), "boot_id": "old"}))
                        r.w = ad.Watcher(r.w.s, open_adapter=r.open_adapter, drive=r, now=r.clock.now,
                                         wall=r.clock.wall, sleep=r.clock.sleep, log=lambda m: None,
                                         saved=ad.saved_state("new"))
                    r.clock.sleep(r.w.tick())
            s = r.w.s
            cap = s["probe_cap_per_h"] + s["confirm_cap_per_h"] + (
                math.ceil(3600 / s["probe_every_s"]) if s["probe_every_s"] else 0)
            with self.subTest(kind=kind, gap=gap):
                self.assertLessEqual(max_per_hour([t for t, _c in r.obd_requests_with_key_off()]), cap)

    def test_noise_never_evicts_an_event_line_and_status_counts_the_rest(self):  # vis8.py
        r = Rig([seg(10**7, OFF)])
        r.clock.t = 600
        r.w._missed("surface", "13.4 V with the PCM silent, up from 12.6 V: the surface charge ...")
        for i in range(40):  # an afternoon of repeating lines
            r.clock.t += ad.MISSED_EVERY_S
            r.w._missed("ccap", f"13.{i % 10} V, and 6 PCM checks this hour are used: can't ask ...")
            r.w._missed("probe-cap", "the voltage dropped 0.30 V (key on?), but 4 probes this hour found none")
            r.w._missed("charger", "13.6 V, back at the charger's level: taken as its usual cycle")
        self.assertEqual(len(r.w.missed), ad.MISSED_KEEP)
        self.assertTrue(any("surface charge" in m[1] for m in r.w.missed))  # the event outlives the noise
        with tempfile.TemporaryDirectory() as d, mock.patch.object(ad, "STATE", Path(d) / "s.json"), \
                mock.patch.object(ad, "LOG", Path(d) / "a.log"), mock.patch.object(ad, "alternator_advice", lambda: None):
            ad.STATE.write_text(json.dumps(r.w.status()))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ad.cmd_status()
        self.assertRegex(out.getvalue(), r"\+ \d+ earlier possible drives, from 07:40")

    def test_dips_under_a_charger_are_one_line_with_a_count(self):
        r = Rig([seg(10**7, OFF)])
        for i in range(4):
            r.clock.t = 1800 + 600 * i
            r.w._missed("chg-dip", f"a 5 s dip under a charger's 13.6 V (key on?), not asked")
        dips = [m[1] for m in r.w.missed if "dip" in m[1]]
        self.assertEqual(len(dips), 1, dips)
        self.assertIn("4 dips under a charger's level since 08:00", dips[0])


class ReviewRound9(unittest.TestCase):
    """Round-9 review: a reboot carries the hour's checks but not a charger's levels, and asks the PCM once on its
    first reading; a hold-back line is written again at once when the voltage moves to a new level."""

    rig = ReviewRound7.rig

    @staticmethod
    def reboot(r, at):  # the Pi browns out on the crank and comes back at `at` with a new boot id
        with tempfile.TemporaryDirectory() as d, mock.patch.object(ad, "STATE", Path(d) / "s.json"):
            ad.STATE.write_text(json.dumps({**r.w.status(), "boot_id": "old"}))
            r.clock.t = at
            r.w = ad.Watcher(r.w.s, open_adapter=r.open_adapter, drive=r, now=r.clock.now, wall=r.clock.wall,
                             sleep=r.clock.sleep, log=r.lines.append, saved=ad.saved_state("new"))

    @staticmethod
    def unplug_then_crank(run_v, crank=3060):  # a maintainer's float for an hour, unplugged, then a start
        def f(t):
            if t < 200:
                return 12.7, False, 0
            if t < 3000:
                return 13.6, False, 0
            if t < crank - 5:
                return 13.0, False, 0
            if t < crank:
                return 12.6, True, 0
            if t < crank + 2:
                return 9.8, True, 200
            return run_v, True, 760
        return f

    def test_a_crank_reboot_after_the_charger_is_unplugged_starts_at_once(self):  # reboot_crank.py
        for run_v in (13.6, 13.7, 14.2):
            with self.subTest(run_v=run_v):
                r = self.rig(self.unplug_then_crank(run_v), busy=(0, 0))
                r.run_until(3059)
                self.assertEqual(r.w._levels(), [13.6])  # learned as a charger's level before the unplug
                self.reboot(r, 3100)
                r.run_until(3700)
                self.assertEqual([e[2] for e in r.starts()], ["booted_running"], r.lines[-6:])
                self.assertLessEqual(r.starts()[0][1], 3100 + 30)

    def test_a_reboot_asks_the_pcm_once_under_start_v(self):  # a smart alternator's low phase after the reboot
        r = self.rig(self.unplug_then_crank(12.9), busy=(0, 0))
        r.run_until(3059)
        self.reboot(r, 3100)
        r.run_until(3700)
        self.assertEqual([e[2] for e in r.starts()], ["booted_running"], r.lines[-6:])
        self.assertLessEqual(r.starts()[0][1], 3100 + 30)

    def test_a_reboot_with_the_hours_checks_used_writes_a_line(self):
        r = self.rig(self.unplug_then_crank(12.9), busy=(0, 0))
        r.run_until(3059)
        r.w.confirms = [r.clock.t - 60 - i for i in range(r.w.s["confirm_cap_per_h"])]
        self.reboot(r, 3100)
        r.run_until(3130)
        self.assertEqual(r.starts(), [])
        self.assertTrue(any("first reading after a reboot" in m[1] for m in r.w.missed), r.w.missed[-3:])

    def test_a_plain_first_start_still_sends_nothing_at_rest(self):  # only a reboot asks on the first reading
        r = self.rig(lambda t: (12.6, False, 0), busy=(0, 0))
        r.run_until(600)
        self.assertEqual(r.obd_requests_with_key_off() and
                         [c for _t, c in r.obd_requests_with_key_off() if c.startswith("01")], [])

    def test_a_start_after_a_held_back_level_gets_its_own_line_at_once(self):  # ccap_throttle.py
        def f(t):
            if t < 300:
                return 13.1, False, 0
            if t < 400:
                return 13.3, False, 0  # surface or float over start_v
            if t < 412:
                return 12.9, True, 0
            if t < 414:
                return 10.0, True, 200
            return 14.2, True, 760
        r = self.rig(f, busy=(0, 0))
        r.run_until(250)
        r.w.confirms = [r.clock.t - 3600 + 300 + 10 * i for i in range(6)]
        r.run_until(460)
        lines = [m[1] for m in r.w.missed]
        self.assertTrue(any(m.startswith("13.3 V") for m in lines), lines)
        self.assertTrue(any(m.startswith("14.2 V") for m in lines), lines)  # the run, not throttled behind 13.3 V
        self.assertNotIn("noise", [m[2] for m in r.w.missed if len(m) > 2 and m[1].startswith("14.2 V")])

    def test_a_rise_at_the_paced_check_is_not_held_behind_it(self):
        def f(t):
            if t < 200:
                return 12.7, False, 0
            if t < 2000:
                return 13.6, False, 0  # a charger's level, learned
            return 14.1, False, 0  # a new stage while the paced check waits for a free PCM check
        r = self.rig(f, busy=(0, 0))
        r.run_until(1990)
        self.assertEqual(set(r.w._levels()), {13.6})
        r.w.next_charger_check = r.clock.t - 1
        r.w.confirms = [r.clock.t - 60 - i for i in range(r.w.s["confirm_cap_per_h"])]
        r.run_until(2030)
        lines = [m[1] for m in r.w.missed]
        self.assertTrue(any(m.startswith("14.1 V") and "paced check" not in m for m in lines), lines)

    def test_a_key_on_rise_from_a_chargers_level_is_car_on(self):  # sim seeds 33067, 34960
        # from the level: a key on under the charger reads 0.2 V higher. Just off it: the level was learned over an
        # hour ago (its silent check has aged out), a fall under start_v clears the block, then the key on
        for name, t0, dip in (("from the level", 2000, None), ("just off it", 4400, 13.1)):
            def f(t, t0=t0, dip=dip):
                if t < 200:
                    return 12.7, False, 0
                if t < t0:
                    return 13.6, False, 0  # a charger's level, learned
                if dip is not None and t < t0 + 60:
                    return dip, False, 0
                if t < t0 + 90:
                    return (13.8 if dip is None else 13.5), True, 0  # key on: up 0.2 V or more, no crank yet
                return 14.2, True, 760
            with self.subTest(name):
                r = self.rig(f, busy=(0, 0))
                r.run_until(t0 + 200)
                self.assertEqual([e[2] for e in r.starts()], ["car_on"], r.lines[-6:])
                self.assertLess(r.starts()[0][1], t0 + 90)

    def test_the_paced_start_note_names_no_charger_it_did_not_see(self):  # the level may be surface charge
        def f(t):
            if t < 200:
                return 12.7, False, 0
            return (13.4, t >= 2000, 0)  # a level the PCM was silent at, then the key on with no visible change
        r = self.rig(f, busy=(0, 0))
        r.run_until(1990)
        r.w.next_charger_check = r.clock.t + 20
        r.run_until(2100)
        self.assertEqual([e[2] for e in r.starts()], ["car_on"], r.lines[-6:])
        note = next(l for l in r.lines if l.startswith("Starting the drive log"))
        self.assertIn("paced PCM check", note)
        self.assertNotIn("charger connected", note)
        self.assertNotIn("hidden by the charger", note)


class ReviewRound10(unittest.TestCase):
    """Round-10 review: a held-back line is written again as an event only on an engine-like jump, so a regulating
    alternator or a hunting charger with the hour's PCM checks used can't push earlier event lines out."""

    @staticmethod
    def missed_short_drive_then(then):  # a short drive the watcher misses (port busy 100-410 s), then `then`
        def f(t):
            if t < 100:
                return 12.6, False, 0
            if t < 400:
                return 14.2, True, 760
            return then(t)
        r = Rig([seg(1, OFF)], busy=lambda: 100 <= r.clock.t < 410 or r.busy_extra(r.clock.t))
        r.busy_extra = lambda t: False
        r.car = FnCar(r.clock, f)
        return r

    @staticmethod
    def q(v):  # ATRV's 0.1 V resolution
        return round(round(v * 10) / 10, 1)

    def test_a_swinging_alternator_under_a_cap_writes_few_event_lines(self):  # ccap_swing.py
        a = 3000  # the engine starts here (crank not seen), the hour's PCM checks used
        for seed in (1, 2, 3):
            rng, sw = random.Random(seed), {}

            def then(t, rng=rng, sw=sw):
                if t < a - 20:
                    return self.q(12.6 + 0.8 * math.exp(-(t - 400) / 300)), False, 0
                if t < a:
                    return (12.4, True, 0) if t < a - 2 else (10.0, True, 200)
                if t < a + 1500:  # regulation under load: anywhere in 13.3-14.6 V each poll
                    return self.q(sw.setdefault(int(t // 5), rng.uniform(13.3, 14.6))), True, 760
                return 12.7, False, 0
            r = self.missed_short_drive_then(then)
            r.busy_extra = lambda t: a - 25 <= t < a + 3
            r.run_until(a - 30)
            earlier = [m for m in r.w.missed if len(m) == 2]
            r.w.confirms = [r.clock.t - 3600 + 1900 + 10 * i for i in range(6)]
            r.run_until(a + 2100)
            with self.subTest(seed=seed):
                self.assertTrue(earlier)
                self.assertTrue(all(m in r.w.missed for m in earlier))
                self.assertLessEqual(len([m for m in r.w.missed if len(m) == 2]) - len(earlier), 3, r.w.missed)
                self.assertLessEqual(len(r.w.missed), 8, r.w.missed)

    def test_which_voltage_moves_write_a_held_back_line_again(self):
        def lines(*steps):  # (seconds later, volts) for one hold-back's _missed calls -> the tier of each written
            r = Rig([seg(10**7, OFF)])
            r.clock.t = 600
            out = []
            for dt, v in steps:
                r.clock.t += dt
                r.w._missed("ccap", f"{v:.1f} V, and 6 PCM checks this hour are used", v)
                e = r.w.last_entry
                out.append(None if e is None else ("noise" if "noise" in e[2:] else "event"))
            return out
        self.assertEqual(lines((0, 13.3), (60, 14.2)), ["event", "event"])  # an engine started under the cap
        self.assertEqual(lines((0, 13.3), (60, 13.6)), ["event", None])  # a charger's stage: no new event
        self.assertEqual(lines((0, 13.0), (60, 13.3)), ["event", "event"])  # crossing start_v upward
        self.assertEqual(lines((0, 14.2), (60, 14.7), (300, 14.8)), ["event", None, "noise"])  # regulation
        self.assertEqual(lines((0, 13.0), (60, 13.2), (60, 13.7)), ["event", "event", None])  # once per 5 min
        self.assertEqual(lines((0, 13.3), (60, 14.2), (300, 13.3), (60, 14.2)), ["event", "event", "noise", None])

    def test_a_hunting_charger_with_the_checks_used_keeps_the_earlier_line(self):  # hunt.py
        for seed, mid, amp in ((1, 13.65, 0.3), (7, 14.0, 0.6)):
            rng, noise = random.Random(seed), {}

            def then(t, rng=rng, noise=noise, mid=mid, amp=amp):
                if t < 900:
                    return self.q(12.6 + 0.8 * math.exp(-(t - 400) / 300)), False, 0
                return self.q(mid + noise.setdefault(int(t // 5), rng.uniform(-amp, amp))), False, 0
            r = self.missed_short_drive_then(then)
            r.run_until(900)
            earlier = [m for m in r.w.missed if len(m) == 2]
            r.run_until(2100)
            r.w.confirms = [r.clock.t - 60 + i for i in range(6)]
            n0 = len(r.lines)
            r.run_until(2100 + 3600)
            hour = [l for l in r.lines[n0:] if l.startswith("Possible drive")]
            with self.subTest(seed=seed):
                self.assertTrue(earlier)
                self.assertTrue(all(m in r.w.missed for m in earlier))
                self.assertLessEqual(len(hour), 30)
                self.assertLessEqual(len([m for m in r.w.missed if len(m) == 2]), 6, r.w.missed)


class StateFile(unittest.TestCase):
    """Round-10 review: logs/.auto_drive.json is written atomically; a torn or missing one falls back safely."""

    def test_a_failed_write_leaves_the_last_whole_state(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / ".auto_drive.json"
            ad.write_state(path, {"confirms": [1, 2], "boot_id": "b"})
            with mock.patch.object(ad.os, "replace", side_effect=OSError("brown-out")), self.assertRaises(OSError):
                ad.write_state(path, {"confirms": [], "boot_id": "b"})
            self.assertEqual(json.loads(path.read_text())["confirms"], [1, 2])
            with mock.patch.object(ad.os, "fsync") as fs:
                ad.write_state(path, {"confirms": [3], "boot_id": "b"})
            fs.assert_called_once()  # on disk before it replaces the old file
            self.assertEqual(json.loads(path.read_text())["confirms"], [3])

    def test_the_run_loop_writes_through_write_state(self):
        r = Rig([seg(10**7, OFF)])
        with tempfile.TemporaryDirectory() as d, mock.patch.object(ad, "write_state") as ws:
            r.w.sleep = mock.Mock(side_effect=[None, KeyboardInterrupt])
            with self.assertRaises(KeyboardInterrupt):
                r.w.run(state_path=Path(d) / ".auto_drive.json", boot="b")
            self.assertGreaterEqual(ws.call_count, 1)

    def test_a_torn_or_missing_state_starts_fresh_without_a_first_check(self):
        for content in (None, '{"confirms": [1', ""):
            with self.subTest(content=content), tempfile.TemporaryDirectory() as d, \
                    mock.patch.object(ad, "STATE", Path(d) / ".auto_drive.json"):
                if content is not None:
                    ad.STATE.write_text(content)
                saved = ad.saved_state("new")
                self.assertIsNone(saved)
                r = Rig([seg(10**7, (12.9, False, 0))])
                r.w = ad.Watcher(r.w.s, open_adapter=r.open_adapter, drive=r, now=r.clock.now, wall=r.clock.wall,
                                 sleep=r.clock.sleep, log=r.lines.append, saved=saved)
                r.run_until(600)
                self.assertEqual([c for _t, c in r.obd_requests_with_key_off() if c.startswith("01")], [])


class SettingsValidation(unittest.TestCase):
    def test_bad_values_are_refused(self):
        for k, v in [("poll_s", "abc"), ("poll_s", "nan"), ("poll_s", "inf"), ("stop_after_s", "inf"),
                     ("probe_gap_s", -1), ("settle_s", -5), ("probe_tries", 0.5), ("probe_tries", 0),
                     ("start_v", 99), ("stop_v", 5), ("poll_s", 0), ("wake_drop_v", 0), ("max_restarts", -1),
                     ("probe_cap_per_h", True)]:
            with self.subTest(k=k, v=v), self.assertRaises(ValueError):
                ad.load_settings({k: v})
        s = ad.load_settings({"probe_gap_s": 0, "settle_s": 0, "probe_every_s": 0, "max_restarts": 0})
        self.assertEqual(s["max_restarts"], 0)

    def test_auto_drive_must_be_an_object(self):
        for bad in ([1, 2], "x", 5):
            with self.subTest(bad=bad), self.assertRaises(ValueError) as cm:
                ad.load_settings(bad)
            self.assertIn("must be an object", str(cm.exception))

    def _cli(self, cfg_obj, *pairs):
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / ".car-diag.json"
            cfg.write_text(json.dumps(cfg_obj))
            with mock.patch.object(ad.pu, "CONFIG", cfg), contextlib.redirect_stdout(io.StringIO()):
                try:
                    ad.cmd_settings(list(pairs))
                    return None, json.loads(cfg.read_text())
                except SystemExit as ex:
                    return str(ex.code), json.loads(cfg.read_text())

    def test_settings_command_prints_one_line_and_saves_nothing(self):
        for p in ("poll_s=abc", "poll_s=nan", "probe_gap_s=-1", "probe_tries=0.5", "start_v=99", "stop_v=13.5",
                  "pol_s=5", "nokey"):
            with self.subTest(p=p):
                err, saved = self._cli({}, p)
                self.assertTrue(err and err.startswith("Not saved:") and "\n" not in err, err)
                self.assertEqual(saved, {})

    def test_settings_command_with_a_broken_saved_block(self):
        err, _ = self._cli({"auto_drive": [1, 2]})
        self.assertIn("not a set of settings", err)

    def test_run_with_bad_saved_settings_exits_with_the_no_restart_status(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / ".car-diag.json"
            cfg.write_text(json.dumps({"auto_drive": {"start_v": 99}}))
            old = os.getcwd()
            os.chdir(d)
            try:
                with mock.patch.object(ad.pu, "CONFIG", cfg), contextlib.redirect_stdout(io.StringIO()), \
                        self.assertRaises(SystemExit) as cm:
                    ad.cmd_run()
                self.assertEqual(cm.exception.code, ad.BAD_CONFIG)
                self.assertIn("start_v", (Path(d) / "logs" / "auto_drive.log").read_text())
            finally:
                os.chdir(old)
        unit = (ROOT / "pi" / "autodrive.sh").read_text()
        self.assertIn(f"RestartPreventExitStatus={ad.BAD_CONFIG}", unit)


class PortSafety(unittest.TestCase):
    def test_elm_opens_the_port_exclusively(self):
        with mock.patch.object(obd_tool.serial, "Serial") as S:
            obd_tool.Elm("/dev/ttyUSB0", 38400)
        self.assertTrue(S.call_args.kwargs.get("exclusive"))

    def test_open_adapter_reports_a_locked_port_cleanly(self):
        ex = serial.SerialException(11, "Could not exclusively lock port /dev/ttyUSB0: [Errno 11] busy")
        errs = []
        with mock.patch.object(obd_tool, "find_ports", return_value=["/dev/ttyUSB0"]), \
                mock.patch.object(obd_tool, "Elm", side_effect=ex), contextlib.redirect_stdout(io.StringIO()):
            self.assertIsNone(obd_tool.open_adapter(verbose=False, give_up=False, errors=errs))
        self.assertEqual(errs[0][0], "/dev/ttyUSB0")
        msg, can_wait = obd_tool.open_error_help(*errs[0])
        self.assertTrue(can_wait)
        self.assertIn("Another program may hold the port", msg)

    def test_port_busy_without_lsof_is_busy(self):
        self.assertTrue(ad.port_busy("/dev/x", which=lambda _: None, linux=False, windows=False))

    def test_port_busy_lsof_timeout_or_error_is_busy(self):
        def timeout(*a, **k):
            raise subprocess.TimeoutExpired("lsof", 10)

        def oserr(*a, **k):
            raise OSError("exec failed")

        for run in (timeout, oserr, lambda *a, **k: types.SimpleNamespace(returncode=2, stdout="")):
            with self.subTest(run=run):
                self.assertTrue(ad.port_busy("/dev/x", which=lambda _: "/usr/sbin/lsof", run=run, linux=False,
                                             windows=False))

    def test_port_busy_lsof_answers(self):
        free = lambda *a, **k: types.SimpleNamespace(returncode=1, stdout="")  # noqa: E731
        held = lambda *a, **k: types.SimpleNamespace(returncode=0, stdout="4242\n")  # noqa: E731
        kw = dict(which=lambda _: "/usr/sbin/lsof", linux=False, windows=False)
        self.assertFalse(ad.port_busy("/dev/x", run=free, **kw))
        self.assertTrue(ad.port_busy("/dev/x", run=held, **kw))

    @unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "POSIX permissions, not root")
    def test_port_busy_linux_proc(self):
        with tempfile.TemporaryDirectory() as d:
            proc, port = Path(d) / "proc", Path(d) / "ttyUSB0"
            port.write_text("")
            (proc / "100" / "fd").mkdir(parents=True)
            self.assertFalse(ad.port_busy(str(port), linux=True, windows=False, proc=proc))
            (proc / "100" / "fd" / "3").symlink_to(port)
            self.assertTrue(ad.port_busy(str(port), linux=True, windows=False, proc=proc))
            (proc / "100" / "fd" / "3").unlink()
            (proc / "100" / "fd").chmod(0)  # this user's process, fd list unreadable: can't rule it out
            try:
                self.assertTrue(ad.port_busy(str(port), linux=True, windows=False, proc=proc))
            finally:
                (proc / "100" / "fd").chmod(0o755)
            self.assertTrue(ad.port_busy(str(port), linux=True, windows=False, proc=Path(d) / "no-proc"))

    def test_port_busy_windows_relies_on_exclusive_ports(self):
        self.assertFalse(ad.port_busy("COM3", windows=True))


class LoggerSafety(unittest.TestCase):
    """obd_log with the key off (no supported PIDs) and with a clock step: the #85 review's runaway log."""

    class KeyOff:
        def cmd(self, c, wait=5.0):
            return ["OK"] if c.startswith("AT") else ["NO DATA"]

        def close(self):
            pass

    def setUp(self):
        self._old = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)

    def tearDown(self):
        os.chdir(self._old)
        self._tmp.cleanup()

    def test_refuses_to_log_with_no_supported_pids(self):
        out = Path(self._tmp.name) / "k.csv"
        with mock.patch.object(obd_log, "open_adapter", lambda verbose=False: self.KeyOff()), \
                mock.patch.object(sys, "argv", ["obd_log", "test_drive_x", "2", "--out", str(out)]), \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as cm:
            obd_log.main()
        self.assertNotIn(cm.exception.code, (0, None))
        self.assertIn("no supported PIDs", str(cm.exception.code))
        self.assertFalse(out.exists())

    def test_rows_without_answers_are_paced_and_a_clock_step_does_not_end_the_log(self):
        class Silent(self.KeyOff):  # supports RPM, then the engine stops answering
            def cmd(self, c, wait=5.0):
                if c == "0100":
                    return ["7E8 06 41 00 00 10 00 00"]  # 0x0C supported
                return super().cmd(c, wait)

        clock = {"mono": 0.0, "wall": 1e9}
        fake = types.SimpleNamespace(
            monotonic=lambda: clock["mono"], time=lambda: clock["wall"],
            sleep=lambda s: clock.update(mono=clock["mono"] + s, wall=clock["wall"] + s + 86400))  # NTP jumps
        out = Path(self._tmp.name) / "s.csv"
        with mock.patch.object(obd_log, "open_adapter", lambda verbose=False: Silent()), \
                mock.patch.object(obd_log, "time", fake), \
                mock.patch.object(sys, "argv", ["obd_log", "test_drive_x", "10", "--out", str(out)]), \
                contextlib.redirect_stdout(io.StringIO()):
            obd_log.main()
        rows = out.read_text().splitlines()[1:]
        self.assertTrue(15 <= len(rows) <= 21, len(rows))  # ~2 rows/s for 10 s, not 165k, not cut short


# ------------------------------------------------------------------------------------------- service script
@unittest.skipIf(os.name == "nt" or not shutil.which("bash"), "bash service script")
class ServiceScript(unittest.TestCase):
    """pi/autodrive.sh with fake systemctl/loginctl on PATH and a temp HOME: nothing is installed for real."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "home"
        self.bin = Path(self.tmp.name) / "bin"
        self.home.mkdir()
        self.bin.mkdir()
        self.calls = Path(self.tmp.name) / "calls.txt"
        for name in ("systemctl", "loginctl"):
            p = self.bin / name
            p.write_text(f'#!/bin/sh\necho "{name} $*" >> "{self.calls}"\n'
                         'case "$*" in *is-enabled*) echo enabled;; *is-active*) echo active;; '
                         '*Linger*) echo yes;; esac\n')
            p.chmod(0o755)

    def tearDown(self):
        self.tmp.cleanup()

    def sh(self, *args):
        env = dict(os.environ, HOME=str(self.home), PATH=f"{self.bin}:/usr/bin:/bin", USER="pi",
                   CAR_DIAG_VOICE="0")
        return subprocess.run(["bash", str(ROOT / "pi" / "autodrive.sh"), *args], env=env,
                              capture_output=True, text=True, timeout=60)

    def unit(self):
        return self.home / ".config/systemd/user/car-diag-autodrive.service"

    def test_install_writes_the_unit_and_enables_it(self):
        r = self.sh("install", "examples/2012-ford-fusion")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        txt = self.unit().read_text()
        self.assertIn(f"ExecStart={ROOT}/diag examples/2012-ford-fusion auto_drive run", txt)
        self.assertIn("KillMode=process", txt)
        self.assertIn("RestartPreventExitStatus=78", txt)  # a watcher restart never kills a running drive log
        self.assertIn("Restart=", txt)
        calls = self.calls.read_text()
        self.assertIn("systemctl --user daemon-reload", calls)
        self.assertIn("systemctl --user enable --now car-diag-autodrive.service", calls)

    def test_install_needs_a_vehicle_that_exists(self):
        r = self.sh("install")
        self.assertNotEqual(r.returncode, 0)
        r = self.sh("install", "no-such-car")
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse(self.unit().exists())

    def test_uninstall_removes_it(self):
        self.sh("install", "examples/2012-ford-fusion")
        r = self.sh("uninstall")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(self.unit().exists())
        self.assertIn("systemctl --user disable --now car-diag-autodrive.service", self.calls.read_text())

    def test_status_reports_service_and_watcher(self):
        self.sh("install", "examples/2012-ford-fusion")
        r = self.sh("status")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("service: enabled, active", r.stdout)
        self.assertIn("vehicle: examples/2012-ford-fusion", r.stdout)


if __name__ == "__main__":
    unittest.main()
