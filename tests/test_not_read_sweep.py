"""#80 review 3: a scan section that couldn't be read (scan_data `not_read`) is never read as absent.

Every scan-reading tool runs against the example Fusion with one more, newest scan that is a copy of its last
real scan with sections blanked and listed in `not_read` (what obd_tool saves when python-OBD can't connect or
stops part way). Two fixtures: all four sections unread, and only Mode 06 unread. Each reader that uses an
unread section must:
  - say no confident verdict (none / gone / held / pass / complete / "not reported" / "hasn't run"),
  - persist nothing decided from the blank data,
  - say it couldn't read.
No adapter; nothing here talks to a car.
"""
import contextlib
import io
import json
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TESTS = Path(__file__).resolve().parent
ROOT = TESTS.parent
sys.path.insert(0, str(ROOT / "tools"))

import cat_check  # noqa: E402
import clear_check  # noqa: E402
import converter_gate  # noqa: E402
import evap_check  # noqa: E402
import fix_check  # noqa: E402
import handoff  # noqa: E402
import misfire  # noqa: E402
import parts  # noqa: E402
import scorecard  # noqa: E402
import trend  # noqa: E402
from scan_data import NOT_READ_LINE, OBD_SECTIONS, load_scan  # noqa: E402

EXAMPLE = ROOT / "examples" / "2012-ford-fusion"
SRC = "scan_2026-12-01_1714"
NEW = "scan_2026-12-02_0900"
ALL = list(OBD_SECTIONS)
M06 = ["mode06"]
CONFIDENT = re.compile(r"\b(none|gone|held|pass(?:ed)?|complete|not reported(?: by this car)?|hasn't run)\b", re.I)
COULDNT = "couldn't read"


def make_vehicle(t, secs):
    """The example car in a temp dir, plus NEW: SRC with `secs` blanked and listed in not_read."""
    d = Path(t) / "2012-ford-fusion"
    shutil.copytree(EXAMPLE, d)
    rec = json.loads((d / "scans" / f"{SRC}.json").read_text(encoding="utf-8"))
    rec.update(file=NEW, taken_at="2026-12-02T09:00:00", not_read=list(secs))
    if "mode06" in secs:
        rec["mode06"] = []
    if "freeze_frame" in secs:
        rec["freeze_frame"] = {}
    if "pids" in secs:
        rec.update(pids={}, since_clear={}, mil_on={})
    if "readiness" in secs:
        rec.update(readiness={}, mil=None, dtc_count=None)
    (d / "scans" / f"{NEW}.json").write_text(json.dumps(rec, indent=1), encoding="utf-8")
    md = (d / "scans" / f"{SRC}.md").read_text(encoding="utf-8")
    drop = {"mode06": "## Mode 6", "freeze_frame": "## Freeze", "readiness": "## Readiness"}
    keep = [p for p in re.split(r"(?m)^(?=## )", md)
            if not any(sec in secs and p.startswith(h) for sec, h in drop.items())]
    md = "".join(keep).replace(f"# Scan {SRC[5:]}", f"# Scan {NEW[5:]}", 1)
    # obd_tool's own line for a failed read, so the .md alone (no .json) still says what wasn't read
    md = md.replace("## Raw DTC replies", f"{NOT_READ_LINE}{', '.join(secs)}.\n\n## Raw DTC replies", 1)
    (d / "scans" / f"{NEW}.md").write_text(md, encoding="utf-8")
    return d


def quiet(fn, *a, **kw):
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        try:
            r = fn(*a, **kw)
        except SystemExit as e:
            r = e
    return r, out.getvalue()


# ------------------------------------------------------------------ the readers: (name, sections it uses, run)
# run(d) -> (verdict words to test, text that must say "couldn't read", {file: before/after} it may persist)
def r_misfire_check(d):
    a = misfire.analyse(load_scan(d / "scans" / f"{NEW}.md"))
    assert not a["misfires_ruled_out"]
    return a["verdict"], a["summary"]


def r_misfire_verdict(d):
    plan = {"schema": 1, "cylinder": 3, "moves": {"coil": 5, "plug": 1}, "basis": "current",
            "before_scan": f"{SRC}.md", "before_flagged": [3], "results": [],
            "before_counts": {"3": {"current": 40, "avg10": 30}, "5": {"current": 0}, "1": {"current": 0}}}
    (d / misfire.PLAN).write_text(json.dumps(plan), encoding="utf-8")
    _, out = quiet(misfire.main, ["verdict", str(d)])
    saved = json.loads((d / misfire.PLAN).read_text(encoding="utf-8"))
    assert saved["results"] == [], saved["results"]          # nothing persisted from the blank scan
    v = misfire.swap_verdict(plan, load_scan(d / "scans" / f"{NEW}.md"))
    return v["verdict"], v["text"] + out


def r_misfire_swap(d):
    r, _ = quiet(misfire.make_plan, d, d / "scans" / f"{NEW}.md", 3)
    assert isinstance(r, SystemExit), r                       # no plan from blank before-counts
    assert not (d / misfire.PLAN).exists()
    return "refused", str(r.code)


def r_cat_check(d):
    r = cat_check.analyse(d)
    words = " ".join(b["verdict"] for b in r["banks"])
    assert all(b["verdict"] != "ok" for b in r["banks"]), r["banks"]
    return words, cat_check.render(r)


def r_converter_gate(d):
    g = converter_gate.gate(d)
    assert g["misfire"]["status"] == "blocked"
    return g["misfire"]["verdict"], " ".join(g["misfire"]["reasons"]) + g["misfire"]["summary"]


def r_parts_gate(d):
    g = parts.gate(d, "bank 2 catalytic converter")
    assert not g["open"]
    return "closed", " ".join(g["reasons"])


def r_evap_scan(d):
    r = evap_check.scan_report(d, d / "scans" / f"{NEW}.md")
    _, out = quiet(evap_check.print_scan, r)
    return r["evap_readiness"] or "", out


def r_evap_monitor(d):
    r = evap_check.monitor_report(d)
    _, out = quiet(evap_check.print_monitor, r)
    assert not any(NEW in c for c in r["readiness_changes"]), r["readiness_changes"]
    return r["headline"], out


def no_active_codes(d):
    """The codes stayed away on NEW (stored/pending empty, read fine): only readiness decides the fix."""
    p = d / "scans" / f"{NEW}.json"
    if p.exists():
        rec = json.loads(p.read_text(encoding="utf-8"))
        rec["codes"].update(stored=[], pending=[])
        p.write_text(json.dumps(rec, indent=1), encoding="utf-8")
    m = p.with_suffix(".md")
    m.write_text(re.sub(r"(?m)^(Stored \(confirmed\)|Pending)(\s+)PCM: .*$", r"\1\2none",
                        m.read_text(encoding="utf-8")), encoding="utf-8")


def r_fix_check(d):
    no_active_codes(d)
    data = fix_check.load_fixes(d)
    fix = data["fixes"][0]
    res = fix_check.evaluate(d, fix)
    for c in res["codes"]:
        assert c["reason"] not in ("monitor_incomplete", "monitor_complete", "went_away"), c
    _, out = quiet(fix_check.main, ["status", str(d), "--apply", "--odometer", "162300"])
    after = fix_check.load_fixes(d)["fixes"][0]
    assert not after.get("decided"), after.get("decided")    # nothing decided from the blank scan
    return " ".join(c["verdict"] for c in res["codes"]), fix_check.render(res) + out


def baseline_case(d, cleared):
    """NEW (maybe unread) is the fix's baseline; a fully read copy of SRC follows it a day later."""
    sd = d / "scans"
    r = json.loads((sd / f"{SRC}.json").read_text(encoding="utf-8"))
    r.update(file="scan_2026-12-03_0900", taken_at="2026-12-03T09:00:00")
    (sd / "scan_2026-12-03_0900.json").write_text(json.dumps(r), encoding="utf-8")
    shutil.copy(sd / f"{SRC}.md", sd / "scan_2026-12-03_0900.md")
    return dict(id="x", date="2026-12-02", odometer=1, work="w", codes=["P0420"], baseline_scan=NEW,
                cleared=cleared, cleared_at=None)


def r_fix_check_baseline(d):
    out = []
    for cleared in (False, True):   # a noted clear doesn't make a Mode 06 pass new against an unread baseline
        c = fix_check.evaluate(d, baseline_case(d, cleared))["codes"][0]
        assert c["mode06"] != "pass" and c["reason"] != "mode06_pass", c
        out.append((c["verdict"], " ".join(c["missing"]) + c["text"]))
    # with no clear, nothing read shows the monitor ran after the repair: not held (with a clear, the latest
    # scan's own complete readiness may say held: that is read data, not the blank baseline)
    assert out[0][0] == "waiting", out
    return out[0][0], " ".join(t for _, t in out)


def r_clear_check(d):
    v = clear_check.verdict(*clear_check.pick(d / "scans" / f"{NEW}.md"))
    assert v["verdict"] == "unknown", v["verdict"]
    return v["verdict"], " ".join(v["text"].values())


def r_trend(d):
    res = trend.build(d, warn=lambda s: None)
    assert NEW in res["sources"]["not_read"]
    return "", trend.render_text(res)


def r_scorecard(d):
    sc0 = json.loads((d / "scorecard.json").read_text(encoding="utf-8"))
    before = {c["id"]: (c["status"], c["value"]) for c in sc0["checks"]}
    quiet(scorecard.cmd_fill_obd, mock.Mock(dir=str(d), scan=str(d / "scans" / f"{NEW}.md"), log=None))
    sc = json.loads((d / "scorecard.json").read_text(encoding="utf-8"))
    kept = [c for c in sc["checks"] if c.get("scan_note")]
    assert kept
    for c in kept:   # kept exactly as the earlier scan left them, and that scan named as the evidence
        assert (c["status"], c["value"]) == before[c["id"]], c["id"]
        assert c.get("evidence_scan") == f"scans/{SRC}.md", (c["id"], c.get("evidence_scan"))
    _, status = quiet(scorecard.cmd_status, mock.Mock(dir=str(d), all=True))
    sheet = scorecard.sheet_text(scorecard.sheet_data(sc))
    h = handoff.handoff_data(sc, d)
    text = handoff.handoff_text(h)
    assert not {c["id"] for c in h["cleared"]} & {k["id"] for k in kept}   # never "no need to re-check"
    return "", "\n".join((status, sheet, text))


READERS = [
    ("misfire check", {"mode06"}, r_misfire_check),
    ("misfire verdict", {"mode06"}, r_misfire_verdict),
    ("misfire swap", {"mode06"}, r_misfire_swap),
    ("cat_check", {"mode06"}, r_cat_check),
    ("converter gate", {"mode06"}, r_converter_gate),
    ("parts gate", {"mode06"}, r_parts_gate),
    ("evap_check scan", {"readiness", "mode06"}, r_evap_scan),
    ("evap_check monitor", {"readiness"}, r_evap_monitor),
    ("fix_check status --apply", {"readiness"}, r_fix_check),
    ("fix_check, unread baseline", {"mode06"}, r_fix_check_baseline),
    ("clear_check", {"readiness", "pids"}, r_clear_check),
    ("trend", {"mode06"}, r_trend),
    ("scorecard fill-obd/status/sheet + handoff", {"mode06", "readiness", "pids"}, r_scorecard),
]


class Sweep(unittest.TestCase):
    def run_table(self, secs, md_only=False):
        ran = 0
        for name, uses, fn in READERS:
            if not uses & set(secs):
                continue
            with self.subTest(reader=name, not_read=secs, md_only=md_only), tempfile.TemporaryDirectory() as t:
                d = make_vehicle(t, secs)
                if md_only:   # only the .md: from_markdown must recover not_read from obd_tool's line
                    (d / "scans" / f"{NEW}.json").unlink()
                verdict, text = fn(d)
                self.assertIsNone(CONFIDENT.fullmatch(str(verdict or "").strip()), f"{name}: verdict {verdict!r}")
                self.assertIn(COULDNT, text, f"{name}: no couldn't-read mention in:\n{text}")
                ran += 1
        return ran

    def test_all_four_sections_unread(self):
        self.assertEqual(self.run_table(ALL), len(READERS))

    def test_md_only_scans(self):
        self.assertEqual(self.run_table(ALL, md_only=True), len(READERS))
        self.assertEqual(self.run_table(M06, md_only=True), sum(1 for _, u, _ in READERS if "mode06" in u))

    def test_only_mode06_unread(self):
        self.assertEqual(self.run_table(M06), sum(1 for _, u, _ in READERS if "mode06" in u))


# ------------------------------------------------------------------ the four review findings, one test each
class Findings(unittest.TestCase):
    def test_handoff_cites_the_scan_that_set_a_kept_check_and_shows_the_note(self):
        with tempfile.TemporaryDirectory() as t:
            d = make_vehicle(t, ALL)
            quiet(scorecard.cmd_fill_obd, mock.Mock(dir=str(d), scan=str(d / "scans" / f"{NEW}.md"), log=None))
            sc = json.loads((d / "scorecard.json").read_text(encoding="utf-8"))
            self.assertEqual(sc["drive"]["scan"], f"scans/{NEW}.md")
            h = handoff.handoff_data(sc, d)
            text = handoff.handoff_text(h)
            html = handoff.handoff_html(h, "Handoff")
            kept = {c["id"] for c in sc["checks"] if c.get("scan_note") and c["status"] == "pass"}
            self.assertTrue(kept)
            self.assertFalse(kept & {c["id"] for c in h["cleared"]})   # its own group, never "cleared"
            line = next(x for x in h["also"] if x.startswith("Re-check, passed only on the"))
            self.assertIn("12-01 scan", line)                         # the scan that set it
            self.assertNotIn("12-02", line)
            self.assertIn(COULDNT, line)
            self.assertIn("passed only on the 12-01 scan", html)

    def test_handoff_kept_check_with_no_earlier_scan_is_not_backed(self):
        with tempfile.TemporaryDirectory() as t:
            d = make_vehicle(t, ALL)
            sc = json.loads((d / "scorecard.json").read_text(encoding="utf-8"))
            sc["drive"]["scan"] = None   # nothing recorded before: the kept passes have no evidence on disk
            (d / "scorecard.json").write_text(json.dumps(sc), encoding="utf-8")
            quiet(scorecard.cmd_fill_obd, mock.Mock(dir=str(d), scan=str(d / "scans" / f"{NEW}.md"), log=None))
            sc = json.loads((d / "scorecard.json").read_text(encoding="utf-8"))
            kept = {c["id"] for c in sc["checks"] if c.get("scan_note")}
            h = handoff.handoff_data(sc, d)
            self.assertFalse(kept & {c["id"] for c in h["cleared"]})

    def test_fix_check_unread_baseline_never_mode06_pass(self):
        for secs in (M06, ALL):
            with self.subTest(not_read=secs), tempfile.TemporaryDirectory() as t:
                d = make_vehicle(t, secs)
                verdict, text = r_fix_check_baseline(d)
                self.assertEqual(verdict, "waiting")
                self.assertIn(COULDNT, text)

    def test_fix_check_unread_baseline_anchors_on_a_later_read_scan(self):
        with tempfile.TemporaryDirectory() as t:
            d = make_vehicle(t, M06)
            fix = baseline_case(d, False)
            sd = d / "scans"   # a second read scan: the 12-03 one becomes the comparison anchor
            r = json.loads((sd / f"{SRC}.json").read_text(encoding="utf-8"))
            r.update(file="scan_2026-12-04_0900", taken_at="2026-12-04T09:00:00")
            (sd / "scan_2026-12-04_0900.json").write_text(json.dumps(r), encoding="utf-8")
            shutil.copy(sd / f"{SRC}.md", sd / "scan_2026-12-04_0900.md")
            c = fix_check.evaluate(d, fix)["codes"][0]
            self.assertEqual(c["mode06"], "stale")   # same values as the anchor: not a new run
            self.assertFalse(any(COULDNT in m for m in c["missing"]))

    def test_fix_check_start_refuses_unread_baseline(self):
        with tempfile.TemporaryDirectory() as t:
            d = make_vehicle(t, M06)
            before = (d / "fixes.json").read_text(encoding="utf-8")
            r, _ = quiet(fix_check.main, ["start", str(d), "--codes", "P0420", "--odometer", "1", "--no-log"])
            self.assertIsInstance(r, SystemExit)
            self.assertIn("re-scan with the key on", str(r.code).lower())
            self.assertEqual((d / "fixes.json").read_text(encoding="utf-8"), before)
            _, out = quiet(fix_check.main, ["start", str(d), "--codes", "P0420", "--odometer", "1", "--no-log",
                                            "--anyway"])
            self.assertIn("Warning", out)
            self.assertEqual(fix_check.load_fixes(d)["fixes"][-1]["baseline_not_read"], ["mode06"])

    def test_kept_codes_not_cleared_pass_drops_when_stored_codes_vanish(self):
        for secs, drops in ((ALL, True), (["pids"], True), (M06, False)):
            with self.subTest(not_read=secs), tempfile.TemporaryDirectory() as t:
                d = make_vehicle(t, secs)
                no_active_codes(d)   # codes read fine, and P0430/P0457 are gone since the 12-01 scan
                quiet(scorecard.cmd_fill_obd, mock.Mock(dir=str(d), scan=str(d / "scans" / f"{NEW}.md"), log=None))
                sc = json.loads((d / "scorecard.json").read_text(encoding="utf-8"))
                ch = scorecard.check_map(sc)["codes_not_cleared"]
                h = handoff.handoff_data(sc, d)
                if drops:
                    self.assertEqual(ch["status"], "pending")
                    self.assertIn("gone since scan_2026-12-01_1714.md", ch["detail"])
                    self.assertIn(COULDNT, ch["detail"])
                    self.assertNotIn("codes_not_cleared", {c["id"] for c in h["cleared"]})
                    self.assertFalse(any("Codes not recently cleared" in x and "passed only" in x for x in h["also"]))
                else:   # the counters were read: clear_check decides as before
                    self.assertNotEqual(ch["status"], "pending")

    def test_decided_codes_not_cleared_fail_or_warn_survives_vanished_codes(self):
        for start in ("fail", "warn"):
            with self.subTest(start=start), tempfile.TemporaryDirectory() as t:
                d = make_vehicle(t, ALL)
                no_active_codes(d)
                p = d / "scorecard.json"
                sc = json.loads(p.read_text(encoding="utf-8"))
                c = scorecard.check_map(sc)["codes_not_cleared"]
                c.update(status=start, value="12 mi", detail="Codes cleared 12 miles ago")
                p.write_text(json.dumps(sc), encoding="utf-8")
                quiet(scorecard.cmd_fill_obd, mock.Mock(dir=str(d), scan=str(d / "scans" / f"{NEW}.md"), log=None))
                ch = scorecard.check_map(json.loads(p.read_text(encoding="utf-8")))["codes_not_cleared"]
                self.assertEqual(ch["status"], start)
                self.assertEqual(ch["detail"], "Codes cleared 12 miles ago")

    def test_report_template_shows_scan_note(self):
        tpl = (ROOT / "templates" / "purchase-report.html").read_text(encoding="utf-8")
        self.assertIn("c.scan_note", tpl)

    def test_misfire_verdict_on_unread_mode06_is_not_gone_and_not_saved(self):
        with tempfile.TemporaryDirectory() as t:
            d = make_vehicle(t, M06)
            verdict, text = r_misfire_verdict(d)
            self.assertEqual(verdict, "not_read")
            self.assertIn("re-scan", text.lower())

    def test_evap_monitor_unread_readiness(self):
        with tempfile.TemporaryDirectory() as t:
            d = make_vehicle(t, ALL)
            r = evap_check.monitor_report(d)
            self.assertIn("couldn't read readiness", r["headline"])
            self.assertNotIn("not reported", r["headline"])
            self.assertFalse([c for c in r["readiness_changes"] if "None" in c])
            self.assertTrue(any(NEW in s for s in r["skipped_unread"]))
            self.assertTrue(any("skipped" in b.lower() for b in r["blockers"]))
            r = evap_check.scan_report(d, d / "scans" / f"{NEW}.md")
            _, out = quiet(evap_check.print_scan, r)
            self.assertIn("Evap monitor: couldn't read", out)

    def test_fix_check_unread_readiness_cant_tell(self):
        with tempfile.TemporaryDirectory() as t:
            d = make_vehicle(t, ALL)
            no_active_codes(d)
            res = fix_check.evaluate(d, fix_check.load_fixes(d)["fixes"][0])
            by = {c["code"]: c for c in res["codes"]}
            for code in ("P0430", "P0455", "P0457"):
                self.assertEqual(by[code]["verdict"], "waiting")
                self.assertEqual(by[code]["reason"], "readiness_unread")
                self.assertIn("can't tell", by[code]["text"])
                self.assertNotIn("hasn't run", by[code]["text"])
            for p in res["permanent"]:
                self.assertNotIn("not run since the clear", p["text"])
                self.assertNotIn("hasn't passed", p["text"])


if __name__ == "__main__":
    unittest.main()
