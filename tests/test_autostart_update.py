"""pi/autostart.sh update: the boot-time repo update says why it failed and heals a rewritten history.

2026-12-02: GitHub's main was rewritten (filter-repo) and force-pushed. The Pi's `git pull --ff-only` then
failed on every boot until 2026-12-04, logged only as "offline or local changes", and nobody heard about it.
Each case here builds a throwaway "GitHub" (bare repo), a dev clone that pushes to it and a Pi clone that
runs the real script, with HOME pointed at a temp dir so the log and notice files stay inside it.

2026-12-06: before the repo goes public, the boot update became opt-in (`./diag update-mode off|release|main`,
default off), so nobody following the Pi guide runs unreviewed commits from main on a box in their car.
AutostartUpdate covers mode main (the maintainer's Pi); UpdateModes covers off, release and the switches.

2026-12-07 (PR #112 reviews): release mode checks out GitHub's highest vX.Y.Z tag, detached, in either direction
(a moved, sideways or withdrawn tag included). GitHub's tags are fetched into refs/car-diag/releases/, so local
refs/tags are never pruned or overwritten. It never moves off Pi-only commits, and a commit a move would leave with
no ref (a withdrawn release, a deleted GitHub branch) is kept under refs/car-diag/left/. A fetch failure says
"offline" only when the network is down. Bash and Python read the mode from one table (UpdateModeParity).
"""
import json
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
class Repos(unittest.TestCase):
    """Throwaway GitHub + dev clone + Pi clone (no test cases of its own)."""
    MODE = None   # CAR_DIAG_UPDATE for the run; None = not set

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.env = {**os.environ, "HOME": str(self.home), "CAR_DIAG_VOICE": "0",
                    "GIT_CONFIG_GLOBAL": str(self.tmp / "gitconfig"), "GIT_CONFIG_NOSYSTEM": "1"}
        for k in ("CAR_DIAG_NO_PULL", "CAR_DIAG_UPDATE", "CAR_DIAG_CONFIG"):
            self.env.pop(k, None)
        if self.MODE:
            self.env["CAR_DIAG_UPDATE"] = self.MODE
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

    def update(self, *args, env=None):
        return subprocess.run(["bash", str(self.pi / "pi" / "autostart.sh"), "update", *args], capture_output=True,
                              text=True, env=env or self.env, timeout=60)

    def tag(self, name):
        self.g("tag", name, cwd=self.dev)
        self.g("push", "-q", "origin", name, cwd=self.dev)

    def go_offline(self):
        """No network: the name lookup fails (git: "Could not resolve host")."""
        self.g("remote", "set-url", "origin", "https://github.invalid/car-diag.git", cwd=self.pi)

    def go_online(self):
        self.g("remote", "set-url", "origin", str(self.origin), cwd=self.pi)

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


class AutostartUpdate(Repos):
    MODE = "main"   # the pull-main behaviour from PR #98 (the maintainer's Pi)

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
        self.go_offline()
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
        self.go_online()
        self.assertEqual(self.update().returncode, 0)
        self.assertEqual(self.notice(), "")

    def test_fetch_failure_online_is_not_called_offline(self):
        """GitHub answers but the fetch fails (here: the repo is gone): its own reason, never "offline"."""
        self.origin.rename(self.tmp / "gone.git")
        r = self.update()
        self.assertEqual(r.returncode, 1)
        n = self.notice()
        self.assertIn("fetching from GitHub (origin) failed", n)
        self.assertIn("does not appear to be a git repository", n)
        self.assertNotIn("offline", n)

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
        before_reset = self.head(self.pi)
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
        self.assertIn("kept as refs/car-diag/left/", n)
        self.assertNotIn("FAILED", n)
        self.assertEqual(self.notice(), "")   # the note is shown once
        left = self.g("for-each-ref", "--format=%(objectname)", "refs/car-diag/left", cwd=self.pi)
        self.assertEqual(left, before_reset)   # the old main, kept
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

    def test_detached_head_off_github_says_so(self):
        self.g("checkout", "-q", "--detach", cwd=self.pi)
        self.commit("tools/pi_fix.py", "x = 1\n", "Pi-only fix", repo=self.pi)
        before = self.head(self.pi)
        r = self.update()
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.head(self.pi), before)
        self.assertIn("detached at " + before[:7] + ", which isn't on GitHub", self.notice())

    def test_no_tracking_branch_says_so(self):
        self.g("checkout", "-q", "-b", "local-only", cwd=self.pi)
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
        before = self.head(self.pi)
        self.commit("CLAUDE.md", "rules\n", "new rules")
        self.push()
        for v in ("1", "true", " YES "):
            r = subprocess.run(["bash", str(self.pi / "pi" / "autostart.sh"), "update"], capture_output=True,
                               text=True, env={**self.env, "CAR_DIAG_NO_PULL": v}, timeout=30)
            self.assertEqual(r.returncode, 0)
            self.assertEqual(self.head(self.pi), before, v)

    def test_no_pull_zero_does_not_turn_updates_off(self):
        self.commit("CLAUDE.md", "rules\n", "new rules")
        self.push()
        r = self.update(env={**self.env, "CAR_DIAG_NO_PULL": "0"})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(self.pi), self.head(self.dev))

    def test_no_pull_clears_an_old_failure_notice(self):
        self.origin.rename(self.tmp / "gone.git")
        self.update()
        self.assertIn("FAILED", self.notice())
        env = {**self.env, "CAR_DIAG_NO_PULL": "1"}
        subprocess.run(["bash", str(self.pi / "pi" / "autostart.sh"), "update"], env=env, timeout=30, check=True,
                       capture_output=True)
        self.assertEqual(self.notice(), "")


class UpdateModes(Repos):
    """No CAR_DIAG_UPDATE unless a case sets one: what someone who followed the Pi guide gets."""

    def origin_ref(self):
        return self.g("rev-parse", "refs/remotes/origin/main", cwd=self.pi)

    def save_mode(self, mode):
        (self.pi / ".car-diag.json").write_text(json.dumps({"voice": False, "update": mode}, indent=2) + "\n")

    def test_default_is_off_and_touches_no_network(self):
        before, ref = self.head(self.pi), self.origin_ref()
        self.commit("CLAUDE.md", "rules\n", "new rules")
        self.push()
        self.origin.rename(self.tmp / "gone.git")   # a fetch would fail: off mustn't even try
        r = self.update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(self.pi), before)
        self.assertEqual(self.origin_ref(), ref)    # no fetch happened
        self.assertIn("boot updates are off", self.log())
        self.assertIn("pi/autostart.sh update release", r.stdout)   # how to update by hand
        self.assertEqual(self.notice(), "")

    def test_config_env_points_at_another_settings_file(self):
        """CAR_DIAG_CONFIG: the same settings file tools/platform_util.py reads."""
        cfg = self.tmp / "elsewhere.json"
        cfg.write_text(json.dumps({"update": "main"}))
        self.save_mode("off")
        self.commit("CLAUDE.md", "rules\n", "new rules")
        self.push()
        r = self.update(env={**self.env, "CAR_DIAG_CONFIG": str(cfg)})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(self.pi), self.head(self.dev))

    def test_saved_off_and_unknown_values_are_off(self):
        for mode in ("off", "nightly"):
            self.save_mode(mode)
            before = self.head(self.pi)
            self.commit("CLAUDE.md", f"rules {mode}\n", f"rules {mode}")
            self.push()
            self.assertEqual(self.update().returncode, 0)
            self.assertEqual(self.head(self.pi), before)

    def test_saved_main_pulls(self):
        """The owner's one-liner, ./diag update-mode main, writes this; the script reads it without the env."""
        self.save_mode("main")
        self.commit("CLAUDE.md", "rules\n", "new rules")
        self.push()
        r = self.update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(self.pi), self.head(self.dev))

    def test_no_pull_beats_a_saved_mode(self):
        self.save_mode("main")
        before = self.head(self.pi)
        self.commit("CLAUDE.md", "rules\n", "new rules")
        self.push()
        r = self.update(env={**self.env, "CAR_DIAG_NO_PULL": "1", "CAR_DIAG_UPDATE": "main"})
        self.assertEqual(r.returncode, 0)
        self.assertEqual(self.head(self.pi), before)

    def test_env_mode_beats_the_saved_one(self):
        self.save_mode("off")
        self.commit("CLAUDE.md", "rules\n", "new rules")
        self.push()
        self.assertEqual(self.update(env={**self.env, "CAR_DIAG_UPDATE": "main"}).returncode, 0)
        self.assertEqual(self.head(self.pi), self.head(self.dev))

    def test_manual_update_with_a_mode_works_while_off(self):
        self.commit("CLAUDE.md", "rules\n", "new rules")
        self.tag("v1.0.0")
        self.push()
        r = self.update("release")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(self.pi), self.head(self.dev))
        self.assertEqual(self.update("nightly").returncode, 2)

    # --- release ---------------------------------------------------------------------------------------
    def tag_at(self, name, ref="HEAD", force=False):
        """Tag `ref` in dev and push it (force: move it on GitHub)."""
        self.g("tag", *(["-f"] if force else []), name, ref, cwd=self.dev)
        self.g("push", "-q", *(["--force"] if force else []), "origin", f"refs/tags/{name}", cwd=self.dev)

    def rev(self, ref, repo=None):
        return self.g("rev-parse", f"{ref}^{{commit}}", cwd=repo or self.dev)

    def detached(self):
        return subprocess.run(["git", "symbolic-ref", "-q", "HEAD"], cwd=self.pi, env=self.env).returncode == 1

    def side_branch(self, name, start, path, text, msg):
        """A commit on a new GitHub branch `name` from `start`; dev goes back to main."""
        self.g("checkout", "-q", "-b", name, start, cwd=self.dev)
        self.commit(path, text, msg)
        self.g("push", "-q", "origin", name, cwd=self.dev)
        sha = self.head(self.dev)
        self.g("checkout", "-q", "main", cwd=self.dev)
        return sha

    def test_release_without_tags_does_nothing_and_says_so(self):
        before = self.head(self.pi)
        self.commit("CLAUDE.md", "rules\n", "new rules")
        self.push()
        r = self.update("release")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(self.pi), before)
        self.assertIn(f"no release yet; staying on {before[:7]}", self.log())
        self.assertEqual(self.notice(), "")

    def test_release_moves_to_the_highest_tag_never_past_it(self):
        self.save_mode("release")
        main_before = self.head(self.pi)
        self.commit("CLAUDE.md", "rules 1\n", "release 1")
        self.tag("v1.0.0")
        self.commit("CLAUDE.md", "rules 2\n", "release 1.10")
        self.tag("v1.10.0")   # version order, not text order: v1.10.0 > v1.9.0
        tagged = self.head(self.dev)
        self.commit("CLAUDE.md", "rules 1.9\n", "older-numbered tag on a newer commit")
        self.tag("v1.9.0")
        self.commit("CLAUDE.md", "rules 3\n", "work in progress")
        self.tag("v2.0.0-rc1")   # not a release
        self.push()
        r = self.update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(self.pi), tagged)
        self.assertIn("(release v1.10.0)", self.log())
        self.assertTrue(self.detached())   # the local main branch never follows a release
        self.assertEqual(self.g("rev-parse", "main", cwd=self.pi), main_before)
        self.assertEqual(self.update().returncode, 0)   # next boot: nothing newer
        self.assertEqual(self.head(self.pi), tagged)
        self.assertIn("up to date (v1.10.0)", self.log())

    def test_release_untagged_main_checkout_goes_to_the_newest_release(self):
        """A Pi left on main past the newest tag (it used mode main) goes to the release: not Pi-only work."""
        self.tag("v1.0.0")
        tagged = self.head(self.dev)
        self.commit("CLAUDE.md", "rules\n", "unreleased work")
        self.push()
        self.assertEqual(self.update("main").returncode, 0)
        r = self.update("release")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(self.pi), tagged)
        self.assertEqual(self.notice(), "")

    def test_release_offline_leaves_a_notice(self):
        self.go_offline()
        r = self.update("release")
        self.assertEqual(r.returncode, 1)
        self.assertIn("offline", self.notice())

    def test_release_takes_a_tag_moved_forward(self):
        """A tag GitHub moved: plain `fetch --tags` refuses to update it and exits 1 on every boot."""
        self.tag("v1.0.0")
        self.assertEqual(self.update("release").returncode, 0)
        self.commit("CLAUDE.md", "fixed\n", "fix the release")
        self.push()
        self.tag_at("v1.0.0", force=True)
        r = self.update("release")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(self.pi), self.head(self.dev))
        self.assertEqual(self.notice(), "")

    def test_release_takes_a_tag_moved_sideways(self):
        """v1.0.0 re-pointed to a commit on another branch that doesn't contain the old one."""
        self.commit("CLAUDE.md", "rules\n", "release 1")
        self.tag("v1.0.0")
        self.push()
        self.assertEqual(self.update("release").returncode, 0)
        old = self.head(self.pi)
        side = self.side_branch("release-1.0", old + "~1", "CLAUDE.md", "rules, redone\n", "release 1, redone")
        self.tag_at("v1.0.0", side, force=True)
        r = self.update("release")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(self.pi), side)
        self.assertEqual(self.notice(), "")

    def test_release_withdrawn_is_not_pi_work(self):
        """The Pi is on v1.1.0; GitHub force-pushes main without it and re-points v1.1.0. Its commit is GitHub's
        (seen in a release before the fetch), never "commits that aren't on GitHub"."""
        self.commit("CLAUDE.md", "bad\n", "bad release")
        self.tag("v1.1.0")
        self.push()
        self.assertEqual(self.update("release").returncode, 0)
        withdrawn = self.head(self.pi)
        self.g("reset", "-q", "--hard", "HEAD~1", cwd=self.dev)
        self.commit("CLAUDE.md", "good\n", "good release")
        self.g("push", "-q", "--force", "origin", "main", cwd=self.dev)
        self.tag_at("v1.1.0", force=True)
        r = self.update("release")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(self.pi), self.head(self.dev))
        self.assertNotEqual(self.head(self.pi), withdrawn)
        self.assertNotIn("aren't on GitHub", self.log())
        ref, sha = self.left_refs().split()   # the withdrawn commit isn't lost
        self.assertEqual(sha, withdrawn)
        n = self.notice()
        self.assertIn(f"kept as {ref}", n)
        self.assertNotIn("FAILED", n)
        self.assertEqual(self.notice(), "")   # shown once

    def test_release_deleted_tag_falls_back_to_a_lower_one(self):
        self.tag("v1.0.0")
        first = self.head(self.dev)
        self.commit("CLAUDE.md", "oops\n", "bad release")
        self.tag("v1.1.0")
        self.push()
        self.assertEqual(self.update("release").returncode, 0)
        self.assertEqual(self.head(self.pi), self.head(self.dev))
        self.g("push", "-q", "origin", ":refs/tags/v1.1.0", cwd=self.dev)   # withdrawn (still on main)
        r = self.update("release")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(self.pi), first)
        self.assertEqual(self.g("for-each-ref", "refs/car-diag/releases/v1.1.0", cwd=self.pi), "")
        self.assertIn("(release v1.0.0)", self.log())
        self.assertEqual(self.left_refs(), "")   # still on main: nothing to keep

    def test_release_hotfix_pi_moves_to_a_newer_main_release(self):
        self.tag("v1.0.0")
        self.commit("CLAUDE.md", "rules\n", "work on main")
        self.push()
        hotfix = self.side_branch("hotfix-1.0", "v1.0.0", "tools/cloud.py", "MAX_MB = 60\n", "hotfix")
        self.tag_at("v1.0.1", hotfix)
        self.assertEqual(self.update("release").returncode, 0)
        self.assertEqual(self.head(self.pi), hotfix)
        self.tag("v1.1.0")   # on main, which doesn't contain the hotfix
        r = self.update("release")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(self.pi), self.head(self.dev))
        self.assertEqual(self.notice(), "")

    def test_release_keeps_local_tags(self):
        """Local tags, v* ones included, are never pruned, overwritten or picked: only GitHub's releases count."""
        self.g("tag", "pi-experiment", cwd=self.pi)
        self.g("tag", "v0.0.1-local", cwd=self.pi)
        self.g("tag", "v9.9.9", cwd=self.pi)          # higher than any release, but not GitHub's
        self.g("tag", "v1.0.0", cwd=self.pi)          # same name as GitHub's, another commit: left alone
        mine = self.head(self.pi)
        self.commit("CLAUDE.md", "rules 1\n", "release 1")
        self.tag("v1.0.0")
        self.commit("CLAUDE.md", "rules 2\n", "release 2")
        self.tag("v2.0.0")
        self.push()
        r = self.update("release")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(self.pi), self.rev("v2.0.0"))
        self.assertEqual(self.g("tag", "--list", cwd=self.pi).split(),
                         ["pi-experiment", "v0.0.1-local", "v1.0.0", "v9.9.9"])
        self.assertEqual(self.rev("v1.0.0", self.pi), mine)
        self.assertEqual(self.g("for-each-ref", "--format=%(refname)", "refs/car-diag/releases", cwd=self.pi).split(),
                         ["refs/car-diag/releases/v1.0.0", "refs/car-diag/releases/v2.0.0"])

    def test_release_tagged_pi_commit_blocks_and_keeps_its_tag(self):
        """A Pi commit with a local v* tag is still Pi work: no move, and the tag stays."""
        self.commit("tools/pi_fix.py", "x = 1\n", "Pi-only fix", repo=self.pi)
        self.g("tag", "vpi-keep", cwd=self.pi)
        self.g("tag", "v9.9.9-local", cwd=self.pi)
        before = self.head(self.pi)
        self.commit("CLAUDE.md", "rules\n", "release 1")
        self.tag("v1.0.0")
        self.push()
        r = self.update("release")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.head(self.pi), before)
        self.assertIn(f"commits that aren't on GitHub ({before[:7]})", self.notice())
        for t in ("vpi-keep", "v9.9.9-local"):
            self.assertEqual(self.rev(t, self.pi), before)

    def left_refs(self):
        return self.g("for-each-ref", "--format=%(refname) %(objectname)", "refs/car-diag/left", cwd=self.pi)

    def test_release_keeps_a_commit_from_a_deleted_branch(self):
        """The Pi was on a GitHub branch's commit (pushed from the Pi, say); the branch is deleted. Not Pi-only (it
        was on GitHub), so the release update moves on, and the commit is kept under refs/car-diag/left/."""
        feature = self.side_branch("feature", "main", "tools/feature.py", "y = 1\n", "feature work")
        self.g("fetch", "-q", "origin", cwd=self.pi)
        self.g("checkout", "-q", "--detach", "origin/feature", cwd=self.pi)
        self.g("push", "-q", "origin", ":feature", cwd=self.dev)
        self.commit("CLAUDE.md", "rules\n", "release 1")
        self.tag("v1.0.0")
        self.push()
        r = self.update("release")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(self.pi), self.rev("v1.0.0"))
        ref, sha = self.left_refs().split()
        self.assertEqual(sha, feature)
        n = self.notice()
        self.assertIn(f"kept as {ref}", n)
        self.assertIn(feature[:7], n)
        self.assertNotIn("FAILED", n)

    def test_release_pi_only_commit_blocks(self):
        self.commit("tools/pi_fix.py", "x = 1\n", "Pi-only fix", repo=self.pi)
        before = self.head(self.pi)
        self.commit("CLAUDE.md", "rules\n", "release 1")
        self.tag("v1.0.0")
        self.push()
        r = self.update("release")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.head(self.pi), before)
        n = self.notice()
        self.assertIn(f"commits that aren't on GitHub ({before[:7]})", n)
        self.assertIn("pi/autostart.sh update release", n)

    def test_release_then_update_main_returns_to_main(self):
        self.commit("CLAUDE.md", "rules\n", "release 1")
        self.tag("v1.0.0")
        self.commit("CLAUDE.md", "rules 2\n", "more work on main")
        self.push()
        main_at = self.head(self.pi)
        self.assertEqual(self.update("release").returncode, 0)
        self.assertTrue(self.detached())
        self.assertEqual(self.g("rev-parse", "main", cwd=self.pi), main_at)
        r = self.update("main")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.g("symbolic-ref", "--short", "HEAD", cwd=self.pi), "main")
        self.assertEqual(self.head(self.pi), self.head(self.dev))
        self.assertEqual(self.notice(), "")

    def test_update_main_from_a_release_that_cannot_move_goes_back(self):
        self.commit("CLAUDE.md", "rules\n", "release 1")
        self.tag("v1.0.0")
        self.push()
        self.assertEqual(self.update("release").returncode, 0)
        at = self.head(self.pi)
        self.assertEqual(at, self.head(self.dev))
        self.assertNotEqual(self.g("rev-parse", "main", cwd=self.pi), at)   # detached at the tag, main behind
        self.commit("tools/new_tool.py", "x = 2\n", "add a tool")
        self.push()
        (self.pi / "tools" / "new_tool.py").write_text("mine\n")
        r = self.update("main")
        self.assertEqual(r.returncode, 1)
        self.assertIn("would be overwritten (tools/new_tool.py)", self.notice())
        self.assertEqual(self.head(self.pi), at)
        self.assertTrue(self.detached())

    def test_update_main_says_where_it_is_when_it_cannot_go_back(self):
        """The main update fails after leaving the release, and switching back fails too: the notice says the
        checkout is on main now, not "still on" the release."""
        self.commit("CLAUDE.md", "rules\n", "release 1")
        self.tag("v1.0.0")
        self.push()
        self.assertEqual(self.update("release").returncode, 0)
        at = self.head(self.pi)
        main_at = self.g("rev-parse", "main", cwd=self.pi)
        self.commit("tools/new_tool.py", "x = 2\n", "add a tool")
        self.push()
        (self.pi / "tools" / "new_tool.py").write_text("mine\n")
        fake = self.tmp / "bin"
        fake.mkdir()
        real = shutil.which("git")
        (fake / "git").write_text(f'#!/bin/sh\ncase " $* " in *" checkout -q --detach "*) exit 1 ;; esac\n'
                                  f'exec "{real}" "$@"\n')
        (fake / "git").chmod(0o755)
        r = self.update("main", env={**self.env, "PATH": f"{fake}:{self.env['PATH']}"})
        self.assertEqual(r.returncode, 1)
        n = self.notice()
        self.assertIn("would be overwritten (tools/new_tool.py)", n)
        self.assertIn(f"This checkout is now on main ({main_at[:7]}), not back on the release {at[:7]}", n)
        self.assertIn(f"checkout --detach {at[:7]}", n)
        self.assertNotIn("still on", n)

    def test_release_blocking_local_edit_names_the_file(self):
        self.commit("tools/cloud.py", "MAX_MB = 50\n", "upstream edit")
        self.tag("v1.0.0")
        self.push()
        (self.pi / "tools" / "cloud.py").write_text("MAX_MB = 10\n")
        r = self.update("release")
        self.assertEqual(r.returncode, 1)
        n = self.notice()
        self.assertIn("would be overwritten (tools/cloud.py)", n)
        self.assertIn("pi/autostart.sh update release", n)
        self.assertEqual((self.pi / "tools" / "cloud.py").read_text(), "MAX_MB = 10\n")

    def test_release_after_a_history_rewrite_moves_to_the_tag(self):
        """GitHub's main rewritten: the Pi's commits came from GitHub (its branches before the fetch), so it just
        moves to the newest release; a non-colliding uncommitted edit is carried over."""
        self.rewrite_history()
        self.commit("CLAUDE.md", "rules\n", "new rules after the rewrite")
        self.tag("v1.0.0")
        self.commit("CLAUDE.md", "rules 2\n", "untagged")
        self.push()
        (self.pi / "tools" / "cloud.py").write_text("MAX_MB = 10\n")
        r = self.update("release")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(self.pi), self.rev("v1.0.0"))
        self.assertEqual((self.pi / "tools" / "cloud.py").read_text(), "MAX_MB = 10\n")
        self.assertEqual(self.notice(), "")

    def test_release_never_moves_pi_only_work_after_a_rewrite(self):
        self.rewrite_history()
        self.tag("v1.0.0")
        self.commit("tools/pi_fix.py", "x = 1\n", "Pi-only fix", repo=self.pi)
        before = self.head(self.pi)
        r = self.update("release")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.head(self.pi), before)
        self.assertIn("commits that aren't on GitHub", self.notice())

    def test_no_pull_does_not_stop_an_explicit_update(self):
        self.commit("CLAUDE.md", "rules\n", "release 1")
        self.tag("v1.0.0")
        self.push()
        r = self.update("release", env={**self.env, "CAR_DIAG_NO_PULL": "1"})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(self.pi), self.head(self.dev))


class UpdateModeSetting(unittest.TestCase):
    """tools/platform_util.update_mode(), what `./diag update-mode` shows; same order as the shell's."""

    def mode(self, env, cfg=None):
        import sys
        sys.path.insert(0, str(ROOT / "tools"))
        import platform_util as pu
        from unittest import mock
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / ".car-diag.json"
            if cfg is not None:
                path.write_text(json.dumps(cfg))
            clean = {k: v for k, v in os.environ.items() if k not in ("CAR_DIAG_NO_PULL", "CAR_DIAG_UPDATE")}
            with mock.patch.object(pu, "CONFIG", path), mock.patch.dict(os.environ, {**clean, **env}, clear=True):
                return pu.update_mode()

    def test_order(self):
        self.assertEqual(self.mode({}), ("off", "default"))
        self.assertEqual(self.mode({}, {"update": "release"}), ("release", "saved"))
        self.assertEqual(self.mode({}, {"update": "off"}), ("off", "saved"))
        self.assertEqual(self.mode({}, {"update": "bogus"}), ("off", "default"))
        self.assertEqual(self.mode({}, ["update", "main"]), ("off", "default"))   # not an object: no exception
        self.assertEqual(self.mode({"CAR_DIAG_UPDATE": "Main"}, {"update": "off"}), ("main", "CAR_DIAG_UPDATE"))
        self.assertEqual(self.mode({"CAR_DIAG_UPDATE": "nightly"}, {"update": "main"}), ("off", "CAR_DIAG_UPDATE"))
        self.assertEqual(self.mode({"CAR_DIAG_NO_PULL": "1", "CAR_DIAG_UPDATE": "main"}, {"update": "main"}),
                         ("off", "CAR_DIAG_NO_PULL"))
        self.assertEqual(self.mode({"CAR_DIAG_NO_PULL": "0"}, {"update": "main"}), ("main", "saved"))


@unittest.skipIf(os.name == "nt" or not shutil.which("bash"), "bash service script")
class UpdateModeParity(unittest.TestCase):
    """One table through both readers: `pi/autostart.sh mode` (what boots use) and platform_util.update_mode()
    (what `./diag update-mode` shows). Settings file via CAR_DIAG_CONFIG, which both honour."""

    CASES = [   # (env, settings file text or None, expected mode)
        ({}, None, "off"),
        ({}, '{"update": "release"}', "release"),
        ({}, '{"update": " Main\\n\\t"}', "main"),        # ends trimmed, any case
        ({}, '{"update": "ma in"}', "off"),               # inner whitespace is not trimmed
        ({}, '{"update": "\\u00a0main"}', "off"),         # only ASCII whitespace is trimmed
        ({}, '{"update": "off"}', "off"),
        ({}, '{"update": 5}', "off"),
        ({}, '["update", "main"]', "off"),                # JSON but not an object
        ({}, '"main"', "off"),
        ({}, "not json", "off"),
        ({}, "", "off"),
        ({"CAR_DIAG_UPDATE": "RELEASE"}, '{"update": "main"}', "release"),
        ({"CAR_DIAG_UPDATE": "\tmain "}, None, "main"),
        ({"CAR_DIAG_UPDATE": "nightly"}, '{"update": "main"}', "off"),
        ({"CAR_DIAG_UPDATE": "   "}, '{"update": "main"}', "off"),   # set, not empty: overrides, unknown
        ({"CAR_DIAG_UPDATE": ""}, '{"update": "main"}', "main"),     # empty = not set
        ({"CAR_DIAG_NO_PULL": "1"}, '{"update": "main"}', "off"),
        ({"CAR_DIAG_NO_PULL": "true"}, '{"update": "main"}', "off"),
        ({"CAR_DIAG_NO_PULL": " YES "}, '{"update": "main"}', "off"),
        ({"CAR_DIAG_NO_PULL": "0"}, '{"update": "main"}', "main"),
        ({"CAR_DIAG_NO_PULL": "no"}, '{"update": "main"}', "main"),
        ({"CAR_DIAG_NO_PULL": "false", "CAR_DIAG_UPDATE": "release"}, None, "release"),
    ]

    def test_bash_and_python_agree(self):
        import sys
        with tempfile.TemporaryDirectory() as d:
            for env_add, text, want in self.CASES:
                cfg = Path(d) / "settings.json"
                if text is None:
                    cfg.unlink(missing_ok=True)
                else:
                    cfg.write_text(text, encoding="utf-8")
                env = {k: v for k, v in os.environ.items()
                       if k not in ("CAR_DIAG_NO_PULL", "CAR_DIAG_UPDATE", "CAR_DIAG_CONFIG")}
                env.update(env_add, CAR_DIAG_CONFIG=str(cfg), HOME=d)
                sh = subprocess.run(["bash", str(SCRIPT), "mode"], capture_output=True, text=True, env=env,
                                    timeout=30)
                py = subprocess.run([sys.executable, "-c", "import platform_util as pu; print(pu.update_mode()[0])"],
                                    capture_output=True, text=True, env=env, cwd=ROOT / "tools", timeout=30)
                case = f"{env_add} {text!r}"
                self.assertEqual(py.returncode, 0, case + py.stderr)
                self.assertEqual(sh.stdout.strip(), want, case + sh.stderr)
                self.assertEqual(py.stdout.strip(), want, case)


@unittest.skipIf(os.name == "nt" or not shutil.which("bash"), "bash service script")
class DiagUpdateModeCommand(unittest.TestCase):
    """`./diag update-mode`: saves the mode, says what it does, and says when an env var overrides it."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.cfg = self.tmp / "settings.json"
        self.env = {k: v for k, v in os.environ.items()
                    if k not in ("CAR_DIAG_NO_PULL", "CAR_DIAG_UPDATE", "CAR_DIAG_CONFIG")}
        self.env.update(CAR_DIAG_CONFIG=str(self.cfg), HOME=str(self.tmp), CAR_DIAG_VOICE="0")

    def diag(self, *args, **env):
        import sys
        return subprocess.run([sys.executable, str(ROOT / "diag.py"), "update-mode", *args], capture_output=True,
                              text=True, env={**self.env, **env}, timeout=30)

    def test_default_is_off(self):
        r = self.diag()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(),
                         "update mode off: never updates at boot (update by hand: pi/autostart.sh update release)")
        self.assertFalse(self.cfg.exists())   # showing it saves nothing

    def test_saves_the_mode_and_keeps_other_settings(self):
        self.cfg.write_text(json.dumps({"voice": False}))
        r = self.diag("Release")
        self.assertEqual(r.returncode, 0, r.stderr)
        first, hint = r.stdout.strip().split("\n")
        self.assertEqual(first, "update mode release: moves to the newest release tag (vX.Y.Z) at boot")
        self.assertRegex(hint, r"^(No release known here yet|The next boot \(or pi/autostart.sh update release\) moves|This checkout is on)")
        self.assertEqual(json.loads(self.cfg.read_text()), {"voice": False, "update": "release"})
        r = self.diag("main")
        self.assertIn("update mode main: pulls every new commit on main at boot (unreviewed)", r.stdout)
        self.assertEqual(json.loads(self.cfg.read_text())["update"], "main")
        self.assertEqual(self.diag().stdout, r.stdout)

    def test_unknown_argument_is_refused_and_not_saved(self):
        r = self.diag("nightly")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("usage: diag update-mode [off|release|main]", r.stdout + r.stderr)
        self.assertFalse(self.cfg.exists())

    def test_settings_file_that_is_not_an_object(self):
        for text in ("[1, 2]", "not json"):
            self.cfg.write_text(text)
            r = self.diag()
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("update mode off", r.stdout)
            r = self.diag("release")   # saving would replace it: refused, file untouched
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("isn't a JSON object, so it wasn't changed", r.stderr)
            self.assertEqual(self.cfg.read_text(), text)

    def test_env_update_overrides(self):
        self.diag("off")
        r = self.diag(CAR_DIAG_UPDATE="main")
        self.assertIn("update mode main:", r.stdout)
        self.assertIn("(CAR_DIAG_UPDATE=main overrides the saved setting)", r.stdout)

    def test_env_update_unknown_value_says_so(self):
        self.diag("main")
        r = self.diag(CAR_DIAG_UPDATE="nightly")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("update mode off:", r.stdout)
        self.assertIn("CAR_DIAG_UPDATE=nightly overrides the saved setting", r.stdout)
        self.assertIn("that value isn't recognised (off, release or main), so the mode is off", r.stdout)
        r = self.diag("release", CAR_DIAG_UPDATE="nightly")   # saving while the env var overrides: still said
        self.assertEqual(json.loads(self.cfg.read_text())["update"], "release")
        self.assertIn("update mode off:", r.stdout)
        self.assertIn("isn't recognised", r.stdout)

    def test_no_pull_note(self):
        self.diag("main")
        r = self.diag(CAR_DIAG_NO_PULL="1")
        self.assertIn("update mode off:", r.stdout)
        self.assertIn("(CAR_DIAG_NO_PULL=1 is set: it overrides the saved setting)", r.stdout)
        r = self.diag(CAR_DIAG_NO_PULL="0")
        self.assertIn("update mode main:", r.stdout)
        self.assertNotIn("NO_PULL", r.stdout)

    def test_release_hint(self):
        import sys
        sys.path.insert(0, str(ROOT / "tools"))
        import platform_util as pu
        repo = self.tmp / "repo"
        env = {**self.env, "GIT_CONFIG_GLOBAL": str(self.tmp / "gitconfig"), "GIT_CONFIG_NOSYSTEM": "1"}
        (self.tmp / "gitconfig").write_text("[user]\n\tname = T\n\temail = t@example.invalid\n")
        from unittest import mock

        def git(*a):
            subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, env=env)
        repo.mkdir()
        git("init", "-q")
        git("commit", "-q", "--allow-empty", "-m", "one")
        with mock.patch.dict(os.environ, env):
            head = subprocess.run(["git", "-C", str(repo), "rev-parse", "--short=7", "HEAD"], capture_output=True,
                                  text=True, env=env).stdout.strip()
            git("tag", "v5.0.0")   # a local tag, not one of GitHub's releases: never counts
            self.assertIn("No release known here yet", pu.release_hint(repo))
            self.assertIn(f"stays on {head}", pu.release_hint(repo))
            ns = "refs/car-diag/releases/"
            git("update-ref", ns + "v1.9.0", "HEAD")
            git("tag", "pi-experiment")
            self.assertEqual(pu.release_hint(repo), "This checkout is on v1.9.0, the newest release known here.")
            git("commit", "-q", "--allow-empty", "-m", "two")
            git("update-ref", ns + "v1.10.0", "HEAD")
            git("update-ref", ns + "v2.0.0-rc1", "HEAD")
            git("checkout", "-q", "--detach", ns + "v1.9.0")
            hint = pu.release_hint(repo)
            self.assertIn("moves this checkout (v1.9.0) to v1.10.0", hint)
            self.assertIn("pi/autostart.sh update release", hint)
        self.assertEqual(pu.release_hint(self.tmp / "not-a-repo"), "")

    def test_autostart_status_shows_the_mode(self):
        self.diag("release")
        r = subprocess.run(["bash", str(SCRIPT), "status"], capture_output=True, text=True, env=self.env, timeout=30)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("boot updates: release (change: ./diag update-mode off|release|main)", r.stdout)
        r = subprocess.run(["bash", str(SCRIPT), "status"], capture_output=True, text=True,
                           env={**self.env, "CAR_DIAG_NO_PULL": "yes"}, timeout=30)
        self.assertIn("boot updates: off (change:", r.stdout)


if __name__ == "__main__":
    unittest.main()
