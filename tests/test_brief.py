"""Pre-job "bring this" briefs (tools/brief.py, tools/briefs.json). Issue #10.

Run: python -m unittest discover -s tests

The repo tests run on the real tools/briefs.json and .claude/skills/. The failure cases use small synthetic
skill dirs in a temp folder (no fixtures on disk: each SKILL.md is a few lines).
"""
import contextlib
import copy
import io
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import brief  # noqa: E402

# Test types the issue names, mapped to the brief ids that cover them.
ISSUE_TYPES = {"leak hunt": "leak-hunt", "misfire swap": "misfire-swap", "charging": "charging",
               "cold start": "cold-start", "evap": "evap", "cooling": "cooling"}
# Hands-on tests each existing skill runs (from reading the skills), and the brief that must cover it.
SKILL_TESTS = {
    "check-engine": ["idle-2500", "cruise", "leak-hunt", "misfire-swap"],
    "cold-start": ["cold-start"],
    "charging": ["charging", "charging-drain"],
    "evap-leak": ["evap"],
    "cooling": ["cooling"],
    "lean-vacuum": ["idle-2500", "leak-hunt"],
    "test-drive": ["test-drive"],
}


def make_skills(tmp, skills):
    for name, text in skills.items():
        d = Path(tmp) / name
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text(text, encoding="utf-8")
    return Path(tmp)


class Repo(unittest.TestCase):
    """The real definitions and skills pass the check."""

    def setUp(self):
        self.data = brief.load()

    def test_check_passes(self):
        errs, _ = brief.check(self.data)
        self.assertEqual(errs, [])

    def test_issue_types_defined(self):
        for name, bid in ISSUE_TYPES.items():
            self.assertIn(bid, self.data["briefs"], name)

    def test_each_skill_shows_its_briefs(self):
        _, shown = brief.check(self.data)
        for skill, ids in SKILL_TESTS.items():
            for bid in ids:
                self.assertIn(bid, shown[skill], f"{skill} should show {bid}")

    def test_every_field_present(self):
        for bid, b in self.data["briefs"].items():
            for f in ("tools", "consumables", "helper", "time", "safety"):
                self.assertIn(f, b, bid)
            self.assertNotIn("\n", b["safety"], bid)

    def test_phone_short(self):
        for bid, b in self.data["briefs"].items():
            text = brief.render(bid, b, self.data["always"])
            self.assertLessEqual(text.count("\n") + 1, brief.MAX_LINES, bid)
            self.assertLessEqual(len(text), brief.MAX_CHARS, bid)
            self.assertTrue(text.startswith("BRING THIS: "), bid)
            self.assertIn("SAFETY: ", text, bid)

    def test_leak_hunt_content(self):
        text = brief.render("leak-hunt", self.data["briefs"]["leak-hunt"], self.data["always"])
        self.assertIn("carb", text)
        self.assertIn("tape", text)
        self.assertIn("lid open", text)
        self.assertIn("exhaust manifolds", text)

    def test_cli(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = brief.main(["charging"])
        self.assertEqual(rc, 0)
        self.assertIn("Battery and alternator", out.getvalue())
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(brief.main(["no-such-test"]), 2)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(brief.main(["check"]), 0)


class Failures(unittest.TestCase):
    """The check fails in each way the issue cares about."""

    def setUp(self):
        self.data = {"always": "adapter", "no_hands_on": ["intake"],
                     "briefs": {"leak-hunt": copy.deepcopy(brief.load()["briefs"]["leak-hunt"])}}
        self.data["briefs"]["leak-hunt"]["skills"] = ["lean"]
        self.data["briefs"]["leak-hunt"]["planned"] = []

    def run_check(self, skills):
        with tempfile.TemporaryDirectory() as tmp:
            errs, _ = brief.check(self.data, make_skills(tmp, skills))
        return errs

    def test_ok(self):
        errs = self.run_check({"lean": "## 1. Ask\nSend `./diag run brief leak-hunt`.\n## 2\n`./diag $V leak_hunt 20`\n",
                               "intake": "no hands-on\n"})
        self.assertEqual(errs, [])

    def test_unknown_test_type(self):
        errs = self.run_check({"lean": "## 1\n`./diag run brief leak-hunt` then `./diag run brief misfire-swap`\n",
                               "intake": ""})
        self.assertTrue(any("misfire-swap" in e and "no such test type" in e for e in errs), errs)

    def test_new_skill_without_brief(self):
        errs = self.run_check({"lean": "## 1\n`./diag run brief leak-hunt`\n", "intake": "",
                               "misfire": "## 1\n`./diag $V obd_log misfire_drive 900`\n"})
        self.assertTrue(any(e.startswith("misfire: shows no brief") for e in errs), errs)

    def test_placeholder_counts(self):
        errs = self.run_check({"lean": "## 1\n`./diag run brief leak-hunt`\n", "intake": "",
                               "fix-check": "## 1\nShow `./diag run brief <test>` for the test that found it.\n"})
        self.assertEqual(errs, [])

    def test_listed_skill_missing_its_brief(self):
        errs = self.run_check({"lean": "## 1\nnothing here\n", "intake": ""})
        self.assertTrue(any("should show brief 'leak-hunt'" in e for e in errs), errs)

    def test_planned_skill_that_now_exists(self):
        self.data["briefs"]["leak-hunt"]["planned"] = ["vacuum"]
        errs = self.run_check({"lean": "## 1\n`./diag run brief leak-hunt`\n", "intake": "",
                               "vacuum": "## 1\n`./diag run brief <test>`\n"})
        self.assertTrue(any(e.startswith("vacuum: should show brief 'leak-hunt'") for e in errs), errs)

    def test_brief_after_first_hands_on_step(self):
        errs = self.run_check({"lean": "## 1\n`./diag $V obd_log warm_idle_2500 330`\n`./diag run brief leak-hunt`\n",
                               "intake": ""})
        self.assertTrue(any("after its first hands-on step" in e for e in errs), errs)

    def test_prose_word_brief_is_not_a_reference(self):
        errs = self.run_check({"lean": "## 1\nShow the brief before you start: `./diag run brief leak-hunt`.\n",
                               "intake": ""})
        self.assertEqual(errs, [])

    def test_bad_definition(self):
        b = self.data["briefs"]["leak-hunt"]
        b["safety"] = "line one\nline two"
        del b["helper"]
        errs = brief.check_data(self.data)
        self.assertTrue(any("missing field 'helper'" in e for e in errs), errs)
        b["helper"] = "no"
        errs = brief.check_data(self.data)
        self.assertTrue(any("safety must be one line" in e for e in errs), errs)

    def test_too_long(self):
        self.data["briefs"]["leak-hunt"]["tools"] = ["a very long tool name " * 10] * 3
        errs = brief.check_data(self.data)
        self.assertTrue(any("too long for a phone" in e for e in errs), errs)

    def test_wrong_type_field_reported_not_crashed(self):
        # review 4773168411: a field that fails type validation must not reach render()
        self.data["briefs"]["leak-hunt"]["tools"] = 3
        errs = brief.check_data(self.data)
        self.assertTrue(any("'tools' must be a list" in e for e in errs), errs)
        self.data["briefs"]["leak-hunt"]["tools"] = "multimeter"
        errs = brief.check_data(self.data)
        self.assertEqual([e for e in errs if "leak-hunt" in e], ["leak-hunt: 'tools' must be a list"])


class Cli(unittest.TestCase):
    """CLI edge cases (review on PR #24)."""

    def run_main(self, argv, data=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            if data is None:
                rc = brief.main(argv)
            else:
                with mock.patch.object(brief, "load", return_value=data):
                    rc = brief.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_check_without_briefs_key(self):
        # review 4773168397: no KeyError, check reports it
        rc, out, _ = self.run_main(["check"], {"always": "laptop"})
        self.assertEqual(rc, 1)
        self.assertIn("briefs.json: no briefs", out)

    def test_subcommand_with_extra_args(self):
        # review 4773168428: a usage error, not "no brief for: check"
        for argv in (["check", "foo"], ["list", "check"]):
            rc, _, err = self.run_main(argv)
            self.assertEqual(rc, 2, argv)
            self.assertIn(f"'{argv[0]}' takes no test ids", err)
            self.assertNotIn("no brief for", err)

    def test_subcommand_mixed_after_ids(self):
        rc, _, err = self.run_main(["charging", "list"])
        self.assertEqual(rc, 2)
        self.assertNotIn("no brief for: list", err)


if __name__ == "__main__":
    unittest.main()
