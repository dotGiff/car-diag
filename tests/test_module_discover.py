"""#79: which modules answer on the default bus (Ford: HS-CAN), through #78's make profile and module guard.

No adapter: a stateful fake answers per header (ATSH) the way an OBDLink prints with ATS1/ATH1. Reply shapes:
`62 F1 88 <ASCII>` (ISO 14229 read data by identifier, Ford software part number), `7E 00` (tester present),
`7F 22 31` / `7F 22 78`. The part numbers below are made up in Ford's format, not read from the car: every
verdict here is verified only against the fake.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parent.parent / "tools"
sys.path.insert(0, str(TOOLS))

import make_profile as mp  # noqa: E402
import module as modcmd  # noqa: E402
import module_discover as md  # noqa: E402
from makes import ford  # noqa: E402

FORD = ford.PROFILE


def frames(rid, payload):
    """ISO-TP frames as the adapter prints them (ATH1, ATS1) for one reply payload from response ID rid."""
    if len(payload) <= 7:
        return [f"{rid} {len(payload):02X} " + " ".join(f"{b:02X}" for b in payload)]
    out = [f"{rid} 1{len(payload) >> 8:X} {len(payload) & 0xFF:02X} " + " ".join(f"{b:02X}" for b in payload[:6])]
    rest, seq = payload[6:], 1
    while rest:
        out.append(f"{rid} 2{seq & 0xF:X} " + " ".join(f"{b:02X}" for b in rest[:7]))
        rest, seq = rest[7:], seq + 1
    return out


def f188(rid, text):
    return frames(rid, [0x62, 0xF1, 0x88] + list(text.encode("ascii")))


class Car:
    """Stateful fake adapter. answers[request_id][request] = reply lines (or a callable/exception) on HS-CAN;
    ms[request_id][request] the same on MS-CAN (after STP 53, #81). Tracks the header, receive filter, headers-on
    state and the bus (STP 53 / STP 33, STPR prints 53 / 33, as the OBDLink FRPM 8.6 says) so a test can see what
    the next tool inherits. stp53: the reply to STP 53 (["?"] = an adapter without MS-CAN). stp53_takes=False:
    STP 53 says OK but the adapter stays on HS-CAN (STPR keeps printing 33). st_unknown: a plain ELM327 clone,
    every ST command answers "?" and changes nothing."""

    def __init__(self, answers=None, more=None, protocol="6", ms=None, stp53=("OK",), stp53_takes=True,
                 st_unknown=False):
        self.answers = answers or {}
        self.ms = ms or {}
        self.stp53 = list(stp53)
        self.stp53_takes, self.st_unknown = stp53_takes, st_unknown
        self.more_lines = list(more or [])
        self.protocol = protocol
        self.sent = []
        self.sh, self.cra, self.h1 = "7DF", None, False
        self.bus = "33"

    def cmd(self, c, wait=5.0):
        self.sent.append(c)
        if c == "ATZ":
            self.sh, self.cra, self.h1 = "7DF", None, False
            return ["ELM327 v1.4b"]
        if c.startswith("ATSH "):
            self.sh = c[5:]
            return ["OK"]
        if c.startswith("ATCRA"):
            self.cra = c[6:] or None
            return ["OK"]
        if c in ("ATH1", "ATH0"):
            self.h1 = c == "ATH1"
            return ["OK"]
        if c == "ATDPN":
            return [self.protocol]
        if c.startswith("ST") and self.st_unknown:
            return ["?"]
        if c == "STP 53":
            if self.stp53 == ["OK"] and self.stp53_takes:
                self.bus = "53"
            return list(self.stp53)
        if c == "STP 33":
            self.bus = "33"
            return ["OK"]
        if c == "STPR":
            return [self.bus]
        if c.startswith(("AT", "ST")):
            return ["OK"]
        if c == "0100":  # functional request: only works on HS-CAN with the default header and no receive filter
            if self.sh != "7DF" or self.cra or self.bus != "33":
                return ["NO DATA"]
            return ["7E8 06 41 00 BE 3F A8 13"] if self.h1 else ["41 00 BE 3F A8 13"]
        r = (self.answers if self.bus == "33" else self.ms).get(self.sh, {}).get(c)
        if isinstance(r, BaseException) or (isinstance(r, type) and issubclass(r, BaseException)):
            raise r
        return list(r) if r is not None else ["NO DATA"]

    def more(self, wait=1.0):
        out, self.more_lines = self.more_lines, []
        return out

    def headers(self):
        return {c[5:] for c in self.sent if c.startswith("ATSH ")}


CANDIDATES = {m.request_id for m in FORD.modules}  # both buses (#81); IPC and APIM share an ID across them
N_CANDIDATES = len(FORD.modules)
PCM_PN = "CE5A-12A650-AXB"
ABS_PN = "AE53-2C219-AE"


def fusion(**extra):
    a = {"7E0": {"22 F188": f188("7E8", PCM_PN)},
         "760": {"22 F188": f188("768", ABS_PN)},
         "720": {"22 F188": ["728 03 7F 22 31"], "3E 00": ["728 02 7E 00"]},  # refuses F188, answers 3E
         "737": {"22 F188": ["73F 03 7F 22 31"], "3E 00": ["73F 03 7F 3E 12"]}}  # negative only: no answer
    a.update(extra)
    return a


def run(car, d, **kw):
    with mock.patch("builtins.print"):
        return md.run(car, FORD, d, today="2026-12-02", stamp="2026-12-02_1000", chosen_by="test", **kw)


# ----------------------------------------------------------------------------------------------- profile
class FordCandidateTable(unittest.TestCase):
    def test_issue_table_in_the_ford_profile(self):
        want = {"PCM": ("7E0", "7E8", "checked"), "ABS": ("760", "768", "seen"), "IPC-HS": ("720", "728", "seen"),
                "RCM": ("737", "73F", "reported"), "OCSM": ("765", "76D", "reported"),
                "PSCM": ("730", "738", "reported"), "TCM": ("7E1", "7E9", "unknown"),
                "APIM-HS": ("7D0", "7D8", "reported"), "HCM": ("734", "73C", "reported")}
        got = {m.name: (m.request_id, m.response_id, m.confidence) for m in FORD.modules if m.bus == "HS-CAN"}
        self.assertEqual(got, want)
        for m in FORD.modules:
            self.assertEqual(m.presence_did, "F188", m.name)
            self.assertTrue(m.source, m.name)
        mp.validate(FORD)

    def test_presence_reads_pass_the_core_guard_and_nothing_wider(self):
        for m in FORD.modules:
            self.assertIsNone(mp.guard(FORD, m.bus, m.request_id, "22F188"))
            self.assertIsNone(mp.guard(FORD, m.bus, m.request_id, "3E00"))
            self.assertIsNotNone(mp.guard(FORD, m.bus, m.request_id, "1003"))   # session change: core-blocked
            self.assertIsNotNone(mp.guard(FORD, m.bus, m.request_id, "3E80"))   # suppress-reply bit: not allowed
            self.assertIsNotNone(mp.guard(FORD, m.bus, m.request_id, "22F190"))  # DID not named for discovery


# ----------------------------------------------------------------------------------------------- discovery
class Discovery(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_only_candidate_ids_are_addressed(self):
        car = Car(fusion())
        run(car, self.d)
        self.assertEqual(car.headers(), CANDIDATES | {"7DF"})  # 7DF = the restore
        requests = [c for c in car.sent if not c.startswith(("AT", "ST")) and c != "0100"]
        self.assertEqual(set(requests), {"22 F188", "3E 00"})

    def test_list_names_address_answer_and_part_number(self):
        res = md.discover(Car(fusion()), FORD)
        by = {r["module"]: r for r in res["results"]}
        self.assertEqual(by["PCM"]["status"], "answered")
        self.assertEqual(by["PCM"]["part_number"], PCM_PN)
        self.assertEqual(by["PCM"]["answered_by"], "22 F188")
        self.assertEqual(by["ABS"]["part_number"], ABS_PN)
        self.assertEqual((by["IPC-HS"]["status"], by["IPC-HS"]["answered_by"], by["IPC-HS"]["part_number"]),
                         ("answered", "3E 00", None))
        for name in ("OCSM", "PSCM", "TCM", "APIM-HS", "HCM"):
            self.assertEqual(by[name]["status"], "no answer", name)
            self.assertIsNone(by[name]["part_number"])
        self.assertTrue(res["restored"])

    def test_printed_list(self):
        with mock.patch("builtins.print") as p:
            md.run(Car(fusion()), FORD, self.d, today="2026-12-02", stamp="2026-12-02_1000")
        out = "\n".join(" ".join(map(str, c.args)) for c in p.call_args_list)
        self.assertRegex(out, r"PCM\s+7E0/7E8\s+answered\s+" + PCM_PN)
        self.assertRegex(out, r"HCM\s+734/73C\s+no answer")

    def test_negative_reply_from_own_id_is_answered_refused_without_part_number(self):
        # Only that module transmits from its response ID, so a 7F proves it is there (coordinator, #79).
        # It proves no part number. Both probes are tried first; the F188 NRC is the one shown.
        by = {r["module"]: r for r in md.discover(Car(fusion()), FORD)["results"]}
        self.assertEqual(by["RCM"]["status"], "answered (refused: NRC 31)")
        self.assertIsNone(by["RCM"]["part_number"])
        self.assertIn("7F 31", by["RCM"]["detail"])
        self.assertIn("7F 12", by["RCM"]["detail"])

    def test_refused_module_counts_as_present_in_inventory(self):
        with tempfile.TemporaryDirectory() as d:
            run(Car(fusion()), Path(d))
            inv = json.loads((Path(d) / md.INVENTORY_FILE).read_text())["modules"]["RCM"]
            self.assertEqual((inv["status"], inv["confidence"], inv["part_number"]),
                             ("answered (refused: NRC 31)", "checked on this car", None))
            self.assertIn("RCM", [m.name for m in md.present_modules(Path(d), FORD)])

    def test_cut_short_or_malformed_7f_is_no_answer(self):
        for lines in (["73F 03 7F 22"], ["73F 02 7F 22"], ["73F 01 7F"]):
            with self.subTest(lines):
                car = Car({"737": {"22 F188": lines, "3E 00": lines}})
                by = {r["module"]: r for r in md.discover(car, FORD)["results"]}
                self.assertEqual(by["RCM"]["status"], "no answer")

    def test_7f_from_another_id_is_no_answer(self):
        car = Car({"737": {"22 F188": ["768 03 7F 22 31"], "3E 00": ["768 03 7F 3E 12"]}})
        by = {r["module"]: r for r in md.discover(car, FORD)["results"]}
        self.assertEqual(by["RCM"]["status"], "no answer")

    def test_silence_is_no_answer_never_absent(self):
        res = md.discover(Car({}), FORD)
        for r in res["results"]:
            self.assertEqual(r["status"], "no answer")
            self.assertNotIn("absent", json.dumps(r))

    def test_3e_tried_once_only_after_f188_got_no_positive_reply(self):
        car = Car(fusion())
        md.discover(car, FORD)
        seq = [c for c in car.sent if c in ("22 F188", "3E 00") or c.startswith("ATSH")]
        self.assertEqual(seq[:2], ["ATSH 7E0", "22 F188"])  # PCM answered: no 3E 00
        self.assertNotIn("3E 00", seq[1:seq.index("ATSH 760")])
        self.assertEqual(car.sent.count("3E 00"), N_CANDIDATES - 2)

    def test_wrong_id_reply_does_not_count(self):
        car = Car({"765": {"22 F188": f188("7E8", PCM_PN), "3E 00": ["738 02 7E 00"]}})
        by = {r["module"]: r for r in md.discover(car, FORD)["results"]}
        self.assertEqual(by["OCSM"]["status"], "no answer")
        self.assertIsNone(by["OCSM"]["part_number"])

    def test_bad_3e_reply_does_not_count(self):
        car = Car({"765": {"3E 00": ["76D 02 7E 01"]}})
        by = {r["module"]: r for r in md.discover(car, FORD)["results"]}
        self.assertEqual(by["OCSM"]["status"], "no answer")

    def test_busy_waits_for_the_real_reply(self):
        car = Car({"760": {"22 F188": ["768 03 7F 22 78"]}}, more=f188("768", ABS_PN))
        by = {r["module"]: r for r in md.discover(car, FORD)["results"]}
        self.assertEqual((by["ABS"]["status"], by["ABS"]["part_number"]), ("answered", ABS_PN))

    def test_busy_forever_is_no_answer(self):
        car = Car({"760": {"22 F188": ["768 03 7F 22 78"], "3E 00": ["768 03 7F 3E 78"]}})
        with mock.patch.object(mp, "PENDING_WAIT", 0.05):
            by = {r["module"]: r for r in md.discover(car, FORD)["results"]}
        self.assertEqual(by["ABS"]["status"], "no answer")

    def test_part_number_padding_and_binary(self):
        self.assertEqual(md.part_number(list(b"AE53-2C219-AE\x00\x00  ")), "AE53-2C219-AE")
        self.assertEqual(md.part_number([0x01, 0xFF, 0x41]), "hex 01 FF 41")
        self.assertIsNone(md.part_number([]))

    def test_inventory_saved_with_date_and_confidence_upgrade(self):
        run(Car(fusion()), self.d)
        inv = json.loads((self.d / md.INVENTORY_FILE).read_text())
        self.assertEqual((inv["make"], inv["buses"], inv["checked"]), ("Ford", ["HS-CAN", "MS-CAN"], "2026-12-02"))
        m = inv["modules"]
        self.assertEqual(m["ABS"]["confidence"], "checked on this car")
        self.assertEqual(m["ABS"]["last_answered"], "2026-12-02")
        self.assertEqual(m["ABS"]["part_number"], ABS_PN)
        self.assertEqual(m["OCSM"]["confidence"], "reported")  # never answered: keeps the profile's label
        self.assertEqual(m["OCSM"]["status"], "no answer")
        self.assertIsNone(m["OCSM"]["last_answered"])
        self.assertEqual([x.name for x in md.present_modules(self.d, FORD)], ["PCM", "ABS", "IPC-HS", "RCM"])

    def test_inventory_keeps_an_earlier_answer(self):
        run(Car(fusion()), self.d)
        with mock.patch("builtins.print"):
            md.run(Car({}), FORD, self.d, today="2026-12-09", stamp="2026-12-09_1000")
        m = json.loads((self.d / md.INVENTORY_FILE).read_text())["modules"]
        self.assertEqual(m["ABS"]["status"], "no answer")        # today's result, said plainly
        self.assertEqual(m["ABS"]["checked"], "2026-12-09")
        self.assertEqual(m["ABS"]["last_answered"], "2026-12-02")  # but it did answer before
        self.assertEqual(m["ABS"]["confidence"], "checked on this car")
        self.assertEqual(m["ABS"]["part_number"], ABS_PN)

    def test_never_discovered_is_none(self):
        self.assertIsNone(md.present_modules(self.d, FORD))

    def test_report_and_json_twin_in_scans(self):
        mdp, js = run(Car(fusion()), self.d)
        self.assertEqual((mdp.parent, js.parent), (self.d / "scans", self.d / "scans"))
        self.assertEqual(js, mdp.with_suffix(".json"))
        rec = json.loads(js.read_text())
        self.assertEqual(rec["kind"], "module_discovery")
        self.assertEqual(rec["bus"], "HS-CAN")
        self.assertTrue(rec["adapter_restored"])
        self.assertEqual(rec["modules"]["PCM"]["part_number"], PCM_PN)
        self.assertEqual(rec["modules"]["PCM"]["confidence"], "checked on this car")
        self.assertEqual(rec["modules"]["HCM"]["status"], "no answer")
        text = mdp.read_text()
        self.assertIn("| HS-CAN | PCM | 7E0 / 7E8 | answered |", text)
        self.assertIn(PCM_PN, text)
        self.assertIn("Adapter restored: yes", text)

    def test_adapter_restored_so_the_next_tool_works(self):
        car = Car(fusion())
        run(car, self.d)
        self.assertEqual((car.sh, car.cra, car.h1), ("7DF", None, False))
        self.assertEqual(car.cmd("0100"), ["41 00 BE 3F A8 13"])  # obd_tool / obd_log's first request
        car.cmd("ATH1")
        self.assertEqual(car.cmd("0100"), ["7E8 06 41 00 BE 3F A8 13"])

    def test_restored_after_ctrl_c_and_partial_inventory(self):
        car = Car(fusion(**{"720": {"22 F188": KeyboardInterrupt}}))
        mdp, js = run(car, self.d)
        self.assertEqual((car.sh, car.cra, car.h1), ("7DF", None, False))
        rec = json.loads(js.read_text())
        self.assertTrue(rec["interrupted"])
        self.assertEqual(set(rec["modules"]), {"PCM", "ABS"})
        self.assertEqual(rec["not_asked"], ["IPC-HS", "RCM", "OCSM", "PSCM", "TCM", "APIM-HS", "HCM", "SJB", "ACM",
                                            "IPC-MS", "APIM-MS", "FCIM", "FDIM", "HVAC", "PAM"])
        self.assertNotIn("STP 53", car.sent)  # stopped before MS-CAN: never switched
        self.assertIn("not asked", mdp.read_text())
        inv = json.loads((self.d / md.INVENTORY_FILE).read_text())
        self.assertEqual(set(inv["modules"]), {"PCM", "ABS"})  # unasked modules aren't written as "no answer"

    def test_restored_after_adapter_error(self):
        car = Car(fusion(**{"760": {"22 F188": OSError("unplugged")}}))
        mdp, js = run(car, self.d)
        self.assertEqual((car.sh, car.cra, car.h1), ("7DF", None, False))
        self.assertIn("unplugged", json.loads(js.read_text())["error"])

    def test_failed_restore_reported_honestly(self):
        class Stuck(Car):
            def cmd(self, c, wait=5.0):
                return ["?"] if c == "ATSH 7DF" else super().cmd(c, wait)
        mdp, js = run(Stuck(fusion()), self.d)
        rec = json.loads(js.read_text())
        self.assertFalse(rec["adapter_restored"])
        self.assertIn("ATSH 7DF", " ".join(rec["restore_problems"]))
        self.assertIn("Unplug and replug", mdp.read_text())

    def test_not_can_11bit_sends_no_header(self):
        car = Car(fusion(), protocol="A7")
        with self.assertRaises(SystemExit), mock.patch("builtins.print"):
            md.run(car, FORD, self.d)
        self.assertFalse(car.headers())
        self.assertFalse(car.h1)  # headers back off for the next tool

    def test_engine_computer_silent_sends_no_header(self):
        class Off(Car):
            def cmd(self, c, wait=5.0):
                return ["NO DATA"] if c == "0100" else super().cmd(c, wait)
        car = Off(fusion())
        with self.assertRaises(SystemExit), mock.patch("builtins.print"):
            md.run(car, FORD, self.d)
        self.assertFalse(car.headers())
        self.assertFalse(car.h1)


class MakeNeutral(unittest.TestCase):
    def test_second_make_uses_its_own_table_and_did(self):
        prof = mp.MakeProfile(
            make="Dummy", names=("Dummy",), wmis=("ZZZ",),
            buses=(mp.Bus(name="BUS-A", protocol="6", default=True),
                   mp.Bus(name="BUS-B", protocol="6", enter=("STP 53",), leave=("STP 33",), confirm=("STPR", "33"))),
            modules=(mp.Module(name="ENG", request_id="701", response_id="709", bus="BUS-A", confidence="reported",
                               source="t", presence_did="ABCD"),
                     mp.Module(name="NOPROBE", request_id="702", response_id="70A", bus="BUS-A",
                               confidence="reported", source="t"),
                     mp.Module(name="BODY", request_id="726", response_id="72E", bus="BUS-B",
                               confidence="reported", source="t", presence_did="ABCD")),
            dids=(), services=("22",))
        car = Car({"701": {"22 ABCD": frames("709", [0x62, 0xAB, 0xCD, 0x41, 0x42])}})
        res = md.discover(car, prof)
        self.assertEqual([(r["module"], r["bus"], r["status"], r["part_number"]) for r in res["results"]],
                         [("ENG", "BUS-A", "answered", "AB"), ("BODY", "BUS-B", "no answer", None)])
        self.assertEqual(car.headers(), {"701", "726", "7DF"})  # no presence DID: never addressed
        self.assertNotIn("3E 00", car.sent)               # the profile doesn't enable 3E 00
        # #81: the other bus is reached only through the profile's own enter / leave / confirm commands
        self.assertEqual(car.sent[car.sent.index("STP 53"):],
                         ["STP 53", "ATSH 726", "ATCRA 72E", "22 ABCD", "ATCRA", "ATSH 7DF", "ATH0", "STP 33", "STPR"])
        self.assertTrue(res["restored"])

    def test_no_make_profile_never_opens_the_port(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "profile.md").write_text("# x\n- Make: Toyota\n")
            with mock.patch.object(modcmd, "open_elm") as op, self.assertRaises(SystemExit):
                modcmd.main(["discover"], vehicle_dir=d)
            op.assert_not_called()


def with_dids(*extra):
    return mp.MakeProfile(**dict(FORD.__dict__, dids=FORD.dids + tuple(
        mp.Did(did=did, name="x", module=mod, nbytes=1, unit="", confidence="reported", source="t")
        for mod, did in extra)))


def disc(d, car, day, **kw):
    with mock.patch("builtins.print"):
        return md.run(car, FORD, d, today=day, stamp=f"{day}_1000", **kw)


class LaterReads(unittest.TestCase):
    """Skipping is only an optimisation, so it is conservative (review round 1)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def mods(self, prof, **kw):
        todo, note = modcmd.pick_dids(prof, self.d, "probe", [], **kw)
        return {x.module for x in todo}, note

    def test_one_silent_run_skips_nothing(self):
        prof = with_dids(("ABS", "4000"))
        disc(self.d, Car(fusion(**{"760": {}})), "2026-12-02")
        self.assertIn("ABS", self.mods(prof)[0])
        self.assertEqual(md.module_states(self.d, FORD)["ABS"], "unknown")

    def test_two_silent_runs_on_one_date_skip_nothing(self):
        prof = with_dids(("ABS", "4000"))
        disc(self.d, Car(fusion(**{"760": {}})), "2026-12-02")
        with mock.patch("builtins.print"):
            md.run(Car(fusion(**{"760": {}})), FORD, self.d, today="2026-12-02", stamp="2026-12-02_1100")
        self.assertIn("ABS", self.mods(prof)[0])

    def test_silent_on_two_dates_is_skipped_unless_all(self):
        prof = with_dids(("ABS", "4000"))
        disc(self.d, Car(fusion(**{"760": {}})), "2026-12-02")
        disc(self.d, Car(fusion(**{"760": {}})), "2026-12-05")
        self.assertEqual(md.module_states(self.d, FORD)["ABS"], "no_answer")
        mods, note = self.mods(prof)
        self.assertNotIn("ABS", mods)
        self.assertIn("ABS", note)
        self.assertIn("ABS", self.mods(prof, all_=True)[0])
        self.assertEqual(len(modcmd.pick_dids(prof, self.d, "probe", [])[0]), len(FORD.dids))

    def test_an_earlier_answer_is_never_skipped(self):
        prof = with_dids(("ABS", "4000"))
        disc(self.d, Car(fusion()), "2026-12-01")
        disc(self.d, Car(fusion(**{"760": {}})), "2026-12-02")
        disc(self.d, Car(fusion(**{"760": {}})), "2026-12-05")
        self.assertEqual(md.module_states(self.d, FORD)["ABS"], "present")
        self.assertIn("ABS", self.mods(prof)[0])

    def test_silent_pcm_still_asked_because_it_answered_0100(self):
        silent = {"7E0": {}}
        disc(self.d, Car(fusion(**silent)), "2026-12-02")
        disc(self.d, Car(fusion(**silent)), "2026-12-05")
        inv = json.loads((self.d / md.INVENTORY_FILE).read_text())["modules"]["PCM"]
        self.assertEqual(inv["status"], "no answer")
        self.assertEqual(inv["answered_obd"], "2026-12-05")
        self.assertEqual(inv["confidence"], "checked on this car")
        self.assertEqual(md.module_states(self.d, FORD)["PCM"], "present")
        self.assertIn("PCM", self.mods(FORD)[0])
        self.assertEqual(len(modcmd.pick_dids(FORD, self.d, "probe", [])[0]), len(FORD.dids))

    def test_0100_read_with_headers_then_headers_back_off(self):
        car = Car(fusion())
        disc(self.d, car, "2026-12-02")
        i = car.sent.index("0100")
        self.assertEqual(car.sent[i - 1], "ATH1")
        self.assertFalse(car.h1)

    def test_partial_run_leaves_unasked_modules_unknown(self):
        prof = with_dids(("HCM", "4000"))
        for day in ("2026-12-02", "2026-12-05"):
            disc(self.d, Car(fusion(**{"720": {"22 F188": KeyboardInterrupt}})), day)
        st = md.module_states(self.d, FORD)
        self.assertEqual(st["HCM"], "unknown")
        self.assertEqual(st["ABS"], "present")
        self.assertIn("HCM", self.mods(prof)[0])

    def test_never_discovered_states_are_unknown(self):
        self.assertEqual(set(md.module_states(self.d, FORD).values()), {"unknown"})


class ReviewRound2(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def printed(self, p):
        return "\n".join(" ".join(map(str, c.args)) for c in p.call_args_list)

    # --- 1. headers never left on between ATH1 and the link
    def test_ctrl_c_in_obd_responders_restores_headers_and_reports(self):
        car = Car(fusion())
        with mock.patch.object(md, "obd_responders", side_effect=KeyboardInterrupt), \
                mock.patch("builtins.print") as p:
            mdp, js = md.run(car, FORD, self.d, today="2026-12-02", stamp="2026-12-02_1000")
        self.assertFalse(car.h1)
        self.assertEqual(car.sent[-1], "ATH0")
        self.assertFalse(car.headers())
        rec = json.loads(js.read_text())
        self.assertTrue(rec["interrupted"])
        self.assertTrue(rec["adapter_restored"])
        self.assertEqual(rec["modules"], {})
        self.assertEqual(len(rec["not_asked"]), N_CANDIDATES)
        self.assertIn("Adapter restored: yes", self.printed(p))
        self.assertFalse((self.d / md.INVENTORY_FILE).exists())

    def test_link_built_and_validated_before_anything_is_sent(self):
        car = Car(fusion())
        with mock.patch.object(md.mp, "ModuleLink", side_effect=KeyboardInterrupt), \
                mock.patch("builtins.print"), self.assertRaises(KeyboardInterrupt):
            md.run(car, FORD, self.d)
        self.assertEqual(car.sent, [])
        self.assertFalse(car.h1)
        bad = mp.MakeProfile(**dict(FORD.__dict__, services=("22", "2E")))
        with mock.patch("builtins.print"), self.assertRaises(mp.ProfileError):
            md.run(car, bad, self.d)
        self.assertEqual(car.sent, [])

    def test_adapter_error_before_the_link_restores_and_reports(self):
        class E(Car):
            def cmd(self, c, wait=5.0):
                if c == "ATDPN":
                    raise OSError("gone")
                return super().cmd(c, wait)
        car = E(fusion())
        with mock.patch("builtins.print") as p:
            mdp, js = md.run(car, FORD, self.d, today="2026-12-02", stamp="2026-12-02_1000")
        self.assertFalse(car.h1)
        rec = json.loads(js.read_text())
        self.assertIn("gone", rec["error"])
        self.assertTrue(rec["adapter_restored"])
        self.assertIn("Adapter restored: yes", self.printed(p))

    def test_early_exit_checks_the_ath0_reply(self):
        class Stuck(Car):
            def cmd(self, c, wait=5.0):
                return ["?"] if c == "ATH0" else super().cmd(c, wait)
        for prot, ok in (("A7", False), ("6", True)):
            car = Stuck(fusion(), protocol=prot) if not ok else Car(fusion(), protocol="A7")
            with self.subTest(ok=ok), mock.patch("builtins.print") as p, self.assertRaises(SystemExit):
                md.run(car, FORD, self.d)
            out = self.printed(p)
            if ok:
                self.assertIn("Adapter restored: yes", out)
            else:
                self.assertIn("Adapter restored: NO", out)
                self.assertIn("unplug and replug", out.lower())

    # --- 2. adapter errors are not silence
    def test_adapter_errors_never_count_as_silent_dates(self):
        prof = with_dids(("ABS", "4000"))
        for lines in (["CAN ERROR"], [], ["BUS ERROR"], ["BUFFER FULL"], ["?"]):
            with self.subTest(lines), tempfile.TemporaryDirectory() as d:
                d = Path(d)
                car_ans = {k: {"22 F188": lines, "3E 00": lines} for k in CANDIDATES - {"7E0"}}
                for day in ("2026-12-02", "2026-12-05"):
                    with mock.patch("builtins.print"):
                        md.run(Car(fusion(**car_ans)), FORD, d, today=day, stamp=f"{day}_1000")
                st = md.module_states(d, FORD)
                self.assertEqual(st["ABS"], "unknown")
                self.assertEqual(st["HCM"], "unknown")
                self.assertIn("ABS", {x.module for x in modcmd.pick_dids(prof, d, "probe", [])[0]})
                rec = json.loads(sorted((d / "scans").glob("modules_*.json"))[-1].read_text())
                self.assertTrue(rec["modules"]["HCM"]["status"].startswith("no answer (adapter error"))

    def test_pcm_adapter_error_voids_every_silent_date_that_run(self):
        for day in ("2026-12-02", "2026-12-05"):
            car = Car(fusion(**{"7E0": {"22 F188": ["CAN ERROR"], "3E 00": ["CAN ERROR"]}}))
            with mock.patch("builtins.print"):
                md.run(car, FORD, self.d, today=day, stamp=f"{day}_1000")
        self.assertEqual(md.module_states(self.d, FORD)["HCM"], "unknown")  # HCM itself got NO DATA

    def test_two_no_data_runs_across_midnight_do_not_skip(self):
        for day, st in (("2026-12-02", "2026-12-02_2359"), ("2026-12-03", "2026-12-03_0001")):
            with mock.patch("builtins.print"):
                md.run(Car(fusion()), FORD, self.d, today=day, stamp=st)
        self.assertEqual(md.module_states(self.d, FORD)["HCM"], "unknown")

    def test_no_data_runs_20_hours_apart_skip(self):
        for day, st in (("2026-12-02", "2026-12-02_0800"), ("2026-12-03", "2026-12-03_0400")):
            with mock.patch("builtins.print"):
                md.run(Car(fusion()), FORD, self.d, today=day, stamp=st)
        self.assertEqual(md.module_states(self.d, FORD)["HCM"], "no_answer")

    def test_searching_then_no_data_is_silence(self):
        car = Car({"734": {"22 F188": ["SEARCHING...", "NO DATA"], "3E 00": ["NO DATA"]}})
        by = {r["module"]: r for r in md.discover(car, FORD)["results"]}
        self.assertEqual(by["HCM"]["status"], "no answer")
        self.assertTrue(by["HCM"]["silent"])


class CorruptInventory(unittest.TestCase):
    BAD = ("[1,2]", '{"modules":[1]}', '{"modules":{"PCM":"x"}}', "null", "not json", '{"make":"Ford","modules":'
           '{"ABS":{"no_answer_at":"x"}}}', '{"make":"Ford","modules":{"ABS":{"no_answer_at":["x", 3]}}}')

    def test_corrupt_files_never_crash(self):
        for text in self.BAD:
            with self.subTest(text), tempfile.TemporaryDirectory() as d:
                d = Path(d)
                (d / md.INVENTORY_FILE).write_text(text)
                inv = md.load_inventory(d)
                self.assertIsInstance(inv, dict)
                self.assertIsInstance(inv.get("modules", {}), dict)
                self.assertTrue(all(isinstance(v, dict) for v in inv.get("modules", {}).values()))
                self.assertIn(md.module_states(d, FORD)["PCM"], ("unknown",))
                todo, _ = modcmd.pick_dids(FORD, d, "probe", [])
                self.assertEqual(len(todo), len(FORD.dids))
                with mock.patch("builtins.print"):
                    modcmd.info(FORD, "test", d)
                    mdp, js = md.run(Car(fusion()), FORD, d, today="2026-12-02", stamp="2026-12-02_1000")
                self.assertTrue(mdp.is_file() and js.is_file())
                self.assertEqual(md.module_states(d, FORD)["ABS"], "present")

    def test_report_written_even_if_inventory_save_fails(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            with mock.patch.object(md, "save_inventory", side_effect=OSError("disk full")), \
                    mock.patch("builtins.print"), self.assertRaises(OSError):
                md.run(Car(fusion()), FORD, d, today="2026-12-02", stamp="2026-12-02_1000")
            self.assertTrue(list((d / "scans").glob("modules_*.json")))


class Docs(unittest.TestCase):
    def test_docs_name_the_command(self):
        root = TOOLS.parent
        for f in ("CLAUDE.md", "README.md"):
            self.assertIn("module discover", (root / f).read_text(), f)
        self.assertIn("discover", modcmd.__doc__)


if __name__ == "__main__":
    unittest.main()
