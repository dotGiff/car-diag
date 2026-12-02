"""lean_check: test B verdicts and spray-test hits, offline.

Real data: examples/2012-ford-fusion (test B log, leak_hunt logs with the two confirmed leaks).
Synthetic data: tests/fixtures/lean_check (see make_fixtures.py there).
"""
import contextlib
import csv
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import lean_check as lc  # noqa: E402

FUSION = ROOT / "examples" / "2012-ford-fusion"
LOGS = FUSION / "logs"
FIX = ROOT / "tests" / "fixtures" / "lean_check"


def walls(r):
    return [e["wall"] for e in r["events"]]


def near(events, hhmmss, slack=4):
    s = lc.secs(hhmmss)
    return [e for e in events if abs(lc.secs(e["wall"]) - s) <= slack or abs(lc.secs(e["peak_wall"]) - s) <= slack]


def shift(hhmmss, delta):
    s = (lc.secs(hhmmss) + delta) % 86400
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


class TrimsFusion(unittest.TestCase):
    def test_fusion_test_b_is_vacuum_leak_both_banks(self):
        r = lc.analyse_trims(LOGS / "2026-11-28_warm_idle_2500.csv")
        v = r["verdict"]
        self.assertEqual(v["pattern"], "vacuum_leak")
        self.assertEqual(v["scope"], "both_banks")
        self.assertTrue(v["lean"])
        self.assertTrue(v["lean_at_idle"])
        self.assertFalse(v["lean_at_load"])
        self.assertEqual(v["confidence"], "high")
        # report 2026-11-28: idle B1 +24–32%, B2 +28–30% → 2,500 B1 +2%, B2 +3%
        self.assertGreater(v["idle_total_pct"]["B1"], 20)
        self.assertGreater(v["idle_total_pct"]["B2"], 25)
        self.assertLess(abs(v["load_total_pct"]["B1"]), 5)
        self.assertLess(abs(v["load_total_pct"]["B2"]), 5)
        self.assertGreater(r["phases"]["hold_2500"]["rows"], 30)

    def test_json_is_machine_readable(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            lc.main(["trims", str(FUSION), "--json"])
        r = json.loads(out.getvalue())
        self.assertEqual(r["kind"], "lean_check.trims")
        self.assertEqual(r["version"], 1)
        self.assertEqual(r["verdict"]["pattern"], "vacuum_leak")
        self.assertIn("summary", r["verdict"])

    def test_cruise_log_uses_cruise_as_load(self):
        # report 2026-11-28: lean at idle, highway B1 +5%, B2 −0.5%
        v = lc.analyse_trims(LOGS / "2026-11-28_cruise.csv")["verdict"]
        self.assertEqual((v["pattern"], v["load_phase"]), ("vacuum_leak", "cruise"))
        self.assertFalse(v["lean_at_load"])
        self.assertLess(abs(v["load_total_pct"]["B1"]), 8)

    def test_cruise_log_ignores_short_idle_after(self):
        # the cruise log ends with 3 idle rows in the driveway: too few to pool or to call a re-learn
        r = lc.analyse_trims(LOGS / "2026-11-28_cruise.csv")
        ph = r["phases"]
        self.assertLess(ph["idle_after"]["rows"], lc.MIN_IDLE)
        self.assertEqual(ph["idle"]["rows"], ph["idle_before"]["rows"])
        self.assertFalse([n for n in r["notes"] if "re-learned" in n], r["notes"])
        self.assertGreater(r["verdict"]["idle_total_pct"]["B2"], 20)

    def test_test_drive_leaves_out_cold_idle(self):
        # first idle ~71 °C (33 rows), last idle ~99 °C (29 rows): judge on the warm one only
        r = lc.analyse_trims(LOGS / "2026-12-01_test_drive.csv")
        v, ph = r["verdict"], r["phases"]
        self.assertEqual((v["pattern"], v["load_phase"], v["warm"]), ("vacuum_leak", "cruise", True))
        self.assertGreaterEqual(ph["idle"]["coolant_C"], lc.WARM_C)
        self.assertEqual(ph["idle"]["rows"], ph["idle_after"]["rows"])
        self.assertEqual(ph["idle_before"]["rows"], 0)
        self.assertTrue([n for n in r["notes"] if "below 80 °C" in n], r["notes"])

    def test_idle_only_is_inconclusive(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        lines = (LOGS / "2026-11-28_warm_idle_2500.csv").read_text().splitlines()[:200]   # stop before the hold
        (tmp / "idle_only_2500.csv").write_text("\n".join(lines) + "\n")
        v = lc.analyse_trims(tmp / "idle_only_2500.csv")["verdict"]
        self.assertEqual(v["pattern"], "inconclusive")
        self.assertTrue(v["lean_at_idle"])
        self.assertIsNone(v["lean_at_load"])


class TrimsSynthetic(unittest.TestCase):
    def verdict(self, name):
        return lc.analyse_trims(FIX / name)["verdict"]

    def test_fuel_or_maf(self):
        v = self.verdict("fuel_or_maf.csv")
        self.assertEqual((v["pattern"], v["scope"]), ("fuel_or_maf", "both_banks"))
        self.assertTrue(v["lean_at_load"])

    def test_bank_specific(self):
        v = self.verdict("bank1_leak.csv")
        self.assertEqual((v["pattern"], v["scope"]), ("vacuum_leak", "bank_1"))

    def test_normal_rules_out_lean(self):
        v = self.verdict("normal.csv")
        self.assertEqual(v["pattern"], "normal")
        self.assertFalse(v["lean"])

    def test_rich(self):
        v = self.verdict("rich.csv")
        self.assertEqual(v["pattern"], "rich")
        self.assertFalse(v["lean"])

    def test_inline4_without_wideband(self):
        v = self.verdict("inline4_leak.csv")
        self.assertEqual((v["pattern"], v["scope"]), ("vacuum_leak", "one_bank_engine"))

    def test_plus12_everywhere_is_borderline_not_fuel(self):
        # same +15% line at idle and under load: +12% at both is borderline, not a confident fuel/MAF call
        v = self.verdict("borderline12.csv")
        self.assertEqual((v["pattern"], v["confidence"]), ("borderline", "low"))
        self.assertFalse(v["lean_at_load"])
        self.assertIsNone(v["lean"])

    def test_rich_under_load_only(self):
        v = self.verdict("rich_at_load.csv")
        self.assertEqual(v["pattern"], "rich")
        self.assertNotEqual(v["confidence"], "high")
        self.assertFalse(v["lean"])
        self.assertIn("2,500", v["summary"])

    def test_cold_log_is_inconclusive(self):
        v = self.verdict("cold_normal.csv")
        self.assertEqual((v["pattern"], v["confidence"]), ("inconclusive", "low"))
        self.assertIsNone(v["lean"])   # not "False": cold enrichment can hide lean running
        self.assertIs(v["warm"], False)

    def test_cold_lean_log_has_lean_null(self):
        # contract: a cold log decides nothing; the summary still says what the trims read
        v = self.verdict("cold_lean.csv")
        self.assertEqual((v["pattern"], v["confidence"]), ("inconclusive", "low"))
        self.assertIsNone(v["lean"])
        self.assertTrue(v["lean_at_idle"])
        self.assertIn("read as 'fuel_or_maf'", v["summary"])

    def test_no_coolant_column_is_not_trusted_as_normal(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        with open(FIX / "normal.csv", newline="") as f, (tmp / "normal_2500.csv").open("w", newline="") as g:
            rd = csv.DictReader(f)
            cols = [c for c in rd.fieldnames if c != "coolant_C"]
            w = csv.DictWriter(g, cols, extrasaction="ignore")
            w.writeheader()
            w.writerows(rd)
        v = lc.analyse_trims(tmp / "normal_2500.csv")["verdict"]
        self.assertEqual(v["pattern"], "normal")
        self.assertIsNone(v["warm"])
        self.assertIsNone(v["lean"])
        self.assertEqual(v["confidence"], "low")
        self.assertIs(self.verdict("normal.csv")["warm"], True)

    def test_idle_only_normal_has_lean_null(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        lines = (FIX / "normal.csv").read_text().splitlines()[:61]        # header + 120 s of idle, no hold
        (tmp / "normal_idle_only.csv").write_text("\n".join(lines) + "\n")
        v = lc.analyse_trims(tmp / "normal_idle_only.csv")["verdict"]
        self.assertEqual(v["pattern"], "inconclusive")
        self.assertFalse(v["lean_at_idle"])
        self.assertIsNone(v["lean_at_load"])
        self.assertIsNone(v["lean"])

    def dropout_copy(self, b2_lambda_at):
        """normal.csv with bank 2's wideband reading 0.3 (adapter dropout) where b2_lambda_at(t) is true:
        normalize blanks that bank's STFT on those rows."""
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        out = tmp / "dropout_2500.csv"
        with open(FIX / "normal.csv", newline="") as f, out.open("w", newline="") as g:
            rd = csv.DictReader(f)
            w = csv.DictWriter(g, rd.fieldnames)
            w.writeheader()
            for row in rd:
                if b2_lambda_at(float(row["t_s"])):
                    row["b2s1_lambda"] = 0.3
                w.writerow(row)
        return lc.analyse_trims(out)

    def test_bank_dropout_all_idle_no_crash(self):
        # review 4773174164: B2 has STFT only at 2,500, none at idle
        r = self.dropout_copy(lambda t: not 120 <= t < 180)
        self.assertIsNone(r["phases"]["idle"]["B2"])
        self.assertIsNone(r["verdict"]["idle_total_pct"]["B2"])
        self.assertEqual(r["verdict"]["pattern"], "normal")
        self.assertTrue([n for n in r["notes"] if "B2" in n and "idle" in n], r["notes"])

    def test_bank_dropout_whole_hold_no_crash(self):
        # review 4773174177: B2 λ reads 0.3 for the whole 2,500 hold
        r = self.dropout_copy(lambda t: 120 <= t < 180)
        self.assertIsNone(r["phases"]["hold_2500"]["B2"])
        self.assertEqual(r["verdict"]["pattern"], "normal")

    def test_bank_dead_sensor_whole_hold_no_crash_not_cleared(self):
        # #41: b2s1_lambda 0.0 for the whole hold blanks B2's STFT there; no crash, and B2 isn't judged
        # at 2,500, so lean is not ruled out (confidence low: the converter gate stays shut)
        r = self.dropout_copy(lambda t: 120 <= t < 180)
        v = r["verdict"]
        self.assertIsNone(v["load_total_pct"]["B2"])
        self.assertEqual(v["pattern"], "normal")
        self.assertIsNone(v["lean"])
        self.assertEqual(v["confidence"], "low")
        self.assertIn("B2 has no usable trim at 2,500", v["summary"])

    def test_bank_dropout_first_idle_only_no_crash(self):
        # review 4773174187: B2 dropout for the whole first idle, fine afterwards
        r = self.dropout_copy(lambda t: t < 120)
        self.assertIsNone(r["phases"]["idle_before"]["B2"])
        self.assertIsNotNone(r["phases"]["idle"]["B2"])
        self.assertEqual(r["verdict"]["pattern"], "normal")


def lambda_copy(tmp, b2_lambda, b1_lambda=None):
    """normal.csv (trims about +3%) with each bank's wideband λ replaced by a fixed value (None = keep)."""
    return edited_copy(tmp, lambda row, t: row.update({k: v for k, v in (("b2s1_lambda", b2_lambda),
                                                                         ("b1s1_lambda", b1_lambda)) if v is not None}))


def edited_copy(tmp, fn, extra=(), drop=()):
    """normal.csv with fn(row, t) applied to each row; `extra` columns added (blank unless fn sets them)."""
    out = Path(tmp) / "edited_2500.csv"
    with open(FIX / "normal.csv", newline="") as f, out.open("w", newline="") as g:
        rd = csv.DictReader(f)
        w = csv.DictWriter(g, [c for c in rd.fieldnames if c not in drop] + list(extra), extrasaction="ignore")
        w.writeheader()
        for row in rd:
            fn(row, float(row["t_s"]))
            w.writerow(row)
    return out


class TrimsLambda(unittest.TestCase):
    """#40: a bank clearly lean on wideband λ is never 'normal', whatever its trims say."""
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)

    def test_one_bank_lean_on_lambda_is_lean_not_normal(self):
        r = lc.analyse_trims(lambda_copy(self.tmp, 1.09))
        v = r["verdict"]
        self.assertNotEqual(v["pattern"], "normal")
        self.assertIs(v["lean"], True)
        self.assertEqual(v["scope"], "bank_2")
        self.assertNotEqual(v["confidence"], "high")      # λ-only lean: trims don't back it up
        self.assertTrue([n for n in r["notes"] if "B2 reads lean on wideband" in n], r["notes"])

    def test_lambda_just_out_of_band_is_borderline(self):
        v = lc.analyse_trims(lambda_copy(self.tmp, 1.04))["verdict"]
        self.assertEqual((v["pattern"], v["confidence"]), ("borderline", "low"))
        self.assertIsNone(v["lean"])
        self.assertEqual(v["scope"], "bank_2")

    def test_lambda_gap_between_banks_is_never_normal(self):
        # both inside 0.97–1.03 but 0.06 apart: the λ-gap note means one bank is off
        r = lc.analyse_trims(lambda_copy(self.tmp, 1.03, b1_lambda=0.97))
        v = r["verdict"]
        self.assertEqual((v["pattern"], v["confidence"]), ("borderline", "low"))
        self.assertIsNone(v["lean"])
        self.assertEqual(v["scope"], "bank_2")
        self.assertTrue([n for n in r["notes"] if "Trims are close but λ isn't" in n], r["notes"])

    def test_lambda_only_lean_has_its_own_pattern(self):
        v = lc.analyse_trims(lambda_copy(self.tmp, 1.09))["verdict"]
        self.assertEqual(v["pattern"], "lambda_only_lean")
        self.assertIn("exhaust leak", v["summary"])

    def test_lambda_only_scope_is_the_lean_bank_not_the_trim_gap(self):
        # review: B2 λ 1.09 with B2 trims about −9% and B1 +3% read scope bank_1 (from the trim gap)
        def fn(row, t):
            row.update(b2s1_lambda=1.09, ltft2_pct=-10)
        v = lc.analyse_trims(edited_copy(self.tmp, fn))["verdict"]
        self.assertEqual((v["pattern"], v["scope"]), ("lambda_only_lean", "bank_2"))

    def test_lambda_only_at_hold_scope_is_that_bank(self):
        v = lc.analyse_trims(edited_copy(self.tmp, lambda row, t: row.update(b2s1_lambda=1.09)
                                         if 120 <= t < 180 else None))["verdict"]
        self.assertEqual((v["pattern"], v["scope"], v["lean"]), ("lambda_only_lean", "bank_2", True))

    def test_lambda_only_one_wideband_column_scope_is_that_bank(self):
        v = lc.analyse_trims(edited_copy(self.tmp, lambda row, t: row.update(b1s1_lambda=1.09),
                                         drop=("b2s1_lambda",)))["verdict"]
        self.assertEqual((v["pattern"], v["scope"]), ("lambda_only_lean", "bank_1"))

    def test_lambda_threshold_uses_unrounded_median(self):
        # review: med() rounded 1.034 to 1.03 before the 1.03 line, so it read normal/high
        v = lc.analyse_trims(lambda_copy(self.tmp, 1.034))["verdict"]
        self.assertEqual((v["pattern"], v["confidence"]), ("borderline", "low"))
        self.assertEqual(v["idle_lambda"]["B2"], 1.03)              # output still rounded

    def test_open_loop_rows_are_not_lambda_lean(self):
        # review: fuel cut (PID 0x03 = 4) at the hold with λ 1.8, open loop (1) at idle with λ 1.2
        def fn(row, t):
            row["fuel_sys"] = 2
            if 130 <= t < 170:
                row.update(fuel_sys=4, b2s1_lambda=1.8)
            elif t < 40:
                row.update(fuel_sys=1, b1s1_lambda=1.2)
        v = lc.analyse_trims(edited_copy(self.tmp, fn, extra=("fuel_sys",)))["verdict"]
        self.assertEqual((v["pattern"], v["lean"]), ("normal", False))

    def test_open_loop_slow_pid_is_forward_filled(self):
        # fuel_sys read 1 row in 4 (one read lands on the fuel cut's first row, t=130): the blank rows between
        # take the last reading
        def fn(row, t):
            i = int(t / 2)
            if 130 <= t < 170:
                row["b2s1_lambda"] = 1.8
                row["fuel_sys"] = 4 if i % 4 == 1 else ""
            elif i % 4 == 1:
                row["fuel_sys"] = 2
        v = lc.analyse_trims(edited_copy(self.tmp, fn, extra=("fuel_sys",)))["verdict"]
        self.assertEqual((v["pattern"], v["lean"]), ("normal", False))

    def test_commanded_lambda_off_one_is_skipped(self):
        def fn(row, t):
            row["cmd_lambda"] = 1.0
            if 130 <= t < 170:
                row.update(cmd_lambda=1.25, b1s1_lambda=1.25, b2s1_lambda=1.25)
        v = lc.analyse_trims(edited_copy(self.tmp, fn, extra=("cmd_lambda",)))["verdict"]
        self.assertEqual((v["pattern"], v["lean"]), ("normal", False))

    def test_closed_loop_lambda_lean_still_counts_with_fuel_sys(self):
        def fn(row, t):
            row.update(fuel_sys=2, b2s1_lambda=1.09)
        v = lc.analyse_trims(edited_copy(self.tmp, fn, extra=("fuel_sys",)))["verdict"]
        self.assertEqual((v["pattern"], v["lean"]), ("lambda_only_lean", True))

    def test_fuel_sys_16_is_closed_loop(self):
        # review r2: 16 = closed loop with an O2 sensor fault; it was read as open loop, dropping all λ
        for every in (1, 4):
            with self.subTest(every=every):
                def fn(row, t):
                    row.update(b2s1_lambda=1.09, fuel_sys=16 if int(t / 2) % every == 0 else "")
                v = lc.analyse_trims(edited_copy(self.tmp, fn, extra=("fuel_sys",)))["verdict"]
                self.assertEqual((v["pattern"], v["lean"], v["scope"]), ("lambda_only_lean", True, "bank_2"))

    def test_commanded_enrichment_throughout_is_blind_not_normal(self):
        def fn(row, t):
            row.update(fuel_sys=2, cmd_lambda=0.95, b2s1_lambda=1.09)
        r = lc.analyse_trims(edited_copy(self.tmp, fn, extra=("fuel_sys", "cmd_lambda")))
        v = r["verdict"]
        self.assertIsNone(v["lean"])
        self.assertEqual(v["confidence"], "low")
        self.assertIn("no closed-loop λ", v["summary"])
        self.assertTrue([n for n in r["notes"] if "B2 wideband λ was logged" in n and "commanded λ" in n], r["notes"])

    def test_open_loop_throughout_is_inconclusive(self):
        def fn(row, t):
            row.update(fuel_sys=4, b2s1_lambda=1.09)
        v = lc.analyse_trims(edited_copy(self.tmp, fn, extra=("fuel_sys",)))["verdict"]
        self.assertEqual((v["pattern"], v["confidence"]), ("inconclusive", "low"))
        self.assertIsNone(v["lean"])
        self.assertIn("No closed-loop rows", v["summary"])

    def test_open_loop_whole_hold_is_inconclusive(self):
        def fn(row, t):
            row["fuel_sys"] = 4 if 110 <= t < 190 else 2
        v = lc.analyse_trims(edited_copy(self.tmp, fn, extra=("fuel_sys",)))["verdict"]
        self.assertEqual(v["pattern"], "inconclusive")
        self.assertIn("No closed-loop rows at 2,500", v["summary"])

    def test_normal_lambda_stays_normal(self):
        v = lc.analyse_trims(lambda_copy(self.tmp, 1.0, b1_lambda=1.0))["verdict"]
        self.assertEqual((v["pattern"], v["confidence"]), ("normal", "high"))
        self.assertIs(v["lean"], False)


class SprayFusion(unittest.TestCase):
    """The two confirmed leaks of 2026-11-28 (reports/2026-11-28_report.md, addenda 1 and 2)."""

    def test_broken_bolt_corner_two_sprays(self):
        r = lc.analyse_spray(LOGS / "2026-11-28_leak_hunt_broken_bolt_CONFIRMED.csv")
        self.assertEqual(r["mode"], "wideband")
        # sprays at 13:39:30 (just after a fan cycle: leak_hunt itself missed it) and 13:44:35
        self.assertTrue(near(r["events"], "13:39:30"), walls(r))
        hit = near(r["events"], "13:44:35")
        self.assertTrue(hit, walls(r))
        self.assertEqual(hit[0]["banks"], ["1", "2"])
        self.assertEqual(len(r["events"]), 2, walls(r))

    def test_booster_hose_strong_and_repeat(self):
        r = lc.analyse_spray(LOGS / "2026-11-28_leak_hunt_booster_hose_CONFIRMED.csv")
        for t in ("14:34:57", "14:36:05"):
            hit = near(r["events"], t)
            self.assertTrue(hit, f"{t} not in {walls(r)}")
            self.assertEqual(hit[0]["grade"], "strong")
            self.assertGreater(hit[0]["B2"]["lam"]["drop"], 0.2)     # λ2 ~1.00 → 0.71/0.77
        self.assertTrue(near(r["events"], "14:34:48"))               # hose top: the small dip in the report
        self.assertEqual(r["verdict"]["strongest"]["wall"], "14:34:57")
        self.assertLessEqual(len(r["events"]), 4, walls(r))
        # hand-written mark 26 s after the spray still lines up
        m = [m for m in r["marks"] if m["label"] == "SPRAY-BOOSTER-BOTTOM"][0]
        self.assertEqual((m["result"], m["event_wall"]), ("hit", "14:34:57"))

    def test_booster_after_reseat_and_taped_still_hit(self):
        r = lc.analyse_spray(LOGS / "2026-11-28_1442_leak_hunt_booster_after_reseat.csv")
        self.assertEqual([e["grade"] for e in near(r["events"], "14:44:15")], ["strong"])
        self.assertEqual(len(r["events"]), 1, walls(r))
        r = lc.analyse_spray(LOGS / "2026-11-28_1452_leak_hunt_booster_taped.csv")
        self.assertTrue(near(r["events"], "14:56:43", slack=12), walls(r))
        # 14:55:21 was λ1/STFT1 coming back from a dropout after a fan cycle (λ falling, STFT rising): no spray
        self.assertEqual(len(r["events"]), 1, walls(r))
        res = {m["label"]: m["result"] for m in r["marks"]}
        self.assertEqual(res["SPRAY-TAPED"], "masked")       # overlapped a fan cycle (report)
        self.assertEqual(res["SPRAY-TAPED2"], "hit")

    def test_one_hit_per_mark_aim_away(self):
        """Spray-drift aim-away step: the neighbor sprayed 29 s after the booster repeat must not borrow its hit."""
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        marks = tmp / "marks.txt"
        marks.write_text("14:36:03 booster bottom repeat\n14:36:32 PCV grommet (neighbor)\n", encoding="utf-8")
        r = lc.analyse_spray(LOGS / "2026-11-28_leak_hunt_booster_hose_CONFIRMED.csv", [marks])
        res = {m["label"]: (m["result"], m.get("event_wall")) for m in r["marks"]}
        self.assertEqual(res["booster bottom repeat"], ("hit", "14:36:05"))
        self.assertEqual(res["PCV grommet (neighbor)"], ("no_response", None))
        # a late mark still gets an unclaimed hit before it, next to a mark that claimed its own hit
        marks.write_text("14:34:47 booster top\n14:35:23 booster bottom (written late)\n", encoding="utf-8")
        r = lc.analyse_spray(LOGS / "2026-11-28_leak_hunt_booster_hose_CONFIRMED.csv", [marks])
        got = [(m["result"], m.get("event_wall")) for m in r["marks"]]
        self.assertEqual(got, [("hit", "14:34:48"), ("hit", "14:34:57")])

    def test_no_false_hits_from_fan_cycles(self):
        # MAP sensor and intake seams: no response in the report; old STFT-only logs full of fan cycles
        for name in ("2026-11-28_leak_hunt_MAP.csv", "2026-11-28_leak_hunt_intake_front.csv",
                     "2026-11-28_leak_hunt_back_and_front2.csv"):
            r = lc.analyse_spray(LOGS / name)
            self.assertEqual(r["events"], [], f"{name}: {walls(r)}")

    def stft_only(self, name="2026-11-28_leak_hunt_booster_hose_CONFIRMED.csv", every=2, keep_dropouts=False):
        """A leak_hunt log with the λ columns removed (a narrowband car). every=2 ≈ obd_log's ~2.5 Hz.
        keep_dropouts leaves leak_hunt's 0.0 dropout rows in (STFT 0.0 with nothing to flag it)."""
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        out = tmp / "2026-11-28_spray_hunt.csv"
        with open(LOGS / name, newline="") as f, out.open("w", newline="") as g:
            w = csv.writer(g)
            w.writerow(["t_s", "wall", "rpm", "maf_gps", "stft1_pct", "stft2_pct"])
            for i, row in enumerate(csv.DictReader(f)):
                if i % every or (float(row["lam2"]) <= 0.5 and not keep_dropouts):
                    continue
                w.writerow([row["t_s"], row["wall"], row["rpm"], row["maf_gps"], row["stft1"], row["stft2"]])
        return lc.analyse_spray(out)

    VARIANTS = ({}, {"every": 1, "keep_dropouts": True})

    def test_stft_only_still_finds_booster_hits(self):
        for kw in self.VARIANTS:
            r = self.stft_only(**kw)
            self.assertEqual(r["mode"], "stft")
            for t in ("14:34:57", "14:36:05"):
                hit = near(r["events"], t)
                self.assertTrue(hit, f"{kw}: {t} not in {walls(r)}")
                self.assertIn("2", hit[0]["banks"])
            # nothing else: 14:31:40, 14:34:42 and 14:35:19 are B1 climbing back after fan cycles, and 14:37:24
            # is B2 coming back from a dropout; without λ the 14:34:48 hose-top dip can't be told from those
            self.assertEqual(len(r["events"]), 2, f"{kw}: {walls(r)}")

    def test_stft_only_reseat_and_taped_one_event_each(self):
        for kw in self.VARIANTS:
            # after reseat: STFT1 reset to 0 at 14:44:33 and climbed back for ~15 s (was a 2nd STRONG hit)
            r = self.stft_only("2026-11-28_1442_leak_hunt_booster_after_reseat.csv", **kw)
            self.assertEqual(len(r["events"]), 1, f"{kw}: {walls(r)}")
            self.assertTrue(near(r["events"], "14:44:15"), walls(r))
            # taped: one spray, one event (it used to split into B1 14:56:29 + B2 14:56:44)
            r = self.stft_only("2026-11-28_1452_leak_hunt_booster_taped.csv", **kw)
            self.assertEqual(len(r["events"]), 1, f"{kw}: {walls(r)}")
            self.assertTrue(near(r["events"], "14:56:43", slack=12), walls(r))


class SpraySynthetic(unittest.TestCase):
    def test_slow_trim_long_response_and_repeat_spray(self):
        """STFT-only: a response ≥ 8 points down for ~14 s (over the 12 s λ limit) and a repeat spray 10 s
        after a hit must both be found; a 60 s level step is MASKED, never "no response"."""
        r = lc.analyse_spray(FIX / "2026-01-02_spray_hunt_slow.csv")
        self.assertEqual(r["mode"], "stft")
        self.assertEqual(len(r["events"]), 3, walls(r))
        long_ev = near(r["events"], "10:01:02")
        self.assertTrue(long_ev, walls(r))
        self.assertGreater(long_ev[0]["secs"], 12)
        res = [(m["label"], m["result"]) for m in r["marks"]]
        self.assertEqual(res, [("PCV hose", "hit"), ("booster hose", "hit"), ("booster hose repeat", "hit"),
                               ("throttle body", "no_response"), ("intake boot", "masked")])
        self.assertEqual(r["marks"][1]["event_wall"], "10:02:33")
        self.assertEqual(r["marks"][2]["event_wall"], "10:02:42")
        self.assertEqual(r["marks"][4]["why"], "long_drop")
        self.assertTrue(r["long_drops"])

    def hunting(self, period):
        """The slow-trim log again, but the trim hunts ±5 points (synthetic, written to a temp dir)."""
        sys.path.insert(0, str(FIX))
        import make_fixtures as mf
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        mf.spray_slow_trim(tmp, amp=5, period=period)
        return lc.analyse_spray(tmp / "2026-01-02_spray_hunt_slow.csv")

    def test_hunting_trim_keeps_events_and_masks_level_step(self):
        """A trim swinging ±5: each spray is one event (not split by the swing), the repeat 10 s later is
        its own event, and the 60 s level step is one long_drop (MASKED), not a string of hits."""
        for period in (1.5, 3, 4):
            with self.subTest(period=period):
                r = self.hunting(period)
                self.assertEqual(len(r["events"]), 3, walls(r))
                res = [(m["label"], m["result"]) for m in r["marks"]]
                self.assertEqual(res, [("PCV hose", "hit"), ("booster hose", "hit"),
                                       ("booster hose repeat", "hit"), ("throttle body", "no_response"),
                                       ("intake boot", "masked")])
                self.assertTrue(near(r["events"], "10:02:42", slack=2), walls(r))
                self.assertEqual(r["marks"][4]["why"], "long_drop")
                self.assertEqual(len(r["long_drops"]), 1)
                self.assertFalse([e for e in r["events"] if lc.secs(e["wall"]) >= lc.secs("10:04:15")], walls(r))

    def test_hunting_trim_slow_swing_repeat_reads_masked(self):
        """Hunting ±5 once every 6 s, a repeat 10 s after a hit can't be told from the swing: it merges into
        the first event and its mark reads MASKED (inside_hit), never "no response"."""
        r = self.hunting(6)
        self.assertEqual(len(r["events"]), 2, walls(r))
        self.assertEqual([m["result"] for m in r["marks"]], ["hit", "hit", "masked", "no_response", "masked"])
        self.assertEqual([m.get("why") for m in r["marks"]][2:], ["inside_hit", None, "long_drop"])

    def test_marks_hit_no_response_masked(self):
        r = lc.analyse_spray(FIX / "2026-01-01_spray_hunt_inline4.csv")   # marks file found by date
        self.assertEqual(r["banks"], ["1"])
        self.assertEqual(r["mode"], "stft")
        self.assertEqual(len(r["events"]), 1, walls(r))
        res = [(m["label"], m["result"]) for m in r["marks"]]
        self.assertEqual(res, [("PCV hose at valve cover", "hit"), ("brake booster hose", "no_response"),
                               ("throttle body gasket", "masked")])

    def inline4_copy(self, edit, marks_shift=0):
        """The inline-4 spray fixture with edit(t, row) applied to each row (temp copy, marks shifted along)."""
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        out = tmp / "2026-01-01_spray_hunt_inline4.csv"
        with open(FIX / out.name, newline="") as f, out.open("w", newline="") as g:
            rd = csv.DictReader(f)
            w = csv.DictWriter(g, rd.fieldnames)
            w.writeheader()
            for row in rd:
                edit(float(row["t_s"]), row)
                w.writerow(row)
        marks = tmp / "marks.txt"
        lines = []
        for line in (FIX / "2026-01-01_spray_marks.txt").read_text(encoding="utf-8").splitlines():
            hh, rest = line.split(" ", 1)
            lines.append(f"{shift(hh, marks_shift)} {rest}")
        marks.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return lc.analyse_spray(out, [marks])

    def test_blank_stft_cells_start_recovery(self):
        """review 4773174201: 4 s of blank STFT cells (failed reads) with rows still arriving, then the trim
        restarts 12 points low and drifts back: recovery, not a spray (load must not forward-fill STFT)."""
        def edit(t, row):
            if 120 <= t < 124:
                row["stft1_pct"] = ""
            elif 124 <= t < 136:
                row["stft1_pct"] = round(float(row["stft1_pct"]) - 12 * (136 - t) / 12, 1)
        r = self.inline4_copy(edit)
        self.assertEqual(len(r["events"]), 1, walls(r))
        self.assertTrue(near(r["events"], "10:01:01"), walls(r))
        _, rows, _ = lc.load(Path(r["log"]))
        self.assertTrue(all(x["stft1"] is None for x in rows if 120 <= x["t"] < 124))

    def test_spray_log_across_midnight(self):
        """review 4773174218: the same log and marks moved to 23:59:00 → 00:05:40 read the same."""
        delta = lc.secs("23:59:00") - lc.secs("10:00:00")
        r = self.inline4_copy(lambda t, row: row.update(wall=shift(row["wall"], delta)), delta)
        self.assertEqual(len(r["events"]), 1, walls(r))
        self.assertEqual(r["events"][0]["wall"][:5], "00:00")
        res = [(m["label"], m["result"]) for m in r["marks"]]
        self.assertEqual(res, [("PCV hose at valve cover", "hit"), ("brake booster hose", "no_response"),
                               ("throttle body gasket", "masked")])
        self.assertLess(abs(r["marks"][0]["lag_s"]), 5)

    def test_mark_appends_line(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        with contextlib.redirect_stdout(io.StringIO()):
            f = lc.add_mark("PCV hose", "10:01:00", tmp)
            lc.add_mark("booster hose", "10:02:00", tmp)
        marks = lc.parse_marks([f])
        self.assertEqual([(m["wall"], m["label"]) for m in marks],
                         [("10:01:00", "PCV hose"), ("10:02:00", "booster hose")])

    def test_parse_marks_label_first_and_notes(self):
        marks = lc.parse_marks([LOGS / "2026-11-28_press_test_marks.txt"])
        self.assertEqual(marks[0]["label"], "PRESS")
        self.assertNotIn("NOTE", " ".join(m["label"] for m in marks))


if __name__ == "__main__":
    unittest.main()
