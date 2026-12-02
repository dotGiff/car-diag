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
        r = lc.analyse_spray(LOGS / "2026-11-28_1452_leak_hunt_booster_taped.csv")
        self.assertTrue(near(r["events"], "14:56:43", slack=12), walls(r))
        res = {m["label"]: m["result"] for m in r["marks"]}
        self.assertEqual(res["SPRAY-TAPED"], "masked")       # overlapped a fan cycle (report)
        self.assertEqual(res["SPRAY-TAPED2"], "hit")

    def test_no_false_hits_from_fan_cycles(self):
        # MAP sensor and intake seams: no response in the report; old STFT-only logs full of fan cycles
        for name in ("2026-11-28_leak_hunt_MAP.csv", "2026-11-28_leak_hunt_intake_front.csv",
                     "2026-11-28_leak_hunt_back_and_front2.csv"):
            r = lc.analyse_spray(LOGS / name)
            self.assertEqual(r["events"], [], f"{name}: {walls(r)}")

    def test_stft_only_still_finds_booster_hits(self):
        """Narrowband car: same log with the λ columns removed, every other row (~2.5 Hz like obd_log)."""
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        out = tmp / "2026-11-28_spray_hunt.csv"
        with open(LOGS / "2026-11-28_leak_hunt_booster_hose_CONFIRMED.csv", newline="") as f, \
                out.open("w", newline="") as g:
            w = csv.writer(g)
            w.writerow(["t_s", "wall", "rpm", "maf_gps", "stft1_pct", "stft2_pct"])
            for i, row in enumerate(csv.DictReader(f)):
                if i % 2 or float(row["lam2"]) <= 0.5:   # skip adapter dropouts, as a real logger would show none
                    continue
                w.writerow([row["t_s"], row["wall"], row["rpm"], row["maf_gps"], row["stft1"], row["stft2"]])
        r = lc.analyse_spray(out)
        self.assertEqual(r["mode"], "stft")
        for t in ("14:34:57", "14:36:05"):
            hit = near(r["events"], t)
            self.assertTrue(hit, f"{t} not in {walls(r)}")
            self.assertIn("2", hit[0]["banks"])


class SpraySynthetic(unittest.TestCase):
    def test_marks_hit_no_response_masked(self):
        r = lc.analyse_spray(FIX / "2026-01-01_spray_hunt_inline4.csv")   # marks file found by date
        self.assertEqual(r["banks"], ["1"])
        self.assertEqual(r["mode"], "stft")
        self.assertEqual(len(r["events"]), 1, walls(r))
        res = [(m["label"], m["result"]) for m in r["marks"]]
        self.assertEqual(res, [("PCV hose at valve cover", "hit"), ("brake booster hose", "no_response"),
                               ("throttle body gasket", "masked")])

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
