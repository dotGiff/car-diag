"""pi/autostart.sh update: the boot-time repo update says why it failed and heals a rewritten history.

2026-12-02: GitHub's main was rewritten (filter-repo) and force-pushed. The Pi's `git pull --ff-only` then
failed on every boot until 2026-12-04, logged only as "offline or local changes", and nobody heard about it.
Each case here builds a throwaway "GitHub" (bare repo), a dev clone that pushes to it and a Pi clone that
runs the real script, with HOME pointed at a temp dir so the log and notice files stay inside it.

2026-12-06: before the repo goes public, the boot update became opt-in (`./diag update-mode off|main`,
default off), so nobody following the Pi guide runs unreviewed commits from main on a box in their car.
AutostartUpdate covers mode main (the maintainer's Pi); UpdateModes covers off and the switches.

2026-12-07 (PR #112 reviews): main mode pulls only the local main from the remote it tracks (a detached checkout on
GitHub switches to main first, and back if the update fails). It never overwrites untracked or ignored files
(vehicles/ is ignored), never resets Pi-only commits, and keeps a commit the reset would leave with no ref under
refs/car-diag/left/. A fetch failure says "offline" only when the network is down. A release mode (newest release
tag only) is issue #113: "release" is unknown, so off. Bash and Python read the mode from one table
(UpdateModeParity).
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
        self.assertIn(f"reset from {before_reset[:7]} to origin/main", n)
        self.assertIn("The old commit is kept as refs/car-diag/left/", n)
        self.assertNotIn("FAILED", n)
        self.assertEqual(self.notice(), "")   # the note is shown once
        left = self.g("for-each-ref", "--format=%(objectname)", "refs/car-diag/left", cwd=self.pi)
        self.assertEqual(left, before_reset)   # the old main, kept

    def ignore_vehicles(self):
        """vehicles/ ignored on the Pi (the real repo's .gitignore does this) and a file there GitHub now tracks."""
        (self.pi / ".git" / "info" / "exclude").write_text("vehicles/\n")
        (self.dev / "vehicles" / "demo").mkdir(parents=True)
        (self.dev / "vehicles" / "demo" / "profile.md").write_text("from GitHub\n")
        self.g("add", "-f", "vehicles/demo/profile.md", cwd=self.dev)
        self.g("commit", "-q", "-m", "add a demo vehicle", cwd=self.dev)
        self.push()
        mine = self.pi / "vehicles" / "demo" / "profile.md"
        mine.parent.mkdir(parents=True)
        mine.write_text("the owner's car\n")
        return mine

    def test_fast_forward_never_overwrites_an_ignored_file(self):
        mine = self.ignore_vehicles()
        before = self.head(self.pi)
        r = self.update()
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.head(self.pi), before)
        self.assertEqual(mine.read_text(), "the owner's car\n")
        self.assertIn("would be overwritten (vehicles/demo/profile.md)", self.notice())

    def test_rewrite_reset_never_overwrites_an_untracked_file(self):
        self.rewrite_history()
        self.commit("tools/new_tool.py", "x = 2\n", "add a tool")
        self.push()
        mine = self.pi / "tools" / "new_tool.py"
        mine.write_text("mine\n")
        before = self.head(self.pi)
        r = self.update()
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.head(self.pi), before)
        self.assertEqual(mine.read_text(), "mine\n")
        n = self.notice()
        self.assertIn("history was rewritten, but resetting to it would overwrite files on the Pi that git doesn't "
                      "track (tools/new_tool.py)", n)
        self.assertEqual(self.g("for-each-ref", "refs/car-diag", cwd=self.pi), "")

    def test_rewrite_reset_never_overwrites_an_ignored_file(self):
        self.rewrite_history()
        mine = self.ignore_vehicles()
        before = self.head(self.pi)
        r = self.update()
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.head(self.pi), before)
        self.assertEqual(mine.read_text(), "the owner's car\n")
        self.assertIn("doesn't track (vehicles/demo/profile.md)", self.notice())

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root ignores permissions")
    def test_rewrite_reset_stops_when_the_old_commit_cannot_be_kept(self):
        self.rewrite_history()
        left = self.pi / ".git" / "refs" / "car-diag" / "left"
        left.mkdir(parents=True)
        left.chmod(0o555)   # no ref can be created under it
        self.addCleanup(left.chmod, 0o755)
        before = self.head(self.pi)
        r = self.update()
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.head(self.pi), before)
        self.assertIn(f"the Pi's commit {before[:7]} couldn't be saved under refs/car-diag/left", self.notice())

    def test_failed_reset_drops_the_kept_ref(self):
        self.rewrite_history()
        before = self.head(self.pi)
        fake = self.tmp / "bin"
        fake.mkdir()
        real = shutil.which("git")
        (fake / "git").write_text(f'#!/bin/sh\ncase " $* " in *" reset -q --hard "*) exit 1 ;; esac\n'
                                  f'exec "{real}" "$@"\n')
        (fake / "git").chmod(0o755)
        r = self.update(env={**self.env, "PATH": f"{fake}:{self.env['PATH']}"})
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.head(self.pi), before)
        self.assertIn("the reset to origin/main failed", self.notice())
        self.assertEqual(self.g("for-each-ref", "refs/car-diag", cwd=self.pi), "")

    # --- a file where the Pi has a directory, or the reverse (round 5) -----------------------------------------
    def fake_git(self, script):
        """A `git` on PATH that runs `script` (sh) first, then the real git; returns the env to use it."""
        fake = self.tmp / "bin"
        fake.mkdir(exist_ok=True)
        (fake / "git").write_text(f'#!/bin/sh\n{script}\nexec "{shutil.which("git")}" "$@"\n')
        (fake / "git").chmod(0o755)
        return {**self.env, "PATH": f"{fake}:{self.env['PATH']}"}

    def collide(self, github_file_pi_dir):
        """GitHub gains vehicles/fusion and notes; the Pi has an ignored vehicles/... and an untracked notes...
        at the same place, one level apart. github_file_pi_dir: GitHub has the files, the Pi directories under
        them; else GitHub has directories where the Pi has files. Returns the Pi's paths and their contents."""
        (self.pi / ".git" / "info" / "exclude").write_text("vehicles/\n")
        if github_file_pi_dir:
            theirs, mine = ["vehicles/fusion", "notes"], ["vehicles/fusion/profile.md", "notes/today.md"]
        else:
            theirs, mine = ["vehicles/fusion/profile.md", "notes/x"], ["vehicles/fusion", "notes"]
        for t in theirs:
            self.commit(t, "from GitHub\n", f"add {t}")
        self.push()
        kept = {}
        for m in mine:
            f = self.pi / m
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(f"the owner's {m}\n")
            kept[m] = f.read_text()
        return kept

    def assert_kept(self, kept, before, r):
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(self.head(self.pi), before)
        n = self.notice()
        for m, text in kept.items():
            self.assertEqual((self.pi / m).read_text(), text, m)
            self.assertIn(m, n)
        self.assertNotIn("(see ", n)   # the files are named, never "see the log"

    def test_fast_forward_never_deletes_a_directory_for_a_file(self):
        kept, before = self.collide(True), self.head(self.pi)
        self.assert_kept(kept, before, self.update())

    def test_fast_forward_never_deletes_a_file_for_a_directory(self):
        kept, before = self.collide(False), self.head(self.pi)
        self.assert_kept(kept, before, self.update())

    def test_rewrite_reset_never_deletes_a_directory_for_a_file(self):
        self.rewrite_history()
        kept, before = self.collide(True), self.head(self.pi)
        self.assert_kept(kept, before, self.update())
        self.assertIn("resetting to it would overwrite files", self.notice() or self.log())

    def test_rewrite_reset_never_deletes_a_file_for_a_directory(self):
        self.rewrite_history()
        kept, before = self.collide(False), self.head(self.pi)
        self.assert_kept(kept, before, self.update())

    def test_stale_local_main_never_overwrites_an_ignored_file(self):
        """Detached at GitHub's main, local main old: it still tracks vehicles/notes.md, which GitHub has since
        dropped and the Pi now ignores and fills with the owner's notes. Switching to main would overwrite it."""
        self.commit("vehicles/notes.md", "template\n", "add notes")
        self.push()
        self.g("pull", "-q", cwd=self.pi)
        self.g("rm", "-q", "vehicles/notes.md", cwd=self.dev)
        self.g("commit", "-q", "-m", "drop notes", cwd=self.dev)
        self.commit("CLAUDE.md", "rules\n", "new rules")
        self.push()
        self.g("fetch", "-q", cwd=self.pi)
        self.g("checkout", "-q", "--detach", "origin/main", cwd=self.pi)
        (self.pi / ".git" / "info" / "exclude").write_text("vehicles/\n")
        notes = self.pi / "vehicles" / "notes.md"
        notes.parent.mkdir(exist_ok=True)
        notes.write_text("the owner's notes\n")
        before = self.head(self.pi)
        r = self.update()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(notes.read_text(), "the owner's notes\n")
        self.assertEqual(self.head(self.pi), before)
        n = self.notice()
        self.assertIn("switching from the detached checkout", n)
        self.assertIn("(vehicles/notes.md)", n)

    def test_switch_back_never_overwrites_an_untracked_file(self):
        """The update fails after switching to main, and by then a file the detached commit tracks exists
        untracked (written here by a fake git right after the switch): it doesn't switch back over it."""
        self.commit("CLAUDE.md", "rules\n", "new rules")
        self.push()
        self.g("fetch", "-q", cwd=self.pi)
        self.g("checkout", "-q", "--detach", "origin/main", cwd=self.pi)
        before = self.head(self.pi)
        env = self.fake_git('case " $* " in *" checkout -q main "*) '
                            f'"{shutil.which("git")}" "$@" || exit 1; printf mine > "{self.pi}/CLAUDE.md"; exit 0 ;; esac')
        r = self.update(env=env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual((self.pi / "CLAUDE.md").read_text(), "mine")
        n = self.notice()
        self.assertIn("would be overwritten (CLAUDE.md)", n)
        self.assertIn(f"not back on {before[:7]} (switching back would overwrite files git doesn't track: CLAUDE.md)", n)

    def test_safety_ref_ignores_a_stale_remote_branch(self):
        """A remote-tracking branch from before (never pruned) is no safe place: the old commit still gets a ref."""
        before = self.head(self.pi)
        self.g("update-ref", "refs/remotes/origin/old-feature", "HEAD", cwd=self.pi)
        self.g("update-ref", "refs/stash", "HEAD", cwd=self.pi)   # the stash doesn't count either
        self.rewrite_history()
        r = self.update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        left = self.g("for-each-ref", "--format=%(objectname)", "refs/car-diag/left", cwd=self.pi)
        self.assertEqual(left, before)

    def test_a_local_tag_keeps_the_old_commit(self):
        self.g("tag", "mine", cwd=self.pi)
        self.rewrite_history()
        self.assertEqual(self.update().returncode, 0)
        self.assertEqual(self.g("for-each-ref", "refs/car-diag", cwd=self.pi), "")
        self.assertNotIn("kept as", self.notice())

    def test_fetch_timeout_is_not_called_offline(self):
        fake = self.tmp / "tbin"
        fake.mkdir()
        (fake / "timeout").write_text("#!/bin/sh\nexit 124\n")
        (fake / "timeout").chmod(0o755)
        r = self.update(env={**self.env, "PATH": f"{fake}:{self.env['PATH']}"})
        self.assertEqual(r.returncode, 1)
        n = self.notice()
        self.assertIn("fetching from GitHub (origin) timed out after 60 s (slow connection?)", n)
        self.assertNotIn("offline", n)

    def test_fetch_never_waits_for_a_prompt(self):
        seen = self.tmp / "fetch-env"
        env = self.fake_git(f'case " $* " in *" fetch "*) echo "$GIT_TERMINAL_PROMPT|$GIT_SSH_COMMAND" >> "{seen}" ;; esac')
        self.assertEqual(self.update(env=env).returncode, 0)
        self.assertEqual(seen.read_text().splitlines(), ["0|ssh -oBatchMode=yes"])
        seen.unlink()
        self.assertEqual(self.update(env={**env, "GIT_SSH_COMMAND": "ssh -i key"}).returncode, 0)
        self.assertEqual(seen.read_text().splitlines(), ["0|ssh -i key"])   # an existing one is kept

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root ignores permissions")
    def test_saved_patch_is_named_when_the_reset_stops(self):
        self.rewrite_history()
        (self.pi / "tools" / "cloud.py").write_text("MAX_MB = 10\n")
        left = self.pi / ".git" / "refs" / "car-diag" / "left"
        left.mkdir(parents=True)
        left.chmod(0o555)
        self.addCleanup(left.chmod, 0o755)
        for _ in range(2):
            self.assertEqual(self.update().returncode, 1)
        patches = sorted((self.home / ".cache").glob("car-diag-local-edits-*.patch"))
        self.assertEqual(len(patches), 2)   # one per run, never overwritten
        n = self.notice()
        self.assertTrue(any(f"the uncommitted edits were also saved to {p}" in n for p in patches), n)
        self.assertEqual((self.pi / "tools" / "cloud.py").read_text(), "MAX_MB = 10\n")

    def test_a_local_branch_named_like_the_remote_one_is_not_used(self):
        """The target is refs/remotes/origin/main, never a local branch someone named origin/main."""
        self.g("branch", "origin/main", "HEAD~1", cwd=self.pi)
        self.commit("CLAUDE.md", "rules\n", "new rules")
        self.push()
        r = self.update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(self.pi), self.head(self.dev))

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
        self.assertIn("If they're the Pi's own work, push them from a computer; if GitHub dropped them on purpose, "
                      "reset the Pi to GitHub: git -C", n)
        self.assertIn("reset --keep origin/main", n)
        self.assertNotIn("push or drop", n)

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

    def test_another_branch_is_refused(self):
        self.g("checkout", "-q", "-b", "local-only", cwd=self.pi)
        before = self.head(self.pi)
        self.commit("CLAUDE.md", "rules\n", "new rules")
        self.push()
        r = self.update()
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.head(self.pi), before)
        self.assertIn("the checkout is on branch 'local-only', not main; boot updates only pull main", self.notice())

    def test_no_local_main_says_so(self):
        self.g("checkout", "-q", "-b", "other", cwd=self.pi)
        self.g("branch", "-q", "-D", "main", cwd=self.pi)
        r = self.update()
        self.assertEqual(r.returncode, 1)
        self.assertIn("no local main branch that tracks GitHub", self.notice())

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
        self.assertIn("pi/autostart.sh update main", r.stdout)   # how to update by hand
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
        for mode in ("off", "nightly", "release"):   # release mode is #113: unknown, so off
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
        self.push()
        r = self.update("main")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(self.pi), self.head(self.dev))
        self.assertEqual(self.update("nightly").returncode, 2)

    def test_manual_release_update_is_not_available_yet(self):
        before = self.head(self.pi)
        self.commit("CLAUDE.md", "rules\n", "new rules")
        self.push()
        r = self.update("release")
        self.assertEqual(r.returncode, 2)
        self.assertIn("release mode isn't available yet (#113)", r.stdout)
        self.assertEqual(self.head(self.pi), before)

    def test_no_pull_does_not_stop_an_explicit_update(self):
        self.commit("CLAUDE.md", "rules\n", "new rules")
        self.push()
        r = self.update("main", env={**self.env, "CAR_DIAG_NO_PULL": "1"})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(self.pi), self.head(self.dev))

    # --- a detached checkout of a GitHub commit -------------------------------------------------------------
    def detached(self):
        return subprocess.run(["git", "symbolic-ref", "-q", "HEAD"], cwd=self.pi, env=self.env).returncode == 1

    def detach_behind_main(self):
        """The Pi detached at main's first commit (checked out by hand), local main one commit ahead of it."""
        self.g("checkout", "-q", "--detach", "HEAD~1", cwd=self.pi)
        (self.pi / "tools").mkdir(exist_ok=True)   # the first commit has no tools/
        return self.head(self.pi), self.g("rev-parse", "main", cwd=self.pi)

    def test_detached_on_github_switches_to_main(self):
        self.detach_behind_main()
        self.commit("CLAUDE.md", "rules\n", "new rules")
        self.push()
        r = self.update("main")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.g("symbolic-ref", "--short", "HEAD", cwd=self.pi), "main")
        self.assertEqual(self.head(self.pi), self.head(self.dev))
        self.assertEqual(self.notice(), "")

    def test_detached_update_that_cannot_move_goes_back(self):
        at, _ = self.detach_behind_main()
        self.commit("tools/new_tool.py", "x = 2\n", "add a tool")
        self.push()
        (self.pi / "tools" / "new_tool.py").write_text("mine\n")
        r = self.update("main")
        self.assertEqual(r.returncode, 1)
        n = self.notice()
        self.assertIn("would be overwritten (tools/new_tool.py)", n)
        self.assertIn(f"still on {at[:7]}", n)
        self.assertEqual(self.head(self.pi), at)
        self.assertTrue(self.detached())

    def test_detached_update_says_where_it_is_when_it_cannot_go_back(self):
        """The update fails after switching to main, and switching back fails too: the notice says the checkout is
        on main now, not "still on" the detached commit."""
        at, main_at = self.detach_behind_main()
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
        self.assertIn(f"This checkout is now on main ({main_at[:7]}), not back on {at[:7]}", n)
        self.assertIn(f"checkout --detach {at[:7]}", n)
        self.assertNotIn("still on", n)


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
        self.assertEqual(self.mode({}, {"update": "release"}), ("off", "default"))   # release mode: #113
        self.assertEqual(self.mode({}, {"update": "main"}), ("main", "saved"))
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
        ({}, '{"update": "release"}', "off"),             # release mode is #113: unknown
        ({}, '{"update": "main"}', "main"),
        ({}, '{"update": " Main\\n\\t"}', "main"),        # ends trimmed, any case
        ({}, '{"update": "ma in"}', "off"),               # inner whitespace is not trimmed
        ({}, '{"update": "\\u00a0main"}', "off"),         # only ASCII whitespace is trimmed
        ({}, '{"update": "off"}', "off"),
        ({}, '{"update": 5}', "off"),
        ({}, '["update", "main"]', "off"),                # JSON but not an object
        ({}, '"main"', "off"),
        ({}, "not json", "off"),
        ({}, "", "off"),
        ({"CAR_DIAG_UPDATE": "RELEASE"}, '{"update": "main"}', "off"),
        ({"CAR_DIAG_UPDATE": "\tmain "}, None, "main"),
        ({"CAR_DIAG_UPDATE": "nightly"}, '{"update": "main"}', "off"),
        ({"CAR_DIAG_UPDATE": "   "}, '{"update": "main"}', "off"),   # set, not empty: overrides, unknown
        ({"CAR_DIAG_UPDATE": ""}, '{"update": "main"}', "main"),     # empty = not set
        ({"CAR_DIAG_NO_PULL": "1"}, '{"update": "main"}', "off"),
        ({"CAR_DIAG_NO_PULL": "true"}, '{"update": "main"}', "off"),
        ({"CAR_DIAG_NO_PULL": " YES "}, '{"update": "main"}', "off"),
        ({"CAR_DIAG_NO_PULL": "0"}, '{"update": "main"}', "main"),
        ({"CAR_DIAG_NO_PULL": "no"}, '{"update": "main"}', "main"),
        ({"CAR_DIAG_NO_PULL": "false", "CAR_DIAG_UPDATE": "main"}, None, "main"),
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
                         "update mode off: never updates at boot (update by hand: pi/autostart.sh update main)")
        self.assertFalse(self.cfg.exists())   # showing it saves nothing

    def test_saves_the_mode_and_keeps_other_settings(self):
        self.cfg.write_text(json.dumps({"voice": False}))
        r = self.diag("Main")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "update mode main: pulls every new commit on main at boot (unreviewed)")
        self.assertEqual(json.loads(self.cfg.read_text()), {"voice": False, "update": "main"})
        self.assertEqual(self.diag().stdout, r.stdout)
        r = self.diag("off")
        self.assertIn("update mode off:", r.stdout)
        self.assertEqual(json.loads(self.cfg.read_text()), {"voice": False, "update": "off"})

    def test_release_is_refused_and_not_saved(self):
        self.diag("main")
        r = self.diag("release")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("release mode isn't available yet (#113)", r.stderr)
        self.assertEqual(json.loads(self.cfg.read_text())["update"], "main")

    def test_save_is_atomic_and_keeps_the_file(self):
        """Written to a temp file and renamed over it: no half-written settings, no temp left, same permissions,
        and a symlinked settings file stays a symlink."""
        real = self.tmp / "real.json"
        real.write_text(json.dumps({"voice": False}))
        real.chmod(0o600)
        self.cfg.symlink_to(real)
        r = self.diag("main")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.cfg.is_symlink())
        self.assertEqual(json.loads(real.read_text()), {"voice": False, "update": "main"})
        self.assertEqual(real.stat().st_mode & 0o777, 0o600)
        self.assertEqual(sorted(f.name for f in self.tmp.iterdir() if f.name.endswith(".tmp")), [])

    def test_unknown_argument_is_refused_and_not_saved(self):
        r = self.diag("nightly")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("usage: diag update-mode [off|main]", r.stdout + r.stderr)
        self.assertFalse(self.cfg.exists())

    def test_settings_file_that_is_not_an_object(self):
        for text in ("[1, 2]", "not json"):
            self.cfg.write_text(text)
            r = self.diag()
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("update mode off", r.stdout)
            r = self.diag("main")   # saving would replace it: refused, file untouched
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
        self.assertIn("that value isn't recognised (off or main), so the mode is off", r.stdout)
        r = self.diag("RELEASE", CAR_DIAG_UPDATE="release")
        self.assertNotEqual(r.returncode, 0)
        r = self.diag(CAR_DIAG_UPDATE="release")
        self.assertIn("update mode off:", r.stdout)
        self.assertIn("release mode isn't available yet (#113), so the mode is off", r.stdout)
        r = self.diag("off", CAR_DIAG_UPDATE="nightly")   # saving while the env var overrides: still said
        self.assertEqual(json.loads(self.cfg.read_text())["update"], "off")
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

    def test_autostart_status_shows_the_mode(self):
        self.diag("main")
        r = subprocess.run(["bash", str(SCRIPT), "status"], capture_output=True, text=True, env=self.env, timeout=30)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("boot updates: main (change: ./diag update-mode off|main)", r.stdout)
        r = subprocess.run(["bash", str(SCRIPT), "status"], capture_output=True, text=True,
                           env={**self.env, "CAR_DIAG_NO_PULL": "yes"}, timeout=30)
        self.assertIn("boot updates: off (change:", r.stdout)


if __name__ == "__main__":
    unittest.main()
