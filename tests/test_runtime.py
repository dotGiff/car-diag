"""Logger and drive runtime: drive start/stop process handling, log file names, obd_log --wait.

No adapter and no serial port is ever opened: adapters are fakes, Windows behaviour is mocked.
Run: CAR_DIAG_VOICE=0 python -m unittest discover -s tests
"""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import types
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

os.environ["CAR_DIAG_VOICE"] = "0"
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import drive  # noqa: E402
import obd_log  # noqa: E402
import obd_tool  # noqa: E402
import platform_util as pu  # noqa: E402

POSIX = os.name != "nt"


class InTempDir(unittest.TestCase):
    def setUp(self):
        self._old = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)
        Path("logs").mkdir()
        self.procs = []

    def tearDown(self):
        for p in self.procs:
            if p.poll() is None:
                p.kill()
            p.wait()
        os.chdir(self._old)
        self._tmp.cleanup()

    def bg(self, argv):
        p = subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs.append(p)
        return p


def quiet(fn, *a):
    with contextlib.redirect_stdout(io.StringIO()):
        try:
            return fn(*a)
        except SystemExit as ex:
            return ex


# ------------------------------------------------------------------------------------------- #53
@unittest.skipUnless(POSIX, "signals a real process (POSIX)")
class StaleDrivePids(InTempDir):
    """logs/.drive.json from before a power cut: its PIDs now belong to other programs."""

    def write_state(self, **pids):
        st = {"started": "2026-12-02 10:00:00", "start_hms": "10:00:00", "log": "logs/none.csv",
              "boot_id": drive.boot_id(), **pids}
        drive.STATE.write_text(json.dumps(st), encoding="utf-8")

    def test_stop_never_signals_a_reused_pid_and_always_rewrites_state(self):
        stranger = self.bg(["sleep", "30"])
        self.write_state(log_pid=stranger.pid, watch_pid=1)  # 1 = init/launchd: PermissionError on kill
        quiet(drive.stop, types.SimpleNamespace(no_notes=True, apply=False, model=None))
        time.sleep(0.3)
        self.assertIsNone(stranger.poll(), "drive stop signalled an unrelated process")
        st = json.loads(drive.STATE.read_text())
        self.assertIn("stopped", st)
        self.assertFalse(any(k in st for k in ("log_pid", "watch_pid", "mic_pid")))

    def test_stale_state_does_not_block_start(self):
        stranger = self.bg(["sleep", "30"])
        self.write_state(log_pid=stranger.pid, watch_pid=1)
        st = drive.load()
        self.assertFalse(any(drive.ours(st, k) for k in ("log", "watch", "mic")))

    def test_permission_error_is_not_ours(self):
        with mock.patch("drive.os.kill", side_effect=PermissionError):
            self.assertFalse(drive.alive(12345))

    def test_pid_from_before_a_reboot_is_not_ours(self):
        p = self.bg([sys.executable, "-c", "import time; time.sleep(30)", "drive_watch"])
        st = {"watch_pid": p.pid, "boot_id": "boot-before-power-cut"}
        with mock.patch("drive.boot_id", return_value="boot-now"):
            self.assertFalse(drive.ours(st, "watch"))
        with mock.patch("drive.boot_id", return_value="boot-before-power-cut"):
            self.assertTrue(drive.ours(st, "watch"))

    def test_stop_still_stops_its_own_process(self):
        p = self.bg([sys.executable, "-c", "import time; time.sleep(30)", "drive_watch"])
        time.sleep(0.3)
        self.write_state(watch_pid=p.pid)
        quiet(drive.stop, types.SimpleNamespace(no_notes=True, apply=False, model=None))
        self.assertIsNotNone(p.poll(), "drive stop left its own watcher running")

    def test_one_failing_stop_does_not_crash_or_skip_state(self):
        self.write_state(log_pid=999999, watch_pid=999998)
        with mock.patch("drive.ours", return_value=True), \
                mock.patch("drive.alive", return_value=True), \
                mock.patch("drive.os.kill", side_effect=PermissionError("not permitted")):
            quiet(drive.stop, types.SimpleNamespace(no_notes=True, apply=False, model=None))
        st = json.loads(drive.STATE.read_text())
        self.assertIn("stopped", st)
        self.assertNotIn("log_pid", st)


# ------------------------------------------------------------------------------------------- #84
class DriveStopCloudLine(InTempDir):  # drive stop pushes to the private repo once the newest log is finished
    def stop_output(self, profile=True):
        if profile:
            Path("profile.md").write_text("# test car\n", encoding="utf-8")
        Path("logs/2026-12-02_test_drive_1700.csv").write_text("t_s,rpm\n0,800\n", encoding="utf-8")
        st = {"started": "2026-12-02 17:00:00", "start_hms": "17:00:00",
              "log": "logs/2026-12-02_test_drive_1700.csv", "boot_id": drive.boot_id()}
        drive.STATE.write_text(json.dumps(st), encoding="utf-8")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            drive.stop(types.SimpleNamespace(no_notes=True, apply=False, model=None))
        return out.getvalue().rstrip("\n").split("\n")

    def setUp(self):
        super().setUp()
        self.spawned = []
        env = {"CAR_DIAG_SYNC_REMOTE": str(Path(self._tmp.name) / "car-diag-devlog.git"),
               "CAR_DIAG_SYNC_CLONE": str(Path(self._tmp.name) / "clone"),
               "CAR_DIAG_VEHICLES": str(Path(self._tmp.name) / "none"),
               "CAR_DIAG_DEVLOG": str(Path(self._tmp.name) / "no-devlog")}
        self.patches = [mock.patch.dict(os.environ, env),
                        mock.patch("cloud.spawn_background", side_effect=lambda *a: self.spawned.append(a) or 1)]
        for x in self.patches:
            x.start()

    def tearDown(self):
        for x in self.patches:
            x.stop()
        super().tearDown()

    def test_stop_starts_the_push_in_the_background(self):
        with mock.patch("cloud.blob_sha", side_effect=AssertionError("no hashing in drive stop")):
            last = self.stop_output()[-1]
        self.assertIn("Repo sync: pushing devlog/ and the cars", last)
        self.assertEqual(len(self.spawned), 1)
        self.assertEqual(self.spawned[0][1], "devlog: 2026-12-02 drive 1700")   # the commit message (#104)

    def test_stop_says_when_sync_is_not_set_up(self):
        with mock.patch.dict(os.environ, {"CAR_DIAG_SYNC_REMOTE": ""}), \
                mock.patch("cloud.pu.load_config", return_value={}):
            last = self.stop_output()[-1]
        self.assertIn("Repo sync: not set up, nothing is backed up", last)
        self.assertEqual(self.spawned, [])

    def test_wrong_remote_is_refused_not_pushed(self):  # never the public repo
        with mock.patch.dict(os.environ, {"CAR_DIAG_SYNC_REMOTE": "git@github.com:dotGiff/car-diag.git"}):
            last = self.stop_output()[-1]
        self.assertIn("refusing to sync", last)
        self.assertEqual(self.spawned, [])

    def test_prospect_still_pushes_devlog(self):  # the prospect itself is never a target (no profile.md)
        out = self.stop_output(profile=False)
        self.assertIn("Repo sync: pushing devlog/", out[-1])
        self.assertEqual(len(self.spawned), 1)


# ------------------------------------------------------------------------------------------- #54
class LogNames(InTempDir):
    def test_obd_log_restarts_never_overwrite(self):
        paths = []
        for i in range(3):
            f, p = obd_log.log_path("warm_idle")
            with f:
                f.write(f"run {i}\n")
            paths.append(p)
        self.assertEqual(len(set(paths)), 3)
        self.assertEqual([p.read_text() for p in paths], ["run 0\n", "run 1\n", "run 2\n"])

    def test_obd_log_out_is_exact_and_refuses_to_overwrite(self):
        out = Path("logs") / "x_test_drive_1059.csv"
        f, p = obd_log.log_path("test_drive_1059", str(out))
        f.write("keep\n")
        f.close()
        self.assertEqual(p, out)
        self.assertIsInstance(quiet(obd_log.log_path, "test_drive_1059", str(out)), SystemExit)
        self.assertEqual(out.read_text(), "keep\n")

    def test_take_flags_out(self):
        args, wait, cue, out = obd_log.take_flags(["test_drive_1059", "14400", "--out", "/x/y.csv", "--wait", "60"])
        self.assertEqual((args, wait, out), (["test_drive_1059", "14400"], 60.0, "/x/y.csv"))

    def test_open_new_suffixes(self):  # leak_hunt, charging, obd_tool live
        p = Path("logs") / "2026-12-02_1059_leak_hunt.csv"
        names = []
        for _ in range(3):
            f, q = pu.open_new(p)
            f.close()
            names.append(q.name)
        self.assertEqual(names, ["2026-12-02_1059_leak_hunt.csv", "2026-12-02_1059_leak_hunt_2.csv",
                                 "2026-12-02_1059_leak_hunt_3.csv"])

    def test_drive_free_stem_skips_any_existing_drive_file(self):
        now = datetime(2026, 12, 2, 10, 59)
        Path("logs/2026-12-02_test_drive_1059.csv").write_text("x")
        Path("logs/2026-12-02_test_drive_1059_2_watch.txt").write_text("x")
        self.assertEqual(drive.free_stem(now).name, "2026-12-02_test_drive_1059_3")

    def test_drive_start_logger_writes_the_file_the_watcher_watches(self):
        calls = []

        def fake_spawn(argv, out_path, stdin=False):
            calls.append(argv)
            if "--out" in argv:  # the logger: write where it's told
                Path(argv[argv.index("--out") + 1]).write_text("t_s,wall\n" + "1,10:59:00\n" * 40)
            return 4242 + len(calls)

        Path("logs/" + f"{datetime.now():%Y-%m-%d}_test_drive_{datetime.now():%H%M}.csv").write_text("earlier")
        a = types.SimpleNamespace(mic=None, hours=0.01, no_watch=False, evap=False)
        with mock.patch("drive.spawn", fake_spawn), mock.patch("drive.alive", return_value=True), \
                mock.patch("drive.time.sleep"), mock.patch.dict(os.environ, {"OBD_PORT": "/dev/null-test"}):
            quiet(drive.start, a)
        st = json.loads(drive.STATE.read_text())
        log_argv, watch_argv = calls
        self.assertEqual(Path(log_argv[log_argv.index("--out") + 1]), Path(st["log"]).resolve())
        self.assertEqual(Path(watch_argv[2]).resolve(), Path(st["log"]).resolve())
        self.assertTrue(st["log"].endswith("_2.csv"))
        self.assertTrue(any("test_drive_" in x for x in log_argv))  # test name keeps "drive": fast speed PIDs


# ------------------------------------------------------------------------------------------- #55
class WindowsSpawn(InTempDir):
    def test_breaks_away_from_diag_job(self):
        seen = []

        def fake_popen(argv, **kw):
            seen.append(kw.get("creationflags", 0))
            return types.SimpleNamespace(pid=77)

        with mock.patch("drive.IS_WIN", True), mock.patch("drive.subprocess.Popen", fake_popen):
            self.assertEqual(drive.spawn(["x"], "logs/o.txt"), 77)
        self.assertTrue(seen[0] & drive.CREATE_BREAKAWAY_FROM_JOB)

    def test_retries_without_breakaway_if_refused(self):
        seen = []

        def fake_popen(argv, **kw):
            seen.append(kw.get("creationflags", 0))
            if kw["creationflags"] & drive.CREATE_BREAKAWAY_FROM_JOB:
                raise PermissionError("Access is denied")
            return types.SimpleNamespace(pid=78)

        with mock.patch("drive.IS_WIN", True), mock.patch("drive.subprocess.Popen", fake_popen):
            self.assertEqual(drive.spawn(["x"], "logs/o.txt"), 78)
        self.assertEqual(len(seen), 2)
        self.assertFalse(seen[1] & drive.CREATE_BREAKAWAY_FROM_JOB)


class WindowsIdentity(InTempDir):
    """Windows path of proc_cmdline / alive / ours, with recorded tasklist output (mocked subprocess.run)."""
    ROW = '"python.exe","4242","Console","1","12,345 K"\r\n'
    NONE = "INFO: No tasks are running which match the specified criteria.\r\n"
    OTHER = '"python.exe","42420","Console","1","12,345 K"\r\n'

    def tasklist(self, out):
        return mock.patch("drive.subprocess.run", return_value=types.SimpleNamespace(stdout=out, returncode=0))

    def patches(self, out, ctime, boot="win-boot:1764000000"):
        st = contextlib.ExitStack()
        st.enter_context(mock.patch("drive.IS_WIN", True))
        st.enter_context(self.tasklist(out))
        st.enter_context(mock.patch("drive.proc_ctime", return_value=ctime))
        st.enter_context(mock.patch("drive.boot_id", return_value=boot))
        return st

    def test_proc_cmdline_and_alive(self):
        with mock.patch("drive.IS_WIN", True):
            with self.tasklist(self.ROW):
                self.assertEqual(drive.proc_cmdline(4242), "python.exe")
                self.assertTrue(drive.alive(4242))
            with self.tasklist(self.NONE):
                self.assertEqual(drive.proc_cmdline(4242), "")
                self.assertFalse(drive.alive(4242))
            with self.tasklist(self.OTHER):  # PID 42420 must not match 4242
                self.assertFalse(drive.alive(4242))

    def test_ours_needs_matching_creation_time(self):
        st = {"log_pid": 4242, "log_ctime": 133000000000000000, "boot_id": "win-boot:1764000000"}
        with self.patches(self.ROW, 133000000000000000):
            self.assertTrue(drive.ours(st, "log"))
        with self.patches(self.ROW, 133999999999999999):  # PID reused by another python.exe
            self.assertFalse(drive.ours(st, "log"))
        with self.patches(self.ROW, None):  # can't read it: not ours
            self.assertFalse(drive.ours(st, "log"))
        with self.patches(self.ROW, 133000000000000000, boot="win-boot:1764090000"):  # rebooted
            self.assertFalse(drive.ours(st, "log"))
        with self.patches(self.ROW, 133000000000000000, boot="win-boot:1764000030"):  # clock drift: same boot
            self.assertTrue(drive.ours(st, "log"))
        with self.patches(self.NONE, 133000000000000000):
            self.assertFalse(drive.ours(st, "log"))

    def test_old_state_without_ctime_is_not_ours(self):
        with self.patches(self.ROW, 133000000000000000):
            self.assertFalse(drive.ours({"log_pid": 4242}, "log"))

    def test_stop_never_taskkills_unconfirmed_pid_and_clears_state(self):
        drive.STATE.write_text(json.dumps({"started": "2026-12-02 10:00:00", "start_hms": "10:00:00",
                                           "log": "logs/none.csv", "boot_id": "win-boot:1764000000",
                                           "log_pid": 4242, "log_ctime": 1}), encoding="utf-8")
        calls = []

        def fake_run(argv, **kw):
            calls.append(argv)
            return types.SimpleNamespace(stdout=self.ROW, returncode=0)

        with mock.patch("drive.IS_WIN", True), mock.patch("drive.subprocess.run", fake_run), \
                mock.patch("drive.proc_ctime", return_value=None), \
                mock.patch("drive.boot_id", return_value="win-boot:1764000000"):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                drive.stop(types.SimpleNamespace(no_notes=True, apply=False, model=None))
            st = drive.load()
            self.assertFalse(any(drive.ours(st, k) for k in ("log", "watch", "mic")))  # start not blocked
        self.assertFalse(any("taskkill" in a[0] for a in calls))
        self.assertIn("left alone", out.getvalue())
        self.assertNotIn("log_pid", st)
        self.assertNotIn("log_ctime", st)

    def test_start_records_creation_times(self):
        def fake_spawn(argv, out_path, stdin=False):
            if "--out" in argv:
                Path(argv[argv.index("--out") + 1]).write_text("t_s,wall\n" + "1,10:59:00\n" * 40)
            return 4242

        a = types.SimpleNamespace(mic=None, hours=0.01, no_watch=False, evap=False)
        with mock.patch("drive.spawn", fake_spawn), mock.patch("drive.alive", return_value=True), \
                mock.patch("drive.proc_ctime", return_value=133000000000000000), \
                mock.patch("drive.time.sleep"), mock.patch.dict(os.environ, {"OBD_PORT": "/dev/null-test"}):
            quiet(drive.start, a)
        st = drive.load()
        self.assertEqual((st["log_ctime"], st["watch_ctime"]), (133000000000000000, 133000000000000000))


# ------------------------------------------------------------------------------------------- #56
class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def time(self):
        return self.t

    def sleep(self, s):
        self.t += s


class FakeElm:
    def __init__(self):
        self.sent = []

    def cmd(self, c, wait=5.0):
        self.sent.append(c)
        return ["7E8 06 41 00 BE 3E B8 11"] if c == "0100" else ["OK"]

    def close(self):
        pass


class WaitForAdapter(unittest.TestCase):
    def test_keeps_waiting_while_port_is_up_but_adapter_unpowered(self):
        clock, elm = FakeClock(), FakeElm()
        answers = iter([None, None, None, elm])  # USB up, OBD plug not in the car yet, then plugged in

        def fake_open(verbose=True, give_up=True, errors=None):
            self.assertFalse(give_up, "a give_up=True open_adapter exits on the first silent pass")
            clock.t += 10  # one pass over the baud rates
            return next(answers)

        with mock.patch("obd_tool.find_ports", return_value=["/dev/cu.usbserial-TEST"]), \
                mock.patch("obd_tool.open_adapter", fake_open), mock.patch("obd_tool.time", clock), \
                mock.patch("obd_log.time", clock), contextlib.redirect_stdout(io.StringIO()):
            self.assertIs(obd_log.wait_for_car(300), elm)
        self.assertIn("0100", elm.sent)

    def test_still_gives_up_at_the_deadline(self):
        clock = FakeClock()

        def fake_open(verbose=True, give_up=True, errors=None):
            clock.t += 10
            return None

        with mock.patch("obd_tool.find_ports", return_value=["/dev/cu.usbserial-TEST"]), \
                mock.patch("obd_tool.open_adapter", fake_open), mock.patch("obd_tool.time", clock), \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit):
                obd_tool.wait_for_adapter(60)
        self.assertGreaterEqual(clock.t, 1060)

    def run_wait(self, exc, limit=60):
        clock = FakeClock()

        def fake_open(verbose=True, give_up=True, errors=None):
            clock.t += 1
            errors.append(("/dev/ttyUSB0", exc))
            return None

        out = io.StringIO()
        with mock.patch("obd_tool.find_ports", return_value=["/dev/ttyUSB0"]), \
                mock.patch("obd_tool.open_adapter", fake_open), mock.patch("obd_tool.time", clock), \
                contextlib.redirect_stdout(out):
            with self.assertRaises(SystemExit) as cm:
                obd_tool.wait_for_adapter(limit)
        return clock, out.getvalue(), str(cm.exception.code)

    @unittest.skipIf(os.name == "nt", "POSIX permission wording")
    def test_permission_denied_stops_now_with_dialout_hint(self):
        import serial
        ex = serial.SerialException(13, "could not open port /dev/ttyUSB0: [Errno 13] Permission denied")
        with mock.patch("obd_tool.sys.platform", "linux"):
            clock, out, msg = self.run_wait(ex)
        self.assertLess(clock.t, 1010, "waited out the deadline on a permission error")
        self.assertIn("dialout", msg)
        self.assertNotIn("OBD port", out + msg)

    def test_busy_port_is_reported_once_and_not_blamed_on_the_plug(self):
        import serial
        ex = serial.SerialException(16, "could not open port /dev/ttyUSB0: [Errno 16] Resource busy")
        clock, out, msg = self.run_wait(ex)
        self.assertEqual(out.count("can't open"), 1)
        self.assertIn("Another program may hold the port", out)
        self.assertNotIn("plug in the car", out)
        self.assertIn("busy", msg)


    def test_unplugged_mid_probe_keeps_waiting(self):
        import serial
        clock, elm = FakeClock(), FakeElm()
        state = {"n": 0}

        class GoneElm:  # the port opens, then the device vanishes (unplug / USB re-enumeration)
            def __init__(self, port, baud):
                self.s = mock.Mock()
                if state["n"] == 1:
                    self.s.write.side_effect = OSError(6, "Device not configured")

            def cmd(self, c, wait=5.0):
                raise serial.SerialException("device reports readiness to read but returned no data")

            def close(self):
                raise OSError("already gone")

        real_open = obd_tool.open_adapter

        def flaky_open(verbose=True, give_up=True, errors=None):
            state["n"] += 1
            clock.t += 5
            if state["n"] <= 2:
                with mock.patch("obd_tool.Elm", GoneElm):
                    return real_open(verbose, give_up, errors)
            return elm

        out = io.StringIO()
        with mock.patch("obd_tool.find_ports", return_value=["/dev/cu.usbserial-TEST"]), \
                mock.patch("obd_tool.open_adapter", flaky_open), mock.patch("obd_tool.time", clock), \
                mock.patch("obd_log.time", clock), contextlib.redirect_stdout(out):
            self.assertIs(obd_log.wait_for_car(300), elm)
        self.assertEqual(state["n"], 3)
        self.assertNotIn("Another program", out.getvalue())


if __name__ == "__main__":
    unittest.main()
