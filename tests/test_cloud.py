"""cloud plan/mark (tools/cloud.py) on a temp vehicle dir: no Google Drive calls.

Run: python -m unittest discover -s tests
"""
import contextlib
import io
import json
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
        cloud.plan(vdir, 100)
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


if __name__ == "__main__":
    unittest.main()
