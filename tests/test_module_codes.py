"""#80: trouble codes from the HS-CAN modules (UDS 19 02 <mask>, ISO 14229-1), through #78's guard and #79's
module states.

No adapter. Recorded reply: Ford's engineering tool (DET) sent 19 02 8F to module 727 and got back
59 02 CA E1 00 00 0A E1 01 00 0A 9A 89 13 0A (https://stackoverflow.com/questions/17621766/ford-can-data-and-elm327),
= U2100:00, U2101:00, B1A89:13, each status 0A. Here it is replayed from the ABS's response ID (768) as ISO-TP
frames the way an OBDLink prints them with ATH1/ATS1. Other replies (7F 19 11, cut-short frames, CAN ERROR) are
synthetic. Every verdict here is verified only against these fakes, not the car.
"""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS.parent / "tools"))
sys.path.insert(0, str(TESTS))

import make_profile as mp  # noqa: E402
import module_codes as mc  # noqa: E402
from makes import ford  # noqa: E402
from test_module_discover import Car, frames  # noqa: E402

FORD = ford.PROFILE
DET = [0x59, 0x02, 0xCA, 0xE1, 0x00, 0x00, 0x0A, 0xE1, 0x01, 0x00, 0x0A, 0x9A, 0x89, 0x13, 0x0A]
REQ = "19 028F"  # as ModuleLink sends it: service byte, space, the rest (the adapter ignores spaces)

try:
    import obd  # noqa: F401
    import serial  # noqa: F401
    HAVE_OBD = True
except ImportError:
    HAVE_OBD = False


def inventory(d, states):
    """module_inventory.json with these module states (present / no_answer)."""
    mods = {}
    for name, st in states.items():
        if st == "present":
            mods[name] = {"last_answered": "2026-12-01"}
        elif st == "no_answer":
            mods[name] = {"no_answer_at": ["2026-11-30T09:00", "2026-12-01T10:00"]}
    (Path(d) / "module_inventory.json").write_text(json.dumps({"make": "Ford", "modules": mods}))


def read(car, d=None, **kw):
    with tempfile.TemporaryDirectory() as t, contextlib.redirect_stdout(io.StringIO()):
        return mc.read_all(car, FORD, Path(d or t), **kw)


# ----------------------------------------------------------------------------------------------- decode
class Decode(unittest.TestCase):
    def test_det_capture_three_codes(self):
        mask, recs = mc.decode_records(DET[1:])
        self.assertEqual(mask, 0xCA)
        self.assertEqual([r["code"] for r in recs], ["U2100:00", "U2101:00", "B1A89:13"])
        self.assertEqual([r["dtc"] for r in recs], ["U2100", "U2101", "B1A89"])
        self.assertEqual([r["failure_type"] for r in recs], ["00", "00", "13"])
        for r in recs:  # 0A = bits 1 and 3: confirmed (stored), failed this cycle; not failing now, not pending
            self.assertEqual(r["status"], "0A")
            self.assertEqual((r["stored"], r["pending"], r["failing_now"], r["failed_this_cycle"], r["lamp"]),
                             (True, False, False, True, False))

    def test_zero_code_reply_is_a_complete_empty_list(self):
        self.assertEqual(mc.decode_records([0x02, 0xCA]), (0xCA, []))

    def test_letters_and_hex_digits(self):
        cases = {(0x01, 0x71): "P0171", (0x41, 0x45): "C0145", (0x51, 0x45): "C1145", (0x93, 0x18): "B1318",
                 (0xC1, 0x21): "U0121", (0xE1, 0x00): "U2100", (0x9A, 0x89): "B1A89"}
        for (a, b), want in cases.items():
            self.assertEqual(mc.dtc_code(a, b), want)

    def test_status_bits(self):
        f = mc.status_flags(0x8D)  # bits 0, 2, 3, 7
        self.assertEqual((f["failing_now"], f["pending"], f["stored"], f["lamp"], f["failed_this_cycle"]),
                         (True, True, True, True, False))

    def test_profile_form(self):
        _, recs = mc.decode_records([0x02, 0xFF, 0x51, 0x45, 0x1C, 0x08], form="{code}-{ft}")
        self.assertEqual(recs[0]["code"], "C1145-1C")

    def test_malformed_replies_raise_never_a_partial_list(self):
        for data in ([], [0x02], [0x01, 0xCA], DET[1:-1], DET[1:] + [0x00], [0x02, 0xCA, 0x01, 0x71]):
            with self.subTest(data=data), self.assertRaises(ValueError):
                mc.decode_records(data)

    def test_descriptions_only_for_generic_codes(self):
        self.assertIn("Anti-Lock Brake", mc.describe("U0121"))
        self.assertIn("Lean", mc.describe("P0171"))
        for code in ("B1A89", "C1145", "U2100", "B1318", "P1450"):
            self.assertEqual(mc.describe(code), mc.NOT_LOOKED_UP, code)


class FordProfile(unittest.TestCase):
    def test_ford_values_live_in_the_ford_profile(self):
        self.assertEqual(FORD.dtc_mask, "8F")
        self.assertEqual(FORD.dtc_form, "{code}:{ft}")
        self.assertIn("stackoverflow.com/questions/17621766", FORD.dtc_source)
        self.assertEqual(mc.request_for(FORD), "1902" + "8F")

    def test_bad_dtc_fields_rejected(self):
        from test_make_profile import dummy_profile
        for kw in ({"dtc_mask": "8"}, {"dtc_mask": "8FF"}, {"dtc_mask": "zz"}, {"dtc_mask": "8f"},
                   {"dtc_mask": "8F", "services": ("22",)}, {"dtc_form": "{code}"}, {"dtc_form": "{code}{x}"},
                   {"dtc_form": "{code}\r{ft}"}, {"dtc_mask": "00"}, {"dtc_mask": "04"}, {"dtc_mask": "08"},
                   {"dtc_mask": "0C"}, {"dtc_mask": "01"}, {"dtc_form": "{code.__class__}{code}{ft}"},
                   {"dtc_form": "{code}{ft}{code.__class__.__mro__}"}, {"dtc_form": "{code}|{ft}{code!r}"},
                   {"dtc_form": "{code}|{ft}"}, {"dtc_form": "{code}`{ft}"}, {"dtc_form": "{code}{{x}}{ft}"},
                   {"dtc_form": "{code}{ft:>4}"}, {"dtc_form": "{code}{ft!s}"}, {"dtc_form": "{code}{code}{ft}"},
                   {"dtc_form": "{code}{0}{ft}"}, {"dtc_form": "{code}{ft"}):
            svc = kw.pop("services", ("22", "1902"))
            with self.subTest(kw=kw), self.assertRaises(mp.ProfileError):
                mp.validate(dummy_profile(services=svc, **kw))
        mp.validate(dummy_profile(services=("22", "1902"), dtc_mask="FF"))
        mp.validate(dummy_profile(services=("22", "1902"), dtc_mask="0D", dtc_form="{code}-{ft}"))
        mp.validate(dummy_profile(services=("22", "1902"), dtc_mask="8F", dtc_form="{code} {ft}"))

    def test_no_mask_no_read(self):
        from test_make_profile import dummy_profile
        p = dummy_profile(services=("22",))
        res = mc.read_all(Car({}), p, Path(tempfile.gettempdir()))
        self.assertFalse(res["read"])
        self.assertIn("doesn't name a module code read", res["reason"])

    def test_guard_still_refuses_clear_and_length_prefix(self):
        for req in ("14FFFFFF", "1902", "19028F00", "0319028F", "1904", "190A"):
            self.assertIsNotNone(mp.guard(FORD, "HS-CAN", "760", req), req)
        self.assertIsNone(mp.guard(FORD, "HS-CAN", "760", "19028F"))


# ----------------------------------------------------------------------------------------------- one module
class OneModule(unittest.TestCase):
    def result(self, lines, more=None):
        car = Car({"760": {REQ: lines}}, more=more)
        with mp.ModuleLink(car, FORD) as link:
            r = mc.read_module(link, FORD.module("ABS"), FORD)
        self.assertIn(REQ, car.sent)
        return r

    def test_det_capture_from_abs_multi_frame(self):
        r = self.result(frames("768", DET))
        self.assertEqual(r["result"], "codes")
        self.assertEqual([c["code"] for c in r["codes"]], ["U2100:00", "U2101:00", "B1A89:13"])
        self.assertEqual(r["stored"], ["U2100:00", "U2101:00", "B1A89:13"])
        self.assertEqual(r["pending"], [])
        self.assertEqual(r["failing_now"], [])
        self.assertEqual(r["availability_mask"], "CA")

    def test_zero_codes_is_no_codes(self):
        r = self.result(["768 03 59 02 CA"])
        self.assertEqual(r["result"], "no_codes")
        self.assertEqual(r["codes"], [])

    def test_unsupported_service(self):
        for nrc in ("11", "12", "31"):
            r = self.result([f"768 03 7F 19 {nrc}"])
            self.assertEqual(r["result"], "unsupported", nrc)
            self.assertIn("doesn't support the UDS code read", r["result_text"])

    def test_never_no_codes_when_unread(self):
        cut = frames("768", DET)[:-1]  # last consecutive frame lost
        bad_seq = [frames("768", DET)[0], frames("768", DET)[2]]
        cases = {"no_answer": [["NO DATA"], ["SEARCHING...", "NO DATA"], ["760 03 59 02 CA"], ["7E8 03 59 02 CA"]],
                 "unreadable": [cut, bad_seq, ["768 06 59 02 CA"], ["768 04 59 02 CA 01"], ["768 03 59 01 CA"],
                                ["768 02 7F 19"],
                                ["768 07 59 02 CA 01 71 00 08", "768 03 59 02 CA"]],
                 "refused": [["768 03 7F 19 22"], ["768 03 7F 19 7F"]],
                 "adapter_error": [["CAN ERROR"], ["BUS ERROR"], ["BUFFER FULL"], ["?"], [],
                                   ["768 03 59 02 CA", "CAN ERROR"], frames("768", DET) + ["BUFFER FULL"]]}
        for want, replies in cases.items():
            for lines in replies:
                with self.subTest(lines=lines):
                    r = self.result(lines)
                    self.assertEqual(r["result"], want)
                    self.assertFalse(mc.readable(r))
                    self.assertEqual(r["codes"], [])
                    self.assertNotIn("no codes", r["result_text"].lower().replace("not “no codes”", ""))

    def test_busy_then_answer(self):
        r = self.result(["768 03 7F 19 78"], more=["768 03 59 02 CA"])
        self.assertEqual(r["result"], "no_codes")


# ----------------------------------------------------------------------------------------------- all modules
class AllModules(unittest.TestCase):
    def test_present_and_unknown_asked_no_answer_skipped(self):
        car = Car({"760": {REQ: frames("768", DET)}, "737": {REQ: ["73F 03 7F 19 11"]}})
        with tempfile.TemporaryDirectory() as d:
            inventory(d, {"ABS": "present", "RCM": "present", "HCM": "no_answer"})
            res = read(car, d)
        asked = car.headers()
        self.assertNotIn("734", asked)  # HCM: no_answer on 2+ dates
        ids = {m.request_id for m in FORD.modules} - {"734"}  # both buses (#81)
        self.assertEqual(asked, ids | {"7DF"})  # every other module, including unknown ones; then 7DF on restore
        self.assertEqual(res["modules"]["HCM"]["result"], "not_asked")
        self.assertEqual(res["modules"]["ABS"]["result"], "codes")
        self.assertEqual(res["modules"]["RCM"]["result"], "unsupported")
        self.assertEqual(res["modules"]["OCSM"]["result"], "no_answer")
        self.assertTrue(res["restored"])
        self.assertEqual(car.sh, "7DF")
        self.assertFalse(car.h1)
        self.assertIsNone(car.cra)

    def test_all_asks_no_answer_too(self):
        car = Car({})
        with tempfile.TemporaryDirectory() as d:
            inventory(d, {"HCM": "no_answer"})
            res = read(car, d, all_=True)
        self.assertIn("734", car.headers())
        self.assertEqual(res["modules"]["HCM"]["result"], "no_answer")

    def test_only_the_code_read_is_sent(self):
        car = Car({})
        read(car)
        mod = [c for c in car.sent if not c.startswith(("AT", "ST"))]
        self.assertTrue(mod)
        self.assertEqual(set(mod), {REQ})
        self.assertFalse(any(c.startswith(("14", "04", "10", "27", "31", "2E", "2F")) for c in car.sent))

    def test_link_built_before_any_byte(self):
        car = Car({})
        bad = mp.MakeProfile(**{**FORD.__dict__, "services": ("22", "1902", "14")})
        with self.assertRaises(mp.ProfileError):
            mc.read_all(car, bad, Path(tempfile.gettempdir()))
        self.assertEqual(car.sent, [])

    def test_wrong_protocol_nothing_asked(self):
        car = Car({}, protocol="7")
        res = read(car)
        self.assertEqual([c for c in car.sent if c.startswith(("ATSH", "19"))], ["ATSH 7DF"])
        self.assertIn("protocol", res["error"])
        self.assertTrue(all(m["result"] == "not_asked" for m in res["modules"].values()))

    def test_restore_failure_reported(self):
        class Stuck(Car):
            def cmd(self, c, wait=5.0):
                return ["?"] if c == "ATSH 7DF" else super().cmd(c, wait)
        res = read(Stuck({}))
        self.assertFalse(res["restored"])
        md = "\n".join(mc.markdown(res))
        self.assertIn("Adapter restored: NO", md)
        self.assertIn("unplug and replug", md.lower())

    def test_setup_failure_stops_and_restores(self):
        class NoCra(Car):
            def cmd(self, c, wait=5.0):
                return ["?"] if c.startswith("ATCRA ") else super().cmd(c, wait)
        car = NoCra({})
        res = read(car)
        self.assertIn("setup", res["error"])
        self.assertTrue(all(not mc.readable(m) for m in res["modules"].values()))
        self.assertEqual(car.sh, "7DF")

    def test_ctrl_c_mid_read(self):
        car = Car({"760": {REQ: KeyboardInterrupt}})
        res = read(car)
        self.assertTrue(res["interrupted"])
        self.assertTrue(res["restored"])
        self.assertEqual(res["modules"]["ABS"]["result"], "not_asked")
        self.assertEqual(res["modules"]["PCM"]["result"], "no_answer")


# ----------------------------------------------------------------------------------------------- reports
class Report(unittest.TestCase):
    def res(self):
        car = Car({"760": {REQ: frames("768", DET)}, "737": {REQ: ["73F 03 7F 19 11"]},
                   "720": {REQ: ["728 03 59 02 CA"]}, "765": {REQ: ["CAN ERROR"]}})
        return read(car)

    def test_markdown_rows_by_module(self):
        res = self.res()
        md = "\n".join(mc.markdown(res))
        self.assertIn("## Module codes", md)
        self.assertIn("| ABS | 760 / 768 | 3 codes | U2100:00, U2101:00, B1A89:13 | — | — |", md)
        self.assertIn("| IPC-HS | 720 / 728 | no codes |", md)
        self.assertIn("| RCM | 737 / 73F | doesn't support the UDS code read (7F 19 11) | unknown | unknown | unknown |", md)
        self.assertIn("| OCSM | 765 / 76D | couldn't read: adapter error (CAN ERROR) | unknown | unknown | unknown |",
                      md)
        self.assertIn("| ABS | B1A89:13 | 0A | yes | no | no | no | description not looked up |", md)
        self.assertIn("Couldn't read", md)
        self.assertIn("not “no codes”", md)
        self.assertIn("dbcutility.com/blog/uds-dtc-0x19-status-byte", md)
        self.assertIn("explicit approval", md)
        for line in md.splitlines():  # nothing the engine-code parsers would pick up
            self.assertFalse(line.strip().startswith(("Stored", "Pending", "Permanent", "MIL")), line)

    def test_json_under_module_names(self):
        rec = mc.record(self.res())
        self.assertEqual(rec["request"], "19 02 8F")
        self.assertEqual(rec["modules"]["ABS"]["stored"], ["U2100:00", "U2101:00", "B1A89:13"])
        self.assertEqual(rec["modules"]["ABS"]["codes"][2]["description"], mc.NOT_LOOKED_UP)
        self.assertEqual(rec["modules"]["IPC-HS"]["result"], "no_codes")
        self.assertEqual(rec["modules"]["RCM"]["result"], "unsupported")
        self.assertEqual(rec["modules"]["OCSM"]["result"], "adapter_error")
        self.assertEqual(rec["modules"]["OCSM"]["stored"], None)  # unknown, not []
        self.assertTrue(rec["adapter_restored"])
        self.assertIn("OCSM", rec["unread"])
        json.dumps(rec)

    def test_no_profile_says_not_read(self):
        res = {"read": False, "reason": "no make profile for this car"}
        md = "\n".join(mc.markdown(res))
        self.assertIn("not read", md)
        self.assertIn("unknown", md)


# ----------------------------------------------------------------------------------------------- scan
def _fake_obd_classes():
    import test_scan_data as ts

    class NoConnect(ts.FakeOBD):
        def is_connected(self):
            return False

        def status(self):
            return "Not Connected"

    class MidCrash(ts.FakeOBD):
        def query(self, cmd, force=False):
            if cmd.command[:2] == b"06":
                raise RuntimeError("boom")
            return super().query(cmd, force)
    return NoConnect, MidCrash


if HAVE_OBD:
    NoConnect, MidCrash = _fake_obd_classes()


def without_section(md):
    out, skip = [], False
    for line in md.splitlines(keepends=True):
        if line.startswith("## "):
            skip = line.startswith("## Module codes")
        if not skip:
            out.append(line)
    return "".join(out)


def norm(text):
    import re
    return re.sub(r"\d{4}-\d{2}-\d{2}[_T]\d{2}:?\d{2}", "STAMP", text)


@unittest.skipUnless(HAVE_OBD, "needs the repo venv (python-OBD, pyserial)")
class ScanWithModules(unittest.TestCase):
    """obd_tool scan --modules: the module section sits after the engine codes; engine output is unchanged."""

    def run_scan(self, modules, profile_md="- Make: Ford\n", answers=None, stuck=False, obd_cls=None, **car_kw):
        import obd_tool
        import test_scan_data as ts

        class ScanCar(Car):
            port, baud = "/dev/fake", 115200

            def close(self):
                pass

            def cmd(self, c, wait=5.0):
                if stuck and c == "ATSH 7DF":
                    self.sent.append(c)
                    return ["?"]
                if c in ts.ELM and c != "0100":
                    self.sent.append(c)
                    return list(ts.ELM[c])
                return super().cmd(c, wait)

        car = ScanCar(answers or {"760": {REQ: frames("768", DET)}}, **car_kw)
        with tempfile.TemporaryDirectory() as t:
            (Path(t) / "profile.md").write_text(profile_md)
            with mock.patch.object(obd_tool, "open_adapter", lambda *a, **k: car), \
                    mock.patch.object(obd_tool, "OUT", Path(t) / "scans"), \
                    mock.patch("obd.OBD", obd_cls or ts.FakeOBD), contextlib.redirect_stdout(io.StringIO()):
                obd_tool.scan(modules=modules)
            md = next((Path(t) / "scans").glob("scan_*.md"))
            return md.read_text(encoding="utf-8"), json.loads(md.with_suffix(".json").read_text()), car

    def test_module_section_and_json(self):
        md, rec, car = self.run_scan(True)
        plain, prec, _ = self.run_scan(False)
        self.assertIn("## Module codes", md)
        self.assertIn("| ABS | 760 / 768 | 3 codes |", md)
        self.assertLess(md.index("Permanent"), md.index("## Module codes"))
        self.assertLess(md.index("## Module codes"), md.index("## Readiness"))
        self.assertEqual(norm(without_section(md)), norm(plain))  # engine output byte-for-byte the same
        self.assertEqual(rec["module_codes"]["modules"]["ABS"]["stored"], ["U2100:00", "U2101:00", "B1A89:13"])
        self.assertEqual(json.loads(norm(json.dumps({k: v for k, v in rec.items() if k != "module_codes"}))),
                         json.loads(norm(json.dumps(prec))))
        self.assertNotIn("module_codes", prec)
        self.assertEqual(car.sh, "7DF")

    def test_engine_codes_saved_when_modules_or_python_obd_fail(self):
        import test_scan_data as ts

        class NoConnect(ts.FakeOBD):
            def is_connected(self):
                return False

            def status(self):
                return "Not Connected"

        class Crash(ts.FakeOBD):
            def __init__(self, *a, **k):
                raise RuntimeError("port busy")

        cases = {"stuck restore": dict(modules=True, stuck=True, obd_cls=NoConnect),
                 "no connect": dict(modules=True, obd_cls=NoConnect),
                 "no connect, plain scan": dict(modules=False, obd_cls=NoConnect),
                 "python-obd crash": dict(modules=True, obd_cls=Crash)}
        for name, kw in cases.items():
            with self.subTest(name):
                md, rec, car = self.run_scan(**kw)
                self.assertEqual(rec["not_read"], ["readiness", "pids", "freeze_frame", "mode06"])
                self.assertIn("Stored (confirmed)   PCM: P0430, P0457; TCM: P0700, P0731, P0741", md)
                self.assertEqual(rec["codes"]["stored"], ["P0430", "P0457", "P0700", "P0731", "P0741"])
                section = md.split("## Readiness monitors & live snapshot", 1)[1].split("## Raw DTC", 1)[0]
                self.assertIn("couldn't read", section)
                self.assertNotIn("none", section.lower())
                self.assertEqual(rec["readiness"], {})
                self.assertIn("## Raw DTC replies", md)
                if kw.get("stuck"):
                    self.assertIn("Adapter restored: NO", md)
                    self.assertFalse(rec["module_codes"]["adapter_restored"])
                    self.assertIn("unplug and replug", section)

    def test_not_read_mid_crash_and_full_read(self):
        md, rec, _ = self.run_scan(True, obd_cls=MidCrash)
        self.assertEqual(rec["not_read"], ["mode06"])
        self.assertTrue(rec["readiness"])  # read before the crash
        self.assertIn("couldn't read: python-obd stopped", md)
        for modules in (True, False):
            _, rec, _ = self.run_scan(modules)
            self.assertNotIn("not_read", rec)

    def test_no_profile(self):
        md, rec, car = self.run_scan(True, profile_md="- Make: Toyota\n")
        self.assertIn("Module codes: not read", md)
        self.assertFalse(rec["module_codes"]["read"])
        self.assertFalse(any(c.startswith("19") for c in car.sent))


if __name__ == "__main__":
    unittest.main()


# ----------------------------------------------------------------------------------------------- not_read readers
@unittest.skipUnless(HAVE_OBD, "needs the repo venv (python-OBD, pyserial)")
class NotReadReaders(unittest.TestCase):
    """A scan saved after python-OBD was skipped or crashed must not downgrade decided checks (#80 review 2)."""
    STEM = "scan_2026-12-02_0900"

    def saved(self, d, **kw):
        md, rec, _ = ScanWithModules().run_scan(**kw)
        (d / "scans").mkdir(parents=True, exist_ok=True)
        (d / "scans" / f"{self.STEM}.md").write_text(md, encoding="utf-8")
        rec["file"] = self.STEM
        (d / "scans" / f"{self.STEM}.json").write_text(json.dumps(rec), encoding="utf-8")
        return d / "scans" / f"{self.STEM}.md"

    def fill(self, d, scan_p, decided):
        import scorecard
        sc = {"vehicle": {}, "listing": {}, "checks": [scorecard.new_check(r) for r in scorecard.STANDARD_CHECKS]}
        C = scorecard.check_map(sc)
        for cid, (st, val) in decided.items():
            scorecard.setc(C[cid], st, val, "earlier scan")
        (d / "scorecard.json").write_text(json.dumps(sc), encoding="utf-8")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            scorecard.cmd_fill_obd(mock.Mock(dir=str(d), scan=str(scan_p), log=None))
        return scorecard.check_map(json.loads((d / "scorecard.json").read_text())), out.getvalue()

    DECIDED = {"catalyst_b2": ("fail", "0.900 / 0.750"), "catalyst_b1": ("pass", "0.300 / 0.750"),
               "evap": ("fail", "fail"), "cam_timing": ("pass", "0.5–1.0° error"), "misfires": ("pass", "0 / 0"),
               "readiness": ("pass", "8/8 complete"), "mil_off": ("pass", "off"),
               "codes_not_cleared": ("pass", "1,200 mi · 60 warm-ups")}

    def test_fill_obd_keeps_decided_checks_when_nothing_was_read(self):
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            C, out = self.fill(d, self.saved(d, modules=True, obd_cls=NoConnect), self.DECIDED)
            for cid, (st, val) in self.DECIDED.items():
                self.assertEqual((C[cid]["status"], C[cid]["value"]), (st, val), cid)
                self.assertIn("couldn't read", C[cid]["scan_note"], cid)
                self.assertIn("kept previous result", C[cid]["scan_note"], cid)
            self.assertIn("Mode 06", C["catalyst_b2"]["scan_note"])
            self.assertEqual(C["stored_codes"]["status"], "fail")  # engine codes were read: still used
            self.assertIn("kept:", out)
            self.assertNotIn("banks", json.loads((d / "scorecard.json").read_text())["vehicle"])

    def test_fill_obd_mid_crash_keeps_mode06_checks_only(self):
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            C, _ = self.fill(d, self.saved(d, modules=True, obd_cls=MidCrash), self.DECIDED)
            for cid in ("catalyst_b2", "catalyst_b1", "evap", "cam_timing", "misfires"):
                self.assertEqual(C[cid]["status"], self.DECIDED[cid][0], cid)
            self.assertEqual(C["mil_off"]["status"], "fail")  # readiness was read: the fake's MIL is on
            self.assertNotIn("scan_note", C["mil_off"])

    def test_md_only_scan_keeps_not_read(self):
        """#80 review 4: with the .json gone, load_scan and scan_data convert recover not_read from the .md."""
        import scan_data as sd
        cases = [(NoConnect, list(sd.OBD_SECTIONS)), (MidCrash, ["mode06"]), (None, None)]
        for cls, want in cases:
            with self.subTest(obd=getattr(cls, "__name__", "full read")), tempfile.TemporaryDirectory() as t:
                d = Path(t)
                md, rec, _ = ScanWithModules().run_scan(modules=True, obd_cls=cls)
                self.assertEqual(rec.get("not_read"), want)
                p = d / "scans" / f"{self.STEM}.md"
                p.parent.mkdir()
                p.write_text(md, encoding="utf-8")   # no .json twin
                self.assertEqual(sd.load_scan(p)["not_read"], want or [])
                self.assertEqual(sd.from_markdown(md).get("not_read"), want)
                if want is None:
                    self.assertNotIn(sd.NOT_READ_LINE, md)   # a full read's .md is unchanged
                with contextlib.redirect_stdout(io.StringIO()):
                    sd.convert([str(p)])
                self.assertEqual(json.loads(p.with_suffix(".json").read_text()).get("not_read"), want)

    def test_md_legacy_couldnt_read_line_is_every_section(self):
        import scan_data as sd
        md = ("# Scan 2026-12-02_0900\n\n## Readiness monitors & live snapshot\n"
              "python-obd could not connect (Not Connected); raw results above still valid. Readiness, freeze "
              "frame and Mode 06: couldn't read.\n")
        self.assertEqual(sd.from_markdown(md)["not_read"], list(sd.OBD_SECTIONS))

    def test_clear_check_says_couldnt_read(self):
        import clear_check as cc
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            p = self.saved(d, modules=True, obd_cls=NoConnect)
            v = cc.verdict(*cc.pick(p))
            self.assertEqual(v["verdict"], "unknown")
            self.assertEqual(v["status"], "pending")
            self.assertIn("couldn't read", v["text"]["buyer"])
            self.assertIn("adapter/read failure", v["text"]["buyer"])
            self.assertNotIn("doesn't report", v["text"]["buyer"])
            self.assertTrue(any("couldn't read" in e for e in v["evidence"]))

    def test_load_scan_defaults_not_read(self):
        import scan_data as sd
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            p = self.saved(d, modules=False)
            self.assertEqual(sd.load_scan(p)["not_read"], [])
            self.assertEqual(sd.not_read(sd.load_scan(p)), set())
