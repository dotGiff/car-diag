"""cloud plan/mark (tools/cloud.py) on a temp vehicle dir: no Google Drive calls.

Run: python -m unittest discover -s tests
"""
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import cloud  # noqa: E402


def plan(vdir):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        cloud.plan(vdir, cloud.MAX_MB)
    return [json.loads(x) for x in out.getvalue().splitlines()]


def quiet(fn, *a):
    with contextlib.redirect_stdout(io.StringIO()):
        return fn(*a)


class Mark(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.v = Path(self.tmp.name)
        (self.v / "profile.md").write_text("# test car\n", encoding="utf-8")
        (self.v / "logs").mkdir()
        self.log = self.v / "logs" / "drive.csv"
        self.log.write_text("t_s,rpm\n0,800\n", encoding="utf-8")
        quiet(cloud.mark, self.v, "", "top-id", None)
        quiet(cloud.mark, self.v, "logs", "logs-id", None)

    def tearDown(self):
        self.tmp.cleanup()

    def line(self, rel):
        return next(x for x in plan(self.v) if x.get("rel") == rel)

    def test_file_that_grew_after_plan_is_planned_again(self):  # issue #67
        planned = self.line("logs/drive.csv")
        self.log.write_text("t_s,rpm\n0,800\n1,810\n", encoding="utf-8")   # logger kept writing
        out = quiet(cloud.mark, self.v, "logs/drive.csv", "file-id", None, planned["sha256"])
        self.assertIsNone(out)
        st = json.loads((self.v / ".cloud.json").read_text(encoding="utf-8"))
        self.assertEqual(st["files"]["logs/drive.csv"]["sha256"], planned["sha256"])
        again = self.line("logs/drive.csv")
        self.assertEqual(again["action"], "update")
        self.assertEqual(again["id"], "file-id")

    def test_unchanged_file_is_up_to_date_after_mark(self):
        for x in plan(self.v):
            if x["action"] == "create":
                quiet(cloud.mark, self.v, x["rel"], "id-" + x["rel"], None, x["ref"])   # the ref works too
        self.assertEqual([x["action"] for x in plan(self.v)], ["none"])

    def test_file_mark_without_planned_hash_is_refused(self):  # issue #67
        for sha in (None, "", "abc"):
            with self.subTest(sha=sha), self.assertRaises(SystemExit):
                quiet(cloud.mark, self.v, "logs/drive.csv", "file-id", None, sha)
        st = json.loads((self.v / ".cloud.json").read_text(encoding="utf-8"))
        self.assertNotIn("logs/drive.csv", st.get("files", {}))


def make_vehicle(vdir, folder=True):
    vdir.mkdir(parents=True, exist_ok=True)
    (vdir / "profile.md").write_text("# test car\n", encoding="utf-8")
    (vdir / "scans").mkdir(exist_ok=True)
    (vdir / "logs").mkdir(exist_ok=True)
    if folder:
        quiet(cloud.mark, vdir, "", "top-" + vdir.name, None)
        quiet(cloud.mark, vdir, "scans", "scans-" + vdir.name, None)
        quiet(cloud.mark, vdir, "logs", "logs-" + vdir.name, None)
    return vdir


BIG = 10_600_000   # over cloud.MAX_MB, shows as "11 MB" (sparse: nothing written)


def big(p, size=BIG):
    with open(p, "ab") as f:
        f.truncate(size)
    return p


def upload_all(vdir):
    """What Claude does after a plan: upload each file and mark it with the plan line's sha256."""
    for x in plan(vdir):
        if x["action"] in ("create", "update"):
            quiet(cloud.mark, vdir, x["rel"], "id-" + x["rel"], None, x["sha256"])


class Pending(unittest.TestCase):  # issue #84
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "vehicles"
        self.v = make_vehicle(self.root / "2012-test-car")
        (self.v / "scans" / "scan_2026-12-01.md").write_text("# scan\n", encoding="utf-8")
        (self.v / "logs" / "2026-12-01_test_drive_0900.csv").write_text("t_s,rpm\n0,800\n", encoding="utf-8")
        upload_all(self.v)

    def tearDown(self):
        self.tmp.cleanup()

    def test_fully_uploaded_vehicle_has_nothing_pending(self):
        self.assertEqual(cloud.pending(self.v), [])
        self.assertIn("up to date", cloud.pending_line(self.v))

    def test_unmarked_file_is_pending_as_new(self):
        (self.v / "scans" / "scan_2026-12-02.md").write_text("# newest scan\n", encoding="utf-8")
        got = cloud.pending(self.v)
        self.assertEqual([(x["rel"], x["reason"]) for x in got], [("scans/scan_2026-12-02.md", "new")])
        self.assertIn("1 file", cloud.pending_line(self.v))

    def test_changed_file_is_pending_as_changed(self):
        log = self.v / "logs" / "2026-12-01_test_drive_0900.csv"
        log.write_text("t_s,rpm\n0,800\n1,810\n", encoding="utf-8")   # grew after it was uploaded
        got = cloud.pending(self.v)
        self.assertEqual([(x["rel"], x["reason"]) for x in got], [("logs/2026-12-01_test_drive_0900.csv", "changed")])

    def test_marked_after_growth_mid_plan_stays_pending(self):  # #67 + #84: the plan's hash, not the file's
        log = self.v / "logs" / "2026-12-02_test_drive_1700.csv"
        log.write_text("t_s,rpm\n0,800\n", encoding="utf-8")
        line = next(x for x in plan(self.v) if x.get("rel") == "logs/2026-12-02_test_drive_1700.csv")
        log.write_text("t_s,rpm\n0,800\n1,820\n", encoding="utf-8")
        quiet(cloud.mark, self.v, line["rel"], "id-x", None, line["sha256"])
        self.assertEqual([x["reason"] for x in cloud.pending(self.v)], ["changed"])

    def test_pending_matches_plan(self):
        (self.v / "scans" / "scan_2026-12-02.md").write_text("# newest scan\n", encoding="utf-8")
        (self.v / "logs" / "2026-12-01_test_drive_0900.csv").write_text("t_s\n0\n1\n", encoding="utf-8")
        planned = sorted(x["rel"] for x in plan(self.v) if x["action"] in ("create", "update"))
        self.assertEqual(sorted(x["rel"] for x in cloud.pending(self.v)), planned)

    def test_drive_vehicles_finds_only_those_with_a_drive_folder(self):
        prospect = make_vehicle(self.root / "prospects" / "2026-12-01-2014-test-wagon")
        make_vehicle(self.root / "2009-never-uploaded", folder=False)
        found = [p.relative_to(self.root).as_posix() for p in cloud.drive_vehicles(self.root)]
        self.assertEqual(found, ["2012-test-car", "prospects/2026-12-01-2014-test-wagon"])
        self.assertTrue(cloud.has_folder(prospect))
        self.assertFalse(cloud.has_folder(self.root / "2009-never-uploaded"))

    def test_no_drive_folder_line_says_so(self):
        v = make_vehicle(self.root / "2009-never-uploaded", folder=False)
        self.assertIn("no Drive folder", cloud.pending_line(v))


class PendingCli(unittest.TestCase):  # issue #84: what pi/power.sh calls
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "vehicles"
        self.v = make_vehicle(self.root / "2012-test-car")
        (self.v / "scans" / "scan_2026-12-01.md").write_text("# scan\n", encoding="utf-8")
        upload_all(self.v)

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, *args):
        return subprocess.run([sys.executable, str(ROOT / "tools" / "cloud.py"), "pending", *args],
                              cwd=self.tmp.name, capture_output=True, text=True,
                              env=dict(os.environ, CAR_DIAG_VOICE="0"))

    def test_all_uploaded_exits_0(self):
        r = self.run_cli("--all", "--vehicles", str(self.root))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_pending_exits_3_and_lists_files(self):
        (self.v / "scans" / "scan_2026-12-02.md").write_text("# newest\n", encoding="utf-8")
        (self.v / "scans" / "scan_2026-12-01.md").write_text("# scan, edited\n", encoding="utf-8")
        r = self.run_cli("--all", "--vehicles", str(self.root))
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("2012-test-car: 2 files", r.stdout)
        self.assertIn("scans/scan_2026-12-02.md (new)", r.stdout)
        self.assertIn("scans/scan_2026-12-01.md (changed)", r.stdout)

    def test_one_vehicle_from_its_dir(self):
        (self.v / "logs" / "x.csv").write_text("t\n", encoding="utf-8")
        r = subprocess.run([sys.executable, str(ROOT / "tools" / "cloud.py"), "pending"], cwd=self.v,
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("logs/x.csv (new)", r.stdout)


class CorruptState(unittest.TestCase):  # review #1: a state file that can't be read is an error, never "empty"
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "vehicles"
        self.v = make_vehicle(self.root / "2012-test-car")
        (self.v / "scans" / "scan_2026-12-01.md").write_text("# scan\n", encoding="utf-8")
        upload_all(self.v)
        self.state = self.v / ".cloud.json"

    def tearDown(self):
        if self.state.exists():
            self.state.chmod(0o644)
        self.tmp.cleanup()

    def cli(self, *args, cwd=None):
        return subprocess.run([sys.executable, str(ROOT / "tools" / "cloud.py"), *args], cwd=cwd or self.v,
                              capture_output=True, text=True)

    def corrupt(self):
        self.state.write_text("{not json", encoding="utf-8")

    def test_invalid_json_is_an_error(self):
        self.corrupt()
        with self.assertRaises(cloud.StateError):
            cloud.pending(self.v)
        with self.assertRaises(cloud.StateError):
            cloud.pending_line(self.v)
        r = self.cli("pending", "--all", "--vehicles", str(self.root))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("2012-test-car/.cloud.json", r.stdout + r.stderr)

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), "chmod 000 (POSIX, not root)")
    def test_unreadable_state_is_an_error(self):
        self.state.chmod(0)
        r = self.cli("pending", "--all", "--vehicles", str(self.root))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(".cloud.json", r.stdout + r.stderr)

    def test_plan_mark_status_and_car_file_refuse_and_keep_the_file(self):
        self.corrupt()
        for args in (["plan"], ["mark", "scans", "x"], ["mark", "scans/scan_2026-12-01.md", "x", "--sha256", "0" * 64],
                     ["status"], ["car-file", "doc-id", "https://docs.google.com/x"]):
            with self.subTest(args=args):
                r = self.cli(*args)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn(".cloud.json", r.stdout + r.stderr)
                self.assertEqual(self.state.read_text(encoding="utf-8"), "{not json")

    def test_missing_vehicles_dir_is_an_error(self):  # review #3
        r = self.cli("pending", "--all", "--vehicles", str(Path(self.tmp.name) / "nope"))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("nope", r.stdout + r.stderr)

    def test_uploads_but_no_top_folder_exits_1(self):  # review round 2
        st = json.loads(self.state.read_text(encoding="utf-8"))
        del st["folders"][""]
        self.state.write_text(json.dumps(st), encoding="utf-8")
        with self.assertRaises(cloud.StateError):
            cloud.drive_vehicles(self.root)
        r = self.cli("pending", "--all", "--vehicles", str(self.root))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("has uploads but no top Drive folder", r.stdout + r.stderr)
        self.assertIn("2012-test-car/.cloud.json", r.stdout + r.stderr)

    def test_empty_state_is_named_not_dropped(self):  # review round 2
        other = make_vehicle(self.root / "2009-empty-state", folder=False)
        (other / ".cloud.json").write_text("{}", encoding="utf-8")
        r = self.cli("pending", "--all", "--quiet", "--vehicles", str(self.root))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("2009-empty-state: no Drive folder yet", r.stdout)

    def test_no_state_file_is_still_fine(self):
        self.state.unlink()
        self.assertFalse(cloud.has_folder(self.v))
        self.assertEqual([x["reason"] for x in cloud.pending(self.v)], ["new"] * len(cloud.pending(self.v)))


class Oversize(unittest.TestCase):  # review #2: over MAX_MB never uploads, so say so instead of hiding it
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "vehicles"
        self.v = make_vehicle(self.root / "2012-test-car")
        (self.v / "scans" / "scan_2026-12-01.md").write_text("# scan\n", encoding="utf-8")
        upload_all(self.v)

    def tearDown(self):
        self.tmp.cleanup()

    def cli(self, *args):
        return subprocess.run([sys.executable, str(ROOT / "tools" / "cloud.py"), "pending", *args], cwd=self.v,
                              capture_output=True, text=True)

    def test_oversize_is_its_own_group_not_pending(self):
        big(self.v / "logs" / "drive_memo.mka")
        c = cloud.check(self.v)
        self.assertEqual(c["pending"], [])
        self.assertEqual([(x["rel"], x["size"]) for x in c["oversize"]], [("logs/drive_memo.mka", BIG)])

    def test_uploaded_file_that_grew_past_the_limit_is_oversize_not_up_to_date(self):
        memo = self.v / "logs" / "drive_memo.mka"
        memo.write_bytes(b"short")
        upload_all(self.v)
        self.assertEqual(cloud.check(self.v)["oversize"], [])
        big(memo)
        c = cloud.check(self.v)
        self.assertEqual(c["pending"], [])
        self.assertEqual([x["rel"] for x in c["oversize"]], ["logs/drive_memo.mka"])

    def test_cli_only_oversize_exits_4_with_size(self):
        big(self.v / "logs" / "drive_memo.mka")
        r = self.cli()
        self.assertEqual(r.returncode, cloud.OVERSIZE_EXIT, r.stdout + r.stderr)
        self.assertIn("too big to upload (1): logs/drive_memo.mka (11 MB)", r.stdout)

    def test_cli_pending_and_oversize_exits_3_and_lists_both(self):
        big(self.v / "logs" / "drive_memo.mka")
        (self.v / "logs" / "drive.csv").write_text("t\n", encoding="utf-8")
        r = self.cli()
        self.assertEqual(r.returncode, cloud.PENDING_EXIT, r.stdout + r.stderr)
        self.assertIn("logs/drive.csv (new)", r.stdout)
        self.assertIn("too big to upload (1)", r.stdout)

    def test_pending_line_counts_oversize_recordings(self):
        big(self.v / "logs" / "drive_memo.mka")
        self.assertIn("1 recording too big to upload, copy it by hand", cloud.pending_line(self.v))
        (self.v / "logs" / "drive.csv").write_text("t\n", encoding="utf-8")
        line = cloud.pending_line(self.v)
        self.assertIn("1 file new or changed", line)
        self.assertIn(" · 1 recording too big to upload, copy it by hand", line)

    def test_plan_still_skips_oversize(self):
        big(self.v / "logs" / "drive_memo.mka")
        skips = [x for x in plan(self.v) if x["action"] == "skip"]
        self.assertEqual(skips[0]["rel"], ["logs/drive_memo.mka"])


BASH = shutil.which("bash")


@unittest.skipUnless(os.name != "nt" and BASH, "pi/power.sh is bash")
class PowerOff(unittest.TestCase):  # issue #84: never really powers off: systemctl is a stub on PATH
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.root = t / "vehicles"
        self.v = make_vehicle(self.root / "2012-test-car")
        (self.v / "scans" / "scan_2026-12-01.md").write_text("# scan\n", encoding="utf-8")
        upload_all(self.v)
        make_vehicle(self.root / "2009-never-uploaded", folder=False)   # no Drive folder: not checked
        (self.root / "2009-never-uploaded" / "scans" / "scan.md").write_text("x\n", encoding="utf-8")
        self.bin = t / "bin"
        self.bin.mkdir()
        self.calls = t / "systemctl.calls"
        stub = self.bin / "systemctl"
        stub.write_text(f'#!/bin/sh\necho "$@" >> "{self.calls}"\n', encoding="utf-8")
        stub.chmod(0o755)

    def tearDown(self):
        self.tmp.cleanup()

    def power(self, *args):
        env = dict(os.environ, CAR_DIAG_VOICE="0", CAR_DIAG_VEHICLES=str(self.root),
                   PATH=f"{self.bin}{os.pathsep}{os.environ.get('PATH', '')}")
        return subprocess.run([BASH, str(ROOT / "pi" / "power.sh"), *args], capture_output=True, text=True,
                              env=env, timeout=60)

    def systemctl_calls(self):
        return self.calls.read_text(encoding="utf-8").split("\n")[:-1] if self.calls.exists() else []

    def test_nothing_pending_powers_off_as_today(self):
        r = self.power("off")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout, "Shutting down. Unplug when the green light stops blinking.\n")
        self.assertEqual(self.systemctl_calls(), ["poweroff --no-ask-password"])

    def test_pending_files_are_listed_and_power_off_refused(self):
        (self.v / "logs" / "2026-12-02_test_drive_1700.csv").write_text("t_s\n0\n", encoding="utf-8")
        r = self.power("off")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.systemctl_calls(), [], "powered off with files still pending")
        self.assertIn("logs/2026-12-02_test_drive_1700.csv (new)", r.stdout)
        self.assertIn("2012-test-car: 1 file", r.stdout)
        self.assertIn("--anyway", r.stdout)
        self.assertNotIn("2009-never-uploaded", r.stdout)

    def test_anyway_powers_off_with_pending_files(self):
        (self.v / "logs" / "2026-12-02_test_drive_1700.csv").write_text("t_s\n0\n", encoding="utf-8")
        r = self.power("off", "--anyway")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.systemctl_calls(), ["poweroff --no-ask-password"])
        self.assertIn("logs/2026-12-02_test_drive_1700.csv", r.stdout)   # still says what it leaves behind

    def test_failed_check_refuses_too(self):  # never a false "nothing pending"
        for bad in (json.dumps({"folders": {"": {"id": "top"}}, "files": "broken"}), "{not json"):
            with self.subTest(bad=bad):
                (self.v / ".cloud.json").write_text(bad, encoding="utf-8")
                r = self.power("off")
                self.assertNotEqual(r.returncode, 0)
                self.assertEqual(self.systemctl_calls(), [])
                self.assertIn("couldn't check", r.stdout)
                self.assertIn("--anyway", r.stdout)

    def test_missing_vehicles_dir_refuses(self):  # review #3
        shutil.rmtree(self.root)
        r = self.power("off")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.systemctl_calls(), [])
        self.assertIn("couldn't check", r.stdout)

    def test_no_drive_folder_anywhere_says_so_then_powers_off(self):  # review #3
        shutil.rmtree(self.v)
        r = self.power("off")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("no vehicle has a Drive folder", r.stdout)
        self.assertEqual(self.systemctl_calls(), ["poweroff --no-ask-password"])

    def test_anyway_with_failed_check_says_couldnt_check(self):  # review minor
        (self.v / ".cloud.json").write_text("{not json", encoding="utf-8")
        r = self.power("off", "--anyway")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("couldn't check", r.stdout)
        self.assertNotIn("Left on the Pi", r.stdout)
        self.assertEqual(self.systemctl_calls(), ["poweroff --no-ask-password"])

    def test_only_oversize_files_are_shown_but_do_not_block(self):  # review #2
        big(self.v / "logs" / "2026-12-02_test_drive_1700_memo.mka")
        r = self.power("off")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("too big to upload (1)", r.stdout)
        self.assertIn("logs/2026-12-02_test_drive_1700_memo.mka", r.stdout)
        self.assertEqual(self.systemctl_calls(), ["poweroff --no-ask-password"])

    def test_pending_plus_oversize_refuses_and_lists_both(self):  # review #2
        big(self.v / "logs" / "2026-12-02_test_drive_1700_memo.mka")
        (self.v / "logs" / "2026-12-02_test_drive_1700.csv").write_text("t_s\n0\n", encoding="utf-8")
        r = self.power("off")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.systemctl_calls(), [])
        self.assertIn("logs/2026-12-02_test_drive_1700.csv (new)", r.stdout)
        self.assertIn("too big to upload (1)", r.stdout)

    def test_symlinked_vehicle_dir_with_pending_files_refuses(self):  # review round 2
        elsewhere = make_vehicle(Path(self.tmp.name) / "usb" / "2015-linked-car")
        (elsewhere / "logs" / "2026-12-02_test_drive_1700.csv").write_text("t_s\n0\n", encoding="utf-8")
        (self.root / "2015-linked-car").symlink_to(elsewhere, target_is_directory=True)
        (self.root / "prospects").mkdir()
        (self.root / "prospects" / "loop").symlink_to(self.root, target_is_directory=True)   # a cycle: no hang
        r = self.power("off")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.systemctl_calls(), [])
        self.assertIn("2015-linked-car: 2 files", r.stdout)   # never uploaded: profile.md + the log
        self.assertIn("logs/2026-12-02_test_drive_1700.csv (new)", r.stdout)
        self.assertEqual(r.stdout.count("2012-test-car"), 0)   # the loop didn't list the real car twice

    def test_state_with_uploads_but_no_top_folder_refuses(self):  # review round 2
        st = json.loads((self.v / ".cloud.json").read_text(encoding="utf-8"))
        del st["folders"][""]
        (self.v / ".cloud.json").write_text(json.dumps(st), encoding="utf-8")
        r = self.power("off")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.systemctl_calls(), [])
        self.assertIn("couldn't check", r.stdout)
        self.assertIn("no top Drive folder", r.stdout)

    def test_empty_state_names_the_car_then_powers_off(self):  # review round 2
        shutil.rmtree(self.v)
        (self.root / "2009-never-uploaded" / ".cloud.json").write_text("{}", encoding="utf-8")
        r = self.power("off")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("2009-never-uploaded", r.stdout)
        self.assertIn("no Drive folder yet", r.stdout)
        self.assertEqual(self.systemctl_calls(), ["poweroff --no-ask-password"])

    def test_reboot_is_unchanged(self):
        (self.v / "logs" / "2026-12-02_test_drive_1700.csv").write_text("t_s\n0\n", encoding="utf-8")
        r = self.power("reboot")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.systemctl_calls(), ["reboot --no-ask-password"])


if __name__ == "__main__":
    unittest.main()
