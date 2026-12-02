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

    def test_prior_warn_kept(self):
        sc = self.sc()
        scorecard.check_map(sc)["brakes"].update(status="warn", detail="Driver felt a pulse")
        sc["inspection"]["prior"]["brakes"] = {"status": "warn", "value": None, "detail": "Driver felt a pulse"}
        (self.d / "scorecard.json").write_text(json.dumps(sc), encoding="utf-8")
        run(["record", str(self.d), "brake_rotor", "--result", "pass", "--reason", "smooth rotor", "--photo", str(PHOTOS / "tread.jpg")])
        self.assertEqual(self.check("brakes")["status"], "warn")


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

    def test_weak_spot_alone_never_passes(self):
        sc = self.sc()
        sc["model_issues"].append({"area": "Strut mounts", "problem": "Cracked rubber", "signs": "Clunk",
                                   "inspect": {"check": "steering_suspension", "zone": "outside", "ask": "Photo", "look_for": "x"}})
        (self.d / "scorecard.json").write_text(json.dumps(sc), encoding="utf-8")
        run(["plan", str(self.d)])
        self.rec("issue_strut_mounts", "pass", "rubber intact")
        self.assertEqual(self.check("steering_suspension")["status"], "pending")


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


if __name__ == "__main__":
    unittest.main()
