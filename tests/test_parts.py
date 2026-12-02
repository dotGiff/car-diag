"""Parts and fitment records (tools/parts.py): the no-premature-parts gate, the record format, labels, privacy.
All offline: the web lookups happen in the /parts skill at run time, never here.

Run: python -m unittest discover -s tests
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

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import parts  # noqa: E402

FUSION = ROOT / "examples" / "2012-ford-fusion"
FIX = ROOT / "tests" / "fixtures" / "parts"
GASKET = FIX / "fusion_upper_intake_gasket.json"          # real lookup 2026-12-02, sources opened
CONVERTER = FIX / "fusion_bank2_manifold_converter.json"  # real lookup 2026-12-02, sources opened
CONFIRMED = ["booster port: repeat spray hit, still hit with the joint taped"]


def load(p):
    return json.loads(Path(p).read_text(encoding="utf-8"))


def scan(file, taken, cat_b2="FAIL", misfire=0.0, codes=(), cat_b1="PASS", b2_value=0.55, warmups=None,
         km=2000.0, permanent=(), monitor="complete", tagged=True, cyl_rows=True):
    """Synthetic scan record (scan_data schema: the fields the gate and misfire.analyse read). Defaults: a car long
    past its last clear, misfire monitor complete, 0 misfires. tagged=False drops the `cylinder` key so the rows are
    found by MID 0xA2+ alone, as misfire.cylinder_counts does. cyl_rows=False leaves only the catalyst rows (a car
    with no per-cylinder misfire counts: misfire verdict no_data)."""
    rows = [{"mid": 0x21, "status": cat_b1, "value": 0.6 if cat_b1 == "FAIL" else 0.12, "max": 0.449},
            {"mid": 0x22, "status": cat_b2, "value": b2_value if cat_b2 == "FAIL" else 0.2, "max": 0.449}]
    for c in range(1, 7) if cyl_rows else ():
        for tid in (0x0B, 0x0C):
            r = {"mid": 0xA1 + c, "tid": tid, "value": misfire, "status": "PASS", "units": "count"}
            if tagged:
                r["cylinder"] = c
            rows.append(r)
    wu = 70 if warmups is None and km and km > 1000 else warmups
    return {"file": file, "taken_at": taken,
            "codes": {"stored": list(codes), "pending": [], "permanent": list(permanent)},
            "since_clear": {"distance_km": km, "warmups": wu, "minutes": None}, "mode06": rows,
            "readiness": {"MISFIRE_MONITORING": monitor, "FUEL_SYSTEM_MONITORING": "complete",
                          "COMPONENT_MONITORING": "complete", "CATALYST_MONITORING": "complete"}}


# The category contract: realistic part names (catalog names, owner words, every review repro) -> kind.
# intake_leak = test B vacuum_leak + a confirmed hit opens it; catalyst = the converter rules; other = a skill's
# verdict + evidence file + a confirmed check.
CATEGORY_TABLE = [
    # intake / vacuum leak parts
    ("upper intake manifold gasket", "intake_leak"),
    ("intake manifold gasket set", "intake_leak"),
    ("lower intake manifold gasket", "intake_leak"),
    ("upper intake plenum", "intake_leak"),
    ("fuel injection plenum gasket set", "intake_leak"),
    ("intake tube", "intake_leak"),
    ("air intake boot", "intake_leak"),
    ("throttle body gasket", "intake_leak"),
    ("throttle body coupler", "intake_leak"),
    ("vacuum hose", "intake_leak"),
    ("vacuum check valve", "intake_leak"),
    ("vacuum reservoir", "intake_leak"),
    ("PCV valve", "intake_leak"),
    ("PCV hose", "intake_leak"),
    ("positive crankcase ventilation valve", "intake_leak"),
    ("crankcase breather hose", "intake_leak"),
    ("breather hose", "intake_leak"),
    ("vent hose", "intake_leak"),
    ("oil separator", "intake_leak"),
    ("brake booster", "intake_leak"),
    ("brake booster port grommet", "intake_leak"),
    ("brake booster check valve", "intake_leak"),
    ("fuel injector o-rings", "intake_leak"),
    ("injector seal kit", "intake_leak"),
    ("MAP sensor seal", "intake_leak"),
    ("intake manifold bolt", "intake_leak"),
    # catalyst
    ("bank 2 manifold catalytic converter", "catalyst"),
    ("catalytic converter", "catalyst"),
    ("front exhaust manifold", "other"),  # catalyst only when the profile says the converter is built in
    ("Exhaust Manifold And Catalyst Assy", "catalyst"),
    ("exhaust manifold with catalyst", "catalyst"),
    ("pre-cat", "catalyst"),
    ("precat", "catalyst"),
    ("passenger side catalytic converter", "catalyst"),
    ("downstream catalytic converter", "catalyst"),
    # other: sensors, controls, and things that only sound gated
    ("intake camshaft position sensor", "other"),
    ("intake air temperature sensor", "other"),
    ("IAT sensor", "other"),
    ("intake cam solenoid", "other"),
    ("MAP sensor", "other"),
    ("intake manifold runner control actuator", "other"),
    ("intake manifold runner control valve", "other"),
    ("intake manifold tuning valve", "other"),
    ("EGR valve", "other"),
    ("idle air control valve", "other"),
    ("catalyst monitor sensor", "other"),
    ("downstream O2 sensor", "other"),
    ("catalytic converter heat shield", "other"),
    ("cat-back exhaust", "other"),
    ("cat back exhaust system", "other"),
    ("torque converter", "other"),
    ("exhaust manifold gasket", "other"),
    ("exhaust manifold studs", "other"),
    ("evap canister vent valve", "other"),
    ("purge valve", "other"),
    ("thermostat", "other"),
    ("ignition coil", "other"),
    ("spark plugs", "other"),
    ("battery", "other"),
    ("alternator", "other"),
    ("wiper blade", "other"),
]

STUB_NORMAL = {"pattern": "normal", "scope": None, "lean": False, "confidence": "high"}
STUB_LEAK = {"pattern": "vacuum_leak", "scope": "both_banks", "lean": True, "confidence": "high"}
EVID = {"supported_by": ["cooling_check: thermostat stuck_open"], "evidence": ["logs/2026-12-01_test_drive.csv"]}
# A new monitor run shows as a new value (a repeated value is Mode 06's leftover), so two runs differ. The first
# fail after test B counts only against an earlier, different result: PRE is a scan from before the Fusion's
# test B (2026-11-28 11:46) with another 0x22 value, so the fails after it are provably new.
PRE = scan("s0", "2026-11-20T08:00", b2_value=0.50)
TWO_DAYS = [PRE, scan("s1", "2026-12-05T08:00", warmups=70), scan("s2", "2026-12-09T08:00", warmups=78, b2_value=0.57)]
# (name, part, gate kwargs, test B verdict stub, scans or None for the real Fusion scans, expected open)
GATE_TABLE = [
    # stated categories never loosen
    ("thermostat stated intake_leak", "thermostat", {"stated": "intake_leak", "confirmed": ["x"]}, STUB_LEAK, None, False),
    ("EGR valve stated intake_leak", "EGR valve", {"stated": "intake_leak", "confirmed": ["x"]}, STUB_LEAK, None, False),
    ("thermostat stated intake_leak + other's proof", "thermostat",
     {"stated": "intake_leak", "confirmed": ["x"], **EVID}, STUB_LEAK, None, True),
    ("thermostat stated intake_leak, no leak", "thermostat",
     {"stated": "intake_leak", "confirmed": ["x"], **EVID}, STUB_NORMAL, None, False),
    ("converter stated other", "bank 2 catalytic converter",
     {"stated": "other", "confirmed": ["x"], **EVID}, STUB_NORMAL, TWO_DAYS, False),
    ("gasket stated other", "upper intake gasket", {"stated": "other", "confirmed": ["x"], **EVID}, STUB_LEAK, None, False),
    # catalyst counting
    ("two days", "bank 2 catalytic converter", {}, STUB_NORMAL, TWO_DAYS, True),
    ("same session key-on + hot", "bank 2 catalytic converter", {}, STUB_NORMAL,
     [scan("k", "2026-12-05T08:00", warmups=70), scan("h", "2026-12-05T09:10", warmups=70)], False),
    ("more warm-ups but the same value (a leftover)", "bank 2 catalytic converter", {}, STUB_NORMAL,
     [scan("k", "2026-12-05T08:00", warmups=70), scan("h", "2026-12-05T18:10", warmups=71)], False),
    ("two days, same value (a leftover)", "bank 2 catalytic converter", {}, STUB_NORMAL,
     [scan("s1", "2026-12-05T08:00", warmups=70), scan("s2", "2026-12-09T08:00", warmups=78)], False),
    ("same day, new value", "bank 2 catalytic converter", {}, STUB_NORMAL,
     [PRE, scan("k", "2026-12-05T08:00", b2_value=0.55), scan("h", "2026-12-05T18:10", b2_value=0.58)], True),
    ("no scan before test B: the first fail is only the baseline", "bank 2 catalytic converter", {}, STUB_NORMAL,
     [scan("k", "2026-12-05T08:00", b2_value=0.55), scan("h", "2026-12-05T18:10", b2_value=0.58)], False),
    ("no bank in the text", "passenger side catalytic converter", {}, STUB_NORMAL,
     [scan("s1", "2026-12-05T08:00", cat_b1="FAIL"), scan("s2", "2026-12-09T08:00", cat_b1="FAIL")], False),
    ("downstream converter, bank 1 failing", "downstream catalytic converter", {}, STUB_NORMAL,
     [scan("s1", "2026-12-05T08:00", cat_b1="FAIL"), scan("s2", "2026-12-09T08:00", cat_b1="FAIL")], False),
    ("front = bank 2 by the profile", "front exhaust manifold", {}, STUB_NORMAL, TWO_DAYS, True),
    ("rear = bank 1 by the profile, bank 1 passes", "rear catalytic converter", {}, STUB_NORMAL, TWO_DAYS, False),
    ("lean blocks the converter", "bank 2 catalytic converter", {}, STUB_LEAK, TWO_DAYS, False),
    # misfires: /misfire's verdict decides (round 3 repros: all had 0 counts and no stored/pending code)
    ("codes recently cleared (misfire: recently_cleared)", "bank 2 catalytic converter", {}, STUB_NORMAL,
     [scan("a", "2026-12-20T08:00", warmups=3, km=30), scan("b", "2026-12-21T08:00", warmups=5, km=50, b2_value=0.57)], False),
    ("permanent P0302 after a coil fix (misfire: clearing)", "bank 2 catalytic converter", {}, STUB_NORMAL,
     [scan("a", "2026-12-20T08:00", warmups=60, km=1450, permanent=["P0302"]),
      scan("b", "2026-12-22T08:00", warmups=64, km=1530, permanent=["P0302"], b2_value=0.57)], False),
    ("misfire monitor incomplete", "bank 2 catalytic converter", {}, STUB_NORMAL,
     [scan("a", "2026-12-20T08:00", monitor="incomplete"), scan("b", "2026-12-22T08:00", monitor="incomplete", b2_value=0.57)], False),
    ("misfire counts found by MID alone (no cylinder key)", "bank 2 catalytic converter", {}, STUB_NORMAL,
     [scan("a", "2026-12-20T08:00", tagged=False), scan("b", "2026-12-22T08:00", tagged=False, misfire=2.0, b2_value=0.57)], False),
    ("clean car, rows by MID alone", "bank 2 catalytic converter", {}, STUB_NORMAL,
     [PRE, scan("a", "2026-12-20T08:00", tagged=False), scan("b", "2026-12-22T08:00", tagged=False, b2_value=0.57)],
     True),
    # round 4 repro: only 0x21/0x22 rows, monitor complete, no codes, 0x22 FAIL on two days. /misfire says
    # no_data (ruled out, low confidence); a converter needs the counts to exist.
    ("no per-cylinder counts (misfire: no_data)", "bank 2 catalytic converter", {}, STUB_NORMAL,
     [scan("a", "2026-12-20T08:00", cyl_rows=False), scan("b", "2026-12-22T08:00", cyl_rows=False, b2_value=0.57)], False),
]


class Category(unittest.TestCase):
    def test_category_table(self):
        self.assertGreaterEqual(len(CATEGORY_TABLE), 50)
        for part, want in CATEGORY_TABLE:
            self.assertEqual(parts.category(part), want, part)

    def test_exhaust_manifold_follows_the_profile(self):
        # the Fusion profile: "front catalytic converters are built into the exhaust manifolds"
        self.assertEqual(parts.category("front exhaust manifold", FUSION), "catalyst")
        self.assertEqual(parts.category("exhaust manifold gasket", FUSION), "other")
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            (d / "profile.md").write_text("## Engine facts\n- Bank 1 = rear bank\n"
                                          "- The catalytic converters are in the underbody Y-pipe.\n"
                                          "- Bank 2 catalyst failing on Mode 06; exhaust manifold looks fine.\n")
            self.assertEqual(parts.category("front exhaust manifold", d), "other")
            self.assertEqual(parts.category("bank 2 catalytic converter", d), "catalyst")
            # a cracked plain manifold opens on other's rules, not on catalyst Mode 06 fails
            (d / "logs").mkdir()
            (d / "logs" / "tick.csv").write_text("t_s\n0\n")
            g = parts.gate(d, "front exhaust manifold", confirmed=["crack seen at runner 5"],
                           supported_by=["visual: cracked manifold"], evidence=["logs/tick.csv"], scans=[])
            self.assertEqual(g["category"], "other")
            self.assertTrue(g["open"], g["reasons"])

    def test_stated_category(self):
        cat, problem, _ = parts.pick_category("front exhaust manifold", "other", FUSION)
        self.assertEqual(cat, "catalyst")
        self.assertIsNotNone(problem)
        self.assertIsNotNone(parts.pick_category("upper intake gasket", "catalyst")[1])
        # stricter is allowed, but then other's checks run too
        self.assertEqual(parts.pick_category("downpipe assembly", "catalyst"), ("catalyst", None, True))
        self.assertIsNotNone(parts.pick_category("thermostat", "nonsense")[1])

    def test_log_start(self):
        self.assertEqual(parts.log_start(FUSION / "logs" / "2026-11-28_warm_idle_2500.csv"), "2026-11-28T11:46")
        self.assertEqual(parts.log_start(Path("2026-12-05_0930_warm_idle_2500.csv")), "2026-12-05T09:30")

    def test_bank(self):
        self.assertEqual(parts.bank_of("bank 2 manifold catalytic converter"), 2)
        self.assertEqual(parts.bank_of("B1 converter"), 1)
        self.assertIsNone(parts.bank_of("catalytic converter"))
        # the Fusion profile: bank 1 = rear (firewall side), bank 2 = front (radiator side)
        self.assertEqual(parts.bank_layout(FUSION)["front"], 2)
        self.assertEqual(parts.bank_of("front exhaust manifold", FUSION), 2)
        self.assertEqual(parts.bank_of("firewall side converter", FUSION), 1)
        self.assertIsNone(parts.bank_of("passenger side catalytic converter", FUSION))

    def test_both_banks_named(self):
        # issue #50: a part naming both banks covers both converters; bank_of has no single answer
        for t in ("bank 1 and bank 2 catalytic converters", "B1 and B2 converters", "both catalytic converters",
                  "catalytic converters, both banks", "bank 1/2 converter pair", "bank 1 & 2 converters",
                  "B1/B2 converters", "dual catalytic converters", "pair of catalytic converters"):
            self.assertEqual(parts.banks_of(t), {1, 2}, t)
            self.assertIsNone(parts.bank_of(t), t)
        self.assertEqual(parts.banks_of("front and rear catalytic converters", FUSION), {1, 2})
        self.assertEqual(parts.banks_of("bank 2 catalytic converter"), {2})
        self.assertEqual(parts.banks_of("catalytic converter"), set())


class GateTable(unittest.TestCase):
    def setUp(self):
        self._orig = parts.lean_check.analyse_trims

    def tearDown(self):
        parts.lean_check.analyse_trims = self._orig

    def test_gate_table(self):
        for name, part, kw, stub, scans, want in GATE_TABLE:
            parts.lean_check.analyse_trims = lambda p, s=stub: {"verdict": dict(s)}
            g = parts.gate(FUSION, part, scans=scans, **kw)
            self.assertEqual(g["open"], want, f"{name}: {g['reasons']}")

    def test_no_bank_message_and_mid_reported(self):
        parts.lean_check.analyse_trims = lambda p: {"verdict": dict(STUB_NORMAL)}
        g = parts.gate(FUSION, "downstream catalytic converter", scans=TWO_DAYS)
        self.assertTrue(any("say which bank" in r for r in g["reasons"]))
        g = parts.gate(FUSION, "bank 2 catalytic converter", scans=TWO_DAYS)
        self.assertTrue(any("MID 0x22" in e and "0.550" in e for e in g["evidence"]), g["evidence"])

    def test_gate_agrees_with_misfire(self):
        """For every catalyst row: when /misfire says not ruled out, the gate is blocked with its verdict."""
        import misfire
        for name, part, kw, stub, scans, want in GATE_TABLE:
            if scans is None or parts.category(part, FUSION) != "catalyst":
                continue
            parts.lean_check.analyse_trims = lambda p, s=stub: {"verdict": dict(s)}
            m = misfire.analyse(scans[-1])
            g = parts.gate(FUSION, part, scans=scans, **kw)
            if not m["misfires_ruled_out"]:
                self.assertFalse(g["open"], name)
                self.assertTrue(any(m["verdict"] in r for r in g["reasons"]), (name, g["reasons"]))

    def test_warn_clear_is_a_caution_not_a_block(self):
        parts.lean_check.analyse_trims = lambda p: {"verdict": dict(STUB_NORMAL)}
        # 300 mi / 30 warm-ups since the clear: clear_check "warn", misfire still "none"
        sc = [PRE, scan("a", "2026-12-20T08:00", warmups=28, km=450), scan("b", "2026-12-22T08:00", warmups=30, km=480, b2_value=0.57)]
        g = parts.gate(FUSION, "bank 2 catalytic converter", scans=sc)
        self.assertTrue(g["open"], g["reasons"])
        self.assertTrue(any("fairly recently" in c for c in g["cautions"]), g)

    def test_both_banks_need_both_to_fail(self):
        # issue #50: bank 1 fails twice, bank 2 passes -> a pair of converters stays blocked, naming bank 2
        parts.lean_check.analyse_trims = lambda p: {"verdict": dict(STUB_NORMAL)}
        b1 = [scan("s0", "2026-11-20T08:00", cat_b1="FAIL", cat_b2="PASS"),
              scan("s1", "2026-12-05T08:00", cat_b1="FAIL", cat_b2="PASS"),
              scan("s2", "2026-12-09T08:00", cat_b1="FAIL", cat_b2="PASS")]
        b1[1]["mode06"][0]["value"], b1[2]["mode06"][0]["value"] = 0.62, 0.65
        self.assertTrue(parts.gate(FUSION, "bank 1 catalytic converter", scans=b1)["open"])
        for t in ("bank 1 and bank 2 catalytic converters", "both catalytic converters"):
            g = parts.gate(FUSION, t, scans=b1)
            self.assertFalse(g["open"], t)
            self.assertTrue(any("MID 0x22" in r and "fails in 0" in r for r in g["reasons"]), (t, g["reasons"]))
        # both failing, each with new values -> open
        both = [dict(x, mode06=[dict(r) for r in x["mode06"]]) for x in b1]
        for x, v in zip(both, (0.50, 0.55, 0.57)):
            x["mode06"][1].update(status="FAIL", value=v)
        self.assertTrue(parts.gate(FUSION, "both catalytic converters", scans=both)["open"])

    def test_same_session_counted_once(self):
        same = [PRE, scan("k", "2026-12-05T08:00", warmups=70), scan("h", "2026-12-05T09:10", warmups=70)]
        self.assertEqual([f["file"] for f in parts.catalyst_fails(same, 0x22)], ["k"])


class GateFusion(unittest.TestCase):
    """The real Fusion data: vacuum leak at idle (test B), B2 catalyst failing, no misfires."""

    def test_gasket_needs_a_physical_check(self):
        g = parts.gate(FUSION, "upper intake manifold gasket")
        self.assertFalse(g["open"])
        self.assertTrue(any("physical" in r for r in g["reasons"]))

    def test_gasket_open_with_pattern_and_confirmed_hit(self):
        g = parts.gate(FUSION, "upper intake manifold gasket", confirmed=CONFIRMED)
        self.assertTrue(g["open"], g["reasons"])
        self.assertTrue(any("vacuum_leak" in e for e in g["evidence"]))

    def test_converter_blocked_while_lean(self):
        g = parts.gate(FUSION, "bank 2 manifold catalytic converter", confirmed=["anything"])
        self.assertFalse(g["open"])
        self.assertTrue(any("lean running not ruled out" in r for r in g["reasons"]))
        # no misfires on the real data; B2 fails, but only the 12-01 scan is after test B (11-28 11:46):
        # the 11-28 11:27 key-on scan came before it, so it doesn't count
        self.assertTrue(any("misfire verdict none" in e for e in g["evidence"]))
        self.assertTrue(any("fails in 1 separate run(s)" in r for r in g["reasons"]))

    def test_front_exhaust_manifold_gets_catalyst_rules(self):
        g = parts.gate(FUSION, "front exhaust manifold", confirmed=["x"], supported_by=["y"],
                       evidence=["logs/2026-12-01_test_drive.csv"])
        self.assertEqual(g["category"], "catalyst")
        self.assertFalse(g["open"])

    def test_intake_sensor_not_opened_by_vacuum_leak(self):
        g = parts.gate(FUSION, "intake camshaft position sensor", confirmed=CONFIRMED)
        self.assertEqual(g["category"], "other")
        self.assertFalse(g["open"])

    def test_stated_category_cant_loosen(self):
        g = parts.gate(FUSION, "bank 2 manifold catalytic converter", stated="other", confirmed=["x"],
                       supported_by=["y"], evidence=["logs/2026-12-01_test_drive.csv"])
        self.assertFalse(g["open"])
        self.assertTrue(any("doesn't match" in r for r in g["reasons"]))

    def test_other_part_needs_verdict_file_and_check(self):
        g = parts.gate(FUSION, "thermostat")
        self.assertFalse(g["open"])
        self.assertEqual(len(g["reasons"]), 3)
        g = parts.gate(FUSION, "thermostat", confirmed=["upper hose cold at 90 C"],
                       supported_by=["cooling_check: thermostat stuck_open, confirmed at cruise"],
                       evidence=["logs/2026-12-01_test_drive.csv"])
        self.assertTrue(g["open"], g["reasons"])
        g = parts.gate(FUSION, "thermostat", confirmed=["x"], supported_by=["y"], evidence=["logs/nope.csv"])
        self.assertFalse(g["open"])
        self.assertTrue(any("not found" in r for r in g["reasons"]))

    def test_evidence_must_be_inside_the_vehicle_dir(self):
        with tempfile.TemporaryDirectory() as t:
            outside = Path(t) / "hosts"
            outside.write_text("x")
            for e in (str(outside), "../2012-ford-fusion/../../README.md"):
                g = parts.gate(FUSION, "thermostat", confirmed=["x"], supported_by=["y"], evidence=[e])
                self.assertFalse(g["open"], e)
                self.assertTrue(any("vehicle dir" in r for r in g["reasons"]), (e, g["reasons"]))
        g = parts.gate(FUSION, "thermostat", confirmed=["x"], supported_by=["y"],
                       evidence=[str(FUSION / "logs" / "2026-12-01_test_drive.csv")])
        self.assertTrue(g["open"], g["reasons"])

    def test_directory_is_not_evidence(self):
        # issue #48: `--evidence .` (the vehicle dir itself) or a subdirectory is not a log, scan or report
        for e in (".", "logs", str(FUSION)):
            g = parts.gate(FUSION, "thermostat", confirmed=["x"], supported_by=["y"], evidence=[e])
            self.assertFalse(g["open"], e)
            self.assertFalse(any(x.startswith("file: ") for x in g["evidence"]), (e, g["evidence"]))


class GateCatalystRules(unittest.TestCase):
    """Synthetic scans, with lean_check stubbed to 'normal' (no lean running) so only the scan rules decide."""

    def setUp(self):
        self._orig = parts.lean_check.analyse_trims
        parts.lean_check.analyse_trims = lambda p: {"verdict": dict(STUB_NORMAL)}

    def tearDown(self):
        parts.lean_check.analyse_trims = self._orig

    def g(self, scans):
        # the Fusion's test B log started 2026-11-28 11:46: only scans at or after that count
        return parts.gate(FUSION, "bank 2 manifold catalytic converter", scans=scans)

    def test_open_after_two_fails(self):
        r = self.g([PRE, scan("s1", "2026-12-05T08:00"), scan("s2", "2026-12-09T08:00", b2_value=0.57)])
        self.assertTrue(r["open"], r["reasons"])

    def test_one_fail_is_not_enough(self):
        r = self.g([scan("s1", "2026-12-05T08:00")])
        self.assertFalse(r["open"])

    def test_fails_before_test_b_dont_count(self):
        r = self.g([scan("s0", "2026-11-01T08:00"), scan("s1", "2026-12-05T08:00")])
        self.assertFalse(r["open"])

    def test_misfires_block(self):
        r = self.g([scan("s1", "2026-12-05T08:00"), scan("s2", "2026-12-09T08:00", misfire=3.0, b2_value=0.57)])
        self.assertFalse(r["open"])
        r = self.g([scan("s1", "2026-12-05T08:00"), scan("s2", "2026-12-09T08:00", codes=["P0304"], b2_value=0.57)])
        self.assertFalse(r["open"])

    def test_same_day_scan_counts_only_after_test_b_time(self):
        self.assertFalse(self.g([scan("s0", "2026-11-28T11:27"), scan("s1", "2026-12-05T08:00", b2_value=0.57)])["open"])
        # s0 is after test B but has nothing earlier to compare: only the baseline (it may predate the fix)
        self.assertFalse(self.g([scan("s0", "2026-11-28T12:30"), scan("s1", "2026-12-05T08:00", b2_value=0.57)])["open"])
        self.assertTrue(self.g([scan("s0", "2026-11-28T12:30"), scan("s1", "2026-12-05T08:00", b2_value=0.57),
                                scan("s2", "2026-12-09T08:00", b2_value=0.59)])["open"])

    def test_no_scan_before_test_b_first_fail_is_baseline(self):
        """Round 2 repro: the first fail after test B can be Mode 06's result from before the fix."""
        sc = [scan("s1", "2026-12-05T08:00", b2_value=0.55), scan("s2", "2026-12-09T08:00", b2_value=0.57)]
        self.assertEqual([f["file"] for f in parts.catalyst_fails(sc, 0x22, "2026-11-28T11:46")], ["s2"])
        r = self.g(sc)
        self.assertFalse(r["open"])
        self.assertTrue(any("fails in 1 separate run(s)" in x for x in r["reasons"]), r["reasons"])

    def test_clear_after_test_b_makes_the_first_fail_count(self):
        since = "2026-11-28T11:46"
        # since-clear minutes are engine RUN time (PID 0x4E), not clock time: small minutes alone never prove a clear
        # after test B, with warm-ups rising or the minutes reading 0
        for mins in (60, 0, 0.0):
            s1 = scan("s1", "2026-12-05T08:00", b2_value=0.55)
            s1["since_clear"]["minutes"] = mins
            self.assertEqual(parts.catalyst_fails([s1], 0x22, since), [], mins)
        # a counter drop between two scans after test B: the clear resets Mode 06, so even the same value counts
        sc = [scan("a", "2026-12-05T08:00", warmups=70, km=2000, b2_value=0.55),
              scan("b", "2026-12-07T08:00", warmups=3, km=40, b2_value=0.55),
              scan("c", "2026-12-09T08:00", warmups=8, km=120, b2_value=0.57)]
        self.assertEqual([(f["file"], f["why"]) for f in parts.catalyst_fails(sc, 0x22, since)],
                         [("b", "cleared"), ("c", "new value")])
        # a counter drop from a scan before test B proves nothing about when the clear happened
        pre = [scan("a", "2026-11-20T08:00", warmups=70, km=2000, b2_value=0.55),
               scan("b", "2026-12-07T08:00", warmups=3, km=40, b2_value=0.55)]
        self.assertEqual(parts.catalyst_fails(pre, 0x22, since), [])

    def test_stale_fail_after_test_b_counts_zero(self):
        """The 11-28 key-on read 0.578 before test B; scans after it still showing 0.578 are that same result."""
        stale = [scan("s0", "2026-11-28T11:27", b2_value=0.578), scan("s1", "2026-12-05T08:00", b2_value=0.578),
                 scan("s2", "2026-12-09T08:00", b2_value=0.578, warmups=90)]
        self.assertEqual(parts.catalyst_fails(stale, 0x22, "2026-11-28T11:46"), [])
        self.assertFalse(self.g(stale)["open"])
        # a new value after test B is a run; the leftover before it still isn't
        fresh = stale[:2] + [scan("s2", "2026-12-09T08:00", b2_value=0.56)]
        self.assertEqual([f["file"] for f in parts.catalyst_fails(fresh, 0x22, "2026-11-28T11:46")], ["s2"])

    def test_run_minutes_never_make_a_stale_fail_count(self):
        """Round 3 repros (probe4): the 11-28 value repeated after test B with run-time minutes that look recent.
        Warm-ups keep rising (no clear), so all of it is the old result: zero runs, gate blocked."""
        since = "2026-11-28T11:46"
        cases = {
            "runtime": [("a", "2026-12-01T17:14", 62, 2000), ("b", "2026-12-02T09:00", 63, 2040),
                        ("c", "2026-12-03T09:00", 64, 2080)],
            "zero": [("a", "2026-12-01T17:14", 62, 0.0), ("b", "2026-12-02T09:00", 63, 0.0),
                     ("c", "2026-12-03T09:00", 64, 0.0)],
            "same session": [("a", "2026-12-01T17:00", 62, 5), ("b", "2026-12-01T17:30", 62, 8),
                             ("c", "2026-12-02T09:00", 63, 30)],
            "runtime, realistic": [("a", "2026-12-01T17:14", 62, 640), ("b", "2026-12-02T09:00", 63, 680),
                                   ("c", "2026-12-03T09:00", 64, 720)],
        }
        for name, rows in cases.items():
            sc = [scan("s0", "2026-11-28T11:27", b2_value=0.578, warmups=61)]
            for f, t, wu, mins in rows:
                x = scan(f, t, b2_value=0.578, warmups=wu)
                x["since_clear"]["minutes"] = mins
                sc.append(x)
            self.assertEqual(parts.catalyst_fails(sc, 0x22, since), [], name)
            self.assertFalse(self.g(sc)["open"], name)

    def test_key_on_and_hot_scan_same_value_is_one_run(self):
        same = [PRE, scan("k", "2026-12-05T08:00", warmups=70), scan("h", "2026-12-05T18:10", warmups=71)]
        self.assertEqual([f["file"] for f in parts.catalyst_fails(same, 0x22)], ["k"])
        self.assertFalse(self.g(same)["open"])

    def test_no_data_reason(self):
        r = self.g([scan("s1", "2026-12-05T08:00", cyl_rows=False), scan("s2", "2026-12-09T08:00", cyl_rows=False)])
        self.assertFalse(r["open"])
        self.assertTrue(any("no per-cylinder misfire counts" in x and "shop misfire check" in x
                            for x in r["reasons"]), r["reasons"])

    def test_any_tid_failing_counts(self):
        """Two TIDs for MID 0x22: the first passes, the second fails -> a FAIL for that scan."""
        def two_tids(file, taken):
            s = scan(file, taken, cat_b2="PASS")
            s["mode06"].insert(2, {"mid": 0x22, "tid": 0x81, "status": "FAIL", "value": 0.6 if file == "s1" else 0.62,
                                   "max": 0.449})
            return s
        scans = [PRE, two_tids("s1", "2026-12-05T08:00"), two_tids("s2", "2026-12-09T08:00")]
        self.assertEqual([f["value"] for f in parts.catalyst_fails(scans, 0x22)], [0.6, 0.62])
        self.assertTrue(self.g(scans)["open"], self.g(scans)["reasons"])
        # and both TIDs passing is not a fail
        ok = [scan("s1", "2026-12-05T08:00", cat_b2="PASS"), scan("s2", "2026-12-09T08:00", cat_b2="PASS")]
        self.assertEqual(parts.catalyst_fails(ok, 0x22), [])

    def test_bank_1_failing_doesnt_open_bank_2(self):
        r = self.g([scan("s1", "2026-12-05T08:00", cat_b2="PASS", cat_b1="FAIL"),
                    scan("s2", "2026-12-09T08:00", cat_b2="PASS", cat_b1="FAIL")])
        self.assertFalse(r["open"])


class RecordFormat(unittest.TestCase):
    def test_fixtures_are_valid(self):
        self.assertEqual(parts.validate(load(GASKET)), [])
        self.assertEqual(parts.validate(load(CONVERTER)), [])

    def test_every_entry_needs_a_source_and_date(self):
        lk = load(GASKET)
        del lk["oem"][0]["source_url"]
        lk["aftermarket"][0]["checked"] = "last week"
        errs = parts.validate(lk)
        self.assertTrue(any("oem[0]: source_url" in e for e in errs))
        self.assertTrue(any("aftermarket[0]: checked" in e for e in errs))

    def test_price_label_must_be_approximate(self):
        lk = load(GASKET)
        lk["oem"][0]["price_label"] = "exact"
        self.assertTrue(any("price_label" in e for e in parts.validate(lk)))

    def test_finalize_labels_every_price(self):
        g = parts.gate(FUSION, "upper intake manifold gasket", confirmed=CONFIRMED)
        rec = parts.finalize(load(GASKET), g, FUSION)
        for name in parts.ENTRY_LISTS:
            for e in rec[name]:
                if e.get("price_usd") is not None:
                    self.assertEqual(e["price_label"], "approximate")
        self.assertEqual(rec["status"], "offered")
        self.assertIn("3.0L V6", rec["vehicle"]["description"])

    def test_blocked_refused_unless_research(self):
        g = parts.gate(FUSION, "bank 2 manifold catalytic converter")
        with self.assertRaises(ValueError):
            parts.finalize(load(CONVERTER), g, FUSION)
        rec = parts.finalize(load(CONVERTER), g, FUSION, research=True)
        self.assertEqual(rec["status"], "research_only")
        self.assertFalse(rec["gate"]["open"])


class Privacy(unittest.TestCase):
    def test_location_keys_refused(self):
        for key in ("zip", "city", "address", "location"):
            lk = load(GASKET)
            lk["availability"][0][key] = "somewhere"
            self.assertTrue(any("location" in e for e in parts.validate(lk)), key)
        lk = load(GASKET)
        lk["search"] = {"zip_code": "x"}
        self.assertTrue(parts.validate(lk))

    def test_zip_in_seller_refused_but_part_numbers_fine(self):
        lk = load(GASKET)
        lk["availability"][0]["seller"] = "AutoZone 80202"
        self.assertTrue(any("ZIP" in e for e in parts.validate(lk)))
        # Fel-Pro MS 97194 has five digits: part numbers must not trip the ZIP check
        lk = load(GASKET)
        lk["availability"][0]["note"] = "Fel-Pro MS 97194 on shelf"
        self.assertEqual(parts.validate(lk), [])

    @staticmethod
    def put(field, text):
        lk = load(GASKET)
        if field == "fitment":
            lk["fitment_notes"] = [text]
        elif field == "dealer":
            lk["dealer_only_note"] = text
        else:
            lst, key = {"seller": ("availability", "seller"), "avnote": ("availability", "note"),
                        "oemnote": ("oem", "note")}[field]
            lk[lst][0][key] = text
        return parts.validate(lk)

    # issue #49 + review: the owner's location in any string, not just availability[].seller
    LEAKS = [("seller", "AutoZone Springfield, 123 Main St"), ("seller", "AutoZone #4521"), ("seller", "AutoZone 80202"),
             ("oemnote", "in stock at the Elm St store, 62704"), ("avnote", "pick up at 4501 W. Oak Avenue"),
             ("avnote", "store on Route 66 has it"), ("avnote", "Springfield, IL store"),
             ("fitment", "nearest store 62704"), ("fitment", "call 62704-1234 store"), ("dealer", "dealer near 62704 has it"),
             ("avnote", "at 1200 W 5th St"), ("avnote", "the store on 5th Ave"), ("avnote", "AutoZone 1200 main st"),
             ("avnote", "Springfield IL store"), ("avnote", "Advance Auto, Springfield MO"),
             ("avnote", "on I-55 frontage road"), ("avnote", "AutoZone US-41 store"), ("avnote", "near Springfield"),
             ("avnote", "AutoZone store #4521, 1200 Main St"), ("avnote", "O'Reilly in Springfield, IL 62704"),
             ("avnote", "AutoZone at 1200 Main"), ("avnote", "Napa at 55 Broadway"), ("avnote", "St. Louis, MO store has 2"),
             ("avnote", "stock at the Oak Park, IL location"), ("avnote", "Lake Oswego, OR store"),
             ("avnote", "3 in stock at store 62704"), ("avnote", "Springfield store (62704)"), ("avnote", "ZIP 62704"),
             ("avnote", "store on Main Street"), ("avnote", "store on Elm St."),
             # round 2: seller is a chain or site name only; named stores, full state names, phones
             ("seller", "AutoZone Springfield"), ("seller", "Advance Auto Parts, Springfield"),
             ("seller", "AutoZone (Springfield)"), ("seller", "NAPA Auto Parts Chatham"),
             ("seller", "O'Reilly Auto Parts - Springfield (Main St)"),
             ("avnote", "pickup today at the Glenwood store"), ("avnote", "Store 1234, 500 Elm Street"),
             ("avnote", "call (217) 555-0123 to reserve"), ("avnote", "217-555-0123"), ("avnote", "in stock, zip 62704"),
             ("avnote", "in stock at springfield, il"), ("avnote", "in stock at the Springfield store"),
             ("avnote", "2 in stock at AutoZone on Wabash Ave"), ("avnote", "available at Chatham location"),
             ("avnote", "in stock 3.2 mi away"), ("avnote", "Pickup at O'Reilly in Springfield, Illinois"),
             ("avnote", "in stock at Springfield, Illinois"), ("avnote", "stock checked for 62704"),
             ("avnote", "Springfield IL 62704"), ("avnote", "closest: AutoZone, 2 miles"),
             ("avnote", "in stock: Glenwood Ave store"), ("avnote", "ready for pickup at store 4521"),
             ("avnote", "AutoZone store #4521")]
    SELLERS_FINE = ["AutoZone", "RockAuto", "O'Reilly Auto Parts", "Advance Auto Parts", "eBay", "Steeda (online)",
                    "Ford Parts (parts.ford.com)", "fordpartsdeal.com (Ford dealer, online)",
                    "Koskowski Auto Parts (online)"]
    # wrong-fit traps, part/SKU/casting numbers and units are what fitment_notes are for: never refused
    FINE = ["Fel-Pro MS 96012 is for the 3.5L, not this engine", "Upper gasket MS 92101 also listed but wrong year",
            "trap: Fel-Pro 35805 fits the 2.5L only", "Felpro 17345 lower set sold separately", "use Loctite 24200",
            "SKU 12345", "casting number 12345", "coolant capacity 10500 ml", "RockAuto part 12345",
            "Motorcraft, OR equivalent", "Felpro, OK for V6", "4 Wheel Dr only", "Fel-Pro MS 97194 replaces the old set",
            "recheck after 100000 miles", "2 Dr sedan only; 3 way valve stays", "Fusion SE, 4 door",
            "Dorman 615-187 superseded by 615-188", "torque to 10 Nm in 3 passes", "replace at 60,000 miles",
            "check Ford Way intake routing", "1 Way Valve stays", "Fits Fusion, Milan, MKZ", "Ford TSB 12345",
            "I-4 engines use a different gasket", "Bank 1 = Front, Bank 2 = Rear", "$12345 at dealer",
            # round 2: model years aren't house numbers, emissions states aren't places, 7-digit part numbers
            "Fits 2012 All Wheel Drive models", "Fits 2010-2012 Front Wheel Drive only",
            "Fits 2012 models. Place order before 3pm", "Order by 2 PM CT for same day; 2012 Fusion. Drive belt sold separately",
            "Fits 2012 Fusion SE. Pair with gasket kit", "Includes 12 Point Socket Head Bolts",
            "Fits 3.0L V6, 2010 Fusion Sport Rd test", "Engine built at Lima Engine Plant",
            "For CA, NY, MA emissions (PZEV) models", "California emissions (CA) models use a different converter",
            "Interchange Part Number 12345; Item 54321", "Victor Reinz 15-10777-01 alt; Beck Arnley 039-6538",
            "Mfr part 26258 (Fel-Pro). Weight 0.45 lbs", "Fits 2010 2011 2012 Ford Fusion SE SEL Sport 3.0L",
            "Front Wheel Drive and All Wheel Drive (AWD)", "Replaces OE 7T4Z-9E936-A; Interchange 12345-67890",
            "Fits models built after 10/2010; 2 required; 4.2 oz", "Store pickup available",
            "Limited stock at nearby stores", "Ships in 2-3 business days from warehouse",
            "Ford Parts Center: ships from Michigan warehouse", "Fits Ford Fusion SE, Mercury Milan Premier, Lincoln MKZ"]

    def test_location_in_any_string_refused(self):
        for field, text in self.LEAKS:
            self.assertTrue(self.put(field, text), (field, text))

    def test_seller_chain_or_site_names_fine(self):
        for name in self.SELLERS_FINE:
            self.assertEqual(self.put("seller", name), [], name)

    def test_part_numbers_and_units_are_not_location(self):
        for text in self.FINE:
            self.assertEqual(self.put("fitment", text), [], text)
            self.assertEqual(self.put("avnote", text), [], text)

    def test_full_vin_refused(self):
        lk = load(GASKET)
        lk["vehicle"] = {"vin": "1FAHP3F20CL123456"}
        self.assertTrue(any("VIN" in e for e in parts.validate(lk)))

    def test_full_vin_refused_under_any_key(self):
        lk = load(GASKET)
        lk["fitment_notes"] = ["VIN 3FAHP0JG1CR123456 checked"]
        self.assertTrue(any("VIN" in e for e in parts.validate(lk)), parts.validate(lk))
        lk = load(GASKET)
        lk["availability"][0]["note"] = "fits 3fahp0jg1cr123456"
        self.assertTrue(any("VIN" in e for e in parts.validate(lk)))

    def test_saved_files_have_no_location(self):
        for p in (GASKET, CONVERTER, FUSION / "parts.json"):
            text = p.read_text(encoding="utf-8").lower()
            for word in ('"zip', '"city', '"address', '"location'):
                self.assertNotIn(word, text, p)


class Cli(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.d = self.tmp / "car"
        shutil.copytree(FUSION, self.d, ignore=shutil.ignore_patterns("*.html", "*photos*", "parts.json"))

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def run_cli(self, *args):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = parts.main(list(args))
        return rc, buf.getvalue()

    def test_add_show_roundtrip(self):
        rc, out = self.run_cli("add", str(self.d), str(CONVERTER))
        self.assertEqual(rc, 2)
        self.assertIn("NOT SAVED", out)
        self.assertFalse((self.d / "parts.json").exists())
        rc, _ = self.run_cli("add", str(self.d), str(CONVERTER), "--research")
        self.assertEqual(rc, 0)
        rc, _ = self.run_cli("add", str(self.d), str(GASKET), "--confirmed", CONFIRMED[0])
        self.assertEqual(rc, 0)
        rc, out = self.run_cli("show", str(self.d))
        self.assertIn("9L8Z-9H486-B", out)
        self.assertIn("AE5Z-5G232-B", out)
        self.assertIn("RESEARCH ONLY", out)
        self.assertIn("(approximate)", out)
        self.assertIn("source: https://", out)
        data = load(self.d / "parts.json")
        self.assertEqual([x["status"] for x in data["lookups"]], ["research_only", "offered"])
        # re-adding the same part on the same day replaces it, no duplicates
        self.run_cli("add", str(self.d), str(GASKET), "--confirmed", CONFIRMED[0])
        self.assertEqual(len(load(self.d / "parts.json")["lookups"]), 2)

    def test_blocked_converter_never_saved_as_offered(self):
        ok = ["--supported-by", "wiper check", "--evidence", "logs/2026-12-01_test_drive.csv", "--confirmed", "x"]
        attacks = [["--part", "wiper blade"] + ok, ["--category", "other"] + ok, ["--category", "intake_leak"] + ok,
                   ["--part", "upper intake manifold gasket", "--confirmed", "x"]]
        for extra in attacks:
            rc, out = self.run_cli("add", str(self.d), str(CONVERTER), *extra)
            self.assertNotEqual(rc, 0, extra)
            self.assertFalse((self.d / "parts.json").exists(), extra)
        lk = load(CONVERTER)
        lk["category"] = "other"
        sneaky = self.tmp / "sneaky.json"
        sneaky.write_text(json.dumps(lk))
        self.assertNotEqual(self.run_cli("add", str(self.d), str(sneaky), *ok)[0], 0)
        self.assertFalse((self.d / "parts.json").exists())
        self.run_cli("add", str(self.d), str(CONVERTER), "--research", *ok)
        self.assertEqual([x["status"] for x in load(self.d / "parts.json")["lookups"]], ["research_only"])

    def test_invalid_lookup_not_saved(self):
        bad = self.tmp / "bad.json"
        lk = load(GASKET)
        lk["oem"][0]["source_url"] = ""
        bad.write_text(json.dumps(lk))
        rc, out = self.run_cli("add", str(self.d), str(bad), "--confirmed", "x")
        self.assertEqual(rc, 1)
        self.assertFalse((self.d / "parts.json").exists())

    def run_in(self, cwd, *args):
        old = os.getcwd()
        os.chdir(cwd)
        try:
            return self.run_cli(*args)
        finally:
            os.chdir(old)

    def test_add_needs_a_vehicle_dir(self):
        # one argument outside a vehicle dir (e.g. ./diag run parts add x.json from the repo root): refused
        with self.assertRaises(SystemExit):
            self.run_in(self.tmp, "add", str(GASKET), "--research")
        self.assertFalse((self.tmp / "parts.json").exists())
        # a dir that isn't a vehicle (no profile.md): refused
        with self.assertRaises(SystemExit):
            self.run_cli("add", str(self.tmp), str(GASKET), "--research")
        self.assertFalse((self.tmp / "parts.json").exists())
        # one argument inside the vehicle dir (./diag <vehicle> parts add x.json): fine
        rc, _ = self.run_in(self.d, "add", str(GASKET), "--confirmed", CONFIRMED[0])
        self.assertEqual(rc, 0)
        self.assertTrue((self.d / "parts.json").exists())

    def test_check_add_reject_extra_args(self):
        for cmd in ("check", "add"):
            with self.assertRaises(SystemExit, msg=cmd):
                self.run_cli(cmd, str(self.d), str(GASKET), str(CONVERTER))

    def test_gate_exit_codes(self):
        self.assertEqual(self.run_cli("gate", str(self.d), "--part", "bank 2 catalytic converter")[0], 2)
        self.assertEqual(self.run_cli("gate", str(self.d), "--part", "upper intake gasket",
                                      "--confirmed", "x")[0], 0)


if __name__ == "__main__":
    unittest.main()
