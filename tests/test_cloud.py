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
        git("push", "-q", "origin", "HEAD:main", cwd=other)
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
                    "git@github.com:dotGiff/car-diag-devlog-public.git",
                    "git@github.com:someone-else/car-diag-devlog.git", ""):
            with self.subTest(url=url), self.assertRaises(cloud.StateError):
                cloud.sync(self.s(remote=url, setup=bool(url), key=str(self.fake_key())))
        self.assertTrue(cloud.is_devlog_remote("git@github.com:dotGiff/car-diag-devlog.git"))
        self.assertTrue(cloud.is_devlog_remote("https://github.com/dotGiff/car-diag-devlog"))
        self.assertTrue(cloud.is_devlog_remote("ssh://git@github.com/dotgiff/car-diag-devlog.git"))
        self.assertFalse(cloud.is_devlog_remote("git@github.com:someone-else/car-diag-devlog.git"))
        self.assertTrue(cloud.is_devlog_remote("git@github.com:me/car-diag-devlog.git", owner="me"))
        self.assertTrue(cloud.is_devlog_remote("/srv/git/car-diag-devlog.git"))   # local / test remotes: name only
        self.assertEqual(self.remote_files(), [])

    def fake_key(self):
        k = Path(self.tmp.name) / "key"
        k.write_text("not a real key")
        return k

    def test_github_without_a_deploy_key_is_refused(self):  # never the user's own SSH identity
        with self.assertRaises(cloud.StateError) as cm:
            cloud.sync(self.s(remote="git@github.com:dotGiff/car-diag-devlog.git", key=None))
        self.assertIn("deploy key", str(cm.exception))

    def test_clone_whose_push_url_was_changed_is_refused(self):
        self.sync()
        public = Path(self.tmp.name) / "car-diag.git"
        git("init", "-q", "--bare", str(public))
        git("remote", "set-url", "--push", "origin", str(public), cwd=self.clone)
        (self.devlog / "new.md").write_text("x\n")
        r, out = self.sync()
        self.assertEqual(r, "failed", out)
        self.assertIn("not the car-diag-devlog repo", out)
        self.assertEqual(subprocess.run(["git", "rev-parse", "-q", "--verify", "main"], cwd=public,
                                        capture_output=True).returncode, 1)   # nothing reached it

    def test_more_than_one_push_url_is_refused(self):  # `git push origin` would push to all of them
        self.sync()
        other = Path(self.tmp.name) / "x" / "car-diag-devlog.git"
        git("init", "-q", "--bare", str(other))
        git("remote", "set-url", "--add", "--push", "origin", str(self.remote), cwd=self.clone)
        git("remote", "set-url", "--add", "--push", "origin", str(other), cwd=self.clone)
        (self.devlog / "new.md").write_text("x\n")
        r, out = self.sync()
        self.assertEqual(r, "failed")
        self.assertIn("one push URL", out)
        self.assertNotIn("devlog/new.md", self.remote_files())

    def test_clone_that_is_not_its_own_repo_is_refused(self):  # e.g. a plain folder inside the public checkout
        outer = Path(self.tmp.name) / "public-checkout"
        (outer / ".devlog-repo").mkdir(parents=True)
        (outer / ".devlog-repo" / "x").write_text("x")
        git("init", "-q", str(outer))
        r, out = self.sync_s(self.s(clone=outer / ".devlog-repo"))
        self.assertEqual(r, "failed")
        self.assertEqual(subprocess.run(["git", "rev-parse", "-q", "--verify", "HEAD"], cwd=outer,
                                        capture_output=True).returncode, 1)   # no commit in the outer repo

    def sync_s(self, s):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            return cloud.sync(s), out.getvalue()

    def test_clone_inside_this_repo_must_be_git_ignored(self):
        with self.assertRaises(cloud.StateError) as cm:
            cloud.require(self.s(clone=ROOT / "tools" / "devlog-clone"))
        self.assertIn("not git-ignored", str(cm.exception))
        cloud.require(self.s(clone=ROOT / ".devlog-repo"))   # the default is ignored (.devlog-repo*)

    def test_setup_refuses_a_non_devlog_remote_and_saves_a_good_one(self):
        args = dict(remote=None, key=None, clone=None, max_mb=None, owner=None, include_media=False)
        with self.assertRaises(SystemExit):
            cloud.setup_cmd(mock.Mock(**{**args, "remote": "git@github.com:dotGiff/car-diag.git"}))
        with self.assertRaises(SystemExit):   # github.com needs a deploy key
            cloud.setup_cmd(mock.Mock(**args))
        key = self.fake_key()
        with contextlib.redirect_stdout(io.StringIO()):
            cloud.setup_cmd(mock.Mock(**{**args, "key": str(key), "owner": "someone"}))
        cfg = json.loads(cloud.pu.CONFIG.read_text())["sync"]
        self.assertEqual(cfg, {"remote": "git@github.com:someone/car-diag-devlog.git", "owner": "someone",
                               "key": str(key)})

    def test_ssh_is_batch_mode_with_the_deploy_key_and_pinned_host_keys(self):
        gh = "git@github.com:dotGiff/car-diag-devlog.git"
        env = cloud.git_env(self.s(key="/k/deploy", remote=gh))["GIT_SSH_COMMAND"]
        for part in ('-i "/k/deploy"', "IdentitiesOnly=yes", "BatchMode=yes", "StrictHostKeyChecking=yes",
                     f'UserKnownHostsFile="{cloud.KNOWN_HOSTS}"'):
            self.assertIn(part, env)
        self.assertNotIn("accept-new", env)
        self.assertIn("BatchMode=yes", cloud.git_env(self.s(key=None))["GIT_SSH_COMMAND"])
        self.assertIn("github.com ssh-ed25519 ", cloud.KNOWN_HOSTS.read_text())


class Pending(Base):
    """The exit-code contract pi/power.sh off relies on: 0 none (or not set up), 3 pending, 4 only never-pushed
    files, 1 set up but can't check."""

    def test_exit_codes(self):
        rc, out = self.cli("pending", "--all", "--quiet")
        self.assertEqual(rc, cloud.PENDING_EXIT, out)
        self.assertIn("devlog: 2 files", out)            # devlog is in the power-off check
        self.assertIn("2099-test-car: 2 files", out)
        self.assertNotIn(".drive.json", out)
        self.sync()
        rc, out = self.cli("pending", "--all", "--quiet")
        self.assertEqual((rc, out), (0, ""))
        (self.car / "logs" / "memo.mka").write_bytes(b"\0" * 2000)
        rc, out = self.cli("pending", "--all")
        self.assertEqual(rc, cloud.OVERSIZE_EXIT, out)
        self.assertIn("memo.mka (2 kB, audio/video)", out)
        (self.devlog / "new.md").write_text("x\n")
        rc, _ = self.cli("pending", "--all")
        self.assertEqual(rc, cloud.PENDING_EXIT)

    def write_cfg(self, **sync):
        p = Path(self.tmp.name) / "cfg2.json"
        p.write_text(json.dumps({"sync": sync}))
        return str(p)

    def test_not_set_up_is_a_note_and_a_broken_clone_cannot_check(self):
        rc, out = self.cli("pending", "--all", env={"CAR_DIAG_SYNC_REMOTE": ""})
        self.assertEqual(rc, 0, out)
        self.assertIn("not set up, so nothing here is backed up", out)
        rc, out = self.cli("pending", "--json", env={"CAR_DIAG_SYNC_REMOTE": ""})
        self.assertEqual(json.loads(out)["setup"], False)
        self.clone.mkdir(parents=True)
        (self.clone / "junk").write_text("x")             # set up, but a folder, not a clone
        rc, out = self.cli("pending", "--all")
        self.assertEqual(rc, 1, out)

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
        self.assertIn("nothing pushed or fetched here yet", out)
        self.assertIn("2099-test-car", out)
        self.assertIn("profile.md (new)", out)


class LargeFiles(Base):
    def test_audio_video_skipped_by_default_and_opt_in(self):
        (self.car / "logs" / "memo.mka").write_bytes(b"\0" * 2000)
        self.sync()
        self.assertNotIn("profiles/2099-test-car/logs/memo.mka", self.remote_files())
        c = {x["label"]: x for x in cloud.classify(self.s())}
        self.assertEqual([(x["rel"], x["why"]) for x in c["2099-test-car"]["oversize"]], [("logs/memo.mka", "audio/video")])
        with contextlib.redirect_stdout(io.StringIO()):
            cloud.sync(self.s(include_media=True))
        self.assertIn("profiles/2099-test-car/logs/memo.mka", self.remote_files())

    def test_over_the_size_limit_never_pushed(self):
        (self.car / "photo.jpg").write_bytes(b"\1" * 2_000_000)
        with contextlib.redirect_stdout(io.StringIO()):
            cloud.sync(self.s(max_mb=1))
        self.assertNotIn("profiles/2099-test-car/photo.jpg", self.remote_files())
        self.assertEqual(cloud.MAX_MB, 10)

    def test_text_goes_first_in_its_own_commit(self):
        (self.car / "photo.jpg").write_bytes(b"\1" * 1000)
        self.sync(message="devlog: 2099-01-01 drive 1200")
        subjects = git("log", "--format=%s", "main", cwd=self.remote).splitlines()
        self.assertEqual(subjects, ["devlog: 2099-01-01 drive 1200 (other files)", "devlog: 2099-01-01 drive 1200"])
        first = git("show", "--name-only", "--format=", "main~1", cwd=self.remote).split()
        self.assertNotIn("profiles/2099-test-car/photo.jpg", first)
        self.assertIn("devlog/todo.md", first)

    def test_slow_binary_push_does_not_hold_back_the_text(self):
        (self.car / "photo.jpg").write_bytes(b"\1" * 1000)
        real = cloud.git

        def flaky(s, *args, **kw):
            if args[0] == "push" and "(other files)" in git("log", "-1", "--format=%s", args[3].split(":")[0],
                                                             cwd=self.clone):
                raise cloud.NetError("git push timed out after 60 s")
            return real(s, *args, **kw)
        with mock.patch("cloud.git", side_effect=flaky):
            r, _ = self.sync()
        self.assertEqual(r, "queued")
        self.assertIn("devlog/todo.md", self.remote_files())
        self.assertNotIn("profiles/2099-test-car/photo.jpg", self.remote_files())
        r, _ = self.sync(if_queued=True)
        self.assertIn("profiles/2099-test-car/photo.jpg", self.remote_files())


class EditedElsewhere(Base):
    """#105 "reads and writes": a phone session's or the laptop's newer file is never reverted."""

    def push_from_elsewhere(self, rel, text):
        other = Path(self.tmp.name) / "other"
        if not other.exists():
            git("clone", "-q", str(self.remote), str(other))
        subprocess.run(["git", "pull", "-q"], cwd=other, capture_output=True)   # nothing to pull from an empty repo
        f = other / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
        git("add", "-A", cwd=other)
        git("commit", "-qm", "elsewhere", cwd=other)
        git("push", "-q", "origin", "HEAD:main", cwd=other)

    def test_newer_remote_file_is_not_reverted_or_pending_and_pull_brings_it(self):
        self.sync()
        self.push_from_elsewhere("profiles/2099-test-car/profile.md", "# test car\nfrom the phone\n")
        self.push_from_elsewhere("profiles/2099-test-car/car-file.md", "# car file\n")
        (self.devlog / "todo.md").write_text("- [x] x\n")     # something else to push
        r, _ = self.sync()
        self.assertEqual(r, "pushed")
        self.assertEqual(self.show("profiles/2099-test-car/profile.md"), "# test car\nfrom the phone\n")
        rc, out = self.cli("pending", "--all")
        self.assertEqual(rc, 0, out)                          # someone else's push is not "pending" here
        rc, out = self.cli("status")
        self.assertIn("profile.md (changed elsewhere: `cloud pull`)", out)
        self.assertIn("car-file.md (new elsewhere: `cloud pull`)", out)
        with contextlib.redirect_stdout(io.StringIO()):
            n, conflicts = cloud.pull(self.s())
        self.assertEqual((n, conflicts), (2, []))
        self.assertEqual((self.car / "profile.md").read_text(), "# test car\nfrom the phone\n")
        self.assertEqual((self.car / "car-file.md").read_text(), "# car file\n")
        r, _ = self.sync()
        self.assertEqual(r, "up to date")

    def test_changed_on_both_sides_is_a_conflict_never_overwritten(self):
        self.sync()
        self.push_from_elsewhere("profiles/2099-test-car/profile.md", "# test car\nfrom the laptop\n")
        (self.car / "profile.md").write_text("# test car\nfrom the Pi\n")
        (self.devlog / "todo.md").write_text("- [x] x\n")
        r, out = self.sync()
        self.assertIn("1 conflict(s) left alone", out)
        self.assertEqual(self.show("profiles/2099-test-car/profile.md"), "# test car\nfrom the laptop\n")
        self.assertEqual(self.show("devlog/todo.md"), "- [x] x\n")   # the others still go
        rc, out = self.cli("pending", "--all")
        self.assertEqual(rc, cloud.PENDING_EXIT)
        self.assertIn("profile.md (CONFLICT", out)
        with contextlib.redirect_stdout(io.StringIO()):
            n, conflicts = cloud.pull(self.s())
        self.assertEqual(conflicts, ["2099-test-car/profile.md"])
        self.assertEqual((self.car / "profile.md").read_text(), "# test car\nfrom the Pi\n")

    def test_never_pushed_from_here_but_different_in_the_repo_is_a_conflict(self):
        self.push_from_elsewhere("profiles/2099-test-car/profile.md", "# test car\nfrom the laptop\n")
        r, out = self.sync()
        self.assertEqual(self.show("profiles/2099-test-car/profile.md"), "# test car\nfrom the laptop\n")
        self.assertIn("conflict", out)


class Interrupted(Base):
    def test_marker_written_at_start_survives_a_cut_off_sync(self):
        with mock.patch("cloud._push_round", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.sync(message="devlog: 2099-01-01 drive 1200")
        paths = cloud.state_paths(self.s())
        self.assertTrue(paths["queue"].exists())
        self.assertFalse(paths["lock"].exists())

    def test_killed_mid_sync_then_boot_retry_heals_stale_locks(self):
        self.sync()
        paths = cloud.state_paths(self.s())
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        paths["lock"].write_text(f"{dead.pid} {__import__('time').time():.0f}\n")   # its process is gone
        paths["queue"].write_text(json.dumps({"since": "x", "message": "devlog: 2099-01-01 drive 1200"}))
        (self.clone / ".git" / "index.lock").write_text("")
        (self.clone / ".git" / "refs" / "remotes" / "origin" / "main.lock").write_text("")
        (self.devlog / "new.md").write_text("x\n")
        r, out = self.sync(if_queued=True)                     # what pi/autostart.sh runs at boot
        self.assertEqual(r, "pushed", out)
        self.assertIn("devlog/new.md", self.remote_files())
        self.assertFalse(paths["queue"].exists())
        self.assertFalse((self.clone / ".git" / "index.lock").exists())

    def test_local_git_error_is_queued_and_shown_by_status(self):
        with mock.patch("cloud._push_round", side_effect=cloud.StateError("git write-tree: disk full")):
            r, _ = self.sync()
        self.assertEqual(r, "failed")
        rc, out = self.cli("status")
        self.assertIn("last error: git write-tree: disk full", out)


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
