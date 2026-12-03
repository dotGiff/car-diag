"""Inspection photo walkthrough (tools/inspection.py): ordered checklist per model, typed results into
scorecard.json, not-checked never reads as a pass, photos stored without EXIF/GPS.

Sample photos in tests/fixtures/inspection/ are synthetic (flat-color drawings made from a BMP with sips,
metadata stripped): towel (oil on a paper towel), tread, coolant (overflow tank) and dark (too dark to read).

Run: python -m unittest discover -s tests
"""
import contextlib
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import inspection  # noqa: E402
import photo  # noqa: E402
import scorecard  # noqa: E402

FUSION = ROOT / "examples" / "2012-ford-fusion"
PHOTOS = ROOT / "tests" / "fixtures" / "inspection"


def run(argv):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        inspection.main(argv)
    return buf.getvalue()


def gps_jpeg(src, orientation=6):
    """A copy of a fixture with a planted EXIF block (GPS IFD + a location string), a comment, XMP and
    trailing bytes after the end marker, the way phone photos carry them."""
    data = (PHOTOS / src).read_bytes()
    # little-endian TIFF: IFD0 with Orientation and a GPS IFD pointer; GPS IFD with GPSLatitudeRef 'N'
    t = bytearray(b"II*\0" + (8).to_bytes(4, "little"))
    t += (2).to_bytes(2, "little")
    t += (0x0112).to_bytes(2, "little") + (3).to_bytes(2, "little") + (1).to_bytes(4, "little") + orientation.to_bytes(2, "little") + b"\0\0"
    t += (0x8825).to_bytes(2, "little") + (4).to_bytes(2, "little") + (1).to_bytes(4, "little") + (38).to_bytes(4, "little")
    t += (0).to_bytes(4, "little")
    t += (1).to_bytes(2, "little") + (1).to_bytes(2, "little") + (2).to_bytes(2, "little") + (2).to_bytes(4, "little") + b"N\0\0\0"
    t += (0).to_bytes(4, "little") + b"GPSSECRET 37.7749N 122.4194W"
    exif = b"Exif\0\0" + bytes(t)
    app1 = b"\xff\xe1" + (len(exif) + 2).to_bytes(2, "big") + exif
    xmp = b"http://ns.adobe.com/xap/1.0/\0<x:xmpmeta>GPSSECRET</x:xmpmeta>"
    app1x = b"\xff\xe1" + (len(xmp) + 2).to_bytes(2, "big") + xmp
    com = b"\xff\xfe" + (len(b"GPSSECRET owner") + 2).to_bytes(2, "big") + b"GPSSECRET owner"
    return data[:2] + app1 + app1x + com + data[2:] + b"GPSSECRET trailing"


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.d = self.tmp / "car"
        self.d.mkdir()
        shutil.copy(FUSION / "scorecard.json", self.d / "scorecard.json")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def sc(self):
        return json.loads((self.d / "scorecard.json").read_text(encoding="utf-8"))

    def step(self, sid):
        return next(s for s in self.sc()["inspection"]["steps"] if s["id"] == sid)

    def check(self, cid):
        return scorecard.check_map(self.sc())[cid]


class TestChecklist(Base):
    def test_ordered_by_zone_with_fusion_weak_spots(self):
        run(["plan", str(self.d)])
        steps = self.sc()["inspection"]["steps"]
        zones = [s["zone"] for s in steps]
        self.assertEqual(zones, sorted(zones, key=inspection.ZONES.index), "steps grouped engine bay → inside")
        ids = [s["id"] for s in steps]
        self.assertIn("issue_6f35_transmission", ids, "the 6F35 left halfshaft seal is a step")
        seal = self.step("issue_6f35_transmission")
        self.assertEqual((seal["zone"], seal["check"], seal["source"]), ("underneath", "leaks", "model_issue"))
        self.assertIn("halfshaft", seal["ask"])
        # weak spot first in its zone
        under = [s["id"] for s in steps if s["zone"] == "underneath"]
        self.assertEqual(under[0], "issue_6f35_transmission")
        # non-visual issues (vacuum leak, evap, converters, throttle) get no photo step
        for area in ("upper_intake_and_pcv", "evap_purge_valve_and_capless_filler", "electronic_throttle_body"):
            self.assertNotIn("issue_" + area, ids)
        self.assertTrue(all(s["status"] == "not_checked" and s["recorded_at"] is None for s in steps))

    def test_only_explicit_inspect_makes_a_step(self):
        sc = self.sc()
        sc["vehicle"]["drivetrain"] = "AWD"
        # rust words but no inspect block: no keyword guessing, so no step, and plan says so
        sc["model_issues"] = [{"area": "Rear subframe", "problem": "Rust-through at the rear subframe mounts", "signs": "Flaking metal"},
                              {"area": "Rocker seams", "problem": "Rust", "signs": "Bubbles",
                               "inspect": {"check": "rust", "zone": "underneath", "ask": "Photo: rocker seams", "look_for": "..."}},
                              {"area": "TPMS", "problem": "Sensor leaks air", "signs": "TPMS light", "inspect": False}]
        (self.d / "scorecard.json").write_text(json.dumps(sc), encoding="utf-8")
        out = run(["plan", str(self.d)])
        ids = [s["id"] for s in self.sc()["inspection"]["steps"]]
        self.assertIn("rear_diff", ids)
        self.assertNotIn("issue_rear_subframe", ids)
        self.assertNotIn("issue_tpms", ids)
        self.assertEqual(self.step("issue_rocker_seams")["check"], "rust")
        self.assertIn("Not planned", out)
        self.assertIn("Rear subframe", out)
        self.assertNotIn("TPMS", out.split("Not planned")[1])

    def test_no_weak_spot_step_without_inspect(self):
        run(["plan", str(self.d)])
        issues = {m["area"]: m for m in self.sc()["model_issues"]}
        weak = [s for s in self.sc()["inspection"]["steps"] if s["source"] == "model_issue"]
        self.assertEqual(sorted(s["issue"] for s in weak), ["6F35 transmission", "Water pump"])
        for s in weak:
            self.assertIsInstance(issues[s["issue"]].get("inspect"), dict)

    def test_replan_keeps_answers(self):
        run(["plan", str(self.d)])
        run(["record", str(self.d), "oil_dipstick", "--result", "pass", "--reason", "brown oil", "--photo", str(PHOTOS / "towel.jpg")])
        run(["plan", str(self.d)])
        self.assertEqual(self.step("oil_dipstick")["status"], "pass")


class TestRecord(Base):
    def setUp(self):
        super().setUp()
        run(["plan", str(self.d)])

    def test_each_sample_photo_records_a_result(self):
        cases = [("oil_dipstick", "towel.jpg", "pass", "Brown oil on the towel, not milky"),
                 ("tire_front", "tread.jpg", "concern", "Inner edge worn"),
                 ("coolant_tank", "coolant.jpg", "pass", "Orange coolant between the marks"),
                 ("issue_6f35_transmission", "dark.jpg", "not-checked", "Too dark to see the seal")]
        for sid, img, result, reason in cases:
            out = run(["record", str(self.d), sid, "--result", result, "--reason", reason, "--photo", str(PHOTOS / img)])
            self.assertIn(reason, out)
            s = self.step(sid)
            self.assertEqual(s["status"], result.replace("-", "_"))
            self.assertEqual(s["reason"], reason)
            self.assertEqual(s["evidence"], "photo")
            self.assertTrue(s["recorded_at"])
            self.assertTrue((self.d / s["photos"][0]).is_file(), "photo copied into the vehicle dir")
        self.assertEqual(self.check("coolant_condition")["status"], "pass")
        self.assertEqual(self.check("tires")["status"], "warn")
        self.assertEqual(self.check("oil_condition")["status"], "pending", "oil cap step not answered yet")
        self.assertEqual(self.check("leaks")["status"], "pending", "a too-dark photo is not a pass")
        self.assertIn("Too dark", self.check("leaks")["detail"])

    def test_fail_beats_unanswered_and_sets_model_issue(self):
        run(["record", str(self.d), "issue_6f35_transmission", "--result", "fail", "--reason", "Red drips under the left axle seal",
             "--photo", str(PHOTOS / "tread.jpg")])
        self.assertEqual(self.check("leaks")["status"], "fail")
        m = next(m for m in self.sc()["model_issues"] if m["area"] == "6F35 transmission")
        self.assertEqual((m["this_car"], m["this_car_note"]), ("yes", "Red drips under the left axle seal"))

    def trans(self):
        return next(m for m in self.sc()["model_issues"] if m["area"] == "6F35 transmission")

    def test_superseding_pass_resets_a_yes_the_walkthrough_set(self):
        run(["record", str(self.d), "issue_6f35_transmission", "--result", "concern", "--reason", "seep at seal",
             "--photo", str(PHOTOS / "dark.jpg")])
        self.assertEqual((self.trans()["this_car"], self.trans()["this_car_by"]), ("yes", "walkthrough"))
        run(["record", str(self.d), "issue_6f35_transmission", "--result", "pass", "--reason", "dry seal, clearer retake",
             "--photo", str(PHOTOS / "tread.jpg"), "--supersede", "clearer retake"])
        m = self.trans()
        self.assertEqual((m["this_car"], m["this_car_note"]), ("no_sign", "dry seal, clearer retake"))
        self.assertNotIn("this_car_by", m)

    def test_superseding_pass_never_clears_a_seller_yes(self):
        import previsit
        sc = self.sc()
        iid = next(k for k, m in previsit.issue_map(sc).items() if m["area"] == "6F35 transmission")
        run(["record", str(self.d), "issue_6f35_transmission", "--result", "concern", "--reason", "seep at seal",
             "--photo", str(PHOTOS / "dark.jpg")])
        with contextlib.redirect_stdout(io.StringIO()):
            previsit.main(["answer", str(self.d), "--from", "seller", "--quote", "it drips a bit", "--issue", iid, "yes"])
        run(["record", str(self.d), "issue_6f35_transmission", "--result", "pass", "--reason", "dry seal",
             "--photo", str(PHOTOS / "tread.jpg"), "--supersede", "clearer retake"])
        self.assertEqual(self.trans()["this_car"], "yes")

    def test_pass_never_clears_a_yes_set_by_hand(self):
        sc = self.sc()
        m = next(m for m in sc["model_issues"] if m["area"] == "6F35 transmission")
        m["this_car"], m["this_car_note"] = "yes", "Owner saw red drips"
        scorecard.save(self.d, sc)
        run(["record", str(self.d), "issue_6f35_transmission", "--result", "concern", "--reason", "seep at seal",
             "--photo", str(PHOTOS / "dark.jpg")])
        self.assertNotIn("this_car_by", self.trans())
        run(["record", str(self.d), "issue_6f35_transmission", "--result", "pass", "--reason", "dry seal",
             "--photo", str(PHOTOS / "tread.jpg"), "--supersede", "clearer retake"])
        self.assertEqual(self.trans()["this_car"], "yes")

    def test_reason_over_200_chars_refused(self):
        with self.assertRaises(SystemExit) as cm:
            run(["record", str(self.d), "oil_cap", "--result", "concern", "--reason", "x" * 250, "--photo", str(PHOTOS / "towel.jpg")])
        self.assertIn("over 200 characters", str(cm.exception))
        self.assertIsNone(self.step("oil_cap")["recorded_at"])
        run(["record", str(self.d), "oil_cap", "--result", "concern", "--reason", "y" * 200, "--photo", str(PHOTOS / "towel.jpg")])
        self.assertEqual(self.step("oil_cap")["reason"], "y" * 200)

    def test_all_steps_pass_makes_check_pass(self):
        for sid in ("rust_rockers", "rust_subframe"):
            run(["record", str(self.d), sid, "--result", "pass", "--reason", "surface rust only", "--photo", str(PHOTOS / "tread.jpg")])
        self.assertEqual(self.check("rust")["status"], "pass")

    def test_pass_needs_photo_or_by_eye(self):
        with self.assertRaises(SystemExit):
            run(["record", str(self.d), "tire_date", "--result", "pass", "--reason", "looks fine"])
        self.assertIsNone(self.step("tire_date")["recorded_at"])
        run(["record", str(self.d), "tire_date", "--result", "pass", "--reason", "DOT 2223", "--by-eye"])
        self.assertEqual(self.step("tire_date")["evidence"], "owner")

    def test_rejects_non_jpeg(self):
        png = self.tmp / "x.png"
        png.write_bytes(b"\x89PNG\r\n\x1a\nxxxx")
        with self.assertRaises(SystemExit):
            run(["record", str(self.d), "oil_cap", "--result", "pass", "--reason", "clean", "--photo", str(png)])

    def test_warn_from_elsewhere_kept(self):
        scorecard_cli(["set", str(self.d), "brakes", "warn", "--detail", "Driver felt a pulse"])
        run(["record", str(self.d), "brake_rotor", "--result", "pass", "--reason", "smooth rotor", "--photo", str(PHOTOS / "tread.jpg")])
        self.assertEqual(self.check("brakes")["status"], "warn")
        self.assertTrue(self.check("brakes")["detail"].startswith("Driver felt a pulse · Walkthrough: "))

    def test_assumed_pass_is_no_verdict(self):
        # the Fusion example's visual checks are "Not inspected; assume it passes": an unanswered step leaves pending
        self.assertTrue(scorecard.is_assumed(self.check("oil_condition")) or self.check("oil_condition")["status"] == "pending")
        run(["record", str(self.d), "oil_dipstick", "--result", "pass", "--reason", "brown", "--photo", str(PHOTOS / "towel.jpg")])
        ch = self.check("oil_condition")
        self.assertEqual(ch["status"], "pending")
        self.assertNotIn("Not inspected", ch["detail"])


LEAK_STEPS = ("issue_water_pump", "engine_top", "issue_6f35_transmission", "ground_spot", "under_engine")


def scorecard_cli(argv):
    saved = sys.argv
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            sys.argv = ["scorecard.py"] + argv
            scorecard.main()
    finally:
        sys.argv = saved


class TestOnlyWorse(Base):
    """Rule A: the walkthrough only makes a check worse, or moves it from pending to pass."""

    def setUp(self):
        super().setUp()
        run(["plan", str(self.d)])

    def rec(self, sid, result, reason="ok", img="tread.jpg", *extra):
        args = ["record", str(self.d), sid, "--result", result, "--reason", reason]
        if img:
            args += ["--photo", str(PHOTOS / img)]
        return run(args + list(extra))

    def test_all_leak_steps_pass(self):
        for sid in LEAK_STEPS:
            self.rec(sid, "pass", "dry")
        self.assertEqual(self.check("leaks")["status"], "pass")

    def test_live_warn_set_after_plan_is_kept(self):
        scorecard_cli(["set", str(self.d), "leaks", "warn", "--detail", "Seller admits a slow oil leak"])
        for sid in LEAK_STEPS:
            self.rec(sid, "pass", "dry")
        ch = self.check("leaks")
        self.assertEqual(ch["status"], "warn")
        self.assertIn("Seller admits a slow oil leak", ch["detail"])

    def test_live_fail_set_mid_walkthrough_is_kept(self):
        self.rec("engine_top", "pass", "dry")
        scorecard_cli(["set", str(self.d), "leaks", "fail", "--detail", "Puddle seen on arrival"])
        for sid in LEAK_STEPS:
            self.rec(sid, "pass", "dry")
        self.assertEqual(self.check("leaks")["status"], "fail")
        self.assertIn("Puddle seen on arrival", self.check("leaks")["detail"])

    def test_rerecord_pass_after_fail_does_not_lift(self):
        self.rec("oil_dipstick", "fail", "Milky tan oil on the towel", "towel.jpg")
        with self.assertRaises(SystemExit):
            self.rec("oil_dipstick", "pass", "looks fine now", "towel.jpg")
        self.assertEqual(self.step("oil_dipstick")["status"], "fail")
        self.assertEqual(self.check("oil_condition")["status"], "fail")

    def test_supersede_needs_photo_when_old_had_one(self):
        self.rec("oil_dipstick", "fail", "Milky tan oil", "towel.jpg")
        with self.assertRaises(SystemExit):
            self.rec("oil_dipstick", "pass", "buyer says brown", None, "--by-eye", "--supersede", "buyer looked again")
        self.assertEqual(self.step("oil_dipstick")["status"], "fail")

    def test_supersede_with_photo(self):
        self.rec("tire_front", "concern", "Inner edge worn?", "dark.jpg")
        self.rec("tire_front", "pass", "Even wear, about 6/32 in", "tread.jpg", "--supersede", "first photo too dark to judge")
        s = self.step("tire_front")
        self.assertEqual(s["status"], "pass")
        self.assertEqual([e["result"] for e in s["history"]], ["concern", "pass"])
        self.assertEqual(len(s["history"][0]["photos"]), 1)
        self.assertEqual(len(s["history"][1]["photos"]), 1)
        self.assertNotEqual(s["history"][0]["photos"], s["history"][1]["photos"])
        detail = self.check("tires")["detail"]
        self.assertIn("Superseded ! Front tire tread: Inner edge worn?", detail)
        self.assertIn("first photo too dark", detail)

    def test_worse_answer_needs_no_supersede(self):
        self.rec("under_engine", "pass", "dry")
        self.rec("under_engine", "concern", "Damp at the pan on the retake")
        self.assertEqual(self.step("under_engine")["status"], "concern")

    def test_partial_steps_never_pass(self):
        self.rec("brake_rotor", "pass", "smooth rotor")
        self.rec("dash_lights", "pass", "no lights")
        self.assertEqual(self.check("brakes")["status"], "pending")
        self.assertEqual(self.check("electrics_ac")["status"], "pending")
        self.assertIn("only part", self.check("brakes")["detail"])
        # the manual half (pedal feel from the drive) passes it by hand; a later photo pass doesn't undo that
        scorecard_cli(["set", str(self.d), "brakes", "pass", "--detail", "Pedal firm, no pulse"])
        self.rec("brake_rotor", "pass", "smooth rotor, retake")
        self.assertEqual(self.check("brakes")["status"], "pass")
        self.rec("brake_rotor", "fail", "Deep scoring")
        self.assertEqual(self.check("brakes")["status"], "fail")

    def test_non_visual_check_is_not_planned(self):
        sc = self.sc()
        sc["model_issues"].append({"area": "Strut mounts", "problem": "Cracked rubber", "signs": "Clunk",
                                   "inspect": {"check": "steering_suspension", "zone": "outside", "ask": "Photo", "look_for": "x"}})
        (self.d / "scorecard.json").write_text(json.dumps(sc), encoding="utf-8")
        out = run(["plan", str(self.d)])
        self.assertNotIn("issue_strut_mounts", [s["id"] for s in self.sc()["inspection"]["steps"]])
        self.assertIn("Not planned / invalid: Strut mounts (check 'steering_suspension' isn't a photo check", out)


class TestNotCheckedShows(Base):
    def setUp(self):
        super().setUp()
        run(["plan", str(self.d)])
        run(["record", str(self.d), "oil_dipstick", "--result", "pass", "--reason", "brown oil", "--photo", str(PHOTOS / "towel.jpg")])

    def test_sheet_and_status_list_unanswered(self):
        sc = self.sc()
        text = scorecard.sheet_text(scorecard.sheet_data(sc))
        self.assertIn("Not checked in the walkthrough (16 of 17)", text)
        html = scorecard.sheet_html(scorecard.sheet_data(sc), "t")
        self.assertIn("Not checked in the walkthrough", html)
        out = run(["status", str(self.d)])
        self.assertIn("1/17 photo steps checked", out)
        self.assertIn("? Tire date code (not answered)", out)

    def test_report_has_walkthrough_panel(self):
        out = self.tmp / "r.html"
        with contextlib.redirect_stdout(io.StringIO()):
            scorecard.cmd_render(type("A", (), {"dir": str(self.d), "out": str(out)})())
        html = out.read_text(encoding="utf-8")
        self.assertIn('id="inspPanel"', html)
        self.assertIn('"Not checked"', html)
        self.assertIn('"status": "not_checked"'.replace(" ", ""), html.replace(" ", ""))


class TestPhotoPrivacy(Base):
    def test_strip_removes_exif_gps_xmp_comment_trailer(self):
        dirty = gps_jpeg("towel.jpg")
        self.assertIn(b"GPSSECRET", dirty)
        clean = photo.strip_jpeg_metadata(dirty)
        self.assertNotIn(b"GPSSECRET", clean)
        self.assertNotIn(b"\x25\x88", clean, "no GPS IFD pointer tag")
        self.assertNotIn(b"xap/1.0", clean)
        self.assertTrue(clean.endswith(b"\xff\xd9"))
        self.assertIn(b"Exif\0\0MM", clean, "orientation kept in a minimal EXIF block")
        self.assertEqual(photo._orientation(clean[clean.index(b"Exif") + 6:]), 6)

    def test_recorded_photo_has_no_gps(self):
        run(["plan", str(self.d)])
        src = self.tmp / "phone.jpg"
        src.write_bytes(gps_jpeg("coolant.jpg", orientation=1))
        run(["record", str(self.d), "coolant_tank", "--result", "pass", "--reason", "full", "--photo", str(src)])
        stored = (self.d / self.step("coolant_tank")["photos"][0]).read_bytes()
        self.assertNotIn(b"GPSSECRET", stored)
        self.assertNotIn(b"Exif", stored, "orientation 1 needs no EXIF at all")

    def test_fixtures_carry_no_metadata(self):
        for p in PHOTOS.glob("*.jpg"):
            b = p.read_bytes()
            self.assertNotIn(b"Exif", b, p.name)
            self.assertEqual(photo.strip_jpeg_metadata(b), b, p.name)

    @unittest.skipUnless(shutil.which("sips"), "sips (macOS) decodes the stripped JPEG")
    def test_stripped_jpeg_still_decodes(self):
        import subprocess
        f = self.tmp / "s.jpg"
        f.write_bytes(photo.strip_jpeg_metadata(gps_jpeg("tread.jpg")))
        r = subprocess.run(["sips", "-g", "pixelWidth", str(f)], capture_output=True, text=True)
        self.assertIn("pixelWidth: 96", r.stdout)


# ----------------------------------------------------------------------------- round-2 review probes
LEAKS = ("engine_top", "ground_spot", "under_engine")


class Fresh(unittest.TestCase):
    """A fresh `scorecard init` car (every check pending, no assumed passes), with optional model issues."""
    issues = []
    drivetrain = None

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.d = self.tmp / "car"
        argv = ["init", str(self.d), "--year", "2012", "--make", "Ford", "--model", "Fusion"]
        scorecard_cli(argv + (["--drivetrain", self.drivetrain] if self.drivetrain else []))
        if self.issues:
            self.set_issues(self.issues)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def set_issues(self, issues):
        sc = scorecard.load(self.d)
        sc["model_issues"] = json.loads(json.dumps(issues))
        scorecard.save(self.d, sc)

    def sc(self):
        return scorecard.load(self.d)

    def check(self, cid):
        return scorecard.check_map(self.sc())[cid]

    def step(self, sid):
        return next(s for s in self.sc()["inspection"]["steps"] if s["id"] == sid)

    def plan(self):
        return run(["plan", str(self.d)])

    def set(self, cid, status, detail=None):
        scorecard_cli(["set", str(self.d), cid, status] + (["--detail", detail] if detail else []))

    def rec(self, sid, result, photo=True, sup=None, reason="r"):
        args = ["record", str(self.d), sid, "--result", result, "--reason", reason]
        args += ["--photo", str(PHOTOS / "tread.jpg")] if photo else ["--by-eye"]
        if sup is not None:
            args += ["--supersede", sup]
        return run(args)

    def pass_all(self, steps=LEAKS):
        for s in steps:
            self.rec(s, "pass")


class TestBaseAndSource(Fresh):
    """Finding A: every writer stamps set_by; another writer's check is the base; effective = combine(base, walkthrough)."""

    def test_writers_stamp(self):
        import previsit
        self.set("leaks", "warn")
        self.assertEqual(self.check("leaks")["set_by"], "manual")
        self.assertTrue(self.check("leaks")["set_at"])
        sc = self.sc()
        scorecard.setc(scorecard.check_map(sc)["rust"], "pass", "x", "y")
        previsit.worsen(sc, "body_accident", "warn", "minor accident", "per seller")
        self.assertEqual(scorecard.check_map(sc)["rust"]["set_by"], "obd")
        self.assertEqual(scorecard.check_map(sc)["body_accident"]["set_by"], "previsit")
        self.plan()
        self.rec("tire_front", "concern")
        self.assertEqual(self.check("tires")["set_by"], "walkthrough")

    def test_t1_warn_before_plan_survives_all_pass(self):
        self.set("leaks", "warn", "seller: drips")
        self.plan()
        self.pass_all()
        ch = self.check("leaks")
        self.assertEqual(ch["status"], "warn")
        self.assertTrue(ch["detail"].startswith("seller: drips · Walkthrough: "))

    def test_t2_t3_warn_after_plan_no_detail(self):
        self.plan()
        self.rec("engine_top", "pass")
        self.set("leaks", "warn")
        self.pass_all(LEAKS[1:])
        ch = self.check("leaks")
        self.assertEqual((ch["status"], ch["value"]), ("warn", "set by hand"))
        self.assertTrue(ch["detail"].startswith("Warn set by hand · Walkthrough: "))
        self.assertEqual(self.sc()["inspection"]["base"]["leaks"]["set_by"], "manual")

    def test_t3b_fail_after_all_pass_not_lifted_by_rerecord(self):
        self.plan()
        self.pass_all()
        self.assertEqual(self.check("leaks")["status"], "pass")
        self.set("leaks", "fail")
        self.rec("engine_top", "pass")
        self.assertEqual(self.check("leaks")["status"], "fail")

    def test_t4_concern_beats_hand_pass(self):
        self.plan()
        self.set("leaks", "pass", "hand")
        self.rec("engine_top", "concern")
        ch = self.check("leaks")
        self.assertEqual(ch["status"], "warn")
        self.assertTrue(ch["detail"].startswith("hand · Walkthrough: ! Engine from above"))

    def test_t4b_concern_beats_pass_before_plan(self):
        self.set("leaks", "pass")
        self.plan()
        self.rec("engine_top", "concern")
        self.assertEqual(self.check("leaks")["status"], "warn")

    def test_t5_t6_later_hand_pass_is_the_new_base(self):
        for when in ("before_plan", "after_plan", "after_a_step"):
            with self.subTest(when=when):
                self.tearDown()
                self.setUp()
                if when == "before_plan":
                    self.set("leaks", "fail", "seller")
                    self.set("leaks", "pass", "owner lifted")
                    self.plan()
                else:
                    self.set("leaks", "fail", "seller")
                    self.plan()
                    if when == "after_a_step":
                        self.rec("engine_top", "pass")
                    self.set("leaks", "pass", "owner lifted")
                self.pass_all()
                ch = self.check("leaks")
                self.assertEqual(ch["status"], "pass")
                self.assertTrue(ch["detail"].startswith("owner lifted · Walkthrough: "))
                self.assertNotIn("seller", ch["detail"])

    def test_t7_brakes_hand_pass_kept_by_partial_rotor(self):
        for before in (True, False):
            with self.subTest(before_plan=before):
                self.tearDown()
                self.setUp()
                if before:
                    self.set("brakes", "pass", "drive: firm pedal")
                self.plan()
                if not before:
                    self.set("brakes", "pass", "drive: firm pedal")
                self.rec("brake_rotor", "pass")
                ch = self.check("brakes")
                self.assertEqual(ch["status"], "pass")
                self.assertIn("drive: firm pedal", ch["detail"])

    def test_t7c_stale_walkthrough_fail_recomputed(self):
        self.plan()
        self.set("brakes", "pass", "drive")
        self.rec("brake_rotor", "fail")
        self.assertEqual(self.check("brakes")["status"], "fail")
        self.rec("brake_rotor", "pass", sup="retake")
        ch = self.check("brakes")
        self.assertEqual(ch["status"], "pass")
        self.assertIn("Superseded ✕ Front brake rotor", ch["detail"])

    def test_t8_set_with_no_detail_change_still_counts(self):
        for detail in (None, "narration: smelled ATF"):
            with self.subTest(detail=detail):
                self.tearDown()
                self.setUp()
                self.plan()
                self.rec("engine_top", "concern")
                self.set("leaks", "warn", detail)  # same status the walkthrough wrote; stamped manual
                self.rec("engine_top", "pass", sup="retake")
                self.pass_all(LEAKS[1:])
                ch = self.check("leaks")
                self.assertEqual(ch["status"], "warn")
                self.assertEqual(self.sc()["inspection"]["base"]["leaks"]["set_by"], "manual")
                self.assertNotEqual(ch["value"], "engine from above", "the walkthrough's old value isn't the base's")
                if detail:
                    self.assertTrue(ch["detail"].startswith(detail + " · Walkthrough: "))

    def test_detail_rewritten_not_stacked(self):
        self.plan()
        self.rec("engine_top", "concern")
        self.set("leaks", "warn")  # keeps the walkthrough's detail; the base strips it
        self.rec("ground_spot", "pass")
        self.rec("under_engine", "pass")
        self.assertEqual(self.check("leaks")["detail"].count("Walkthrough:"), 1)

    def test_unstamped_hand_edit_is_a_base(self):
        self.plan()
        self.pass_all()
        sc = self.sc()
        scorecard.check_map(sc)["leaks"].update(status="fail", detail="edited by hand")  # no set_by change
        scorecard.save(self.d, sc)
        self.rec("engine_top", "pass")
        self.assertEqual(self.check("leaks")["status"], "fail")
        self.assertEqual(self.sc()["inspection"]["base"]["leaks"]["set_by"], "unstamped")


class TestSupersedeAudit(Fresh):
    """Finding E and the supersede edge cases (probe t2)."""

    def setUp(self):
        super().setUp()
        self.plan()

    def test_s1_empty_supersede_is_none(self):
        self.rec("oil_dipstick", "fail")
        for sup in ("", "   "):
            with self.assertRaises(SystemExit):
                self.rec("oil_dipstick", "pass", sup=sup)
        self.assertEqual(self.step("oil_dipstick")["status"], "fail")

    def test_s1_by_eye_cannot_supersede_photo(self):
        self.rec("oil_dipstick", "fail")
        with self.assertRaises(SystemExit):
            self.rec("oil_dipstick", "pass", photo=False, sup="looked again")

    def test_s2_each_superseded_entry_has_its_own_reason(self):
        self.rec("oil_dipstick", "fail", reason="milky")
        self.rec("oil_dipstick", "concern", sup="retake A", reason="tan")
        with self.assertRaises(SystemExit):
            self.rec("oil_dipstick", "pass", photo=False, sup="B")
        self.rec("oil_dipstick", "pass", sup="retake B", reason="brown")
        detail = self.check("oil_condition")["detail"]
        self.assertIn("Superseded ✕ Engine oil on the dipstick: milky (replaced: retake A)", detail)
        self.assertIn("Superseded ! Engine oil on the dipstick: tan (replaced: retake B)", detail)

    def test_s3_s6_not_checked_cannot_bridge_a_supersede(self):
        self.rec("oil_dipstick", "fail")
        self.rec("oil_dipstick", "not-checked", sup="bridge")
        self.assertEqual(self.step("oil_dipstick")["status"], "fail")
        self.assertIsNone(self.step("oil_dipstick")["history"][-1]["supersede"])
        with self.assertRaises(SystemExit):
            self.rec("oil_dipstick", "pass", photo=False, sup="eye")
        self.assertEqual(self.check("oil_condition")["status"], "fail")

    def test_s4_s5_photo_in_window_blocks_by_eye(self):
        self.rec("oil_dipstick", "fail")
        self.rec("oil_dipstick", "fail", photo=False)
        with self.assertRaises(SystemExit):
            self.rec("oil_dipstick", "pass", photo=False, sup="x")
        self.rec("oil_cap", "fail", photo=False)
        self.rec("oil_cap", "concern", sup="pic")
        with self.assertRaises(SystemExit):
            self.rec("oil_cap", "pass", photo=False, sup="eye")
        self.assertEqual(self.step("oil_cap")["status"], "concern")


class TestScope(Fresh):
    """Finding C: weak spots are always partial; brakes and electrics_ac never pass from photos (probe t3 P*)."""

    def ws(self, area, check, zone, **extra):
        return {"area": area, "problem": "p", "signs": "s", "this_car": "not_checked",
                "inspect": dict({"check": check, "zone": zone, "ask": "a", "look_for": "l"}, **extra)}

    def test_p1_p2_partial_standard_steps(self):
        self.plan()
        self.rec("brake_rotor", "pass")
        self.rec("dash_lights", "pass")
        self.assertEqual(self.check("brakes")["status"], "pending")
        self.assertEqual(self.check("electrics_ac")["status"], "pending")

    def test_p3_covers_full_ignored_on_brakes_and_electrics(self):
        self.set_issues([self.ws("Rear calipers", "brakes", "outside", covers="full"),
                         self.ws("Blend door", "electrics_ac", "inside", covers="full")])
        self.plan()
        self.assertEqual(self.step("issue_rear_calipers")["covers"], "partial")
        for s in ("issue_rear_calipers", "brake_rotor"):
            self.rec(s, "pass")
        self.rec("issue_blend_door", "pass", photo=False)
        self.rec("dash_lights", "pass", photo=False)
        self.assertEqual(self.check("brakes")["status"], "pending")
        self.assertEqual(self.check("electrics_ac")["status"], "pending")

    def test_p4_weak_spot_alone_never_passes(self):
        self.set_issues([self.ws("Seal", "leaks", "underneath", covers="full")])
        self.plan()
        self.rec("issue_seal", "pass")
        self.assertEqual(self.check("leaks")["status"], "pending")

    def test_p5_non_visual_check_invalid(self):
        self.set_issues([self.ws("Trans", "trans_shifts", "underneath"),
                         self.ws("Trans 2", "trans_shifts", "underneath", covers="full")])
        out = self.plan()
        self.assertFalse([s for s in self.sc()["inspection"]["steps"] if s["source"] == "model_issue"])
        self.assertIn("Trans (check 'trans_shifts' isn't a photo check", out)
        self.assertEqual(self.check("trans_shifts")["status"], "pending")


class TestMalformedInspect(Fresh):
    """Finding D: a malformed inspect fails safe: listed, never planned on a default (probe t3 M*)."""

    def issue(self, area, ins=...):
        m = {"area": area, "problem": "p", "signs": "s", "this_car": "not_checked"}
        if ins is not ...:
            m["inspect"] = ins
        return m

    def planned(self, issues):
        self.set_issues(issues)
        out = self.plan()
        weak = [s["id"] for s in self.sc()["inspection"]["steps"] if s["source"] == "model_issue"]
        return out, weak

    def test_m1_m6_invalid_blocks(self):
        cases = [({"zone": "underneath", "ask": "a", "look_for": "l"}, "no check"),
                 ({"check": "transmision", "zone": "underneath", "ask": "a", "look_for": "l"}, "isn't a photo check"),
                 (True, "inspect must be an object or false, not true"),
                 (None, "inspect must be an object or false, not null"),
                 ({}, "no check; zone must be one of"),
                 ({"check": "leaks", "zone": "under", "ask": "a", "look_for": "l"}, "zone must be one of"),
                 ({"check": "leaks", "zone": "underneath", "ask": " ", "look_for": "l"}, "no ask"),
                 ({"check": "leaks", "zone": "underneath", "ask": "a"}, "no look_for")]
        for ins, why in cases:
            with self.subTest(inspect=ins):
                out, weak = self.planned([self.issue("Trans seal", ins)])
                self.assertEqual(weak, [])
                self.assertIn("Not planned / invalid: Trans seal (", out)
                self.assertIn(why, out.split("Not planned / invalid:")[1])

    def test_m5_false_is_silent_missing_is_listed(self):
        out, weak = self.planned([self.issue("A", False), self.issue("B")])
        self.assertEqual(weak, [])
        self.assertIn("Not planned / invalid: B (no inspect yet", out)
        self.assertNotIn("A (", out.split("Not planned / invalid:")[1])

    def test_m7_unique_ids_on_slug_collision(self):
        a = "Transmission left halfshaft seal and case area"
        out, weak = self.planned([self.issue(a + " one", {"check": "leaks", "zone": "underneath", "ask": "a", "look_for": "l"}),
                                  self.issue(a + " two", {"check": "rust", "zone": "underneath", "ask": "a", "look_for": "l"})])
        self.assertEqual(len(weak), 2)
        self.assertEqual(len(set(weak)), 2)
        self.assertTrue(weak[1].endswith("_2"))
        steps = {s["id"]: s for s in self.sc()["inspection"]["steps"]}
        self.assertEqual({steps[w]["check"] for w in weak}, {"leaks", "rust"})


class TestReplanKeepsAnswers(Fresh):
    """Finding B: a re-plan never drops an answered step (probe t4)."""
    issues = [{"area": "Trans seal", "problem": "p", "signs": "s", "this_car": "not_checked",
               "inspect": {"check": "leaks", "zone": "underneath", "ask": "a", "look_for": "l"}}]

    def test_leaks_stay_fail(self):
        for variant in ("false", "rename", "recheck"):
            with self.subTest(variant=variant):
                self.tearDown()
                self.setUp()
                self.plan()
                self.rec("issue_trans_seal", "fail", reason="red drips at seal")
                self.assertEqual(self.check("leaks")["status"], "fail")
                sc = self.sc()
                m = sc["model_issues"][0]
                if variant == "false":
                    m["inspect"] = False
                elif variant == "rename":
                    m["area"] = "6F35 transmission seal"
                else:
                    m["inspect"]["check"] = "rust"
                scorecard.save(self.d, sc)
                out = self.plan()
                self.assertIn("Kept from earlier: Weak spot: Trans seal [issue_trans_seal → leaks, fail]", out)
                old = self.step("issue_trans_seal")
                self.assertTrue(old["orphaned"])
                self.assertEqual((old["check"], old["status"]), ("leaks", "fail"))
                self.pass_all()
                self.assertEqual(self.check("leaks")["status"], "fail")
                self.assertIn("red drips at seal", self.check("leaks")["detail"])
                self.assertEqual(self.sc()["model_issues"][0]["this_car"], "yes")
                ids = [s["id"] for s in self.sc()["inspection"]["steps"]]
                self.assertEqual(len(ids), len(set(ids)), "step ids stay unique")
                if variant == "recheck":
                    self.assertEqual(self.step("issue_trans_seal_2")["check"], "rust")

    def test_rechecked_step_keeps_its_id_on_the_next_plan(self):
        # #66: once the re-checked step (_2) is answered, the next plan keeps it; no blank _3, no orphaned _2
        self.plan()
        self.rec("issue_trans_seal", "fail", reason="red drips at seal")
        sc = self.sc()
        sc["model_issues"][0]["inspect"]["check"] = "rust"
        scorecard.save(self.d, sc)
        self.plan()
        self.rec("issue_trans_seal_2", "concern", reason="flaking seal flange")
        for _ in range(2):
            self.plan()
            steps = self.sc()["inspection"]["steps"]
            ids = [s["id"] for s in steps]
            self.assertEqual(len(ids), len(set(ids)))
            self.assertNotIn("issue_trans_seal_3", ids)
            two = self.step("issue_trans_seal_2")
            self.assertFalse(two.get("orphaned"))
            self.assertEqual((two["check"], two["status"]), ("rust", "concern"))
            self.assertTrue(self.step("issue_trans_seal")["orphaned"])
            self.assertEqual(len([s for s in steps if s["issue"] == "Trans seal"]), 2)
            self.assertEqual(self.check("rust")["status"], "warn")
            self.assertEqual(self.check("leaks")["status"], "fail")
        # back to leaks: the original answered step is planned again (not orphaned); _2 is kept as an orphan
        sc = self.sc()
        sc["model_issues"][0]["inspect"]["check"] = "leaks"
        scorecard.save(self.d, sc)
        out = self.plan()
        steps = self.sc()["inspection"]["steps"]
        self.assertEqual(len([s for s in steps if s["issue"] == "Trans seal"]), 2)
        self.assertFalse(self.step("issue_trans_seal").get("orphaned"))
        self.assertEqual(self.step("issue_trans_seal")["status"], "fail")
        self.assertTrue(self.step("issue_trans_seal_2")["orphaned"])
        self.assertIn("issue_trans_seal_2 → rust, concern] (now planned for leaks)", out)

    def test_unanswered_step_dropped_quietly(self):
        self.plan()
        self.set_issues([dict(self.issues[0], inspect=False)])
        out = self.plan()
        self.assertNotIn("Kept from earlier", out)
        self.assertNotIn("issue_trans_seal", [s["id"] for s in self.sc()["inspection"]["steps"]])



class TestSetOverrulesPhoto(Base):
    """Owner decision on #15: `scorecard set` can't silently lift a check a photo-backed walkthrough step set to
    concern/fail. It needs --supersede "why"; the reason and what it overrode are kept on the check and shown."""

    def setUp(self):
        super().setUp()
        run(["plan", str(self.d)])
        run(["record", str(self.d), "oil_dipstick", "--result", "fail", "--reason", "Milky tan oil on the towel",
             "--photo", str(PHOTOS / "towel.jpg")])

    def test_lift_without_reason_refused(self):
        for status in ("pass", "warn", "pending", "na"):
            with self.assertRaises(SystemExit) as cm:
                scorecard_cli(["set", str(self.d), "oil_condition", status])
            self.assertIn("--supersede", str(cm.exception))
            self.assertEqual(self.check("oil_condition")["status"], "fail")
            self.assertEqual(self.check("oil_condition")["set_by"], "walkthrough")

    def test_lift_with_reason_recorded_and_shown(self):
        scorecard_cli(["set", str(self.d), "oil_condition", "pass", "--detail", "Oil changed, no coolant",
                       "--supersede", "Mechanic: towel had brake cleaner on it; oil sample clean"])
        ch = self.check("oil_condition")
        self.assertEqual((ch["status"], ch["set_by"]), ("pass", "manual"))
        ov = ch["overrides"][-1]
        self.assertEqual(ov["reason"], "Mechanic: towel had brake cleaner on it; oil sample clean")
        self.assertEqual((ov["was"]["status"], ov["was"]["set_by"], ov["steps"]), ("fail", "walkthrough", ["oil_dipstick"]))
        self.assertTrue(ov["at"])
        self.assertNotIn("Oil changed", ch["detail"] or "")  # round 6: the override's own text stays on it
        self.assertEqual(ov["wrote"]["detail"], "Oil changed, no coolant")
        shown = scorecard.display_detail(ch)
        self.assertTrue(shown.startswith("Override: photo walkthrough fail (engine oil on the dipstick) → pass by hand: Mechanic"))
        self.assertTrue(shown.endswith(" · Oil changed, no coolant"))
        self.assertEqual(self.shown_in_report(ch), shown)  # the report renders the same line
        # the report carries the check (with its override) into the page and marks it
        out = self.tmp / "r.html"
        scorecard_cli(["render", str(self.d), "--out", str(out)])
        html = out.read_text(encoding="utf-8")
        self.assertIn('"reason": "Mechanic: towel had brake cleaner', html)  # the page's data
        self.assertIn('Photo overruled', html)  # the template marks such a check

    def test_worse_never_needs_a_reason(self):
        run(["record", str(self.d), "engine_top", "--result", "concern", "--reason", "Damp valve cover edge",
             "--photo", str(PHOTOS / "tread.jpg")])
        self.assertEqual(self.check("leaks")["status"], "warn")
        scorecard_cli(["set", str(self.d), "leaks", "fail", "--detail", "Puddle on arrival"])
        ch = self.check("leaks")
        self.assertEqual(ch["status"], "fail")
        self.assertNotIn("overrides", ch)

    def test_by_eye_concern_is_not_photo_backed(self):
        # no reason needed over a by-eye answer, but the overrule is recorded (#65) so the step stops voting
        run(["record", str(self.d), "engine_top", "--result", "concern", "--reason", "buyer saw a damp edge", "--by-eye"])
        scorecard_cli(["set", str(self.d), "leaks", "pass", "--detail", "Mechanic: dry on the lift"])
        ch = self.check("leaks")
        self.assertEqual(ch["status"], "pass")
        ov = ch["overrides"][-1]
        self.assertEqual((ov["reason"], ov["by_eye"], ov["steps"], ov["to"]), (None, True, ["engine_top"], "pass"))
        shown = scorecard.display_detail(ch)
        self.assertTrue(shown.startswith("Override: by-eye walkthrough concern (engine from above) → pass by hand"), shown)
        self.assertIn("Mechanic: dry on the lift", shown)

    def test_by_eye_overrule_survives_the_next_record(self):
        # #65: a hand pass over a by-eye concern isn't outvoted by the next record on another step of that check
        run(["record", str(self.d), "engine_top", "--result", "concern", "--reason", "buyer saw a damp edge", "--by-eye"])
        self.assertEqual(self.check("leaks")["status"], "warn")
        scorecard_cli(["set", str(self.d), "leaks", "pass", "--detail", "mechanic: dry, it was water"])
        run(["record", str(self.d), "ground_spot", "--result", "pass", "--reason", "dry",
             "--photo", str(PHOTOS / "towel.jpg")])
        ch = self.check("leaks")
        self.assertEqual(ch["status"], "pass")
        self.assertIn("Overruled by hand: ! Engine from above", ch["detail"])
        run(["plan", str(self.d)])  # a re-plan adds no answer: still overruled
        self.assertEqual(self.check("leaks")["status"], "pass")
        # only a newer answer on that step undoes it, and then it counts again
        out = run(["record", str(self.d), "engine_top", "--result", "concern", "--reason", "still damp", "--by-eye"])
        self.assertIn("override undone", out)
        ch = self.check("leaks")
        self.assertEqual(ch["status"], "warn")
        self.assertTrue(ch["overrides"][-1]["undone"])
        # overruling it again still needs no reason
        scorecard_cli(["set", str(self.d), "leaks", "pass"])
        self.assertEqual(self.check("leaks")["status"], "pass")

    def test_by_eye_concern_refuses_na(self):
        # review: na over a by-eye concern would silence it with no reason and hide it from every list
        run(["record", str(self.d), "engine_top", "--result", "concern", "--reason", "damp", "--by-eye"])
        with self.assertRaises(SystemExit) as cm:
            scorecard_cli(["set", str(self.d), "leaks", "na"])
        self.assertIn("by-eye answer saw something", str(cm.exception))
        self.assertEqual(self.check("leaks")["status"], "warn")
        self.assertNotIn("overrides", self.check("leaks"))
        # also after a by-hand pass overrule of that step
        scorecard_cli(["set", str(self.d), "leaks", "pass"])
        with self.assertRaises(SystemExit):
            scorecard_cli(["set", str(self.d), "leaks", "na"])
        self.assertEqual(self.check("leaks")["status"], "pass")
        run(["record", str(self.d), "ground_spot", "--result", "pass", "--reason", "dry",
             "--photo", str(PHOTOS / "towel.jpg")])
        self.assertEqual(self.check("leaks")["status"], "pass")

    def test_by_eye_pill_says_by_eye(self):
        run(["record", str(self.d), "engine_top", "--result", "concern", "--reason", "damp", "--by-eye"])
        scorecard_cli(["set", str(self.d), "leaks", "pass"])
        tpl = inspection.scorecard.TEMPLATE.read_text(encoding="utf-8")
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        import re
        import subprocess
        fns = [re.search(r"function " + n + r"\(.*?\) \{.*?\n  \}", tpl, re.S).group(0)
               for n in ("inEffect", "overrideInEffect", "ovPill")]
        js = ("function esc(s) { return String(s); }\n" + "\n".join(fns) +
              "\nconsole.log(ovPill(" + json.dumps(self.check("leaks")) + "));")
        r = subprocess.run([node, "-e", js], capture_output=True, text=True, check=True)
        self.assertIn("By-eye answer overruled", r.stdout)
        self.assertNotIn("Photo overruled", r.stdout)

    def test_other_step_answer_keeps_the_override(self):
        # a new answer on another step counts on its own; the overruled dipstick photo stays overruled
        scorecard_cli(["set", str(self.d), "oil_condition", "pass", "--supersede", "mechanic says clean"])
        run(["record", str(self.d), "oil_cap", "--result", "concern", "--reason", "Light tan sludge",
             "--photo", str(PHOTOS / "towel.jpg")])
        ch = self.check("oil_condition")
        self.assertEqual(ch["status"], "warn")
        self.assertIsNone(ch["overrides"][-1]["undone"])
        self.assertIn("Overruled by hand: ✕ Engine oil on the dipstick", ch["detail"])

    def test_same_then_lift_still_refused(self):
        # finding 1: re-stamping the check (same status by hand, no reason) doesn't open a back door
        scorecard_cli(["set", str(self.d), "oil_condition", "fail"])
        self.assertEqual(self.check("oil_condition")["set_by"], "manual")
        with self.assertRaises(SystemExit):
            scorecard_cli(["set", str(self.d), "oil_condition", "pass"])
        self.assertEqual(self.check("oil_condition")["status"], "fail")

    def test_other_writer_restamp_then_lift_refused(self):
        import previsit
        run(["record", str(self.d), "body_sides", "--result", "concern", "--reason", "Door a shade off",
             "--photo", str(PHOTOS / "tread.jpg")])
        sc = scorecard.load(self.d)
        previsit.apply_facts(sc, [("accidents", "major")], "seller", "hit in the front")
        scorecard.save(self.d, sc)
        self.assertEqual(self.check("body_accident")["set_by"], "previsit")
        scorecard_cli(["set", str(self.d), "body_accident", "warn"])  # not milder than the photo concern: fine
        with self.assertRaises(SystemExit):
            scorecard_cli(["set", str(self.d), "body_accident", "pass"])
        self.assertEqual(self.check("body_accident")["status"], "warn")

    def test_replan_keeps_the_override(self):
        # finding 2: an override with a reason is kept; `inspection plan` adds no answer, so it can't undo it
        scorecard_cli(["set", str(self.d), "oil_condition", "pass", "--supersede", "mechanic: oil sample clean"])
        run(["plan", str(self.d)])
        run(["plan", str(self.d)])
        ch = self.check("oil_condition")
        self.assertEqual(ch["status"], "pass")
        self.assertIsNone(ch["overrides"][-1]["undone"])
        self.assertNotIn("Override: ", ch["detail"])
        self.assertTrue(scorecard.display_detail(ch).startswith("Override: "))

    def test_new_answer_on_the_step_undoes_it(self):
        scorecard_cli(["set", str(self.d), "oil_condition", "pass", "--supersede", "mechanic: oil sample clean"])
        out = run(["record", str(self.d), "oil_dipstick", "--result", "fail", "--reason", "Still milky on a fresh towel",
                   "--photo", str(PHOTOS / "towel.jpg")])
        self.assertIn("override undone", out)
        ch = self.check("oil_condition")
        self.assertEqual(ch["status"], "fail")
        self.assertTrue(ch["overrides"][-1]["undone"])
        self.assertEqual(ch["overrides"][-1]["undone"]["steps"], ["oil_dipstick"])
        self.assertNotIn("Override: ", scorecard.display_detail(ch))  # undone: no longer shown as in effect
        self.assertEqual(self.shown_in_report(ch), scorecard.display_detail(ch))
        run(["plan", str(self.d)])
        self.assertEqual(self.check("oil_condition")["status"], "fail")
        with self.assertRaises(SystemExit):  # the photo counts again: a new override needs a new reason
            scorecard_cli(["set", str(self.d), "oil_condition", "pass"])

    def test_partial_override_only_down_to_its_status(self):
        # round 2: fail → warn with a reason doesn't license warn → pass without one
        scorecard_cli(["set", str(self.d), "oil_condition", "warn", "--supersede", "only a concern: thin film"])
        self.assertEqual(self.check("oil_condition")["status"], "warn")
        with self.assertRaises(SystemExit):
            scorecard_cli(["set", str(self.d), "oil_condition", "pass"])
        self.assertEqual(self.check("oil_condition")["status"], "warn")
        scorecard_cli(["set", str(self.d), "oil_condition", "pass", "--supersede", "mechanic: oil sample clean"])
        ch = self.check("oil_condition")
        self.assertEqual(ch["status"], "pass")
        self.assertEqual([o["to"] for o in ch["overrides"]], ["warn", "pass"])
        self.assertTrue(scorecard.display_detail(ch).startswith("Override: photo walkthrough fail (engine oil on the dipstick) → pass"))

    def test_reason_survives_a_later_detail(self):
        # round 2: a later `set --detail` can't drop the reason while the override stands
        scorecard_cli(["set", str(self.d), "oil_condition", "pass", "--supersede", "mech ok"])
        scorecard_cli(["set", str(self.d), "oil_condition", "pass", "--detail", "fresh oil"])
        ch = self.check("oil_condition")
        self.assertNotIn("fresh oil", ch["detail"] or "")
        self.assertEqual(ch["overrides"][-1]["wrote"]["detail"], "fresh oil")
        shown = scorecard.display_detail(ch)
        self.assertTrue(shown.startswith("Override: "))
        self.assertTrue(shown.endswith("by hand: mech ok · fresh oil"))
        self.assertEqual(self.shown_in_report(ch), shown)
        tpl = inspection.scorecard.TEMPLATE.read_text(encoding="utf-8")
        self.assertIn("esc(ov.reason)", tpl)  # and the pill prints the reason itself

    def test_pill_only_while_in_effect(self):
        tpl = (inspection.scorecard.TEMPLATE).read_text(encoding="utf-8")
        self.assertIn("var ov = overrideInEffect(c);", tpl)

    def two_overrides(self, second_step_result):
        """R1 overrules the dipstick fail → pass; R2 overrules a later cap answer → `to`; returns the check."""
        scorecard_cli(["set", str(self.d), "oil_condition", "pass", "--supersede", "R1 lab oil sample clean"])
        run(["record", str(self.d), "oil_cap", "--result", second_step_result, "--reason", "sludge",
             "--photo", str(PHOTOS / "towel.jpg")])
        to = "pass"
        scorecard_cli(["set", str(self.d), "oil_condition", to, "--supersede", "R2 cap is aftermarket residue"])
        return self.check("oil_condition")

    def test_undo_rewords_its_own_line(self):
        # round 3: a new cap answer undoes R2 (the cap's override) only, and only R2's line is reworded
        self.two_overrides("fail")
        out = run(["record", str(self.d), "oil_cap", "--result", "pass", "--reason", "clean retake",
                   "--photo", str(PHOTOS / "dark.jpg"), "--supersede", "retake in daylight"])
        self.assertIn('override undone ("R2', out)
        ch = self.check("oil_condition")
        self.assertEqual([bool(o["undone"]) for o in ch["overrides"]], [False, True])
        self.assertEqual(ch["status"], "pass")
        shown = scorecard.display_detail(ch)
        self.assertTrue(shown.startswith(ch["overrides"][0]["line"]), shown)  # R1 still leads
        self.assertNotIn("R2 cap is aftermarket residue", shown)  # undone: not shown as in effect
        self.assertEqual(shown.count("R1 lab oil sample clean"), 1)
        self.assertNotIn("Override", ch["detail"])
        self.assertEqual(self.shown_in_report(ch), shown)

    def test_pill_shows_earlier_override_in_effect(self):
        # round 3: the last override undone, an earlier one still in effect → the pill shows R1's reason
        self.two_overrides("fail")
        run(["record", str(self.d), "oil_cap", "--result", "pass", "--reason", "clean retake",
             "--photo", str(PHOTOS / "dark.jpg"), "--supersede", "retake in daylight"])
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        import re
        import subprocess
        tpl = inspection.scorecard.TEMPLATE.read_text(encoding="utf-8")
        fn = "\n".join(re.search(r"function " + n + r"\(.*?\) \{.*?\n  \}", tpl, re.S).group(0)
                       for n in ("inEffect", "overrideInEffect"))
        js = fn + "\nconsole.log(JSON.stringify(overrideInEffect(" + json.dumps(self.check("oil_condition")) + ")));"
        r = subprocess.run([node, "-e", js], capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(r.stdout)["reason"], "R1 lab oil sample clean")

    def test_other_writer_then_plain_set_restores_the_reason(self):
        # round 3: previsit replaces the detail; a plain `set pass` brings R1 back with its line leading
        import previsit
        run(["record", str(self.d), "body_sides", "--result", "concern", "--reason", "door shade off",
             "--photo", str(PHOTOS / "tread.jpg")])
        scorecard_cli(["set", str(self.d), "body_accident", "pass", "--supersede", "R1 paint meter even"])
        sc = scorecard.load(self.d)
        previsit.apply_facts(sc, [("accidents", "minor")], "seller", "small fender bender")
        scorecard.save(self.d, sc)
        ch = self.check("body_accident")
        self.assertEqual(ch["status"], "warn")
        # round 6: R1 still silences the photo, so it shows, saying the check has moved off its pass
        self.assertIn("pass by hand: R1 paint meter even (check now warn)", scorecard.display_detail(ch))
        self.assertEqual(self.shown_in_report(ch), scorecard.display_detail(ch))
        scorecard_cli(["set", str(self.d), "body_accident", "pass"])
        ch = self.check("body_accident")
        self.assertTrue(scorecard.display_detail(ch).startswith("Override: photo walkthrough concern (body sides) → pass by hand: R1"))
        run(["plan", str(self.d)])
        ch = self.check("body_accident")
        self.assertEqual(ch["status"], "pass")
        shown = scorecard.display_detail(ch)
        self.assertTrue(shown.startswith("Override: "))
        self.assertEqual(shown.count("R1 paint meter even"), 1)
        self.assertNotIn("R1 paint meter even", ch["detail"] or "")

    # round 4: override lines are rendered from overrides[] at display time; an override write is never a base

    def shown_in_report(self, ch):
        """The detail the report's JS renders for this check (shownDetail), or the Python view if node is missing."""
        node = shutil.which("node")
        if not node:
            return scorecard.display_detail(ch) or ""
        import re
        import subprocess
        tpl = inspection.scorecard.TEMPLATE.read_text(encoding="utf-8")
        fns = [re.search(r"function " + n + r"\(.*?\) \{.*?\n  \}", tpl, re.S).group(0)
               for n in ("inEffect", "overrideSeg", "shownDetail")]
        js = "\n".join(fns) + "\nconsole.log(JSON.stringify(shownDetail(" + json.dumps(ch) + ")));"
        r = subprocess.run([node, "-e", js], capture_output=True, text=True, check=True)
        return json.loads(r.stdout)

    def leaks_override_then_retake(self, middle=None):
        """leaks starts as "assume it passes"; a photo concern, an override to pass, optionally `middle`, then a new
        passing answer on the overruled step undoes the override."""
        self.assertTrue(scorecard.is_assumed(self.check("leaks")))
        run(["record", str(self.d), "engine_top", "--result", "concern", "--reason", "Damp valve cover",
             "--photo", str(PHOTOS / "tread.jpg")])
        self.assertEqual(self.check("leaks")["status"], "warn")
        scorecard_cli(["set", str(self.d), "leaks", "pass", "--supersede", "mechanic: dry on lift"])
        self.assertEqual(self.check("leaks")["status"], "pass")
        if middle:
            middle()
        out = run(["record", str(self.d), "engine_top", "--result", "pass", "--reason", "Retake: dry",
                   "--photo", str(PHOTOS / "dark.jpg"), "--supersede", "retake in daylight"])
        self.assertIn("override undone", out)
        return self.check("leaks")

    def test_undo_returns_to_photos_and_pre_override_base(self):
        # s1: the override's pass is no base; after undo the photos + "assume it passes" (no verdict) leave pending
        ch = self.leaks_override_then_retake()
        self.assertEqual(ch["status"], "pending", scorecard.display_detail(ch))
        self.assertNotIn("set by hand", ch["detail"])
        self.assertNotIn("Override", scorecard.display_detail(ch))
        base = scorecard.load(self.d)["inspection"]["base"]["leaks"]
        self.assertNotEqual(base.get("set_by"), "manual")
        self.assertTrue(scorecard.is_assumed(base))
        run(["plan", str(self.d)])
        self.assertEqual(self.check("leaks")["status"], "pending")

    def test_answer_on_another_step_keeps_the_base(self):
        # s2: the walkthrough rewriting the check while the override stands is not a hand edit ("unstamped" base)
        def other():
            run(["record", str(self.d), "ground_spot", "--result", "pass", "--reason", "dry ground",
                 "--photo", str(PHOTOS / "dark.jpg")])
            self.assertEqual(self.check("leaks")["status"], "pass")
            base = scorecard.load(self.d)["inspection"]["base"]["leaks"]
            self.assertNotEqual(base.get("set_by"), "unstamped")
            self.assertTrue(scorecard.is_assumed(base))
        ch = self.leaks_override_then_retake(other)
        self.assertEqual(ch["status"], "pending")
        base = scorecard.load(self.d)["inspection"]["base"]["leaks"]
        self.assertNotIn(base.get("set_by"), ("unstamped", "manual"))

    def test_reason_with_separator_is_shown_once(self):
        # s4: a reason containing " · " is one line, shown once, and unrelated segments are never collapsed
        why = "mechanic: dry · lab sample clean"
        scorecard_cli(["set", str(self.d), "oil_condition", "pass", "--supersede", why])
        scorecard_cli(["set", str(self.d), "oil_condition", "pass", "--detail", "fresh oil · fresh oil"])
        run(["plan", str(self.d)])
        run(["plan", str(self.d)])
        ch = self.check("oil_condition")
        shown = scorecard.display_detail(ch)
        self.assertEqual(shown.count(why), 1, shown)
        self.assertEqual(shown.count("Override: "), 1, shown)
        self.assertNotIn(why, ch["detail"])
        self.assertIn("fresh oil · fresh oil", shown)  # the owner's own repeated text is left alone
        self.assertEqual(self.shown_in_report(ch), shown)

    def test_restated_override_keeps_another_writers_text(self):
        # round 5 (t4): previsit writes, then a plain `set` restates the standing override; a re-plan keeps the text
        import previsit
        run(["record", str(self.d), "body_sides", "--result", "concern", "--reason", "door shade off",
             "--photo", str(PHOTOS / "tread.jpg")])
        scorecard_cli(["set", str(self.d), "body_accident", "pass", "--supersede", "R1 paint meter even"])
        sc = scorecard.load(self.d)
        previsit.apply_facts(sc, [("accidents", "minor")], "seller", "small fender bender")
        scorecard.save(self.d, sc)
        seller = self.check("body_accident")["detail"]
        self.assertIn("small fender bender", seller)
        scorecard_cli(["set", str(self.d), "body_accident", "pass"])
        run(["plan", str(self.d)])
        ch = self.check("body_accident")
        self.assertEqual(ch["status"], "pass")
        self.assertIn(seller, ch["detail"])
        self.assertTrue(scorecard.display_detail(ch).startswith("Override: "))

    def test_leaving_the_override_status_carries_none_of_its_text(self):
        # round 5 (a.sh): override text never reaches the check or the base through a plain set off its status
        run(["record", str(self.d), "engine_top", "--result", "concern", "--reason", "damp",
             "--photo", str(PHOTOS / "towel.jpg")])
        scorecard_cli(["set", str(self.d), "leaks", "pass", "--value", "dry", "--detail", "mechanic dry on lift",
                       "--supersede", "lift check"])
        run(["plan", str(self.d)])
        run(["plan", str(self.d)])
        self.assertIn("mechanic dry on lift", scorecard.display_detail(self.check("leaks")))  # in effect: shown
        scorecard_cli(["set", str(self.d), "leaks", "warn"])
        ch = self.check("leaks")
        self.assertNotIn("mechanic dry on lift", ch["detail"] or "")
        self.assertNotEqual(ch["value"], "dry")
        scorecard_cli(["set", str(self.d), "leaks", "pass"])
        out = run(["record", str(self.d), "engine_top", "--result", "concern", "--reason", "damp again",
                   "--photo", str(PHOTOS / "towel.jpg")])
        self.assertIn("override undone", out)
        ch = self.check("leaks")
        self.assertEqual(ch["status"], "warn")
        self.assertNotIn("mechanic dry on lift", scorecard.display_detail(ch))
        self.assertNotIn("lift check", scorecard.display_detail(ch))
        self.assertNotEqual(ch["value"], "dry")
        base = scorecard.load(self.d)["inspection"]["base"]["leaks"]
        self.assertNotIn("mechanic dry on lift", json.dumps(base))
        self.assertNotEqual(base.get("value"), "dry")
        self.assertEqual(self.shown_in_report(ch), scorecard.display_detail(ch))

    def test_one_rule_active_override_always_shown(self):
        # round 6 (w2): a pass override, then `set warn`: the photo stays silenced, so the line and reason show
        run(["record", str(self.d), "engine_top", "--result", "fail", "--reason", "oil dripping off pan",
             "--photo", str(PHOTOS / "towel.jpg")])
        scorecard_cli(["set", str(self.d), "leaks", "pass", "--supersede", "mechanic: dry on lift"])
        scorecard_cli(["set", str(self.d), "leaks", "warn"])
        run(["plan", str(self.d)])
        ch = self.check("leaks")
        self.assertEqual(ch["status"], "warn")
        self.assertIn("Overruled by hand: ✕ Engine from above", ch["detail"])  # still silenced ...
        shown = scorecard.display_detail(ch)
        self.assertTrue(shown.startswith("Override: photo walkthrough fail (engine from above) → pass by hand: "
                                         "mechanic: dry on lift (check now warn)"), shown)  # ... and said so
        self.assertEqual(self.shown_in_report(ch), shown)
        self.assertEqual(self.pill_in_report(ch)["reason"], "mechanic: dry on lift")

    def test_na_refused_over_a_photo_even_with_a_reason(self):
        # round 7: na would drop the red flag and hide the override (the report never renders na checks)
        for extra in ([], ["--supersede", "mechanic: not applicable"]):
            with self.assertRaises(SystemExit) as cm:
                scorecard_cli(["set", str(self.d), "oil_condition", "na", *extra])
            self.assertIn("can't be \"not applicable\"", str(cm.exception))
            self.assertIn("pending, warn or pass with --supersede", str(cm.exception))
        ch = self.check("oil_condition")
        self.assertEqual(ch["status"], "fail")
        self.assertNotIn("overrides", ch)
        # still refused while an override stands on that photo
        scorecard_cli(["set", str(self.d), "oil_condition", "pass", "--supersede", "lab sample clean"])
        with self.assertRaises(SystemExit):
            scorecard_cli(["set", str(self.d), "oil_condition", "na", "--supersede", "n/a"])
        self.assertEqual(self.check("oil_condition")["status"], "pass")
        # a check with no photo-backed concern/fail can still be na
        scorecard_cli(["set", str(self.d), "leaks", "na"])
        self.assertEqual(self.check("leaks")["status"], "na")

    def test_pending_override_row_has_the_pill(self):
        # round 7: an override to pending shows in the pending list with the "Photo overruled" pill and reason
        scorecard_cli(["set", str(self.d), "oil_condition", "pending", "--supersede", "retest after an oil change"])
        ch = self.check("oil_condition")
        self.assertEqual(ch["status"], "pending")
        tpl = inspection.scorecard.TEMPLATE.read_text(encoding="utf-8")
        self.assertIn('sevPill(c.severity) + (ovPill(c) ? " " + ovPill(c) : "")', tpl)
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        import re
        import subprocess
        fns = [re.search(r"function " + n + r"\(.*?\) \{.*?\n  \}", tpl, re.S).group(0)
               for n in ("inEffect", "overrideInEffect", "ovPill")]
        js = ("function esc(s) { return String(s); }\n" + "\n".join(fns) +
              "\nconsole.log(ovPill(" + json.dumps(ch) + "));")
        r = subprocess.run([node, "-e", js], capture_output=True, text=True, check=True)
        self.assertIn("Photo overruled", r.stdout)
        self.assertIn("(retest after an oil change)", r.stdout)

    def test_drive_notes_keeps_override_text_on_the_override(self):
        # round 6 (dn): drive_notes --apply after an override with --detail: its text never reaches the check or base
        import drive_notes
        run(["record", str(self.d), "engine_top", "--result", "concern", "--reason", "damp",
             "--photo", str(PHOTOS / "towel.jpg")])
        mech = "mechanic: dry on lift, damp was spilled washer fluid"
        scorecard_cli(["set", str(self.d), "leaks", "pass", "--detail", mech, "--supersede", "lift check"])
        self.assertNotIn(mech, self.check("leaks")["detail"] or "")
        self.drive_notes_issue(drive_notes)
        ch = self.check("leaks")
        self.assertEqual((ch["status"], ch["set_by"]), ("warn", "drive_notes"))
        self.assertNotIn(mech, ch["detail"])
        run(["plan", str(self.d)])
        ch = self.check("leaks")
        self.assertNotIn(mech, ch["detail"])
        self.assertIn("I smell something burning", ch["detail"])
        base = scorecard.load(self.d)["inspection"]["base"]["leaks"]
        self.assertNotIn(mech, json.dumps(base))
        shown = scorecard.display_detail(ch)  # active: shown from the override, with where the check is now
        self.assertIn("pass by hand: lift check (check now warn) · " + mech, shown)
        self.assertEqual(shown.count(mech), 1)
        self.assertEqual(self.shown_in_report(ch), shown)

    def test_drive_notes_quote_after_walkthrough_survives_replan(self):
        # round 6 (dn0): a quote drive_notes appends after the walkthrough segment is not cut by the next plan
        import drive_notes
        for st in ("engine_top", "under_engine"):
            run(["record", str(self.d), st, "--result", "pass", "--reason", "dry", "--photo", str(PHOTOS / "towel.jpg")])
        self.assertIn("Walkthrough: ", self.check("leaks")["detail"])
        self.drive_notes_issue(drive_notes)
        self.assertTrue(self.check("leaks")["detail"].endswith("“I smell something burning”"))
        run(["plan", str(self.d)])
        ch = self.check("leaks")
        self.assertIn("I smell something burning", ch["detail"])
        self.assertEqual(ch["detail"].count("Walkthrough: "), 1)
        self.assertEqual(inspection.strip_walkthrough("a · Walkthrough: x. y; q", "Walkthrough: x. y"), "a · q")
        self.assertEqual(inspection.strip_walkthrough("a · Walkthrough: x. y; q"), "a")  # unknown segment: as before

    def drive_notes_issue(self, drive_notes):
        """drive_notes --apply with one remark, then Claude's decision that it flags leaks (no audio, no alignment)."""
        logs = self.d / "logs"
        logs.mkdir(exist_ok=True)
        (logs / "2026-12-02_test_drive.csv").write_text(
            "wall,t_s,rpm,speed_kph\n10:00:00,0,800,0\n10:00:01,1,800,0\n10:05:00,300,2000,60\n", encoding="utf-8")
        notes = self.tmp / "notes.csv"
        notes.write_text("wall,text,label,checks,polarity,kind\n"
                         "10:02:00,I smell something burning,smell,leaks,issue,remark\n", encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()):
            drive_notes.analyze(str(self.d), str(notes), apply=True, align="none")
            drive_notes.decide(str(self.d), "10:02:00", "leaks", "warn", "smell something burning")

    def pill_in_report(self, ch):
        """The override the report's pill shows (overrideInEffect), or the Python view if node is missing."""
        node = shutil.which("node")
        act = [o for o in ch.get("overrides") or [] if not o.get("undone")]
        if not node:
            return act[-1] if act else None
        import re
        import subprocess
        tpl = inspection.scorecard.TEMPLATE.read_text(encoding="utf-8")
        fns = [re.search(r"function " + n + r"\(.*?\) \{.*?\n  \}", tpl, re.S).group(0)
               for n in ("inEffect", "overrideInEffect")]
        js = "\n".join(fns) + "\nconsole.log(JSON.stringify(overrideInEffect(" + json.dumps(ch) + ")));"
        r = subprocess.run([node, "-e", js], capture_output=True, text=True, check=True)
        return json.loads(r.stdout)

class TestReportScriptParses(Base):
    """The report is one inline script: a syntax error anywhere blanks every section (a quote typo in the
    walkthrough list did, before #15's follow-up). Needs node; skipped without it."""

    def test_rendered_report_script_is_valid_js(self):
        import re
        import subprocess
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        out = self.tmp / "r.html"
        scorecard_cli(["render", str(self.d), "--out", str(out)])
        js = re.findall(r"<script[^>]*>(.*?)</script>", out.read_text(encoding="utf-8"), re.S)[-1]
        f = self.tmp / "report.js"
        f.write_text(js, encoding="utf-8")
        r = subprocess.run([node, "--check", str(f)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr[-400:])


if __name__ == "__main__":
    unittest.main()
