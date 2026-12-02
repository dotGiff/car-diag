"""tools/misfire.py: per-cylinder misfire verdicts, swap plans and the after-swap verdict.

Fixtures in tests/fixtures/misfire/ are SYNTHETIC counts on the Fusion's real scan shape (see make_fixtures.py
there): no logged car has had misfire counts yet. The clean case reads the real Fusion scan in examples/.
"""
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import misfire  # noqa: E402
from scan_data import load_scan  # noqa: E402

FIX = ROOT / "tests" / "fixtures" / "misfire"
FUSION = ROOT / "examples" / "2012-ford-fusion"
BEFORE = "scan_2026-12-05_0900.json"


def scan(case, name):
    return load_scan(FIX / case / "scans" / name)


def run(*argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        misfire.main(list(argv))
    return out.getvalue()


class Check(unittest.TestCase):
    def test_fusion_clean_is_ruled_out(self):
        r = misfire.analyse(load_scan(FUSION / "scans" / "scan_2026-12-01_1714.json"))
        self.assertEqual(r["verdict"], "none")
        self.assertTrue(r["misfires_ruled_out"])
        self.assertEqual(len(r["cylinders"]), 6)
        self.assertEqual(r["worst_cylinders"], [])

    def test_fusion_markdown_scan_reads_the_same(self):
        r = misfire.analyse(misfire.load_scan(FUSION / "scans" / "scan_2026-11-28_1127.md"))
        self.assertEqual(r["verdict"], "none")
        self.assertEqual(len(r["cylinders"]), 6)

    def test_one_cylinder_names_it(self):
        r = misfire.analyse(scan("one_cylinder", BEFORE))
        self.assertEqual(r["verdict"], "single")
        self.assertEqual(r["worst_cylinders"], [2])
        self.assertEqual(r["basis"], "current")
        self.assertFalse(r["misfires_ruled_out"])
        self.assertEqual(r["route"], "/misfire swap")
        self.assertEqual(r["codes"]["stored"], ["P0302"])

    def test_spread_routes_to_lean_vacuum(self):
        r = misfire.analyse(scan("spread", "scan_2026-12-06_0800.json"))
        self.assertEqual(r["verdict"], "spread")
        self.assertEqual(sorted(r["worst_cylinders"]), [1, 3, 4, 6])
        self.assertEqual(r["route"], "/lean-vacuum")
        self.assertIn("/lean-vacuum", r["next"])
        self.assertFalse(r["misfires_ruled_out"])

    def test_code_without_counts(self):
        rec = load_scan(FUSION / "scans" / "scan_2026-12-01_1714.json")
        rec["codes"]["pending"] = ["P0304"]
        r = misfire.analyse(rec)
        self.assertEqual((r["verdict"], r["worst_cylinders"], r["misfires_ruled_out"]), ("code_only", [4], False))

    def test_permanent_only_is_not_ruled_out(self):
        rec = load_scan(FUSION / "scans" / "scan_2026-12-01_1714.json")
        rec["codes"]["permanent"] = ["P0300"]
        r = misfire.analyse(rec)
        self.assertEqual((r["verdict"], r["misfires_ruled_out"]), ("clearing", False))

    def test_no_per_cylinder_data(self):
        rec = load_scan(FUSION / "scans" / "scan_2026-12-01_1714.json")
        rec["mode06"] = [r for r in rec["mode06"] if not 0xA1 <= (r["mid"] or 0) <= 0xAD]
        r = misfire.analyse(rec)
        self.assertEqual((r["verdict"], r["misfires_ruled_out"], r["confidence"]), ("no_data", True, "low"))

    def test_empty_scan_is_not_ruled_out(self):
        r = misfire.analyse({"file": "x", "mode06": [], "codes": {}, "readiness": {}})
        self.assertEqual((r["verdict"], r["misfires_ruled_out"]), ("unknown", False))

    def test_monitor_missing_or_not_supported_is_not_ruled_out(self):
        for state in (None, "not_supported"):
            rec = load_scan(FUSION / "scans" / "scan_2026-12-01_1714.json")
            if state is None:
                del rec["readiness"]["MISFIRE_MONITORING"]
            else:
                rec["readiness"]["MISFIRE_MONITORING"] = state
            r = misfire.analyse(rec)
            self.assertEqual((r["verdict"], r["misfires_ruled_out"]), ("unknown", False), state)
            rec["mode06"] = [x for x in rec["mode06"] if not 0xA1 <= (x["mid"] or 0) <= 0xAD]
            self.assertFalse(misfire.analyse(rec)["misfires_ruled_out"], state)

    def test_recently_cleared_fixture_is_not_ruled_out(self):
        r = misfire.analyse(scan("recently_cleared", "scan_2026-12-08_0900.json"))
        self.assertEqual(r["monitor"], "complete")
        self.assertEqual((r["verdict"], r["misfires_ruled_out"]), ("recently_cleared", False))
        self.assertIn("cleared recently", r["ruled_out_basis"])

    def test_fusion_scan_just_cleared(self):
        rec = load_scan(FUSION / "scans" / "scan_2026-12-01_1714.json")
        rec["codes"] = {"stored": [], "pending": [], "permanent": []}
        rec["since_clear"] = {"distance_km": 0.0, "warmups": 0, "minutes": 1.0}
        r = misfire.analyse(rec)
        self.assertEqual((r["verdict"], r["misfires_ruled_out"]), ("recently_cleared", False))

    def test_uses_clear_check_thresholds(self):
        import clear_check
        rec = load_scan(FUSION / "scans" / "scan_2026-12-01_1714.json")
        rec["since_clear"] = {"distance_km": (clear_check.FAIL_MI + 50) / clear_check.MI_PER_KM,
                              "warmups": clear_check.FAIL_WARMUPS + 5, "minutes": None}
        self.assertEqual(misfire.analyse(rec)["verdict"], "none")   # past clear_check's fail line
        rec["since_clear"]["warmups"] = clear_check.FAIL_WARMUPS - 1
        self.assertEqual(misfire.analyse(rec)["verdict"], "recently_cleared")

    def test_cylinder_rows_without_count_tids_are_no_data(self):
        rec = load_scan(FUSION / "scans" / "scan_2026-12-01_1714.json")
        rec["mode06"] = [x for x in rec["mode06"] if not (x.get("cylinder") and x["tid"] in (0x0B, 0x0C))]
        self.assertTrue(any(x.get("cylinder") for x in rec["mode06"]))
        r = misfire.analyse(rec)
        self.assertEqual((r["verdict"], r["confidence"]), ("no_data", "low"))

    def test_monitor_incomplete_has_its_own_verdict(self):
        rec = load_scan(FUSION / "scans" / "scan_2026-12-01_1714.json")
        rec["readiness"]["MISFIRE_MONITORING"] = "incomplete"
        r = misfire.analyse(rec)
        self.assertEqual((r["verdict"], r["misfires_ruled_out"]), ("monitor_incomplete", False))

    def test_json_contract(self):
        r = json.loads(run("check", str(FIX / "one_cylinder"), BEFORE, "--json"))
        for k in ("schema", "verdict", "misfires_ruled_out", "ruled_out_basis", "worst_cylinders", "cylinders",
                  "codes", "route", "next"):
            self.assertIn(k, r)
        self.assertEqual(r["scan"], "scan_2026-12-05_0900")


class Layout(unittest.TestCase):
    def test_profile_banks(self):
        self.assertEqual(misfire.profile_banks(FUSION), [[1, 2, 3], [4, 5, 6]])

    def test_banks_flag(self):
        self.assertEqual(misfire.parse_banks("1,3,5/2,4,6"), [[1, 3, 5], [2, 4, 6]])
        self.assertEqual(misfire.parse_banks("1-4"), [[1, 2, 3, 4]])

    def test_targets_stay_on_bank_and_skip_misfiring(self):
        lay = {"banks": [[1, 2, 3], [4, 5, 6]]}
        self.assertEqual(misfire.pick_targets(2, lay, {2}, 2), [1, 3])
        self.assertEqual(misfire.pick_targets(3, lay, {3, 2}, 2), [1, 4])
        odd_even = {"banks": [[1, 3, 5], [2, 4, 6]]}
        self.assertEqual(misfire.pick_targets(3, odd_even, {3}, 2), [1, 5])

    def test_targets_never_fall_back_to_a_misfiring_cylinder(self):
        lay = {"banks": [[1, 2, 3, 4]]}
        self.assertEqual(misfire.pick_targets(2, lay, {1, 2, 3}, 2), [4])


class Swap(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        os.environ["CAR_DIAG_VOICE"] = "0"

    def copy(self, case):
        d = self.tmp / case
        shutil.copytree(FIX / case, d, dirs_exist_ok=True)
        return d

    def test_one_cylinder_swap_guidance(self):
        d = self.copy("one_cylinder")
        out = run("swap", str(d), BEFORE)
        plan = json.loads((d / misfire.PLAN).read_text())
        self.assertEqual(plan["cylinder"], 2)
        self.assertEqual(plan["moves"], {"coil": 1, "plug": 3})   # same bank (rear, 1-3), neighbors of 2
        self.assertEqual(plan["layout"]["source"], "profile.md")
        self.assertIn("Swap coil 2 and 1.", [s["cue"] for s in plan["steps"]])
        self.assertIn("Drive", out)
        self.assertIn("obd_tool scan", plan["steps"][-1]["text"])

    def test_destination_equal_to_cylinder_is_refused(self):
        d = self.copy("one_cylinder")
        for flag in ("--coil-to", "--plug-to"):
            with self.assertRaises(SystemExit) as e:
                run("swap", str(d), BEFORE, "--cyl", "2", flag, "2")
            self.assertIn("cylinder under test", str(e.exception.code))
        self.assertFalse((d / misfire.PLAN).exists())

    def test_targets_skip_a_cylinder_with_its_own_code(self):
        d = self.copy("one_cylinder")
        f = d / "scans" / BEFORE
        rec = json.loads(f.read_text())
        rec["codes"]["pending"] = rec["codes"].get("pending", []) + ["P0301"]
        f.write_text(json.dumps(rec))
        p = misfire.make_plan(d, f, coil_type="cop")
        self.assertEqual(p["cylinder"], 2)
        self.assertNotIn(1, p["moves"].values())

    def test_no_clean_destination_exits_instead_of_using_a_misfiring_one(self):
        d = self.copy("few")   # 2 and 4 misfire; only 1 is clean on this layout
        with self.assertRaises(SystemExit) as e:
            misfire.make_plan(d, d / "scans" / "scan_2026-12-07_0900.json", coil_type="cop", banks="1-2/4")
        self.assertIn("--coil-to", str(e.exception.code))

    def test_after_swap_coil_verdict(self):
        d = self.copy("one_cylinder")
        run("swap", str(d), BEFORE)
        v = json.loads(run("verdict", str(d), "--json"))
        self.assertEqual(v["verdict"], "coil")
        self.assertEqual(v["after_scan"], "scan_2026-12-05_1130")
        plan = json.loads((d / misfire.PLAN).read_text())
        self.assertEqual([r["verdict"] for r in plan["results"]], ["coil"])

    def test_plug_verdict_when_plug_went_there(self):
        d = self.copy("one_cylinder")
        run("swap", str(d), BEFORE, "--coil-to", "3", "--plug-to", "1")
        self.assertEqual(json.loads(run("verdict", str(d), "--json"))["verdict"], "plug")

    def test_stayed_then_injector_then_compression(self):
        d = self.copy("stayed")
        run("swap", str(d), BEFORE)
        v = json.loads(run("verdict", str(d), "--json"))
        self.assertEqual((v["verdict"], v["next_step"]), ("stayed", "injector"))
        plan = misfire.make_plan(d, d / "scans" / BEFORE, parts=["injector"])
        v2 = misfire.swap_verdict(plan, load_scan(d / "scans" / "scan_2026-12-05_1130.json"))
        self.assertEqual((v2["verdict"], v2["next_step"]), ("stayed", "compression"))
        self.assertIn("compression gauge", v2["next"])

    def test_gone_and_no_new_scan(self):
        d = self.copy("one_cylinder")
        plan = misfire.make_plan(d, d / "scans" / BEFORE)
        self.assertEqual(misfire.swap_verdict(plan, load_scan(FUSION / "scans" / "scan_2026-12-01_1714.json")
                                              | {"file": "scan_2026-12-06_0000"})["verdict"], "gone")
        self.assertEqual(misfire.swap_verdict(plan, load_scan(d / "scans" / BEFORE))["verdict"], "no_new_scan")

    def after(self, counts, stamp="scan_2026-12-05_1200"):
        """The before scan with new last-drive counts {cyl: n} (others 0), as a later scan."""
        rec = scan("one_cylinder", BEFORE)
        rec["file"] = stamp
        for r in rec["mode06"]:
            if r.get("cylinder") and r["tid"] == 0x0C:
                r["value"] = float(counts.get(r["cylinder"], 0))
        return rec

    def plan(self, before=20):
        d = self.copy("one_cylinder")
        p = misfire.make_plan(d, d / "scans" / BEFORE, coil_type="cop")
        self.assertEqual(p["moves"], {"coil": 1, "plug": 3})
        p["before_counts"]["2"]["current"] = before
        return p

    def test_partly_followed_coil(self):
        v = misfire.swap_verdict(self.plan(), self.after({1: 30, 2: 8}))
        self.assertEqual((v["verdict"], v["part"]), ("partly", "coil"))
        self.assertIn("mostly followed the coil", v["text"])

    def test_both_destinations_misfiring(self):
        v = misfire.swap_verdict(self.plan(), self.after({1: 30, 3: 25}))
        self.assertEqual(v["verdict"], "both_moved")
        self.assertNotIn("wasn't part of the swap", v["text"])

    def test_mixed_and_other(self):
        self.assertEqual(misfire.swap_verdict(self.plan(), self.after({1: 30, 2: 25}))["verdict"], "mixed")
        self.assertEqual(misfire.swap_verdict(self.plan(), self.after({5: 30}))["verdict"], "other")

    def test_rescan_step_names_the_vehicle(self):
        d = self.copy("one_cylinder")
        p = misfire.make_plan(d, d / "scans" / BEFORE)
        last = p["steps"][-1]["text"]
        self.assertNotIn("$V", last)
        self.assertNotIn("$D", last)
        self.assertIn(f"./diag {d.resolve().as_posix()} misfire verdict", last)
        self.assertEqual(misfire.vehicle_arg(FUSION), "examples/2012-ford-fusion")

    def test_coil_type_unknown_does_not_claim_cop(self):
        d = self.copy("one_cylinder")
        p = misfire.make_plan(d, d / "scans" / BEFORE)
        self.assertEqual(p["coil_type"], "unknown")
        coil = next(s["text"] for s in p["steps"] if s["cue"].startswith("Swap coil"))
        self.assertIn("stop and tell me", coil)
        self.assertNotIn("one bolt", coil)
        cop = misfire.make_plan(d, d / "scans" / BEFORE, coil_type="cop")
        self.assertIn("one bolt", next(s["text"] for s in cop["steps"] if s["cue"].startswith("Swap coil")))

    def test_waste_spark_swaps_plug_and_wire(self):
        d = self.copy("one_cylinder")
        (d / "profile.md").write_text((d / "profile.md").read_text() + "- Ignition: waste spark coil pack.\n")
        p = misfire.make_plan(d, d / "scans" / BEFORE)
        self.assertEqual((p["coil_type"], p["moves"]), ("waste", {"plug": 1, "wire": 3}))
        self.assertFalse(any(s["cue"].startswith("Swap coil") for s in p["steps"]))
        with self.assertRaises(SystemExit):
            misfire.make_plan(d, d / "scans" / BEFORE, parts=["coil", "plug"])
        with self.assertRaises(SystemExit):
            run("swap", str(d), BEFORE, "--coil-type", "distributor", "--parts", "coil")
        out = run("swap", str(d), BEFORE, "--coil-type", "distributor")
        self.assertIn("plug wire", out)
        v = misfire.swap_verdict(json.loads((d / misfire.PLAN).read_text()), self.after({3: 30}))
        self.assertEqual(v["verdict"], "wire")

    def test_few_other_cylinder_is_unchanged_not_other(self):
        d = self.copy("few")
        plan = misfire.make_plan(d, d / "scans" / "scan_2026-12-07_0900.json", coil_type="cop")
        self.assertEqual((plan["cylinder"], sorted(plan["before_flagged"])), (2, [2, 4]))
        self.assertNotIn(4, plan["moves"].values())
        v = misfire.swap_verdict(plan, load_scan(d / "scans" / "scan_2026-12-07_1130.json"))
        self.assertEqual(v["verdict"], "gone")
        self.assertEqual(v["still_misfiring"], [4])
        self.assertIn("Cylinder 2 has no misfires", v["text"])
        self.assertIn("misfire swap --cyl 4", v["text"])
        del plan["before_flagged"]   # older plans: rebuilt from before_counts
        self.assertEqual(misfire.swap_verdict(plan, load_scan(d / "scans" / "scan_2026-12-07_1130.json"))["verdict"],
                         "gone")

    def test_few_unchanged_cylinder_does_not_hide_a_moved_misfire(self):
        d = self.copy("few")
        plan = misfire.make_plan(d, d / "scans" / "scan_2026-12-07_0900.json", coil_type="cop")
        self.assertEqual(plan["moves"], {"coil": 1, "plug": 3})
        for c1 in (18, 12, 25):   # between the floor (5) and half of cylinder 4's 40, and above it
            rec = load_scan(d / "scans" / "scan_2026-12-07_1130.json")
            rec["file"] = "scan_2026-12-07_1200"
            for r in rec["mode06"]:
                if r.get("cylinder") and r["tid"] == 0x0C:
                    r["value"] = float({4: 40, 1: c1, 2: 1}.get(r["cylinder"], 0))
            v = misfire.swap_verdict(plan, rec)
            self.assertEqual((v["verdict"], v.get("still_misfiring")), ("coil", [4]), c1)

    # Every after-swap repro from review rounds 2-4, plus the single-cylinder cases. Last-drive counts {cyl: n}.
    FEW_TABLE = [  # plan on the few fixture: cylinder 2 (before 40), cylinder 4 (before 30) not in the swap,
        # coil 2 -> 1, plug 2 -> 3
        ({4: 30}, "gone", [4]),
        ({4: 40, 1: 18}, "coil", [4]),
        ({4: 40, 1: 12}, "coil", [4]),
        ({4: 40, 1: 25}, "coil", [4]),
        ({4: 60, 2: 6, 1: 5}, "coil", [4]),          # was "spread" in round 4: 2 dropped 40 -> 6 = quiet
        ({4: 60, 3: 5, 1: 6}, "gone", [4]),          # small counts on both destinations, none near 40: noise
        ({4: 30, 1: 30, 3: 5}, "coil", [4]),         # 3 is under half of 1's count: dropped
        ({4: 60, 2: 6}, "gone", [4]),
        ({4: 60, 1: 6}, "coil", [4]),
        ({4: 3, 2: 30, 1: 30}, "mixed", None),       # 4 quiet now: not listed
        ({4: 30, 2: 40}, "stayed", [4]),
        ({4: 30, 2: 12, 1: 25}, "partly", [4]),      # 2 dropped 40 -> 12: not quiet, not held
        ({4: 30, 5: 25}, "other", [4]),
        ({1: 20, 3: 20, 5: 20, 6: 20}, "spread", None),
    ]
    ONE_TABLE = [  # plan on the one_cylinder fixture: cylinder 2 (before 48), coil 2 -> 1, plug 2 -> 3
        ({1: 41, 2: 1}, "coil"),
        ({1: 41, 3: 5}, "coil"),                     # 3 at the floor is noise next to 41
        ({3: 41, 1: 5}, "plug"),
        ({1: 41, 3: 6, 2: 1}, "coil"),
        ({3: 41, 2: 1}, "plug"),
        ({2: 52, 1: 1}, "stayed"),
        ({}, "gone"),
        ({1: 30, 3: 25}, "both_moved"),
        ({1: 30, 2: 30}, "mixed"),
        ({1: 30, 2: 12}, "partly"),
        ({5: 30}, "other"),
        ({1: 20, 3: 20, 5: 20}, "spread"),
    ]

    def run_table(self, case, before_scan, after_scan, table):
        d = self.copy(case)
        plan = misfire.make_plan(d, d / "scans" / before_scan, coil_type="cop")
        self.assertEqual((plan["cylinder"], plan["moves"]), (2, {"coil": 1, "plug": 3}))
        for row in table:
            counts, want = row[0], row[1]
            rec = load_scan(d / "scans" / after_scan)
            rec["file"] = "scan_2099-01-01_0000"
            for r in rec["mode06"]:
                if r.get("cylinder") and r["tid"] == 0x0C:
                    r["value"] = float(counts.get(r["cylinder"], 0))
            v = misfire.swap_verdict(plan, rec)
            self.assertEqual(v["verdict"], want, counts)
            if len(row) > 2:
                self.assertEqual(v.get("still_misfiring"), row[2], counts)
            if want != "spread":   # spread is the whole-engine call: same as check on that scan
                self.assertNotEqual(misfire.analyse(rec)["verdict"], "spread", counts)

    def after_scan(self, d, after_scan, counts):
        rec = load_scan(d / "scans" / after_scan)
        rec["file"] = "scan_2099-01-01_0000"
        for r in rec["mode06"]:
            if r.get("cylinder") and r["tid"] == 0x0C:
                r["value"] = float(counts.get(r["cylinder"], 0))
        return rec

    def test_weak_single_hit_asks_to_confirm(self):
        # cylinder 2 had 40; 6 counts on the coil's new cylinder is a lead, not a reason to buy a coil yet
        d = self.copy("few")
        plan = misfire.make_plan(d, d / "scans" / "scan_2026-12-07_0900.json", coil_type="cop")
        for counts, confirm in (({4: 60, 1: 6}, True), ({4: 40, 1: 18}, True), ({4: 40, 1: 25}, False)):
            v = misfire.swap_verdict(plan, self.after_scan(d, "scan_2026-12-07_1130.json", counts))
            self.assertEqual((v["verdict"], v["confirm"]), ("coil", confirm), counts)
            if confirm:
                self.assertIn("looks like the coil", v["text"])
                self.assertIn("re-scan to confirm before buying", v["next"])
            else:
                self.assertEqual(v["next"], misfire.NEXT["coil"])

    def test_avg10_plan_hit_asks_to_confirm(self):
        # #60: a plan built on the 10-drive average has last-drive counts of 0, so "was" is 0 and every hit used
        # to count as strong (confirm False, "The coil is bad"). No part on that: drive once more first.
        p = self.plan()
        p["basis"] = "avg10"
        for c in p["before_counts"].values():
            c["current"] = 0
        p["before_counts"]["2"]["avg10"] = 4
        v = misfire.swap_verdict(p, self.after({1: 5}))
        self.assertEqual((v["verdict"], v["confirm"]), ("coil", True))
        self.assertIn("10-drive average", v["text"])
        self.assertIn("re-scan to confirm before buying", v["next"])
        v = misfire.swap_verdict(p, self.after({1: 40}))   # even a big count: no last-drive count to compare
        self.assertEqual((v["verdict"], v["confirm"]), ("coil", True))
        # a last-drive plan whose old cylinder was under the floor (e.g. --cyl on a quiet cylinder) is weak too
        v = misfire.swap_verdict(self.plan(before=3), self.after({1: 40}))
        self.assertEqual((v["verdict"], v["confirm"]), ("coil", True))
        self.assertNotIn("10-drive average", v["text"])
        self.assertIn("under the floor", v["text"])

    def test_distributorless_is_not_a_distributor(self):
        # #61: "distributorless ignition (DIS)" said nothing about the coils: unknown, not distributor
        d = self.copy("one_cylinder")
        base = (d / "profile.md").read_text()
        for words, want in (("- Ignition: distributorless ignition (DIS).\n", "unknown"),
                            ("- Ignition: distributor-less.\n", "unknown"),
                            ("- Ignition: distributor with plug wires.\n", "distributor"),
                            ("- Ignition: distributorless, waste spark coil pack.\n", "waste")):
            (d / "profile.md").write_text(base + words)
            self.assertEqual(misfire.profile_coil_type(d), want, words)

    def test_repro_table_few(self):
        self.run_table("few", "scan_2026-12-07_0900.json", "scan_2026-12-07_1130.json", self.FEW_TABLE)

    def test_repro_table_one_cylinder(self):
        self.run_table("one_cylinder", BEFORE, "scan_2026-12-05_1130.json", self.ONE_TABLE)

    def test_say_prints_cue_with_voice_off(self):
        d = self.copy("one_cylinder")
        run("swap", str(d), BEFORE)
        out = run("say", str(d), "2")
        self.assertRegex(out, r"CUE \d\d:\d\d:\d\d Swap coil 2 and 1\.")


if __name__ == "__main__":
    unittest.main()
