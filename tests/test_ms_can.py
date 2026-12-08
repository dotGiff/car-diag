"""#81: MS-CAN (Ford, OBD pins 3 and 11) discovery and code reads on the OBDLink EX, through #78's bus-switch
interface: the profile's `enter` (STP 53), and on every exit its `leave` (STP 33) + confirm (STPR = 33).

No adapter: the stateful fake from test_module_discover (`Car`) models the one CAN transceiver the way the OBDLink
Family Reference and Programming Manual rev. F section 8.6 describes it (STP 53 / STP 33 switch it, STPR prints
the preset, one bus at a time). The 19 02 8F reply is Ford DET's capture from module 727 (ACM)
(https://stackoverflow.com/questions/17621766/ford-can-data-and-elm327), replayed here from the SJB's and ACM's
response IDs. Everything is verified only against these fakes, not the car.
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
TOOLS = TESTS.parent / "tools"
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(TESTS))

import make_profile as mp  # noqa: E402
import module_codes as mc  # noqa: E402
import module_discover as md  # noqa: E402
import test_module_codes as tmc  # noqa: E402  (module access only: its TestCases aren't re-collected here)
from makes import ford  # noqa: E402
from test_module_discover import Car, f188, frames  # noqa: E402

FORD = ford.PROFILE
DET = tmc.DET
REQ = tmc.REQ
RESTORE = ["ATCRA", "ATTP 6", "ATSH 7DF", "ATH0"]
RESTORE_MS = ["ATCRA", "ATSH 7DF", "ATH0", "STP 33", "STPR"]   # on MS-CAN: STP 33 re-arms the filter, no ATTP
ENTER = ["STP 53", "STPR"]  # the profile's enter, then its enter_confirm (STPR = 53)
MS_NAMES = ["SJB", "ACM", "IPC-MS", "APIM-MS", "FCIM", "FDIM", "HVAC", "PAM"]


def only(d, *names):
    """module_inventory.json where every module but `names` was silent on two dates (so reads skip them)."""
    tmc.inventory(d, {m.name: "no_answer" for m in FORD.modules if m.name not in names})


def read(car, *names, **kw):
    with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()):
        if names:
            only(d, *names)
        return mc.read_all(car, FORD, Path(d), **kw)


def two_bus_dummy(enter="STP 53"):
    return mp.MakeProfile(
        make="Dummy", names=("Dummy",), wmis=("ZZZ",),
        buses=(mp.Bus(name="BUS-A", protocol="6", default=True),
               mp.Bus(name="BUS-B", protocol="", enter=(enter,), leave=("STP 33",), confirm=("STPR", "33"))),
        modules=(mp.Module(name="ENG", request_id="701", response_id="709", bus="BUS-A", confidence="reported",
                           source="t", presence_did="ABCD"),
                 mp.Module(name="BODY", request_id="726", response_id="72E", bus="BUS-B", confidence="reported",
                           source="t", presence_did="ABCD")),
        dids=(), services=("22", "1902"), dtc_mask="8F")


def one_bus_dummy():
    p = two_bus_dummy()
    return mp.MakeProfile(**{**p.__dict__, "buses": p.buses[:1], "modules": p.modules[:1]})


# ----------------------------------------------------------------------------------------------- Ford profile
class FordMsCanTable(unittest.TestCase):
    def test_issue_table_in_the_ford_profile(self):
        want = {"SJB": ("726", "72E"), "ACM": ("727", "72F"), "IPC-MS": ("720", "728"), "APIM-MS": ("7D0", "7D8"),
                "FCIM": ("7A7", "7AF"), "FDIM": ("7A6", "7AE"), "HVAC": ("733", "73B"), "PAM": ("736", "73E")}
        got = {m.name: (m.request_id, m.response_id) for m in FORD.modules if m.bus == "MS-CAN"}
        self.assertEqual(got, want)
        for m in FORD.modules:
            if m.bus == "MS-CAN":
                self.assertEqual(m.confidence, "reported", m.name)  # none checked on this car yet
                self.assertTrue(m.source, m.name)
                self.assertEqual(m.presence_did, "F188", m.name)
        self.assertIn("ffguide.net", FORD.module("SJB").source)
        self.assertIn("stackoverflow.com/questions/17621766", FORD.module("ACM").source)
        self.assertIn("seen on HS-CAN", FORD.module("IPC-MS").source)
        mp.validate(FORD)

    def test_unknown_addresses_stay_out(self):
        names = {m.name for m in FORD.modules}
        for unknown in ("DDM", "DSM", "DCSM", "DSP", "GPSM", "ILCM", "SOD-L", "SOD-R"):
            self.assertNotIn(unknown, names)

    def test_profile_supplies_the_switch_and_core_hard_codes_none(self):
        ms = FORD.bus("MS-CAN")
        self.assertEqual((ms.enter, ms.leave, ms.confirm, ms.enter_confirm, ms.default),
                         (("STP 53",), ("STP 33",), ("STPR", "33"), ("STPR", "53"), False))
        self.assertEqual([b.name for b in FORD.bus_order()], ["HS-CAN", "MS-CAN"])
        for f in ("module_codes.py", "module_discover.py", "module.py", "obd_tool.py"):
            src = (TOOLS / f).read_text(encoding="utf-8")  # docs may name it; code never sends a literal one
            self.assertFalse(any(q in src for q in ('"STP 53"', "'STP 53'", '"STP53"')), f)

    def test_core_runs_whatever_extra_bus_the_profile_names(self):
        prof = mp.validate(two_bus_dummy())
        car = Car({}, ms={"726": {REQ: frames("72E", DET)}})
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()):
            res = mc.read_all(car, prof, Path(d))
        self.assertEqual(car.sent, ["ATDPN", "ATH1", "ATSH 701", "ATCRA 709", REQ, "STP 53", "ATSH 726", "ATCRA 72E",
                                    REQ] + RESTORE_MS)
        self.assertEqual(res["modules"]["BODY"]["stored"], ["U2100:00", "U2101:00", "B1A89:13"])
        self.assertEqual(res["modules"]["BODY"]["bus"], "BUS-B")


# ----------------------------------------------------------------------------------------------- exact sequences
class CodeReadSequence(unittest.TestCase):
    """The issue's sequence for one MS-CAN code read: STP 53, ATH1, ATSH 726, ATCRA 72E, 19 02 8F, then the
    restore (ATCRA ... STP 33, STPR), on every exit path."""
    SEQ = ["ATDPN", *ENTER, "ATH1", "ATSH 726", "ATCRA 72E", REQ]

    def test_success(self):
        car = Car({}, ms={"726": {REQ: frames("72E", DET)}})
        res = read(car, "SJB")
        self.assertEqual(car.sent, self.SEQ + RESTORE_MS)
        r = res["modules"]["SJB"]
        self.assertEqual((r["result"], r["bus"]), ("codes", "MS-CAN"))
        self.assertEqual(r["stored"], ["U2100:00", "U2101:00", "B1A89:13"])
        self.assertTrue(res["restored"])
        self.assertEqual(res["bus_status"], {"MS-CAN": "read"})
        self.assertEqual(res["switched"], ["MS-CAN"])
        self.assertEqual((car.bus, car.sh, car.cra, car.h1), ("33", "7DF", None, False))

    def test_error_reply(self):
        car = Car({}, ms={"726": {REQ: ["CAN ERROR"]}})
        res = read(car, "SJB")
        self.assertEqual(car.sent, self.SEQ + RESTORE_MS)
        self.assertEqual(res["modules"]["SJB"]["result"], "adapter_error")
        self.assertIsNone(res["modules"]["SJB"]["stored"])  # unknown, never []
        self.assertTrue(res["restored"])

    def test_exception_and_timeout(self):
        for ex in (OSError("unplugged"), TimeoutError("read timed out")):
            with self.subTest(type(ex).__name__):
                car = Car({}, ms={"726": {REQ: ex}})
                res = read(car, "SJB")
                self.assertEqual(car.sent, self.SEQ + RESTORE_MS)
                self.assertIn(str(ex), res["error"])
                self.assertNotEqual(res["modules"]["SJB"]["result"], "no_codes")
                self.assertTrue(res["restored"])
                self.assertEqual(car.bus, "33")

    def test_ctrl_c(self):
        car = Car({}, ms={"726": {REQ: KeyboardInterrupt}})
        res = read(car, "SJB", "ACM")
        self.assertEqual(car.sent, self.SEQ + RESTORE_MS)
        self.assertTrue(res["interrupted"])
        self.assertEqual(res["modules"]["ACM"]["result_text"], "not read (stopped (Ctrl-C))")
        self.assertTrue(res["restored"])
        self.assertEqual(car.bus, "33")

    def test_ctrl_c_during_the_switch(self):
        class Cut(Car):
            def cmd(self, c, wait=5.0):
                if c == "STP 53":
                    self.sent.append(c)
                    self.bus = "53"  # the adapter took it, then Ctrl-C before the reply was read
                    raise KeyboardInterrupt
                return super().cmd(c, wait)
        car = Cut({})
        res = read(car, "SJB")
        self.assertEqual(car.sent, ["ATDPN", "STP 53"] + RESTORE_MS)
        self.assertTrue(res["interrupted"])
        self.assertTrue(res["restored"])
        self.assertEqual(car.bus, "33")

    def test_hs_first_then_one_switch(self):
        car = Car({"760": {REQ: frames("768", DET)}}, ms={"726": {REQ: frames("72E", DET)},
                                                           "727": {REQ: ["72F 03 59 02 CA"]}})
        res = read(car, "ABS", "SJB", "ACM")
        self.assertEqual(car.sent, ["ATDPN", "ATH1", "ATSH 760", "ATCRA 768", REQ, *ENTER, "ATSH 726", "ATCRA 72E",
                                    REQ, "ATSH 727", "ATCRA 72F", REQ] + RESTORE_MS)
        self.assertEqual(car.sent.count("STP 53"), 1)
        self.assertEqual(res["modules"]["ACM"]["result"], "no_codes")
        self.assertEqual(res["bus_status"], {"HS-CAN": "read", "MS-CAN": "read"})

    def test_switch_back_not_confirmed_is_loud(self):
        class Stuck(Car):
            def cmd(self, c, wait=5.0):
                if c == "STP 33":
                    self.sent.append(c)
                    return ["OK"]  # says OK but stays on MS-CAN
                return super().cmd(c, wait)
        car = Stuck({}, ms={"726": {REQ: frames("72E", DET)}})
        res = read(car, "SJB")
        self.assertEqual(car.sent, self.SEQ + RESTORE_MS)
        self.assertFalse(res["restored"])
        self.assertIn("STPR: expected 33, got 53", res["restore_problems"][0])
        text = "\n".join(mc.markdown(res))
        self.assertIn("Adapter restored: NO", text)
        self.assertIn("Unplug and replug the adapter", text)


class Unavailable(unittest.TestCase):
    """STP 53 answering "?": MS-CAN isn't on this adapter or firmware. Say so, stop that bus, check we're on 33."""

    def test_code_read(self):
        car = Car({"760": {REQ: frames("768", DET)}}, stp53=["?"])
        res = read(car, "ABS", "SJB", "ACM")
        self.assertEqual(car.sent, ["ATDPN", "ATH1", "ATSH 760", "ATCRA 768", REQ, "STP 53"] + RESTORE)
        self.assertTrue(res["restored"])
        self.assertIsNone(res["error"])
        self.assertEqual(res["modules"]["ABS"]["result"], "codes")  # HS-CAN results still stand
        for name in ("SJB", "ACM"):
            r = res["modules"][name]
            self.assertIn("MS-CAN not available on this adapter or firmware", r["result_text"])
            self.assertFalse(mc.readable(r))
            self.assertIsNone(r["stored"])
        self.assertIn("MS-CAN not available on this adapter or firmware", res["bus_status"]["MS-CAN"])
        text = "\n".join(mc.markdown(res))
        self.assertIn("**MS-CAN not available on this adapter or firmware", text)
        self.assertIn("Adapter restored: yes", text)
        self.assertEqual(res["switched"], [])  # never left HS-CAN: no STP 33 / STPR needed
        rec = mc.record(res)
        self.assertIn("SJB", rec["unread"])
        self.assertIsNone(rec["modules"]["SJB"]["stored"])

    def test_discovery(self):
        car = Car({"7E0": {"22 F188": f188("7E8", "CE5A-12A650-AXB")}}, stp53=["?"])
        with tempfile.TemporaryDirectory() as d, mock.patch("builtins.print") as p:
            mdp, js = md.run(car, FORD, d, today="2026-12-02", stamp="2026-12-02_1000")
            rec = json.loads(Path(js).read_text())
            text = Path(mdp).read_text()
            inv = json.loads((Path(d) / md.INVENTORY_FILE).read_text())
        self.assertEqual(car.sent[car.sent.index("STP 53"):], ["STP 53"] + RESTORE)
        self.assertTrue(rec["adapter_restored"])
        self.assertEqual(rec["not_asked"], MS_NAMES)
        self.assertIn("MS-CAN not available on this adapter or firmware", rec["bus_status"]["MS-CAN"])
        self.assertIn("| MS-CAN | SJB | 726 / 72E | not asked: MS-CAN not available on this adapter or firmware", text)
        self.assertTrue(set(MS_NAMES).isdisjoint(inv["modules"]))  # never asked: not written as "no answer"
        printed = "\n".join(" ".join(map(str, c.args)) for c in p.call_args_list)
        self.assertIn("MS-CAN not available on this adapter or firmware", printed)

    def test_other_bad_reply_to_the_switch_stops_and_restores(self):
        car = Car({}, stp53=["STOPPED"])
        res = read(car, "SJB")
        self.assertEqual(car.sent, ["ATDPN", "STP 53"] + RESTORE_MS)
        self.assertIn("couldn't switch", res["error"])
        self.assertTrue(res["restored"])


class Review1(unittest.TestCase):
    """#81 review round 1: a plain ELM327 clone (every ST command answers ?) is never "not restored", a switch STPR
    doesn't confirm is "not available" (not silence), and a bus where nobody answered never counts as silence."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def disc(self, car, day="2026-12-02", stamp="2026-12-02_1000"):
        with mock.patch("builtins.print"):
            mdp, js = md.run(car, FORD, self.d, today=day, stamp=stamp, chosen_by="t")
        return Path(mdp).read_text(), json.loads(Path(js).read_text())

    def test_clone_code_read_restored_without_st_commands(self):
        car = Car({"760": {REQ: frames("768", DET)}}, st_unknown=True)
        res = read(car, "ABS", "SJB")
        self.assertEqual(car.sent, ["ATDPN", "ATH1", "ATSH 760", "ATCRA 768", REQ, "STP 53"] + RESTORE)
        self.assertTrue(res["restored"])
        self.assertEqual(res["restore_problems"], [])
        self.assertIn("MS-CAN not available on this adapter or firmware", res["modules"]["SJB"]["result_text"])
        self.assertEqual(res["modules"]["ABS"]["result"], "codes")

    def test_clone_discovery_restored(self):
        from test_module_discover import fusion
        car = Car(fusion(), st_unknown=True)
        text, rec = self.disc(car)
        self.assertTrue(rec["adapter_restored"])
        self.assertNotIn("STP 33", car.sent)
        self.assertNotIn("STPR", car.sent)
        self.assertIn("MS-CAN not available on this adapter or firmware", text)
        self.assertIn("Adapter restored: yes", text)

    @unittest.skipUnless(tmc.HAVE_OBD, "needs the repo venv (python-OBD, pyserial)")
    def test_clone_scan_still_runs_python_obd(self):
        text, rec, car = tmc.ScanWithModules.run_scan(None, True, st_unknown=True)
        self.assertTrue(rec["module_codes"]["adapter_restored"])
        self.assertNotIn("not_read", rec)  # python-OBD ran
        self.assertIn("## Readiness", text)
        self.assertIn("MS-CAN not available on this adapter or firmware", text)
        self.assertNotIn("Unplug and replug", text)

    def test_switch_not_confirmed_is_unavailable_and_still_left(self):
        car = Car({}, ms={"726": {REQ: frames("72E", DET)}}, stp53_takes=False)
        res = read(car, "SJB", "ACM")
        self.assertEqual(car.sent, ["ATDPN", "STP 53", "STPR"] + RESTORE_MS)  # no module asked, bus left anyway
        self.assertTrue(res["restored"])
        for name in ("SJB", "ACM"):
            self.assertIn("MS-CAN switch not confirmed", res["modules"][name]["result_text"])
            self.assertFalse(mc.readable(res["modules"][name]))
        self.assertIn("STPR: expected 53, got 33", res["bus_status"]["MS-CAN"])

    def test_switch_not_confirmed_twice_never_skips(self):
        from test_module_discover import fusion
        for day, stamp in (("2026-12-01", "2026-12-01_0900"), ("2026-12-02", "2026-12-02_1000")):
            text, rec = self.disc(Car(fusion(), stp53_takes=False), day, stamp)
            self.assertEqual(rec["not_asked"], MS_NAMES)
        st = md.module_states(self.d, FORD)
        self.assertEqual({n: st[n] for n in MS_NAMES}, {n: "unknown" for n in MS_NAMES})

    def test_silent_bus_two_runs_leaves_sjb_unknown(self):
        """p2.py: STP 53 OK and confirmed, but nothing answers on pins 3/11, on two runs 25 h apart."""
        from test_module_discover import fusion
        for day, stamp in (("2026-12-01", "2026-12-01_0900"), ("2026-12-02", "2026-12-02_1000")):
            text, rec = self.disc(Car(fusion()), day, stamp)
            self.assertEqual(rec["silent_buses"], ["MS-CAN"])
            self.assertIn("No module answered on MS-CAN this run", text)
        st = md.module_states(self.d, FORD)
        self.assertEqual({n: st[n] for n in MS_NAMES}, {n: "unknown" for n in MS_NAMES})
        inv = json.loads((self.d / md.INVENTORY_FILE).read_text())
        self.assertEqual(inv["bus_silent_at"], {"MS-CAN": ["2026-12-01T09:00", "2026-12-02T10:00"]})
        self.assertEqual(inv["modules"]["SJB"]["no_answer_at"], [])
        self.assertEqual(st["OCSM"], "no_answer")  # HS-CAN silence still counts: the PCM answered there
        car = Car(fusion())
        with contextlib.redirect_stdout(io.StringIO()):
            res = mc.read_all(car, FORD, self.d)
        self.assertIn("726", car.headers())  # SJB still asked by the code read
        self.assertNotEqual(res["modules"]["SJB"]["result_text"][:9], "not asked")

    def test_silence_counts_when_another_module_on_the_bus_answered(self):
        from test_module_discover import fusion
        ms = {"727": {"3E 00": ["72F 02 7E 00"]}}  # the ACM answers: the bus is really there
        for day, stamp in (("2026-12-01", "2026-12-01_0900"), ("2026-12-02", "2026-12-02_1000")):
            text, rec = self.disc(Car(fusion(), ms=ms), day, stamp)
            self.assertEqual(rec["silent_buses"], [])
        st = md.module_states(self.d, FORD)
        self.assertEqual((st["ACM"], st["SJB"]), ("present", "no_answer"))


class Review2(unittest.TestCase):
    """Review round 2: a code read where every MS-CAN module was silent says so at bus level (same rule as
    module_discover.silent_buses), never a plain "read"."""

    def test_silent_ms_can_bus_in_codes(self):
        car = Car({"760": {REQ: frames("768", DET)}})  # ABS answers on HS-CAN; nothing on MS-CAN
        res = read(car, "ABS", "SJB", "ACM")
        self.assertEqual(res["bus_status"]["HS-CAN"], "read")
        self.assertEqual(res["bus_status"]["MS-CAN"], mc.SILENT_BUS)
        self.assertTrue(mc.SILENT_BUS.startswith("no module answered"))
        rec = mc.record(res)
        self.assertEqual(rec["silent_buses"], ["MS-CAN"])
        self.assertEqual(rec["bus_status"]["MS-CAN"], mc.SILENT_BUS)
        self.assertEqual((rec["modules"]["SJB"]["stored"], rec["modules"]["ACM"]["stored"]), (None, None))
        text = "\n".join(mc.markdown(res))
        self.assertIn("**No module answered on MS-CAN this run:**", text)
        self.assertNotIn("No module answered on HS-CAN", text)

    def test_one_ms_can_answer_keeps_the_bus_read(self):
        car = Car({}, ms={"727": {REQ: ["72F 03 59 02 CA"]}})  # ACM answers, SJB silent
        res = read(car, "SJB", "ACM")
        self.assertEqual(res["bus_status"]["MS-CAN"], "read")
        self.assertEqual(res["silent_buses"], [])
        self.assertNotIn("No module answered", "\n".join(mc.markdown(res)))

    def test_refusal_counts_as_an_answer(self):
        car = Car({}, ms={"726": {REQ: ["72E 03 7F 19 22"]}})
        res = read(car, "SJB")
        self.assertEqual(res["modules"]["SJB"]["result"], "refused")
        self.assertEqual(res["bus_status"]["MS-CAN"], "read")

    def test_stopped_run_keeps_its_own_status(self):
        class Cut(Car):
            def cmd(self, c, *a, **k):
                if c == "ATSH 727":
                    raise KeyboardInterrupt
                return super().cmd(c, *a, **k)
        res = read(Cut({}), "SJB", "ACM")
        self.assertTrue(res["interrupted"])
        self.assertEqual(res["silent_buses"], [])
        self.assertNotEqual(res["bus_status"]["MS-CAN"], "read")

    @unittest.skipUnless(tmc.HAVE_OBD, "needs the repo venv (python-OBD, pyserial)")
    def test_silent_ms_can_in_the_scan(self):
        text, rec, car = tmc.ScanWithModules.run_scan(None, True, answers={"760": {REQ: frames("768", DET)}})
        self.assertEqual(rec["module_codes"]["bus_status"]["MS-CAN"], mc.SILENT_BUS)
        self.assertEqual(rec["module_codes"]["silent_buses"], ["MS-CAN"])
        self.assertIn("**No module answered on MS-CAN this run:**", text)


# ----------------------------------------------------------------------------------------------- discovery
class Discovery(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def run_disc(self, car):
        with mock.patch("builtins.print") as p:
            mdp, js = md.run(car, FORD, self.d, today="2026-12-02", stamp="2026-12-02_1000")
        printed = "\n".join(" ".join(map(str, c.args)) for c in p.call_args_list)
        return Path(mdp).read_text(), json.loads(Path(js).read_text()), printed

    def test_ms_can_modules_saved_with_bus_and_checked_on_this_car(self):
        car = Car({}, ms={"726": {"22 F188": f188("72E", "BE5T-14B476-AC")}, "727": {"3E 00": ["72F 02 7E 00"]}})
        text, rec, printed = self.run_disc(car)
        inv = json.loads((self.d / md.INVENTORY_FILE).read_text())["modules"]
        self.assertEqual((inv["SJB"]["bus"], inv["SJB"]["confidence"], inv["SJB"]["part_number"]),
                         ("MS-CAN", "checked on this car", "BE5T-14B476-AC"))
        self.assertEqual((inv["ACM"]["bus"], inv["ACM"]["confidence"]), ("MS-CAN", "checked on this car"))
        self.assertEqual((inv["HVAC"]["bus"], inv["HVAC"]["confidence"]), ("MS-CAN", "reported"))
        self.assertEqual(inv["IPC-HS"]["bus"], "HS-CAN")
        self.assertEqual(rec["modules"]["SJB"]["bus"], "MS-CAN")
        self.assertEqual(rec["bus_status"], {"HS-CAN": "read", "MS-CAN": "read"})
        self.assertIn("# Modules on HS-CAN + MS-CAN", text)
        self.assertIn("| MS-CAN | SJB | 726 / 72E | answered | BE5T-14B476-AC | checked on this car |", text)
        self.assertIn("| HS-CAN | PCM | 7E0 / 7E8 |", text)
        self.assertIn("Adapter restored: yes (back on HS-CAN: STPR confirmed)", text)
        for name in [m.name for m in FORD.modules]:  # the bus is named on every module line
            row = next(l for l in text.splitlines() if l.startswith("| ") and f"| {name} |" in l)
            self.assertTrue(row.startswith(f"| {FORD.module(name).bus} | {name} |"), row)
            line = next(l for l in printed.splitlines() if f" {name} " in l)
            self.assertIn(FORD.module(name).bus, line)
        self.assertEqual(car.sent.count("STP 53"), 1)
        self.assertEqual(car.sent[-5:], RESTORE_MS)
        self.assertEqual(car.bus, "33")

    def test_ms_can_states_are_per_module(self):
        car = Car({}, ms={"726": {"22 F188": f188("72E", "BE5T-14B476-AC")}})
        self.run_disc(car)
        st = md.module_states(self.d, FORD)
        self.assertEqual(st["SJB"], "present")
        self.assertEqual(st["IPC-MS"], "unknown")  # one silent run: still asked next time

    def test_every_exit_path_ends_on_hs_can(self):
        for name, reply in (("error", OSError("unplugged")), ("timeout", TimeoutError("timed out")),
                            ("ctrl-c", KeyboardInterrupt)):
            with self.subTest(name):
                car = Car({}, ms={"726": {"22 F188": reply}})
                text, rec, _ = self.run_disc(car)
                i = car.sent.index("STP 53")
                self.assertEqual(car.sent[i:], [*ENTER, "ATSH 726", "ATCRA 72E", "22 F188"] + RESTORE_MS)
                self.assertTrue(rec["adapter_restored"])
                self.assertEqual(car.bus, "33")
                self.assertIn("SJB", rec["not_asked"])


# ----------------------------------------------------------------------------------------------- guard
class Guard(unittest.TestCase):
    OTHERS = ["STP 51", "STP 52", "STP 54", "STP 31", "STP 32", "STP 34", "STP 6", "STPO", "STPC", "STMA", "STM",
              "ATMA", "STPX H:726, D:19 02 8F", "STPBR 125000", "ATSP 6", "ATCAF0", "ATZ", "STSBR 9600"]

    def test_profile_may_not_switch_to_any_other_preset_or_monitor(self):
        for cmd in self.OTHERS:
            for field in ("enter", "leave"):
                with self.subTest(cmd=cmd, field=field):
                    kw = dict(enter=("STP 53",), leave=("STP 33",), confirm=("STPR", "33"))
                    kw[field] = (cmd,)
                    prof = two_bus_dummy()
                    bad = mp.MakeProfile(**{**prof.__dict__, "buses": (prof.buses[0], mp.Bus(name="BUS-B",
                                                                                            protocol="", **kw))})
                    with self.assertRaises(mp.ProfileError):
                        mp.validate(bad)

    def test_link_writes_nothing_outside_its_allow_list(self):
        for cmd in self.OTHERS + ["STP 53 ", "stp 53", "STP 33\r", "ATSH 7260", "ATCRA 7", "ATH2"]:
            with self.subTest(cmd=cmd):
                e = Car({})
                link = mp.ModuleLink(e, FORD)
                with self.assertRaises(mp.Refused):
                    link._send(cmd)
                self.assertEqual(e.sent, [])

    def test_link_allows_exactly_its_own_commands(self):
        for cmd in ["ATH1", "ATH0", "ATSH 726", "ATCRA 72E", "ATCRA", "STP 53", "STP 33", "STPR", "19 028F", "3E 00",
                    "22 F188"]:
            self.assertTrue(mp.LINK_CMDS.fullmatch(cmd), cmd)

    def test_guard_refuses_bus_commands_typed_as_requests(self):
        for req in ["STP 53", "STP 51", "STMA", "ATMA", "STM"]:
            self.assertIsNotNone(mp.guard(FORD, "MS-CAN", "726", req))

    def test_guard_on_ms_can_is_the_same_allow_list(self):
        self.assertIsNone(mp.guard(FORD, "MS-CAN", "726", "19028F"))
        self.assertIsNone(mp.guard(FORD, "MS-CAN", "726", "22F188"))
        self.assertIsNotNone(mp.guard(FORD, "MS-CAN", "760", "19028F"))  # ABS is on HS-CAN, not MS-CAN
        self.assertIsNotNone(mp.guard(FORD, "MS-CAN", "726", "14FFFFFF"))  # clear: core-blocked
        self.assertIsNotNone(mp.guard(FORD, "MS-CAN", "726", "1003"))      # session change


# ----------------------------------------------------------------------------------------------- no extra bus
class NoExtraBus(unittest.TestCase):
    def test_one_bus_make_never_switches(self):
        prof = mp.validate(one_bus_dummy())
        car = Car({"701": {"22 ABCD": frames("709", [0x62, 0xAB, 0xCD, 0x41])}})
        res = md.discover(car, prof)
        self.assertTrue(res["restored"])
        self.assertEqual(res["switched"], [])
        car2 = Car({})
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()):
            res2 = mc.read_all(car2, prof, Path(d))
        for c in car.sent + car2.sent:
            self.assertFalse(c.startswith("ST"), c)
        self.assertEqual(res2["bus_status"], {"BUS-A": "read"})
        self.assertIn("Adapter restored: yes", "\n".join(mc.markdown(res2)))
        self.assertNotIn("back on", "\n".join(mc.markdown(res2)))


class NotDuringDriveLogging(unittest.TestCase):
    def test_loggers_never_touch_the_module_link_or_switch_bus(self):
        for f in ("obd_log.py", "drive.py", "drive_watch.py", "leak_hunt.py", "cold_check.py"):
            src = (TOOLS / f).read_text(encoding="utf-8")
            # obd_log --enhanced (#82) reads the make profile's log DIDs through a ModuleLink, on the default
            # (HS-CAN) bus only: test_enhanced_log pins that it never addresses another bus or sends STP.
            allowed = {"make_profile", "ModuleLink"} if f == "obd_log.py" else set()
            for word in ("STP", "make_profile", "module_codes", "module_discover", "ModuleLink"):
                if word not in allowed:
                    self.assertNotIn(word, src, f"{f} mentions {word}")


# ----------------------------------------------------------------------------------------------- scan report
@unittest.skipUnless(tmc.HAVE_OBD, "needs the repo venv (python-OBD, pyserial)")
class ScanReport(unittest.TestCase):
    def test_ms_can_codes_in_the_scan(self):
        text, rec, car = tmc.ScanWithModules.run_scan(
            None, True, answers={"760": {REQ: frames("768", DET)}},
            ms={"726": {REQ: frames("72E", DET)}, "727": {REQ: ["72F 03 59 02 CA"]}})
        self.assertIn("## Module codes (19 02 8F on HS-CAN + MS-CAN, Ford profile)", text)
        self.assertIn("| MS-CAN | SJB | 726 / 72E | 3 codes | U2100:00, U2101:00, B1A89:13 |", text)
        self.assertIn("| MS-CAN | ACM | 727 / 72F | no codes |", text)
        self.assertIn("| MS-CAN | SJB | B1A89:13 | 0A | yes |", text)
        self.assertIn("| HS-CAN | ABS | 760 / 768 | 3 codes |", text)
        mcj = rec["module_codes"]
        self.assertEqual(mcj["buses"], ["HS-CAN", "MS-CAN"])
        self.assertEqual(mcj["modules"]["SJB"]["bus"], "MS-CAN")
        self.assertEqual(mcj["modules"]["SJB"]["stored"], ["U2100:00", "U2101:00", "B1A89:13"])
        self.assertTrue(mcj["adapter_restored"])
        self.assertEqual(car.bus, "33")
        self.assertNotIn("not_read", rec)  # back on HS-CAN: python-OBD ran

    def test_switch_back_unconfirmed_skips_python_obd(self):
        with mock.patch.object(Car, "cmd", autospec=True, side_effect=_stuck_on_ms):
            text, rec, car = tmc.ScanWithModules.run_scan(None, True)
        self.assertFalse(rec["module_codes"]["adapter_restored"])
        self.assertIn("STPR: expected 33, got 53", " ".join(rec["module_codes"]["restore_problems"]))
        self.assertIn("Unplug and replug the adapter", text)
        self.assertEqual(rec["not_read"], ["readiness", "pids", "freeze_frame", "mode06"])
        self.assertEqual(rec["codes"]["stored"], ["P0430", "P0457", "P0700", "P0731", "P0741"])  # engine scan kept


_real_cmd = Car.cmd


def _stuck_on_ms(self, c, wait=5.0):
    if c == "STP 33":  # accepted, but the adapter stays on MS-CAN: STPR keeps printing 53
        self.sent.append(c)
        return ["OK"]
    return _real_cmd(self, c, wait)


if __name__ == "__main__":
    unittest.main()
