"""Cleared-codes alarm (tools/clear_check.py) and its use in scorecard fill-obd.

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
import clear_check as cc  # noqa: E402
import scorecard  # noqa: E402
from scan_data import load_scan  # noqa: E402

FUSION = ROOT / "examples" / "2012-ford-fusion"
LONG_AGO = FUSION / "scans" / "scan_2026-12-01_1714.json"            # real: 1,951 km (1,212 mi), 68 warm-ups
FRESH = ROOT / "tests" / "fixtures" / "clear_check" / "scan_2026-12-01_1745.json"  # synthetic: just cleared

SPARK_DONE = {"MISFIRE_MONITORING": "complete", "FUEL_SYSTEM_MONITORING": "complete",
              "COMPONENT_MONITORING": "complete", "CATALYST_MONITORING": "complete",
              "EVAPORATIVE_SYSTEM_MONITORING": "incomplete", "OXYGEN_SENSOR_MONITORING": "complete",
              "OXYGEN_SENSOR_HEATER_MONITORING": "complete", "EGR_VVT_SYSTEM_MONITORING": "complete",
              "SECONDARY_AIR_SYSTEM_MONITORING": "not_supported"}


def rec(km=None, warmups=None, readiness=None, stored=(), permanent=(), minutes=None):
    """Synthetic scan record (scan_data schema, only the fields clear_check reads)."""
    return {"file": "scan_synthetic", "taken_at": "2026-12-02T09:00",
            "since_clear": {"distance_km": km, "warmups": warmups, "minutes": minutes},
            "readiness": dict(SPARK_DONE if readiness is None else readiness),
            "codes": {"stored": list(stored), "pending": [], "permanent": list(permanent)}}


def mi(miles):
    return miles / cc.MI_PER_KM


class Verdicts(unittest.TestCase):
    def test_fusion_long_ago_clear_is_clean(self):
        r = cc.verdict(load_scan(LONG_AGO))
        self.assertEqual((r["verdict"], r["status"]), ("clean", "pass"))
        self.assertEqual((r["miles"], r["warmups"]), (1212, 68))
        self.assertEqual(r["monitors"]["incomplete_non_evap"], [])
        self.assertIn("1,212 mi and 68 warm-ups", r["text"]["buyer"])
        self.assertEqual(r["say"]["buyer"], "No recent code clear.")

    def test_clean_wording_is_qualified(self):
        """Evap not run and permanent P0455: the clean text says so and makes no 'honest'/'full story' claim."""
        r = cc.verdict(load_scan(LONG_AGO))
        for t in r["text"].values():
            self.assertNotIn("honest", t)
            self.assertNotIn("full story", t)
            self.assertIn("Not run yet: evaporative", t)
            self.assertIn("Permanent P0455 with no stored code", t)
        all_done = dict(SPARK_DONE, EVAPORATIVE_SYSTEM_MONITORING="complete")
        t = cc.verdict(rec(km=mi(3000), warmups=120, readiness=all_done))["text"]["owner"]
        self.assertTrue(t.endswith("Every monitor has run since then."))
        self.assertNotIn("Not run yet", t)

    def test_fresh_clear_is_recent(self):
        r = cc.verdict(load_scan(FRESH))
        self.assertEqual((r["verdict"], r["status"], r["level"]), ("recent", "fail", "fail"))
        self.assertEqual((r["miles"], r["warmups"]), (0, 0))
        self.assertEqual(len(r["monitors"]["incomplete_non_evap"]), 4)
        self.assertEqual(r["permanent_only"], ["P0455", "P0430", "P0457"])
        self.assertIn("Ask the seller why", r["text"]["buyer"])
        self.assertIn("may not show yet", r["text"]["buyer"])
        self.assertIn("5 monitors not ready yet, so the light may come back", r["text"]["owner"])
        self.assertIn("Monitors: 3/8 complete", "\n".join(r["evidence"]))

    def test_thresholds_bands(self):
        self.assertEqual(cc.verdict(rec(km=mi(150), warmups=60))["status"], "fail")      # miles alone
        self.assertEqual(cc.verdict(rec(km=mi(5000), warmups=cc.FAIL_WARMUPS - 1))["status"], "fail")
        self.assertEqual(cc.verdict(rec(km=mi(350), warmups=60))["status"], "warn")
        self.assertEqual(cc.verdict(rec(km=mi(5000), warmups=cc.WARN_WARMUPS - 1))["status"], "warn")
        self.assertEqual(cc.verdict(rec(km=mi(5000), warmups=cc.WARN_WARMUPS))["status"], "pass")
        w = cc.verdict(rec(km=mi(350), warmups=60))
        self.assertEqual(w["verdict"], "recent")
        self.assertIn("fairly recently", w["text"]["buyer"])
        self.assertNotIn("may not show yet", w["text"]["buyer"])

    def test_one_counter_is_enough(self):
        self.assertEqual(cc.verdict(rec(km=mi(40)))["verdict"], "recent")
        self.assertEqual(cc.verdict(rec(warmups=200))["verdict"], "clean")

    def test_many_incomplete_with_old_counters_cannot_tell(self):
        ready = dict(SPARK_DONE, CATALYST_MONITORING="incomplete", OXYGEN_SENSOR_MONITORING="incomplete")
        r = cc.verdict(rec(km=mi(3000), warmups=120, readiness=ready))
        self.assertEqual((r["verdict"], r["status"]), ("unknown", "warn"))
        self.assertIn("battery disconnect", r["text"]["buyer"])

    def test_evap_alone_never_counts(self):
        self.assertEqual(cc.verdict(rec(km=mi(3000), warmups=120))["verdict"], "clean")

    def test_no_counters(self):
        none = cc.verdict(rec(readiness={}))
        self.assertEqual((none["verdict"], none["status"]), ("unknown", "pending"))
        done = cc.verdict(rec())
        self.assertEqual((done["verdict"], done["status"]), ("unknown", "pending"))
        self.assertIn("doesn't report miles", done["text"]["buyer"])
        ready = dict(SPARK_DONE, CATALYST_MONITORING="incomplete", OXYGEN_SENSOR_MONITORING="incomplete")
        r = cc.verdict(rec(readiness=ready, permanent=["P0420"]))
        self.assertEqual((r["verdict"], r["status"]), ("recent", "warn"))
        self.assertIn("P0420", r["text"]["buyer"])

    def test_counter_drop_between_scans_means_cleared(self):
        prev, cur = load_scan(LONG_AGO), load_scan(FRESH)
        self.assertTrue(cc.counters_dropped(prev, cur))
        self.assertFalse(cc.counters_dropped(cur, prev))
        r = cc.verdict(cur, prev)
        self.assertTrue(r["cleared_since_prev"])
        self.assertIn("since the 2026-12-01 scan", r["text"]["owner"])

    def test_drop_with_old_counters_is_clean_with_evidence(self):
        """Owned car cleared after a repair, then driven ~1,000 mi: the current counters decide, the drop is evidence."""
        prev = load_scan(LONG_AGO)                                   # 1,212 mi / 68 warm-ups
        all_done = dict(SPARK_DONE, EVAPORATIVE_SYSTEM_MONITORING="complete")
        cur = rec(km=1600.0, warmups=60, readiness=all_done)
        r = cc.verdict(cur, prev)
        self.assertEqual((r["verdict"], r["status"]), ("clean", "pass"))
        self.assertTrue(r["cleared_since_prev"])
        self.assertIn("Cleared since the 2026-12-01T17:14 scan", "\n".join(r["evidence"]))
        self.assertIn("(since the 2026-12-01 scan)", r["text"]["owner"])
        self.assertEqual(r["value"], "994 mi and 60 warm-ups")
        low = cc.verdict(rec(km=mi(300), warmups=60, readiness=all_done), prev)   # under WARN: recent
        self.assertEqual((low["verdict"], low["status"]), ("recent", "warn"))

    def test_prev_without_taken_at_and_no_readiness(self):
        prev = dict(load_scan(LONG_AGO), taken_at=None)
        r = cc.verdict(load_scan(FRESH), prev)
        self.assertIn("since the earlier scan", r["text"]["owner"])
        r = cc.verdict(rec(km=1600.0, warmups=60, readiness={}), prev)
        self.assertEqual(r["verdict"], "clean")
        self.assertNotIn("Every monitor", r["text"]["buyer"])

    def test_thresholds_live_in_one_place(self):
        self.assertEqual(cc.THRESHOLDS["fail_mi"], cc.FAIL_MI)
        self.assertNotIn("< 200", (ROOT / "tools" / "scorecard.py").read_text(encoding="utf-8"))


class Cli(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "scans").mkdir()
        shutil.copy(LONG_AGO, self.tmp / "scans")
        shutil.copy(FRESH, self.tmp / "scans")

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def run_cli(self, *args):
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"CAR_DIAG_VOICE": "0"}), contextlib.redirect_stdout(out):
            cc.main([str(self.tmp), *args])
        return out.getvalue()

    def test_newest_scan_owner_wording(self):
        text = self.run_cli("--for", "owner")
        self.assertTrue(text.startswith("Codes were cleared just now (0 mi and 0 warm-ups)"))
        self.assertIn("light may come back", text)
        self.assertIn("Cleared since the 2026-12-01T17:14 scan", text)

    def test_json_stays_clean_with_speak(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            r = json.loads(self.run_cli("--json", "--speak"))
        self.assertEqual(r["verdict"], "recent")
        # #103: the spoken line is printed as a CUE line (on stderr with --json, so the JSON stays clean)
        self.assertRegex(err.getvalue(), r"CUE \d\d:\d\d:\d\d Codes were cleared recently\. Ask the seller why\.")

    def test_speak_prints_when_voice_off(self):
        text = self.run_cli("--speak")
        self.assertRegex(text.rstrip().splitlines()[-1],
                         r"^CUE \d\d:\d\d:\d\d Codes were cleared recently\. Ask the seller why\.$")
        self.assertNotIn(">>", text)   # printed once, not again by platform_util.speak

    def test_runs_through_diag(self):
        env = dict(os.environ, CAR_DIAG_VOICE="0")
        p = subprocess.run([sys.executable, str(ROOT / "diag.py"), "run", "clear_check", str(FUSION)],
                           capture_output=True, text=True, env=env, cwd=ROOT)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue(p.stdout.startswith("No recent code clear: last cleared 1,212 mi and 68 warm-ups ago"))


class ScorecardHiddenHistory(unittest.TestCase):
    """fill-obd writes the same verdict into codes_not_cleared."""

    def card(self):
        return {"vehicle": {}, "listing": {}, "checks": [scorecard.new_check(r) for r in scorecard.STANDARD_CHECKS]}

    def test_fresh_clear_fails_the_check(self):
        sc = self.card()
        scan = scorecard.parse_scan(FUSION / "scans" / "scan_2026-12-01_1714.md")
        scan["record"] = load_scan(FRESH)
        scorecard.apply_scan(sc, scan, 2)
        c = scorecard.check_map(sc)["codes_not_cleared"]
        self.assertEqual((c["status"], c["value"]), ("fail", "0 mi · 0 warm-ups"))
        self.assertIn("Ask the seller why", c["detail"])

    def test_fill_obd_on_fusion_passes(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            shutil.copytree(FUSION / "scans", tmp / "scans")
            (tmp / "scorecard.json").write_text(json.dumps(self.card()), encoding="utf-8")
            args = mock.Mock(dir=str(tmp), scan=str(tmp / "scans" / "scan_2026-12-01_1714.md"), log=None)
            with contextlib.redirect_stdout(io.StringIO()):
                scorecard.cmd_fill_obd(args)
            c = scorecard.check_map(json.loads((tmp / "scorecard.json").read_text()))["codes_not_cleared"]
            self.assertEqual((c["status"], c["value"]), ("pass", "1,212 mi · 68 warm-ups"))
        finally:
            shutil.rmtree(tmp)

    def test_no_counters_keeps_a_hand_set_value(self):
        """A scan without since-clear counters must not wipe a value set by hand (e.g. from FORScan)."""
        sc = self.card()
        ch = scorecard.check_map(sc)["codes_not_cleared"]
        scorecard.setc(ch, "pass", "4,100 mi (FORScan)", "Read with FORScan")
        scan = scorecard.parse_scan(FUSION / "scans" / "scan_2026-12-01_1714.md")
        for ready in ({}, dict(SPARK_DONE), dict(SPARK_DONE, CATALYST_MONITORING="incomplete",
                                                   OXYGEN_SENSOR_MONITORING="incomplete")):
            scan["record"] = rec(readiness=ready)          # unknown/pending, unknown, and counter-less "recent"
            scorecard.apply_scan(sc, scan, 2)
            self.assertEqual((ch["status"], ch["value"]), ("pass", "4,100 mi (FORScan)"))
        fresh = self.card()                               # still pending: unknown leaves it pending, untouched
        scan["record"] = rec(readiness={})
        scorecard.apply_scan(fresh, scan, 2)
        self.assertEqual(scorecard.check_map(fresh)["codes_not_cleared"]["detail"], None)

    def test_counter_evidence_still_overrides(self):
        sc = self.card()
        ch = scorecard.check_map(sc)["codes_not_cleared"]
        scorecard.setc(ch, "pass", "old", "earlier run")
        scan = scorecard.parse_scan(FUSION / "scans" / "scan_2026-12-01_1714.md")
        scan["record"] = load_scan(FRESH)
        scorecard.apply_scan(sc, scan, 2)
        self.assertEqual(ch["status"], "fail")

    def test_fill_obd_uses_previous_scan_like_the_cli(self):
        """Previous scan 9,000 km / 200 warm-ups, current 1,700 km / 60: the counters dropped. The current counters
        decide (pass), and both the CLI and fill-obd see the previous scan and say "since the 2026-11-01 scan"."""
        tmp = Path(tempfile.mkdtemp())
        try:
            (tmp / "scans").mkdir()
            base = json.loads(LONG_AGO.read_text(encoding="utf-8"))
            for stem, km, wu in (("scan_2026-11-01_0900", 9000.0, 200), ("scan_2026-12-01_0900", 1700.0, 60)):
                r = dict(base, file=stem, taken_at=stem[5:15] + "T09:00",
                         since_clear={"distance_km": km, "warmups": wu, "minutes": None})
                (tmp / "scans" / f"{stem}.json").write_text(json.dumps(r), encoding="utf-8")
            cur = tmp / "scans" / "scan_2026-12-01_0900.json"
            cli = cc.verdict(*cc.pick(cur))
            self.assertEqual(cli["status"], "pass")
            self.assertTrue(cli["cleared_since_prev"])
            self.assertIn("since the 2026-11-01 scan", cli["text"]["buyer"])
            self.assertNotIn("since the", cc.verdict(load_scan(cur))["text"]["buyer"])   # without the previous scan
            (tmp / "scorecard.json").write_text(json.dumps(self.card()), encoding="utf-8")
            args = mock.Mock(dir=str(tmp), scan=str(cur), log=None)
            with contextlib.redirect_stdout(io.StringIO()):
                scorecard.cmd_fill_obd(args)
            c = scorecard.check_map(json.loads((tmp / "scorecard.json").read_text()))["codes_not_cleared"]
            self.assertEqual(c["status"], cli["status"])
            self.assertIn("since the 2026-11-01 scan", c["detail"])
        finally:
            shutil.rmtree(tmp)

    def test_markdown_only_scan_still_works(self):
        sc = self.card()
        scan = scorecard.parse_scan(FUSION / "scans" / "scan_2026-11-28_1127.md")  # no "record": parsed fallback
        scorecard.apply_scan(sc, scan, 2)
        c = scorecard.check_map(sc)["codes_not_cleared"]
        self.assertEqual((c["status"], c["value"]), ("pass", "1,025 mi · 61 warm-ups"))


if __name__ == "__main__":
    unittest.main()
