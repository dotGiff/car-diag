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
        git("config", "uploadpack.allowFilter", "true", cwd=self.remote)   # file:// so --filter=blob:none is real
        self.url = self.remote.as_uri()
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
        self.env = {"CAR_DIAG_SYNC_REMOTE": self.url, "CAR_DIAG_SYNC_CLONE": str(self.clone),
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
        self.assertEqual(git("config", "remote.origin.partialclonefilter", cwd=self.clone).strip(), "blob:none")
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
        pid = cloud.spawn_background(self.s(), "devlog: 2099-01-01 drive 1200")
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
        self.assertEqual(self.remote_files(), [])

    def test_only_ssh_on_exactly_github_com_or_a_local_path(self):
        ok = ("git@github.com:dotGiff/car-diag-devlog.git", "git@github.com:dotGiff/car-diag-devlog",
              "ssh://git@github.com/dotgiff/car-diag-devlog.git", "/srv/git/car-diag-devlog.git",
              "file:///srv/git/car-diag-devlog.git", "C:\\git\\car-diag-devlog.git", "../car-diag-devlog")
        bad = ("https://github.com/dotGiff/car-diag-devlog",            # HTTPS: a credential helper could push
               "http://github.com/dotGiff/car-diag-devlog",
               "git@github-devlog:dotGiff/car-diag-devlog.git",          # ssh-config alias
               "github.com:dotGiff/car-diag-devlog.git",                 # user from ~/.ssh/config
               "git@github.com.evil.example:dotGiff/car-diag-devlog.git",
               "git@gitlab.com:dotGiff/car-diag-devlog.git", "git@myserver:car-diag-devlog.git",
               "ssh://git@github.com.evil.example/dotGiff/car-diag-devlog.git",
               "ssh://git@ssh.github.com:443/dotGiff/car-diag-devlog.git",
               "file://otherhost/srv/car-diag-devlog.git", "git@github.com:someone-else/car-diag-devlog.git",
               "git@github.com:dotGiff/car-diag.git", "/srv/git/car-diag.git")
        for url in ok:
            self.assertTrue(cloud.is_devlog_remote(url), url)
        for url in bad:
            self.assertFalse(cloud.is_devlog_remote(url), url)
        self.assertTrue(cloud.is_devlog_remote("git@github.com:me/car-diag-devlog.git", owner="me"))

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
        self.addCleanup(mock.patch.stopall)
        mock.patch("cloud.anon_ls_remote", return_value=("private", "")).start()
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

    def test_setup_key_again_keeps_a_custom_remote(self):
        args = dict(remote=None, key=None, clone=None, max_mb=None, owner=None, include_media=False)
        with contextlib.redirect_stdout(io.StringIO()):
            cloud.setup_cmd(mock.Mock(**{**args, "remote": self.url}))
            cloud.setup_cmd(mock.Mock(**{**args, "key": str(self.fake_key())}))
        self.assertEqual(json.loads(cloud.pu.CONFIG.read_text())["sync"]["remote"], self.url)

    def test_ssh_is_batch_mode_with_the_deploy_key_and_pinned_host_keys(self):
        gh = "git@github.com:dotGiff/car-diag-devlog.git"
        env = cloud.git_env(self.s(key="/k/deploy", remote=gh))["GIT_SSH_COMMAND"]
        for part in (f'-F "{os.devnull}"', '-i "/k/deploy"', "IdentitiesOnly=yes", "BatchMode=yes",
                     "StrictHostKeyChecking=yes", f'UserKnownHostsFile="{cloud.KNOWN_HOSTS}"'):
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
        self.push_from_elsewhere("profiles/2099-test-car/profile.md", "# test car (laptop)\nfrom the laptop\n")
        (self.car / "profile.md").write_text("# test car (Pi)\nfrom the Pi\n")   # same line edited on both
        (self.devlog / "todo.md").write_text("- [x] x\n")
        r, out = self.sync()
        self.assertEqual(r, "conflicts")
        self.assertIn("1 conflict(s) left alone", out)
        self.assertNotIn("up to date", out)
        self.assertEqual((self.car / "profile.md.remote").read_text(), "# test car (laptop)\nfrom the laptop\n")
        self.assertEqual(self.show("profiles/2099-test-car/profile.md"), "# test car (laptop)\nfrom the laptop\n")
        self.assertEqual(self.show("devlog/todo.md"), "- [x] x\n")   # the others still go
        rc, out = self.cli("pending", "--all")
        self.assertEqual(rc, cloud.PENDING_EXIT)
        self.assertIn("profile.md (CONFLICT", out)
        with contextlib.redirect_stdout(io.StringIO()):
            n, conflicts = cloud.pull(self.s())
        self.assertEqual(conflicts, ["2099-test-car/profile.md"])
        self.assertEqual((self.car / "profile.md").read_text(), "# test car (Pi)\nfrom the Pi\n")

    def test_never_pushed_from_here_but_different_in_the_repo_is_a_conflict(self):
        self.push_from_elsewhere("profiles/2099-test-car/profile.md", "# test car\nfrom the laptop\n")
        (self.car / "profile.md").write_text("# test car\nfrom the Pi\n")   # neither copy contains the other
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
        old = __import__("time").time() - cloud.GIT_LOCK_STALE_S - 60
        for f in (self.clone / ".git" / "index.lock", self.clone / ".git" / "refs" / "remotes" / "origin" / "main.lock"):
            f.write_text("")
            os.utime(f, (old, old))                            # left by the killed sync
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


class Elsewhere(Base):
    def other(self):
        o = Path(self.tmp.name) / "other"
        if not o.exists():
            git("clone", "-q", str(self.remote), str(o))
        subprocess.run(["git", "pull", "-q"], cwd=o, capture_output=True)
        return o

    def push_other(self, files):
        o = self.other()
        for rel, text in files.items():
            f = o / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(text) if isinstance(text, str) else f.write_bytes(text)
        git("add", "-A", cwd=o)
        git("commit", "-qm", "elsewhere", cwd=o)
        git("push", "-q", "origin", "HEAD:main", cwd=o)

    def quiet(self, fn, *a, **kw):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            r = fn(*a, **kw)
        return r, out.getvalue()


class Merge(Elsewhere):
    """Second review #1: text changed on both sides is merged, not left as a conflict nobody can clear."""

    def test_two_machines_append_to_product_insights_the_same_day(self):
        pi = self.devlog / "product-insights.md"
        pi.write_text("# Product insights\n\n- old\n")
        self.sync()
        self.push_other({"devlog/product-insights.md": "# Product insights\n\n- old\n- from the laptop\n"})
        pi.write_text("# Product insights\n\n- old\n- from the Pi\n")
        r, out = self.sync()
        self.assertEqual(r, "pushed", out)
        self.assertIn("merged devlog/product-insights.md", out)
        both = self.show("devlog/product-insights.md")
        self.assertEqual(both.count("# Product insights"), 1)
        self.assertIn("- from the laptop\n", both)
        self.assertIn("- from the Pi\n", both)
        self.assertEqual(pi.read_text(), both)                 # the merge is written here too
        self.assertEqual(self.sync()[0], "up to date")
        self.assertEqual(self.cli("pending", "--all")[0], 0)

    def test_same_date_devlog_file_from_two_machines_first_sync_no_base(self):  # (d), fourth review #1
        self.push_other({"devlog/2099-01-01.md": "# devlog\n## laptop entry\n"})
        (self.devlog / "2099-01-01.md").write_text("# devlog\n## Pi entry\n")
        r, out = self.sync()                                    # this machine never synced: no base blob
        self.assertEqual(r, "conflicts", out)                   # no common version: never glued together
        self.assertEqual(self.show("devlog/2099-01-01.md"), "# devlog\n## laptop entry\n")
        self.assertEqual((self.devlog / "2099-01-01.md").read_text(), "# devlog\n## Pi entry\n")
        self.assertEqual((self.devlog / "2099-01-01.md.remote").read_text(), "# devlog\n## laptop entry\n")

    def test_no_base_merges_when_one_copy_is_the_other_plus_lines(self):  # fourth review #1
        self.push_other({"devlog/2099-01-01.md": "# devlog\n## laptop entry\n"})
        (self.devlog / "2099-01-01.md").write_text("# devlog\n## laptop entry\n## Pi entry\n")
        r, out = self.sync()
        self.assertEqual(r, "pushed", out)
        self.assertEqual(self.show("devlog/2099-01-01.md"), "# devlog\n## laptop entry\n## Pi entry\n")

    def test_other_text_merges_when_edits_dont_overlap(self):
        prof = "".join(f"line {i}\n" for i in range(12))
        (self.car / "profile.md").write_text(prof)
        self.sync()
        self.push_other({"profiles/2099-test-car/profile.md": prof.replace("line 1\n", "line 1 (laptop)\n")})
        (self.car / "profile.md").write_text(prof.replace("line 10\n", "line 10 (Pi)\n"))
        r, out = self.sync()
        self.assertEqual(r, "pushed", out)
        merged = self.show("profiles/2099-test-car/profile.md")
        self.assertIn("line 1 (laptop)", merged)
        self.assertIn("line 10 (Pi)", merged)
        self.assertFalse((self.car / "profile.md.remote").exists())

    def test_pull_merges_too(self):
        prof = "".join(f"line {i}\n" for i in range(12))
        (self.car / "profile.md").write_text(prof)
        self.sync()
        self.push_other({"profiles/2099-test-car/profile.md": prof.replace("line 1\n", "line 1 (laptop)\n")})
        (self.car / "profile.md").write_text(prof.replace("line 10\n", "line 10 (Pi)\n"))
        (n, conflicts), out = self.quiet(cloud.pull, self.s())
        self.assertEqual(conflicts, [])
        self.assertIn("line 1 (laptop)", (self.car / "profile.md").read_text())
        self.assertEqual(self.sync()[0], "pushed")

    def overlap(self):
        self.sync()
        self.push_other({"profiles/2099-test-car/profile.md": "# test car (laptop)\n"})
        (self.car / "profile.md").write_text("# test car (Pi)\n")

    def test_overlap_writes_remote_side_file_and_sync_exits_3(self):  # (b) (c)
        self.overlap()
        rc, out = self.cli("sync")
        self.assertEqual(rc, cloud.PENDING_EXIT, out)
        self.assertNotIn("up to date", out)
        side = self.car / "profile.md.remote"
        self.assertEqual(side.read_text(), "# test car (laptop)\n")
        self.assertEqual(self.show("profiles/2099-test-car/profile.md"), "# test car (laptop)\n")
        self.assertNotIn("profiles/2099-test-car/profile.md.remote", self.remote_files())
        rc, out = self.cli("pending", "--all")
        self.assertEqual(rc, cloud.PENDING_EXIT)
        self.assertNotIn("profile.md.remote (new)", out)        # never synced itself

    def test_resolve_keep_local_pushes_this_copy(self):
        self.overlap()
        self.sync()
        rc, out = self.cli("resolve", "profile.md", "--keep-local")
        self.assertEqual(rc, 0, out)
        self.assertFalse((self.car / "profile.md.remote").exists())
        self.assertEqual(self.sync()[0], "pushed")
        self.assertEqual(self.show("profiles/2099-test-car/profile.md"), "# test car (Pi)\n")
        self.assertEqual(self.cli("pending", "--all")[0], 0)

    def test_resolve_take_remote_writes_the_repo_copy(self):
        self.overlap()
        self.sync()
        rc, out = self.cli("resolve", str(self.car / "profile.md.remote"), "--take-remote")
        self.assertEqual(rc, 0, out)
        self.assertEqual((self.car / "profile.md").read_text(), "# test car (laptop)\n")
        self.assertFalse((self.car / "profile.md.remote").exists())
        self.assertEqual(self.sync()[0], "up to date")

    def test_binary_changed_on_both_sides_is_a_conflict(self):
        (self.car / "photo.jpg").write_bytes(b"\0\1")
        self.sync()
        self.push_other({"profiles/2099-test-car/photo.jpg": b"\0\2"})
        (self.car / "photo.jpg").write_bytes(b"\0\3")
        r, _ = self.sync()
        self.assertEqual(r, "conflicts")
        self.assertEqual((self.car / "photo.jpg.remote").read_bytes(), b"\0\2")
        self.assertEqual((self.car / "photo.jpg").read_bytes(), b"\0\3")

    def test_merge_file_union_and_conflict(self):
        m, clean = cloud.merge_file(b"a\nb\n", b"a\n", b"a\nc\n", union=True)
        self.assertTrue(clean)
        self.assertEqual(m, b"a\nb\nc\n")
        m, clean = cloud.merge_file(b"x\n", b"a\n", b"y\n")
        self.assertFalse(clean)


class InFlight(Elsewhere):
    """Second review #2: a push that reached the repo but timed out here is ours, not a conflict."""

    def lost_reply(self):
        real = cloud.git

        def push_then_timeout(s, *args, **kw):
            r = real(s, *args, **kw)
            if args[0] == "push":
                raise cloud.NetError("git push timed out after 60 s")
            return r
        return mock.patch("cloud.git", side_effect=push_then_timeout)

    def test_push_landed_but_timed_out_is_not_a_conflict(self):
        self.sync()
        (self.car / "profile.md").write_text("# test car\nv2\n")
        with self.lost_reply():
            r, _ = self.sync()
        self.assertEqual(r, "queued")
        self.assertEqual(self.show("profiles/2099-test-car/profile.md"), "# test car\nv2\n")   # it got there
        r, out = self.sync(if_queued=True)
        self.assertEqual(r, "up to date", out)
        self.assertNotIn("conflict", out)
        self.assertEqual(self.cli("pending", "--all")[0], 0)

    def test_changed_again_after_the_lost_reply_is_pushed(self):
        self.sync()
        (self.car / "profile.md").write_text("# test car\nv2\n")
        with self.lost_reply():
            self.sync()
        (self.car / "profile.md").write_text("# test car\nv3\n")
        r, _ = self.sync()
        self.assertEqual(r, "pushed")
        self.assertEqual(self.show("profiles/2099-test-car/profile.md"), "# test car\nv3\n")


class Private(Base):
    """Second review #4: a public car-diag-devlog is never pushed to."""

    GH = "git@github.com:dotGiff/car-diag-devlog.git"

    def gh(self):
        k = Path(self.tmp.name) / "key"
        k.write_text("not a real key")
        return self.s(remote=self.GH, key=str(k))

    def test_public_repo_is_refused_before_anything_is_cloned(self):
        with mock.patch("cloud.anon_ls_remote", return_value=("public", "https://github.com/dotGiff/car-diag-devlog")):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                r = cloud.sync(self.gh())
        self.assertEqual(r, "failed")
        self.assertIn("PUBLIC", out.getvalue())
        self.assertFalse(self.clone.exists())

    def test_private_answer_is_cached_and_offline_uses_it(self):
        s = self.gh()
        paths = cloud.state_paths(s)
        st = {"base": {}}
        with mock.patch("cloud.anon_ls_remote", return_value=("private", "")) as m:
            cloud.check_private(s, st, paths)
            cloud.check_private(s, st, paths)
        self.assertEqual(m.call_count, 1)                      # cached
        st["private_check"]["at"] -= cloud.PRIVATE_TTL + 1     # a day later, offline
        with mock.patch("cloud.anon_ls_remote", return_value=("offline", "no route")), \
                contextlib.redirect_stdout(io.StringIO()):
            cloud.check_private(s, st, paths)                  # last answer stands
        with mock.patch("cloud.anon_ls_remote", return_value=("offline", "no route")), \
                self.assertRaises(cloud.NetError):
            cloud.check_private(s, {"base": {}}, paths)        # never checked: queued, not pushed
        with mock.patch("cloud.anon_ls_remote", return_value=("public", "x")), self.assertRaises(cloud.StateError):
            cloud.check_private(s, st, paths)                  # went public since: refused despite the cache

    def test_local_remotes_are_not_checked(self):
        with mock.patch("cloud.anon_ls_remote") as m:
            cloud.check_private(self.s(), {"base": {}}, cloud.state_paths(self.s()))
        m.assert_not_called()

    def test_setup_refuses_a_public_repo(self):
        args = dict(remote=None, key=str(self.gh()["key"]), clone=None, max_mb=None, owner=None, include_media=False)
        with mock.patch("cloud.anon_ls_remote", return_value=("public", "x")), self.assertRaises(SystemExit):
            cloud.setup_cmd(mock.Mock(**args))
        self.assertFalse(cloud.pu.CONFIG.exists())

    def test_anon_ls_remote_reads_gits_answer_without_credentials(self):
        def run(rc, err):
            res = subprocess.CompletedProcess([], rc, "", err)
            with mock.patch("cloud._run", return_value=res) as m:
                out = cloud.anon_ls_remote("dotGiff")
            argv, kw = m.call_args[0][0], m.call_args[1]
            self.assertIn("credential.helper=", argv)
            self.assertEqual(argv[-1], "https://github.com/dotGiff/car-diag-devlog")
            self.assertEqual(kw["env"]["GIT_TERMINAL_PROMPT"], "0")
            self.assertEqual(kw["env"]["GIT_CONFIG_GLOBAL"], os.devnull)
            self.assertIn("timeout", kw)
            return out[0]
        self.assertEqual(run(0, ""), "public")
        self.assertEqual(run(128, "fatal: could not read Username for 'https://github.com': terminal prompts "
                                  "disabled"), "private")
        self.assertEqual(run(128, "fatal: unable to access '...': Could not resolve host: github.com"), "offline")
        with mock.patch("cloud._run", side_effect=subprocess.TimeoutExpired("git", 20)):
            self.assertEqual(cloud.anon_ls_remote("dotGiff")[0], "offline")


class PullNewCar(Elsewhere):
    def test_pull_creates_a_car_that_is_only_in_the_repo(self):  # #5
        self.sync()
        self.push_other({"profiles/2100-other-car/profile.md": "# other\n",
                         "profiles/2100-other-car/scans/scan_x.md": "x\n"})
        (n, conflicts), _ = self.quiet(cloud.pull, self.s())
        self.assertEqual((n, conflicts), (2, []))
        self.assertEqual((self.vehicles / "2100-other-car" / "profile.md").read_text(), "# other\n")
        self.assertEqual(self.sync()[0], "up to date")


class Small(Base):
    def test_replace_rehashes_right_before_writing(self):
        f = Path(self.tmp.name) / "f.md"
        f.write_text("a\n")
        expect = cloud.blob_sha(f)
        f.write_text("changed meanwhile\n")
        self.assertFalse(cloud._replace(f, b"new\n", expect))
        self.assertEqual(f.read_text(), "changed meanwhile\n")
        self.assertTrue(cloud._replace(f, b"new\n", cloud.blob_sha(f)))
        self.assertFalse(cloud._replace(Path(self.tmp.name) / "g.md", b"x", "abc"))   # expected a file, none

    def test_pull_timeout_is_no_connection(self):
        with mock.patch("cloud._run", side_effect=subprocess.TimeoutExpired("git", 300)), \
                self.assertRaises(cloud.NetError):
            cloud._blob(self.s(), "0" * 40)

    def test_lock_from_before_the_last_boot_is_stale_even_if_the_pid_lives(self):
        paths = cloud.state_paths(self.s())
        paths["lock"].parent.mkdir(parents=True, exist_ok=True)
        now = __import__("time").time()
        paths["lock"].write_text(f"{os.getpid()} {now - 120:.0f}\n")   # our own (live) PID, 2 min old
        with mock.patch("cloud._boot_time", return_value=now - 60):
            self.assertTrue(cloud._lock(paths))
        self.assertEqual(paths["lock"].read_text().split()[0], str(os.getpid()))
        self.assertEqual([x.name for x in paths["lock"].parent.iterdir() if ".stale." in x.name], [])
        paths["lock"].write_text(f"{os.getpid()} {now:.0f}\n")         # live and after the boot: busy
        with mock.patch("cloud._boot_time", return_value=now - 60):
            self.assertFalse(cloud._lock(paths))
        paths["lock"].write_text("")                                     # being written right now: not stolen
        self.assertFalse(cloud._lock(paths))


class ThirdReview(Elsewhere):
    def examples_copy(self):
        """examples/<slug> with the real car's slug, and no vehicles/<slug> on this machine."""
        ex = Path(self.tmp.name) / "examples" / "2099-test-car"
        shutil.move(str(self.car), str(ex))
        return ex

    def test_examples_folder_with_the_same_slug_is_never_synced_or_written(self):  # #1 privacy
        self.sync()
        before = self.show("profiles/2099-test-car/profile.md")
        ex = self.examples_copy()
        (ex / "profile.md").write_text("# example car, public\n")
        (ex / "scans").mkdir()
        (ex / "scans" / "scan_example.md").write_text("example\n")
        rc, out = self.cli("sync", cwd=ex)
        self.assertEqual(self.show("profiles/2099-test-car/profile.md"), before)   # example not pushed over it
        self.assertNotIn("profiles/2099-test-car/scans/scan_example.md", self.remote_files())
        self.push_other({"profiles/2099-test-car/scans/scan_private.md": "private\n"})
        rc, out = self.cli("pull", cwd=ex)
        self.assertEqual(rc, 0, out)
        self.assertFalse((ex / "scans" / "scan_private.md").exists())            # nothing written into examples/
        self.assertEqual((ex / "profile.md").read_text(), "# example car, public\n")
        self.assertEqual((self.vehicles / "2099-test-car" / "scans" / "scan_private.md").read_text(), "private\n")
        self.assertEqual([t[0] for t in cloud.targets()], ["devlog"])

    def test_public_checkout_files_are_never_written_or_synced(self):
        readme = cloud.ROOT / "devlog" / "README.md"
        if readme.exists():
            self.assertFalse(cloud.writable(readme))                          # tracked
            text = readme.read_bytes()
            with self.assertRaises(cloud.StateError):
                cloud._replace(readme, b"private\n", cloud.blob_sha(readme))
            self.assertEqual(readme.read_bytes(), text)
            self.assertNotIn(readme, list(cloud.files(cloud.ROOT / "devlog")))  # never a sync target
        self.assertFalse(cloud.writable(cloud.ROOT / "tools" / "new.md"))      # not git-ignored
        self.assertFalse(cloud.writable(cloud.ROOT / "examples" / "2012-ford-fusion" / "scans" / "x.md"))
        self.assertTrue(cloud.writable(cloud.ROOT / "vehicles" / "2099-x" / "profile.md"))
        self.assertTrue(cloud.writable(Path(self.tmp.name) / "anything"))

    def test_inflight_blob_in_history_then_moved_on_is_changed_elsewhere(self):  # #3
        self.sync()
        (self.car / "profile.md").write_text("# test car\nv2\n")
        real = cloud.git

        def lost(s, *args, **kw):
            r = real(s, *args, **kw)
            if args[0] == "push":
                raise cloud.NetError("git push timed out after 60 s")
            return r
        with mock.patch("cloud.git", side_effect=lost):
            self.sync()
        self.push_other({"profiles/2099-test-car/profile.md": "# test car\nv3 from the laptop\n"})
        (n, conflicts), out = self.quiet(cloud.pull, self.s())   # fetches, then: ours was the base
        self.assertEqual(conflicts, [])
        self.assertIn("pulled 2099-test-car/profile.md (changed elsewhere)", out)
        self.assertEqual((self.car / "profile.md").read_text(), "# test car\nv3 from the laptop\n")

    def test_lock_is_not_stale_by_age_while_its_process_lives(self):  # #2
        paths = cloud.state_paths(self.s())
        paths["lock"].parent.mkdir(parents=True, exist_ok=True)
        paths["lock"].write_text(f"{os.getpid()} {__import__('time').time() - 3 * cloud.LOCK_STALE_S:.0f}\n")
        with mock.patch("cloud._boot_time", return_value=0):
            self.assertFalse(cloud._lock(paths))
        if os.name != "nt":
            self.assertFalse(cloud._lock_stale(f"{os.getpid()} 1", 0) and cloud._boot_time() is None)

    def test_lock_heartbeat_touches_the_lock(self):
        paths = cloud.state_paths(self.s())
        with mock.patch.object(cloud, "HEARTBEAT_S", 0.05):
            self.assertTrue(cloud._lock(paths))
            os.utime(paths["lock"], (1, 1))
            __import__("time").sleep(0.3)
            fresh = paths["lock"].stat().st_mtime
            cloud._unlock(paths)
        self.assertGreater(fresh, 1000)
        self.assertFalse(paths["lock"].exists())

    def test_fresh_git_lock_of_a_live_sync_is_never_deleted(self):
        self.sync()
        f = self.clone / ".git" / "index.lock"
        f.write_text("")
        cloud._clear_git_locks(self.s())
        self.assertTrue(f.exists())

    def test_non_text_split_into_groups_under_the_limit(self):
        big = [{"path": Path(f"p{i}.jpg"), "size": 9_000_000} for i in range(5)]
        groups = cloud.push_groups([{"path": Path("a.md"), "size": 10}] + big)
        self.assertEqual([len(g) for _, g in groups], [1, 2, 2, 1])
        for _, g in groups:
            self.assertLess(cloud.NET_TIMEOUT + sum(x["size"] for x in g) / cloud.BYTES_PER_S, cloud.MAX_SECONDS)

    def test_max_seconds_stops_before_a_push_and_leaves_it_queued(self):
        (self.car / "photo.jpg").write_bytes(b"\1" * 1000)
        with mock.patch.object(cloud, "BYTES_PER_S", 1):                  # the photo "needs" 1000 s
            r, out = self.sync(max_seconds=500)
        self.assertEqual(r, "queued", out)
        self.assertIn("devlog/todo.md", self.remote_files())             # text went first
        self.assertNotIn("profiles/2099-test-car/photo.jpg", self.remote_files())
        self.assertTrue(cloud.state_paths(self.s())["queue"].exists())
        self.assertEqual(self.sync(if_queued=True)[0], "pushed")

    def test_timeout_kills_the_whole_process_group(self):
        if os.name == "nt":
            self.skipTest("POSIX process groups")
        pidfile = Path(self.tmp.name) / "child.pid"
        script = f"import subprocess,sys,time; c=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); " \
                 f"open({str(pidfile)!r},'w').write(str(c.pid)); time.sleep(60)"
        with self.assertRaises(subprocess.TimeoutExpired):
            cloud._run([sys.executable, "-c", script], timeout=2)
        child = int(pidfile.read_text())
        __import__("time").sleep(0.3)
        try:
            os.kill(child, 0)
            alive = subprocess.run(["ps", "-o", "stat=", "-p", str(child)], capture_output=True,
                                   text=True).stdout.strip()
            self.assertTrue(alive == "" or alive.startswith("Z"), alive)    # gone (or a zombie awaiting reaping)
        except ProcessLookupError:
            pass

    def test_background_passes_if_queued(self):
        with mock.patch("cloud.subprocess.Popen") as m:
            m.return_value.pid = 7
            cloud.spawn_background(self.s(), "msg", if_queued=True)
        self.assertIn("--if-queued", m.call_args[0][0])

    def test_pull_runs_a_sync_that_was_asked_for_meanwhile(self):
        self.sync()
        paths = cloud.state_paths(self.s())
        real = cloud._ensure_clone

        def ask_meanwhile(s):
            cloud.write_queue(paths, "devlog: 2099-01-01 drive 1200", requested_at=__import__("time").time())
            return real(s)
        with mock.patch("cloud._ensure_clone", side_effect=ask_meanwhile), \
                mock.patch("cloud.spawn_background") as sp:
            self.quiet(cloud.pull, self.s())
        sp.assert_called_once()
        self.assertTrue(sp.call_args[1].get("if_queued"))

    def test_never_pushed_while_a_request_keeps_coming(self):
        paths = cloud.state_paths(self.s())
        real = cloud._push_round

        def again(*a, **kw):
            r = real(*a, **kw)
            cloud.write_queue(paths, None, requested_at=__import__("time").time() + 1)
            return r
        with mock.patch("cloud._push_round", side_effect=again):
            r, _ = self.sync()
        self.assertEqual(r, "queued")
        self.assertTrue(paths["queue"].exists())

    def test_clone_git_ignores_global_config(self):
        env = cloud.git_env(self.s())
        self.assertEqual(env["GIT_CONFIG_GLOBAL"], os.devnull)
        self.assertEqual(env["GIT_CONFIG_NOSYSTEM"], "1")

    def test_require_needs_check_ignore_to_say_ignored(self):
        with mock.patch("cloud.subprocess.run", return_value=subprocess.CompletedProcess([], 128, b"", b"")), \
                self.assertRaises(cloud.StateError):
            cloud.require(self.s(clone=cloud.ROOT / ".devlog-repo"))

    def test_todo_md_gets_a_normal_merge_not_union(self):
        self.sync()
        self.push_other({"devlog/todo.md": "- [x] x (laptop)\n"})
        (self.devlog / "todo.md").write_text("- [x] x (Pi)\n")
        r, _ = self.sync()
        self.assertEqual(r, "conflicts")                                  # not both lines kept
        self.assertTrue((self.devlog / "todo.md.remote").exists())


class FourthReview(Elsewhere):
    PROF = "".join(f"line {i}\n" for i in range(20))

    def lose_state(self):
        st = cloud.state_paths(self.s())["state"]
        st.unlink()

    # 1. no-base merge never duplicates
    def test_no_base_edits_in_several_places_use_the_oldest_history_version(self):
        (self.car / "profile.md").write_text(self.PROF)
        self.sync()
        self.lose_state()                                                 # a second machine's first sync
        laptop = self.PROF.replace("line 1\n", "line 1 (laptop)\n").replace("line 15\n", "line 15 (laptop)\n")
        self.push_other({"profiles/2099-test-car/profile.md": laptop})
        pi = self.PROF.replace("line 5\n", "line 5 (Pi)\n").replace("line 18\n", "line 18 (Pi)\n")
        (self.car / "profile.md").write_text(pi)
        r, out = self.sync()
        self.assertEqual(r, "pushed", out)
        merged = self.show("profiles/2099-test-car/profile.md")
        for want in ("line 1 (laptop)", "line 15 (laptop)", "line 5 (Pi)", "line 18 (Pi)"):
            self.assertEqual(merged.count(want), 1, merged)
        self.assertEqual(merged.count("line 10\n"), 1, merged)            # nothing duplicated
        self.assertEqual(len(merged.splitlines()), 20)

    def test_no_base_and_no_history_edits_in_several_places_is_a_conflict(self):
        laptop = self.PROF.replace("line 1\n", "line 1 (laptop)\n").replace("line 15\n", "line 15 (laptop)\n")
        self.push_other({"profiles/2099-test-car/profile.md": laptop})   # its only version: no older base
        pi = self.PROF.replace("line 5\n", "line 5 (Pi)\n").replace("line 18\n", "line 18 (Pi)\n")
        (self.car / "profile.md").write_text(pi)
        r, out = self.sync()
        self.assertEqual(r, "conflicts", out)
        self.assertEqual(self.show("profiles/2099-test-car/profile.md"), laptop)
        self.assertEqual((self.car / "profile.md").read_text(), pi)
        self.assertEqual((self.car / "profile.md.remote").read_text(), laptop)

    def test_history_version_this_copy_never_had_is_not_used_as_base(self):
        self.push_other({"profiles/2099-test-car/profile.md": "a\nb\nc\nd\n"})
        self.push_other({"profiles/2099-test-car/profile.md": "a\nb (laptop)\nc\nd\n"})
        (self.car / "profile.md").write_text("w\nx\ny\nz (Pi)\n")         # unrelated: no line of "a b c d"
        self.assertEqual(self.sync()[0], "conflicts")

    def test_merge_text_rules(self):
        self.assertEqual(cloud.merge_text(b"a\nb\n", None, b"a\n")[0], b"a\nb\n")      # suffix added here
        self.assertEqual(cloud.merge_text(b"b\n", None, b"a\nb\n")[0], b"a\nb\n")      # prefix added there
        self.assertIsNone(cloud.merge_text(b"h\nx\n", None, b"h\ny\n")[0])             # no base, no glue
        m, _ = cloud.merge_text(b"h\nmine\n", b"h\n", b"h\ntheirs\n")
        self.assertEqual(m, b"h\ntheirs\nmine\n")
        m, _ = cloud.merge_text(b"h\nmine\n", b"h\n", b"h\ntheirs")                     # no final newline there
        self.assertEqual(m, b"h\ntheirs\nmine\n")

    # 3. both appended at the end
    def test_both_append_to_todo_md(self):
        self.sync()
        self.push_other({"devlog/todo.md": "- [ ] x\n- [ ] laptop item\n"})
        (self.devlog / "todo.md").write_text("- [ ] x\n- [ ] Pi item\n")
        r, out = self.sync()
        self.assertEqual(r, "pushed", out)
        self.assertEqual(self.show("devlog/todo.md"), "- [ ] x\n- [ ] laptop item\n- [ ] Pi item\n")
        self.assertEqual((self.devlog / "todo.md").read_text(), "- [ ] x\n- [ ] laptop item\n- [ ] Pi item\n")

    def test_both_append_to_repair_log_csv(self):
        log = self.car / "repair-log.csv"
        head = "date,odometer,work_done\n2099-01-01,100,oil\n"
        log.write_text(head)
        self.sync()
        self.push_other({"profiles/2099-test-car/repair-log.csv": head + "2099-02-01,200,plugs (laptop)\n"})
        log.write_text(head + "2099-02-02,201,coil (Pi)\n")
        r, out = self.sync()
        self.assertEqual(r, "pushed", out)
        self.assertEqual(self.show("profiles/2099-test-car/repair-log.csv"),
                         head + "2099-02-01,200,plugs (laptop)\n2099-02-02,201,coil (Pi)\n")

    # 2. resolve --keep-local only on a real conflict
    def test_keep_local_refused_when_only_the_repo_changed(self):
        self.sync()
        self.push_other({"profiles/2099-test-car/profile.md": "# test car\nnewer (laptop)\n"})
        self.quiet(cloud.sync, self.s())                                  # fetched: changed elsewhere, not here
        rc, out = self.cli("resolve", "profile.md", "--keep-local")
        self.assertNotEqual(rc, 0)
        self.assertIn("isn't a conflict", out)
        self.assertIn("cloud pull", out)
        self.assertEqual(self.sync()[0], "up to date")
        self.assertEqual(self.show("profiles/2099-test-car/profile.md"), "# test car\nnewer (laptop)\n")

    def test_keep_local_refused_when_only_this_copy_changed(self):
        self.sync()
        (self.car / "profile.md").write_text("# test car\nmine\n")
        rc, out = self.cli("resolve", "profile.md", "--keep-local")
        self.assertNotEqual(rc, 0)
        self.assertIn("cloud sync", out)

    # 4. a request written while the queue is being cleared is never lost
    def test_finish_queue_claims_before_clearing(self):
        import time as _t
        paths = cloud.state_paths(self.s())
        paths["queue"].parent.mkdir(parents=True, exist_ok=True)
        t0 = _t.time()
        cloud.write_queue(paths, "m", started_at=t0)
        self.assertTrue(cloud.finish_queue(paths, t0))                    # nobody asked: cleared
        self.assertFalse(paths["queue"].exists())
        cloud.write_queue(paths, "m", started_at=t0, requested_at=t0 + 1)
        self.assertFalse(cloud.finish_queue(paths, t0))                   # asked meanwhile: kept, go again
        self.assertEqual(cloud.read_queue(paths)["requested_at"], t0 + 1)
        cloud.write_queue(paths, "m", started_at=t0 + 2)
        real = cloud._read_json

        def busy_writes_now(p):                                           # the request lands mid-claim
            cloud.write_queue(paths, "drive", requested_at=t0 + 5)
            return real(p)
        with mock.patch("cloud._read_json", side_effect=busy_writes_now):
            self.assertFalse(cloud.finish_queue(paths, t0 + 2))
        self.assertEqual(cloud.read_queue(paths)["requested_at"], t0 + 5)
        self.assertEqual([x.name for x in paths["queue"].parent.iterdir() if ".claimed." in x.name], [])

    def test_request_after_the_last_check_is_run_after_unlock(self):
        paths = cloud.state_paths(self.s())
        real = cloud.finish_queue

        def late(p, t0):
            r = real(p, t0)
            cloud.write_queue(paths, "late", requested_at=__import__("time").time())
            return r
        with mock.patch("cloud.finish_queue", side_effect=late), mock.patch("cloud.spawn_background") as sp:
            self.assertEqual(self.sync()[0], "pushed")
        sp.assert_called_once()
        self.assertTrue(sp.call_args[1].get("if_queued"))

    # 5. SIGTERM kills git's process group
    def test_sigterm_kills_the_process_group_and_releases(self):
        if os.name == "nt":
            self.skipTest("POSIX signals")
        import signal as _sig
        import time as _t
        pidfile = Path(self.tmp.name) / "grandchild.pid"
        code = (f"import sys,signal; sys.path.insert(0, {str(ROOT / 'tools')!r}); import cloud; "
                f"signal.signal(signal.SIGTERM, cloud._on_term); "
                f"cloud._run(['sh', '-c', 'echo $$ > {pidfile}; exec sleep 60'])")
        proc = subprocess.Popen([sys.executable, "-c", code])
        for _ in range(100):
            if pidfile.exists() and pidfile.read_text().strip():
                break
            _t.sleep(0.05)
        child = int(pidfile.read_text())
        proc.send_signal(_sig.SIGTERM)
        self.assertEqual(proc.wait(timeout=20), 128 + _sig.SIGTERM)
        _t.sleep(0.2)
        with self.assertRaises(ProcessLookupError):
            os.kill(child, 0)

    def test_main_installs_the_sigterm_handler(self):
        if not hasattr(__import__("signal"), "SIGTERM"):
            self.skipTest("no SIGTERM")
        with mock.patch("cloud.signal.signal") as sg, mock.patch.object(sys, "argv", ["cloud", "status"]), \
                contextlib.redirect_stdout(io.StringIO()):
            cloud.main()
        sg.assert_any_call(cloud.signal.SIGTERM, cloud._on_term)

    # 6. inherited GIT_* never reach git
    def test_git_dir_in_the_environment_is_ignored(self):
        env = dict(GIT_DIR=str(ROOT / ".git"), GIT_WORK_TREE=str(ROOT), GIT_INDEX_FILE="/nonexistent/index")
        with mock.patch.dict(os.environ, env):
            e = cloud.git_env(self.s())
            for k in env:
                self.assertNotIn(k, e)
            r, out = self.sync()
            self.assertEqual(r, "pushed", out)
            self.assertTrue(cloud.writable(cloud.ROOT / "vehicles" / "2099-x" / "profile.md"))
        self.assertIn("devlog/todo.md", self.remote_files())

    # 7. smaller items
    def test_background_passes_max_seconds(self):
        with mock.patch("cloud.subprocess.Popen") as m:
            m.return_value.pid = 7
            cloud.spawn_background(self.s(), "msg", if_queued=True, max_seconds=1500)
        argv = m.call_args[0][0]
        self.assertEqual(argv[argv.index("--max-seconds") + 1], "1500")
        with mock.patch("cloud.spawn_background", return_value=7) as sp, \
                mock.patch.object(sys, "argv", ["cloud", "sync", "--background", "--max-seconds", "900"]), \
                contextlib.redirect_stdout(io.StringIO()):
            cloud.main()
        self.assertEqual(sp.call_args[0][3], 900)

    def test_setup_refuses_a_personal_ssh_key(self):
        k = Path(self.tmp.name) / "id_ed25519"
        k.write_text("not a real key")
        args = dict(remote=None, key=str(k), clone=None, max_mb=None, owner=None, include_media=False)
        with mock.patch("cloud.anon_ls_remote") as m, self.assertRaises(SystemExit) as ex:
            cloud.setup_cmd(mock.Mock(**args))
        self.assertIn("deploy key", str(ex.exception.code))
        m.assert_not_called()
        self.assertFalse(cloud.pu.CONFIG.exists())

    def test_only_clear_answers_count_as_private(self):
        def run(rc, err):
            with mock.patch("cloud._run", return_value=subprocess.CompletedProcess([], rc, "", err)):
                return cloud.anon_ls_remote("dotGiff")[0]
        self.assertEqual(run(128, "remote: Repository not found.\nfatal: repository '...' not found"), "private")
        self.assertEqual(run(128, "fatal: Authentication failed for 'https://github.com/x/y/'"), "private")
        self.assertEqual(run(128, "fatal: unable to access '...': The requested URL returned error: 403"),
                         "offline")
        self.assertEqual(run(128, "fatal: unable to access '...': The requested URL returned error: 404"),
                         "offline")
        self.assertEqual(run(128, "fatal: unable to access '...': SSL certificate problem"), "offline")
        k = Path(self.tmp.name) / "key"
        k.write_text("x")
        s = self.s(remote="git@github.com:dotGiff/car-diag-devlog.git", key=str(k))
        st, paths = {"base": {}}, cloud.state_paths(s)
        with mock.patch("cloud.anon_ls_remote", return_value=("offline", "503")), \
                self.assertRaises(cloud.NetError):
            cloud.check_private(s, st, paths)
        self.assertNotIn("private_check", st)                              # other errors aren't cached

    def test_stale_sync_tmp_files_are_cleaned(self):
        self.sync()
        left = self.car / ".profile.md.sync-tmp"
        left.write_text("half written")
        old = cloud.state_paths(self.s())["queue"].with_name(".devlog-repo.queue.json.99999.tmp")
        old.write_text("{}")
        os.utime(old, (1, 1))
        fresh = old.with_name(".devlog-repo.queue.json.99998.tmp")
        fresh.write_text("{}")
        self.sync()
        self.assertFalse(left.exists())
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists())                                   # may be a live write_queue

    def test_background_log_rotates(self):
        log = cloud.state_paths(self.s())["log"]
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_bytes(b"x" * (cloud.LOG_MAX + 1))
        with mock.patch("cloud.subprocess.Popen") as m:
            m.return_value.pid = 7
            cloud.spawn_background(self.s(), "msg")
        self.assertEqual(log.with_name(log.name + ".1").stat().st_size, cloud.LOG_MAX + 1)
        self.assertLess(log.stat().st_size, 1000)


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
