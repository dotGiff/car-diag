"""cloud sync (tools/cloud.py) against a local bare repo standing in for the private car-diag-devlog repo
(#104, #105): no network, no GitHub, no keys.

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
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import cloud  # noqa: E402

HAS_GIT = shutil.which("git") is not None


def git(*args, cwd=None):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd,
                          capture_output=True, text=True, check=True).stdout


@unittest.skipUnless(HAS_GIT, "git not installed")
class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.remote = t / "car-diag-devlog.git"
        git("init", "-q", "--bare", str(self.remote))
        git("symbolic-ref", "HEAD", "refs/heads/main", cwd=self.remote)
        self.clone = t / "work" / ".devlog-repo"
        self.vehicles = t / "vehicles"
        self.devlog = t / "devlog"
        self.car = self.vehicles / "2099-test-car"
        (self.car / "logs").mkdir(parents=True)
        (self.car / "profile.md").write_text("# test car\n", encoding="utf-8")
        (self.car / "logs" / "2099-01-01_test_drive_1200.csv").write_text("t_s,rpm\n0,800\n", encoding="utf-8")
        (self.car / "logs" / ".drive.json").write_text("{}", encoding="utf-8")   # dot-file: never pushed
        (self.car / ".cloud.json").write_text("{}", encoding="utf-8")
        (self.vehicles / "prospects" / "2099-01-01-a-b").mkdir(parents=True)   # prospects: not synced
        (self.vehicles / "prospects" / "2099-01-01-a-b" / "scorecard.json").write_text("{}")
        self.devlog.mkdir()
        (self.devlog / "2099-01-01.md").write_text("# devlog\n", encoding="utf-8")   # no profile.md here
        (self.devlog / "todo.md").write_text("- [ ] x\n", encoding="utf-8")
        self.env = {"CAR_DIAG_SYNC_REMOTE": str(self.remote), "CAR_DIAG_SYNC_CLONE": str(self.clone),
                    "CAR_DIAG_SYNC_KEY": "", "CAR_DIAG_VEHICLES": str(self.vehicles),
                    "CAR_DIAG_DEVLOG": str(self.devlog), "CAR_DIAG_CONFIG": str(t / "car-diag.json")}
        self.p = mock.patch.dict(os.environ, self.env)
        self.p.start()
        self.cfgp = mock.patch.object(cloud.pu, "CONFIG", t / "car-diag.json")
        self.cfgp.start()

    def tearDown(self):
        self.cfgp.stop()
        self.p.stop()
        self.tmp.cleanup()

    def s(self, **over):
        s = cloud.settings()
        s.update(over)
        return s

    def sync(self, **kw):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            r = cloud.sync(self.s(), **kw)
        return r, out.getvalue()

    def remote_files(self):
        out = subprocess.run(["git", "ls-tree", "-r", "--name-only", "main"], cwd=self.remote,
                             capture_output=True, text=True).stdout
        return sorted(out.split())

    def show(self, path):
        return git("show", f"main:{path}", cwd=self.remote)

    def cli(self, *args, cwd=None, env=None):
        e = dict(os.environ, **(env or {}))
        r = subprocess.run([sys.executable, str(ROOT / "tools" / "cloud.py"), *args], cwd=str(cwd or self.car),
                           env=e, capture_output=True, text=True, timeout=120)
        return r.returncode, r.stdout + r.stderr


class FirstSync(Base):
    def test_first_sync_pushes_devlog_and_profiles(self):
        r, out = self.sync()
        self.assertEqual(r, "pushed", out)
        self.assertEqual(self.remote_files(), [
            "devlog/2099-01-01.md", "devlog/todo.md",
            "profiles/2099-test-car/logs/2099-01-01_test_drive_1200.csv", "profiles/2099-test-car/profile.md"])
        self.assertEqual(self.show("profiles/2099-test-car/profile.md"), "# test car\n")

    def test_devlog_without_any_car_is_synced(self):  # #102: devlog/ has no profile.md
        shutil.rmtree(self.vehicles)
        r, _ = self.sync()
        self.assertEqual(r, "pushed")
        self.assertEqual(self.remote_files(), ["devlog/2099-01-01.md", "devlog/todo.md"])

    def test_commit_message(self):
        self.sync(message="devlog: 2099-01-01 drive 1200")
        self.assertEqual(git("log", "-1", "--format=%s", "main", cwd=self.remote).strip(),
                         "devlog: 2099-01-01 drive 1200")
        self.assertRegex(cloud.default_message(), r"^devlog: \d{4}-\d\d-\d\d \d{4}$")

    def test_second_sync_with_nothing_new_is_up_to_date(self):
        self.sync()
        n = git("rev-list", "--count", "main", cwd=self.remote)
        r, _ = self.sync()
        self.assertEqual(r, "up to date")
        self.assertEqual(git("rev-list", "--count", "main", cwd=self.remote), n)


class OverwriteInPlace(Base):
    def test_changed_file_is_overwritten_not_duplicated(self):  # #105
        self.sync()
        (self.car / "profile.md").write_text("# test car\nupdated\n", encoding="utf-8")
        (self.devlog / "todo.md").write_text("- [x] x\n", encoding="utf-8")
        r, _ = self.sync()
        self.assertEqual(r, "pushed")
        files = self.remote_files()
        self.assertEqual(len([f for f in files if f.endswith("profile.md")]), 1)
        self.assertEqual(len(files), 4)
        self.assertEqual(self.show("profiles/2099-test-car/profile.md"), "# test car\nupdated\n")
        hist = git("log", "--format=%H", "main", "--", "profiles/2099-test-car/profile.md", cwd=self.remote)
        self.assertEqual(len(hist.split()), 2)   # git keeps the history

    def test_files_pushed_from_elsewhere_are_never_deleted(self):
        self.sync()
        other = Path(self.tmp.name) / "other"
        git("clone", "-q", str(self.remote), str(other))
        (other / "profiles" / "2099-test-car" / "from-laptop.md").write_text("x\n")
        git("add", "-A", cwd=other)
        git("commit", "-qm", "laptop", cwd=other)
        git("push", "-q", "origin", "main", cwd=other)
        (self.car / "profile.md").write_text("# test car\nv2\n", encoding="utf-8")
        r, _ = self.sync()   # its clone is one commit behind: fetch, then push on top
        self.assertEqual(r, "pushed")
        self.assertIn("profiles/2099-test-car/from-laptop.md", self.remote_files())


class Queue(Base):
    def test_network_down_queues_then_retry_succeeds(self):  # #104/#105
        gone = self.remote.with_name("moved.git")
        self.remote.rename(gone)                         # "no network": the remote can't be reached
        r, out = self.sync(message="devlog: 2099-01-01 drive 1200")
        self.assertEqual(r, "queued")
        self.assertIn("queued", out)
        q = json.loads(cloud.state_paths(self.s())["queue"].read_text())
        self.assertEqual(q["message"], "devlog: 2099-01-01 drive 1200")
        rc, text = self.cli("pending")
        self.assertEqual(rc, cloud.PENDING_EXIT, text)
        gone.rename(self.remote)                          # back online
        r, _ = self.sync(if_queued=True)                  # the boot retry
        self.assertEqual(r, "pushed")
        self.assertFalse(cloud.state_paths(self.s())["queue"].exists())
        self.assertEqual(git("log", "-1", "--format=%s", "main", cwd=self.remote).strip(),
                         "devlog: 2099-01-01 drive 1200")   # the queued drive's message
        self.assertEqual(self.cli("pending")[0], 0)

    def test_if_queued_does_nothing_when_nothing_is_queued(self):
        r, _ = self.sync(if_queued=True)
        self.assertEqual(r, "idle")
        self.assertFalse(self.clone.exists())

    def test_busy_queues_and_the_running_sync_takes_it(self):
        paths = cloud.state_paths(self.s())
        paths["lock"].parent.mkdir(parents=True, exist_ok=True)
        paths["lock"].write_text(f"{os.getpid()} {__import__('time').time():.0f}\n")
        r, _ = self.sync()
        self.assertEqual(r, "busy")
        self.assertTrue(paths["queue"].exists())
        paths["lock"].unlink()
        r, _ = self.sync(if_queued=True)
        self.assertEqual(r, "pushed")

    def test_background_sync_returns_at_once_and_pushes(self):
        pid = cloud.spawn_background(self.s(), "devlog: 2099-01-01 drive 1200", self.car)
        self.assertGreater(pid, 0)
        os.waitpid(pid, 0) if os.name != "nt" else None
        self.assertIn("profiles/2099-test-car/profile.md", self.remote_files())


class Guard(Base):
    def test_public_repo_remote_is_refused(self):  # nothing from devlog/ or vehicles/ in dotGiff/car-diag
        for url in ("git@github.com:dotGiff/car-diag.git", "https://github.com/dotGiff/car-diag",
                    "git@github.com:dotGiff/car-diag-devlog-public.git", ""):
            with self.subTest(url=url), self.assertRaises(cloud.StateError):
                cloud.sync(self.s(remote=url, setup=bool(url)))
        self.assertTrue(cloud.is_devlog_remote("git@github.com:dotGiff/car-diag-devlog.git"))
        self.assertTrue(cloud.is_devlog_remote("https://github.com/dotGiff/car-diag-devlog"))
        self.assertEqual(self.remote_files(), [])

    def test_clone_whose_origin_was_changed_is_refused(self):
        self.sync()
        public = Path(self.tmp.name) / "car-diag.git"
        git("init", "-q", "--bare", str(public))
        git("remote", "set-url", "--push", "origin", str(public), cwd=self.clone)
        (self.devlog / "new.md").write_text("x\n")
        with self.assertRaises(cloud.StateError), contextlib.redirect_stdout(io.StringIO()):
            cloud.sync(self.s())
        self.assertEqual(subprocess.run(["git", "rev-parse", "-q", "--verify", "main"], cwd=public,
                                        capture_output=True).returncode, 1)   # nothing reached it

    def test_clone_that_is_not_its_own_repo_is_refused(self):  # e.g. a plain folder inside the public checkout
        outer = Path(self.tmp.name) / "public-checkout"
        (outer / ".devlog-repo").mkdir(parents=True)
        (outer / ".devlog-repo" / "x").write_text("x")
        git("init", "-q", str(outer))
        with self.assertRaises(cloud.StateError):
            cloud.sync(self.s(clone=outer / ".devlog-repo"))
        self.assertEqual(subprocess.run(["git", "rev-parse", "-q", "--verify", "HEAD"], cwd=outer,
                                        capture_output=True).returncode, 1)   # no commit in the outer repo

    def test_setup_refuses_a_non_devlog_remote_and_saves_a_good_one(self):
        with self.assertRaises(SystemExit):
            cloud.setup_cmd(mock.Mock(remote="git@github.com:dotGiff/car-diag.git", key=None, clone=None, max_mb=None))
        key = Path(self.tmp.name) / "key"
        key.write_text("not a real key")
        with contextlib.redirect_stdout(io.StringIO()):
            cloud.setup_cmd(mock.Mock(remote=None, key=str(key), clone=None, max_mb=None))
        cfg = json.loads(cloud.pu.CONFIG.read_text())["sync"]
        self.assertEqual(cfg, {"remote": cloud.DEFAULT_REMOTE, "key": str(key)})

    def test_deploy_key_goes_in_git_ssh_command(self):
        env = cloud.git_env(self.s(key="/k/deploy"))
        self.assertIn('-i "/k/deploy"', env["GIT_SSH_COMMAND"])
        self.assertIn("IdentitiesOnly=yes", env["GIT_SSH_COMMAND"])
        self.assertNotIn("GIT_SSH_COMMAND", cloud.git_env(self.s(key=None)))


class Pending(Base):
    """The exit-code contract pi/power.sh off relies on: 0 none, 3 pending, 4 only too big, 1 can't check."""

    def test_exit_codes(self):
        rc, out = self.cli("pending", "--all", "--quiet")
        self.assertEqual(rc, cloud.PENDING_EXIT, out)
        self.assertIn("devlog: 2 files", out)            # devlog is in the power-off check
        self.assertIn("2099-test-car: 2 files", out)
        self.assertNotIn(".drive.json", out)
        self.sync()
        rc, out = self.cli("pending", "--all", "--quiet")
        self.assertEqual((rc, out), (0, ""))
        (self.car / "logs" / "big.mka").write_bytes(b"\0" * 2_000_000)
        rc, out = self.cli("pending", "--all", env={"CAR_DIAG_CONFIG": self.write_cfg(max_mb=1)})
        self.assertEqual(rc, cloud.OVERSIZE_EXIT, out)
        self.assertIn("big.mka (2 MB)", out)
        (self.devlog / "new.md").write_text("x\n")
        rc, _ = self.cli("pending", "--all", env={"CAR_DIAG_CONFIG": self.write_cfg(max_mb=1)})
        self.assertEqual(rc, cloud.PENDING_EXIT)

    def write_cfg(self, **sync):
        p = Path(self.tmp.name) / "cfg2.json"
        p.write_text(json.dumps({"sync": sync}))
        return str(p)

    def test_not_set_up_or_broken_clone_cannot_check(self):
        rc, out = self.cli("pending", "--all", env={"CAR_DIAG_SYNC_REMOTE": ""})
        self.assertEqual(rc, 1, out)
        self.assertIn("not set up", out)
        self.clone.mkdir(parents=True)
        (self.clone / "junk").write_text("x")             # a folder, not a clone
        rc, out = self.cli("pending", "--all")
        self.assertEqual(rc, 1, out)

    def test_oversize_file_is_never_pushed(self):
        (self.car / "logs" / "big.mka").write_bytes(b"\0" * 2_000_000)
        self.sync()
        self.assertIn("profiles/2099-test-car/logs/big.mka", self.remote_files())   # 2 MB < 50 MB default
        s = self.s(max_mb=1)
        (self.car / "logs" / "bigger.mka").write_bytes(b"\1" * 2_000_000)
        with contextlib.redirect_stdout(io.StringIO()):
            cloud.sync(s)
        self.assertNotIn("profiles/2099-test-car/logs/bigger.mka", self.remote_files())
        c = {x["label"]: x for x in cloud.check(s)}
        self.assertEqual([x["rel"] for x in c["2099-test-car"]["oversize"]], ["logs/bigger.mka"])

    def test_json_for_one_car(self):
        rc, out = self.cli("pending", "--json")
        lines = [json.loads(x) for x in out.splitlines()]
        self.assertEqual(rc, cloud.PENDING_EXIT)
        self.assertEqual(lines[-1]["done"], True)
        self.assertIn({"target": "2099-test-car", "rel": "profile.md", "reason": "new"}, lines)
        self.assertIn({"target": "devlog", "rel": "todo.md", "reason": "new"}, lines)

    def test_status_lists_files_and_queue(self):
        rc, out = self.cli("status")
        self.assertEqual(rc, 0, out)
        self.assertIn("nothing pushed from this machine yet", out)
        self.assertIn("2099-test-car", out)
        self.assertIn("profile.md (new)", out)


@unittest.skipIf(os.name == "nt" or not shutil.which("bash"), "pi/power.sh is bash on the Pi")
class PowerOff(unittest.TestCase):
    """pi/power.sh off against a stub ./diag (exit code of `cloud pending --all`) and a stub systemctl."""

    def run_off(self, rc, *extra):
        with tempfile.TemporaryDirectory() as t:
            t = Path(t)
            (t / "pi").mkdir()
            shutil.copy(ROOT / "pi" / "power.sh", t / "pi" / "power.sh")
            (t / "diag").write_text(f'#!/usr/bin/env bash\n[ "$2" = cloud ] || exit 0\necho "devlog: 1 file"\nexit {rc}\n')
            (t / "bin").mkdir()
            (t / "bin" / "systemctl").write_text("#!/usr/bin/env bash\necho POWEROFF\n")
            for f in (t / "diag", t / "bin" / "systemctl"):
                f.chmod(0o755)
            r = subprocess.run(["bash", str(t / "pi" / "power.sh"), "off", *extra], capture_output=True, text=True,
                               env=dict(os.environ, PATH=f"{t / 'bin'}:{os.environ['PATH']}"), timeout=30)
            return r.returncode, r.stdout

    def test_contract(self):
        for rc, off in ((0, True), (cloud.OVERSIZE_EXIT, True), (cloud.PENDING_EXIT, False), (1, False)):
            with self.subTest(rc=rc):
                code, out = self.run_off(rc)
                self.assertEqual("POWEROFF" in out, off, out)
                if not off:
                    self.assertEqual(code, 1)
        code, out = self.run_off(cloud.PENDING_EXIT, "--anyway")
        self.assertIn("POWEROFF", out)
        self.assertIn("not in the car-diag-devlog repo", out)


if __name__ == "__main__":
    unittest.main()
