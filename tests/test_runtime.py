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

        def fake_open(verbose=True, give_up=True):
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

        def fake_open(verbose=True, give_up=True):
            clock.t += 10
            return None

        with mock.patch("obd_tool.find_ports", return_value=["/dev/cu.usbserial-TEST"]), \
                mock.patch("obd_tool.open_adapter", fake_open), mock.patch("obd_tool.time", clock), \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit):
                obd_tool.wait_for_adapter(60)
        self.assertGreaterEqual(clock.t, 1060)


if __name__ == "__main__":
    unittest.main()
