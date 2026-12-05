"""pi/autostart.sh update: the boot-time repo update says why it failed and heals a rewritten history.

2026-12-02: GitHub's main was rewritten (filter-repo) and force-pushed. The Pi's `git pull --ff-only` then
failed on every boot until 2026-12-04, logged only as "offline or local changes", and nobody heard about it.
Each case here builds a throwaway "GitHub" (bare repo), a dev clone that pushes to it and a Pi clone that
runs the real script, with HOME pointed at a temp dir so the log and notice files stay inside it.
"""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "pi" / "autostart.sh"


def git(cwd, *args, env=None, check=True):
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=check,
                          env=env).stdout.strip()


@unittest.skipIf(os.name == "nt" or not shutil.which("bash") or not shutil.which("git"), "bash service script")
class AutostartUpdate(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.env = {**os.environ, "HOME": str(self.home), "CAR_DIAG_VOICE": "0",
                    "GIT_CONFIG_GLOBAL": str(self.tmp / "gitconfig"), "GIT_CONFIG_NOSYSTEM": "1"}
        (self.tmp / "gitconfig").write_text(
            "[user]\n\tname = T\n\temail = t@example.invalid\n[init]\n\tdefaultBranch = main\n"
            "[advice]\n\tdetachedHead = false\n")
        self.origin = self.tmp / "origin.git"
        self.dev = self.tmp / "dev"
        self.pi = self.tmp / "pi"
        self.g("init", "-q", "--bare", str(self.origin), cwd=self.tmp)
        self.g("clone", "-q", str(self.origin), str(self.dev), cwd=self.tmp)
        self.t = 1764600000
        self.commit("README.md", "Times are local (somewhere).\n", "first")
        self.commit("tools/cloud.py", "MAX_MB = 100\n", "cloud")
        self.g("push", "-q", "-u", "origin", "main", cwd=self.dev)
        self.g("clone", "-q", str(self.origin), str(self.pi), cwd=self.tmp)
        (self.pi / "pi").mkdir()
        shutil.copy(SCRIPT, self.pi / "pi" / "autostart.sh")   # untracked: like a script the update must keep
        self.unit = self.home / ".config" / "systemd" / "user" / "car-diag-claude.service"
        self.unit.parent.mkdir(parents=True)
        self.unit.write_text("[Unit]\n")   # the autostart service is installed: this is "the Pi"

    def g(self, *args, cwd):
        return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True,
                              env=self.env).stdout.strip()

    def commit(self, path, text, msg, repo=None):
        repo = repo or self.dev
        f = repo / path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
        self.t += 60
        env = {**self.env, "GIT_AUTHOR_DATE": f"@{self.t}", "GIT_COMMITTER_DATE": f"@{self.t}"}
        subprocess.run(["git", "add", path], cwd=repo, check=True, env=env)
        subprocess.run(["git", "commit", "-q", "-m", msg], cwd=repo, check=True, env=env)

    def push(self):
        self.g("push", "-q", "origin", "main", cwd=self.dev)

    def update(self):
        return subprocess.run(["bash", str(self.pi / "pi" / "autostart.sh"), "update"], capture_output=True,
                              text=True, env=self.env, timeout=60)

    def notice(self):
        return subprocess.run(["bash", str(self.pi / "pi" / "autostart.sh"), "notice"], capture_output=True,
                              text=True, env=self.env, timeout=30).stdout

    def head(self, repo):
        return self.g("rev-parse", "HEAD", cwd=repo)

    def log(self):
        return (self.home / ".cache" / "car-diag-autostart.log").read_text()

    def rewrite_history(self):
        """What filter-repo did: same messages, author times and authors, one line changed, new hashes."""
        old = self.g("log", "--reverse", "--format=%H %at %s", cwd=self.dev).splitlines()
        self.g("checkout", "-q", "--orphan", "rewritten", cwd=self.dev)
        self.g("rm", "-rqf", ".", cwd=self.dev)   # empty index and worktree
        for line in old:
            h, at, msg = line.split(" ", 2)
            self.g("checkout", "-q", h, "--", ".", cwd=self.dev)
            readme = self.dev / "README.md"
            readme.write_text(readme.read_text().replace(" (somewhere)", ""))
            env = {**self.env, "GIT_AUTHOR_DATE": f"@{at}", "GIT_COMMITTER_DATE": f"@{at}"}
            subprocess.run(["git", "add", "-A"], cwd=self.dev, check=True, env=env)
            subprocess.run(["git", "commit", "-q", "-m", msg], cwd=self.dev, check=True, env=env)
        self.g("branch", "-q", "-M", "main", cwd=self.dev)
        self.g("push", "-q", "--force", "origin", "main", cwd=self.dev)

    # --- cases -------------------------------------------------------------------------------------------
    def test_up_to_date(self):
        r = self.update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("already up to date", self.log())
        self.assertEqual(self.notice(), "")

    def test_behind_fast_forwards(self):
        self.commit("CLAUDE.md", "rules\n", "new rules")
        self.push()
        r = self.update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(self.pi), self.head(self.dev))
        self.assertIn("updated", self.log())

    def test_offline_says_offline_and_leaves_a_notice(self):
        self.commit("CLAUDE.md", "rules\n", "new rules")
        self.push()
        before = self.head(self.pi)
        self.origin.rename(self.tmp / "gone.git")
        r = self.update()
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.head(self.pi), before)
        self.assertIn("offline", self.log())
        self.assertNotIn("local changes", self.log())
        n = self.notice()
        self.assertIn("Pi update FAILED", n)
        self.assertIn("offline", n)
        self.assertIn("Pi update FAILED", self.notice())   # shown every session until an update works
        # back online: the update works and the notice goes away
        (self.tmp / "gone.git").rename(self.origin)
        self.assertEqual(self.update().returncode, 0)
        self.assertEqual(self.notice(), "")

    def test_blocking_local_edit_names_the_file(self):
        self.commit("tools/cloud.py", "MAX_MB = 50\n", "upstream edit")
        self.push()
        (self.pi / "tools" / "cloud.py").write_text("MAX_MB = 10\n")
        r = self.update()
        self.assertEqual(r.returncode, 1)
        self.assertIn("would be overwritten (tools/cloud.py)", self.log())
        self.assertIn("tools/cloud.py", self.notice())
        self.assertEqual((self.pi / "tools" / "cloud.py").read_text(), "MAX_MB = 10\n")   # never lost

    def test_local_edit_elsewhere_does_not_block(self):
        self.commit("CLAUDE.md", "rules\n", "new rules")
        self.push()
        (self.pi / "tools" / "cloud.py").write_text("MAX_MB = 10\n")
        r = self.update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(self.pi), self.head(self.dev))
        self.assertEqual((self.pi / "tools" / "cloud.py").read_text(), "MAX_MB = 10\n")

    def test_rewritten_history_resets_and_saves_edits(self):
        """The real 2026-12-04 case: every Pi commit is on GitHub under a new hash, plus an uncommitted edit."""
        self.rewrite_history()
        self.commit("CLAUDE.md", "rules\n", "new rules after the rewrite")
        self.push()
        (self.pi / "tools" / "cloud.py").write_text("MAX_MB = 10\n")
        r = self.update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(self.pi), self.head(self.dev))
        self.assertTrue((self.pi / "pi" / "autostart.sh").exists())   # untracked files kept
        patches = list((self.home / ".cache").glob("car-diag-local-edits-*.patch"))
        self.assertEqual(len(patches), 1)
        self.assertIn("MAX_MB = 10", patches[0].read_text())
        n = self.notice()
        self.assertIn("history was rewritten", n)
        self.assertIn(str(patches[0]), n)
        self.assertNotIn("FAILED", n)
        self.assertEqual(self.notice(), "")   # the note is shown once

    def test_pi_only_commit_is_never_reset(self):
        self.rewrite_history()
        self.commit("tools/pi_fix.py", "x = 1\n", "Pi-only fix", repo=self.pi)
        before = self.head(self.pi)
        r = self.update()
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.head(self.pi), before)
        n = self.notice()
        self.assertIn("commits that aren't on GitHub", n)
        self.assertIn(before[:7], n)

    def test_pi_ahead_only_is_reported(self):
        self.commit("tools/pi_fix.py", "x = 1\n", "Pi-only fix", repo=self.pi)
        r = self.update()
        self.assertEqual(r.returncode, 1)
        self.assertIn("commits that aren't on GitHub", self.notice())

    def test_detached_head_says_so(self):
        self.g("checkout", "-q", "--detach", cwd=self.pi)
        r = self.update()
        self.assertEqual(r.returncode, 1)
        self.assertIn("isn't on a branch", self.notice())

    def test_blocking_untracked_file_is_named(self):
        self.commit("tools/new_tool.py", "x = 2\n", "add a tool")
        self.push()
        (self.pi / "tools" / "new_tool.py").write_text("mine\n")
        (self.pi / "tools" / "cloud.py").write_text("MAX_MB = 10\n")   # modified but not in GitHub's update
        r = self.update()
        self.assertEqual(r.returncode, 1)
        n = self.notice()
        self.assertIn("would be overwritten (tools/new_tool.py)", n)
        self.assertNotIn("cloud.py", n)

    def test_amended_pi_commit_is_never_reset(self):
        """Amending keeps author time and subject; the new committer time marks it as the Pi's own work."""
        f = self.pi / "tools" / "cloud.py"
        f.write_text("MAX_MB = 10\n")
        env = {**self.env, "GIT_COMMITTER_DATE": f"@{self.t + 3600}"}
        subprocess.run(["git", "commit", "-q", "-a", "--amend", "--no-edit"], cwd=self.pi, check=True, env=env)
        before = self.head(self.pi)
        r = self.update()
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.head(self.pi), before)
        self.assertIn("commits that aren't on GitHub", self.notice())

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root ignores permissions")
    def test_no_reset_when_edits_cannot_be_saved(self):
        self.rewrite_history()
        (self.pi / "tools" / "cloud.py").write_text("MAX_MB = 10\n")
        before = self.head(self.pi)
        cache = self.home / ".cache"
        cache.mkdir()
        (cache / "car-diag-autostart.log").write_text("")
        (cache / "car-diag-update-notice").write_text("")
        cache.chmod(0o555)   # existing files stay writable; a new patch file can't be created
        self.addCleanup(cache.chmod, 0o755)
        r = self.update()
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.head(self.pi), before)
        self.assertEqual((self.pi / "tools" / "cloud.py").read_text(), "MAX_MB = 10\n")
        self.assertIn("couldn't be saved", self.log())

    def test_notice_is_silent_off_the_pi(self):
        self.origin.rename(self.tmp / "gone.git")
        self.assertEqual(self.update().returncode, 1)
        self.unit.unlink()   # a dev machine: no autostart service
        self.assertEqual(self.notice(), "")

    def test_no_pull_switch(self):
        env = {**self.env, "CAR_DIAG_NO_PULL": "1"}
        r = subprocess.run(["bash", str(self.pi / "pi" / "autostart.sh"), "update"], capture_output=True,
                           text=True, env=env, timeout=30)
        self.assertEqual(r.returncode, 0)
        self.assertEqual(self.head(self.pi), self.head(self.dev))

    def test_no_pull_clears_an_old_failure_notice(self):
        self.origin.rename(self.tmp / "gone.git")
        self.update()
        self.assertIn("FAILED", self.notice())
        env = {**self.env, "CAR_DIAG_NO_PULL": "1"}
        subprocess.run(["bash", str(self.pi / "pi" / "autostart.sh"), "update"], env=env, timeout=30, check=True)
        self.assertEqual(self.notice(), "")


if __name__ == "__main__":
    unittest.main()
