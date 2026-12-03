"""auto_drive: the key-on watcher that starts and stops `drive` by itself (#85).

Every test drives the watcher with a fake car + fake adapter (scripted voltage, key state and RPM over time)
and a fake `drive`. No serial port is opened, no service is installed, systemctl is never run.
Run: CAR_DIAG_VOICE=0 python -m unittest discover -s tests
"""
import contextlib
import io
import json
import os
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
        self.assertNotIn("0100", [c for _, c, _ in r.sent])  # volts alone were enough

    def test_short_key_on_with_no_start_stops_after_the_timeout(self):
        r = Rig([seg(30, OFF), seg(400, ON), seg(10**6, OFF)])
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
        r = Rig([seg(10, OFF), seg(14, ON), seg(16, CRANK), seg(120, RUN), seg(10**6, ON)])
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
        self.assertEqual(r2.starts()[0][2], "key_on")


# ------------------------------------------------------------------------------------------- settings
class Settings(unittest.TestCase):
    def test_defaults_match_the_issue(self):
        s = ad.load_settings({})
        self.assertEqual((s["start_v"], s["stop_v"], s["stop_after_s"], s["no_answer_s"], s["poll_s"]),
                         (13.2, 12.8, 60, 60, 5))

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
        self.assertIn("KillMode=process", txt)  # a watcher restart never kills a running drive log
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
