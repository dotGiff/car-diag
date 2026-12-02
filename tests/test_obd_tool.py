"""obd_tool's adapter-facing pure functions: the `raw` read-only guard (#38) and reply decoding for every
ELM327 reply shape (#39). No adapter: replies are synthetic lines in the ELM327 formats (ATH1, ATS1).

Fixture shapes (ELM327 datasheet, "Headers" / multi-line responses):
  CAN 11-bit   7E8 <PCI> <data>                    ISO 15765-4, 11/500 or 11/250
  CAN 29-bit   18 DA F1 <ecu> <PCI> <data>         ISO 15765-4, 29/500 or 29/250
  J1850 VPW    48 6B <ecu> <data> <CRC>            SAE J1850 (GM); PWM (Ford) is 41 6B <ecu> ...
  ISO 9141-2   48 6B <ecu> <data> <checksum>       sum of the bytes mod 256
  KWP 2000     8L F1 <ecu> <data> <checksum>       ISO 14230-4, L = data length in the format byte
Non-CAN DTC replies carry 3 codes per line and no count byte; mode 09 lines are 49 <infotype> <seq> + 4 bytes.
The VIN is the ELM327 datasheet's example, 1D4GP00R55B123456. Verified against these synthetic lines only,
not a real non-CAN or 29-bit car.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import scan_data as sd  # noqa: E402

try:
    import obd_tool
    HAVE_SERIAL = True
except ImportError:  # obd_tool imports pyserial
    HAVE_SERIAL = False

VIN = "1D4GP00R55B123456"


def crc_j1850(data):
    crc = 0xFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1D) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc ^ 0xFF


def hx(bs):
    return " ".join(f"{b:02X}" for b in bs)


def j1850(ecu, data):
    b = [0x48, 0x6B, ecu] + data
    return hx(b + [crc_j1850(b)])


def iso9141(ecu, data):
    b = [0x48, 0x6B, ecu] + data
    return hx(b + [sum(b) & 0xFF])


def kwp(ecu, data):
    b = [0x80 | len(data), 0xF1, ecu] + data
    return hx(b + [sum(b) & 0xFF])


def can29(ecu, frame):
    return hx([0x18, 0xDA, 0xF1, ecu] + frame)


def can11(hdr, frame):
    return f"{hdr} " + hx(frame)


def nc_vin(wrap, ecu=0x10):
    """Non-CAN 0902 reply: 5 lines, 3 pad bytes then the VIN, 4 bytes per line."""
    body = [0, 0, 0] + [ord(c) for c in VIN]
    return [wrap(ecu, [0x49, 0x02, n + 1] + body[4 * n:4 * n + 4]) for n in range(5)]


def can_vin(frame_of):
    p = [0x49, 0x02, 0x01] + [ord(c) for c in VIN]  # 20 bytes: first frame + 2 consecutive
    return [frame_of([0x10, len(p)] + p[:6]), frame_of([0x21] + p[6:13]), frame_of([0x22] + p[13:20])]


class ParseFrames(unittest.TestCase):
    def test_each_shape(self):
        self.assertEqual(sd.parse_frame("7E8 06 43 02 04 30 04 57"), ("7E8", [6, 0x43, 2, 4, 0x30, 4, 0x57]))
        self.assertEqual(sd.parse_frame("18 DA F1 10 06 43 02 01 33 04 20"),
                         ("18DAF110", [6, 0x43, 2, 1, 0x33, 4, 0x20]))
        self.assertEqual(sd.parse_frame(j1850(0x10, [0x43, 1, 0x33, 4, 0x20, 0, 0])),
                         ("486B10", [0x43, 1, 0x33, 4, 0x20, 0, 0]))
        for status in ("NO DATA", "SEARCHING...", "BUS INIT: ...OK", "CAN ERROR", "?"):
            self.assertIsNone(sd.parse_frame(status))

    def test_kwp_header_ignores_length_bits(self):
        """A KWP ECU's format byte changes with message length; its frames still key as one ECU."""
        lines = [kwp(0x10, [0x7F, 0x03, 0x78]), kwp(0x10, [0x43, 0x01, 0x33, 0, 0, 0, 0])]
        self.assertEqual(sd.decode_dtcs(lines), {"80F110": ["P0133"]})

    def test_ecu_names_by_address(self):
        self.assertEqual(sd.ecu_name("7E8"), "PCM")
        self.assertEqual(sd.ecu_name("18DAF110"), "PCM")
        self.assertEqual(sd.ecu_name("18DAF118"), "TCM")
        self.assertEqual(sd.ecu_name("486B10"), "PCM")
        self.assertEqual(sd.ecu_name("486B11"), "486B11")  # unknown address keeps its header


class DecodeDtcsAllProtocols(unittest.TestCase):
    """#39: before the fix these all decoded to {} and the scan printed 'none'."""

    def test_issue_examples(self):
        self.assertEqual(sd.decode_dtcs(["18 DA F1 10 06 43 02 01 33 04 20"]), {"18DAF110": ["P0133", "P0420"]})
        self.assertEqual(sd.decode_dtcs(["48 6B 10 43 01 33 04 20 00 00 7A"]), {"486B10": ["P0133", "P0420"]})

    def test_can11_unchanged(self):
        lines = ["7E8 06 43 02 04 30 04 57", "7E9 10 08 43 03 07 00 07 31", "7E9 21 07 41 00 00 00 00 00"]
        self.assertEqual(sd.decode_dtcs(lines), {"7E8": ["P0430", "P0457"], "7E9": ["P0700", "P0731", "P0741"]})

    def test_can29_multi_frame_two_ecus(self):
        lines = [can29(0x10, [0x10, 0x0A, 0x43, 0x04, 0x01, 0x71, 0x01, 0x74]),
                 can29(0x10, [0x21, 0x03, 0x00, 0x04, 0x20, 0, 0, 0]),
                 can29(0x18, [0x02, 0x43, 0x00])]
        self.assertEqual(sd.decode_dtcs(lines), {"18DAF110": ["P0171", "P0174", "P0300", "P0420"],
                                                 "18DAF118": []})

    def test_noncan_three_codes_per_line_many_lines(self):
        for wrap in (j1850, iso9141, kwp):
            with self.subTest(wrap=wrap.__name__):
                lines = [wrap(0x10, [0x43, 0x01, 0x71, 0x01, 0x74, 0x03, 0x00]),
                         wrap(0x10, [0x43, 0x04, 0x42, 0x00, 0x00, 0x00, 0x00])]
                self.assertEqual(sd.decode_dtcs(lines), {"486B10" if wrap is not kwp else "80F110":
                                                         ["P0171", "P0174", "P0300", "P0442"]})

    def test_noncan_no_codes_is_none_not_undecoded(self):
        lines = [j1850(0x10, [0x47, 0, 0, 0, 0, 0, 0])]
        self.assertEqual(sd.decode_dtcs(lines), {"486B10": []})
        self.assertFalse(sd.dtc_undecoded(lines))

    def test_unreadable_reply_is_undecoded_not_none(self):
        """Data arrived but nothing decoded (e.g. a reply shape this parser doesn't know): never 'none'."""
        for lines in (["43 01 33 04 20"], ["7E8 05 99 01 02 03 04"]):
            with self.subTest(lines=lines):
                self.assertEqual(sd.decode_dtcs(lines), {})
                self.assertTrue(sd.dtc_undecoded(lines))

    def test_no_data_and_refusal_are_not_undecoded(self):
        self.assertFalse(sd.dtc_undecoded(["NO DATA"]))
        self.assertFalse(sd.dtc_undecoded(["SEARCHING...", "NO DATA"]))
        self.assertFalse(sd.dtc_undecoded(["BUS INIT: ...OK", j1850(0x10, [0x43, 0, 0, 0, 0, 0, 0])]))
        self.assertFalse(sd.dtc_undecoded(["7E8 03 7F 0A 11"]))  # mode 0A not supported (older CAN car)

    def test_set_dtcs_keeps_real_header_and_flag(self):
        rec = sd.new_scan("2026-12-02_1200")
        lines = ["18 DA F1 10 06 43 02 01 33 04 20"]
        sd.set_dtcs(rec, "03", sd.decode_dtcs(lines), lines)
        self.assertEqual(rec["ecus"]["PCM"]["header"], "18DAF110")
        self.assertEqual(rec["codes"]["stored"], ["P0133", "P0420"])
        sd.set_dtcs(rec, "07", {}, ["43 01 33"], undecoded=True)
        self.assertEqual(rec["dtc_undecoded"], ["07"])

    def test_markdown_round_trip_keeps_undecoded(self):
        md = ("# Scan 2026-12-02_1200\nStored (confirmed)   couldn't decode (reply under Raw DTC replies; codes "
              "unknown, NOT none)\nPending              PCM: P0420\n")
        rec = sd.from_markdown(md)
        self.assertEqual(rec["dtc_undecoded"], ["03"])
        self.assertEqual(rec["codes"]["pending"], ["P0420"])


class ScorecardUndecoded(unittest.TestCase):
    """#39: a purchase check must not pass 'no stored or pending codes' on a reply it couldn't decode."""

    def test_undecoded_codes_stay_pending(self):
        import tempfile
        import scorecard
        md = ("# Scan 2026-12-02_1200\nStored (confirmed)   couldn't decode (reply under Raw DTC replies; codes "
              "unknown, NOT none)\nPending              couldn't decode (reply under Raw DTC replies; codes "
              "unknown, NOT none)\nPermanent            couldn't decode (reply under Raw DTC replies; codes "
              "unknown, NOT none)\n")
        with tempfile.TemporaryDirectory() as t:
            f = Path(t) / "scan_2026-12-02_1200.md"
            f.write_text(md, encoding="utf-8")
            scan = scorecard.parse_scan(f)
        self.assertEqual(scan["dtcs_undecoded"], ["stored", "pending", "permanent"])
        sc = {"vehicle": {}, "listing": {}, "checks": [scorecard.new_check(r) for r in scorecard.STANDARD_CHECKS]}
        scorecard.apply_scan(sc, scan, 1)
        cm = scorecard.check_map(sc)
        self.assertEqual(cm["stored_codes"]["status"], "pending")
        self.assertEqual(cm["permanent_codes"]["status"], "pending")


@unittest.skipUnless(HAVE_SERIAL, "needs the repo venv (pyserial)")
class VinAndMode09(unittest.TestCase):
    """#39: the VIN joined every line and kept each line's 49 02 0N (0x49 = 'I')."""

    def test_vin_every_protocol(self):
        cases = {"can11": can_vin(lambda f: can11("7E8", f)), "can29": can_vin(lambda f: can29(0x10, f)),
                 "j1850": nc_vin(j1850), "iso9141": nc_vin(iso9141), "kwp": nc_vin(kwp)}
        for name, lines in cases.items():
            with self.subTest(name):
                self.assertEqual(obd_tool.vin_text(lines), VIN)

    def test_vin_lines_out_of_order(self):
        lines = nc_vin(j1850)
        self.assertEqual(obd_tool.vin_text(lines[::-1]), VIN)

    def test_no_vin(self):
        self.assertIsNone(obd_tool.vin_text(["NO DATA"]))

    def test_cvn_noncan(self):
        lines = [j1850(0x10, [0x49, 0x06, 0x01, 0x1A, 0x2B, 0x3C, 0x4D])]
        self.assertEqual(obd_tool.cvn_text(obd_tool.mode09_records(lines, 0x06, 4)["486B10"]), ["1A2B3C4D"])

    def test_dtc_text(self):
        self.assertEqual(obd_tool.dtc_text(["NO DATA"], {}), "none")
        self.assertTrue(obd_tool.dtc_text(["43 01 33 04 20"], {}).startswith("couldn't decode"))
        lines = ["18 DA F1 10 06 43 02 01 33 04 20"]
        self.assertEqual(obd_tool.dtc_text(lines, sd.decode_dtcs(lines)), "PCM: P0133, P0420")

    def test_mil_status_and_clear_reply_29bit_and_noncan(self):
        self.assertEqual(obd_tool.mil_status([can29(0x10, [0x06, 0x41, 0x01, 0x82, 0x07, 0xE5, 0x00])]),
                         (True, 2))
        self.assertEqual(obd_tool.mil_status([j1850(0x10, [0x41, 0x01, 0x81, 0x07, 0x65, 0x00])]), (True, 1))
        self.assertEqual(obd_tool.parse_clear_reply([can29(0x10, [0x03, 0x7F, 0x04, 0x78]),
                                                     can29(0x10, [0x01, 0x44])]), {"18DAF110": "ok"})
        self.assertEqual(obd_tool.parse_clear_reply([j1850(0x10, [0x44])]), {"486B10": "ok"})


@unittest.skipUnless(HAVE_SERIAL, "needs the repo venv (pyserial, python-OBD)")
class ScanEndToEnd(unittest.TestCase):
    """obd_tool.scan() on a J1850 car and a 29-bit CAN car (fake adapter): codes and VIN in .md and .json."""

    def run_scan(self, replies):
        import json
        import tempfile
        import test_scan_data as ts
        from unittest import mock
        with tempfile.TemporaryDirectory() as t, mock.patch.dict(ts.ELM, replies, clear=True):
            md, js = ts.run_fake_scan(t)
            return md.read_text(encoding="utf-8"), json.loads(js.read_text(encoding="utf-8"))

    def test_j1850_and_can29(self):
        cars = {
            "j1850": {"ATRV": ["12.4V"], "0100": ["41 00 BE 3F A8 13"], "ATDP": ["SAE J1850 VPW"],
                      "0902": nc_vin(j1850),
                      "03": [j1850(0x10, [0x43, 0x01, 0x71, 0x01, 0x74, 0x03, 0x00]),
                             j1850(0x10, [0x43, 0x04, 0x20, 0x00, 0x00, 0x00, 0x00])],
                      "07": [j1850(0x10, [0x47, 0x04, 0x42, 0x00, 0x00, 0x00, 0x00])], "0A": ["NO DATA"]},
            "can29": {"ATRV": ["12.4V"], "0100": ["41 00 BE 3F A8 13"], "ATDP": ["ISO 15765-4 (CAN 29/500)"],
                      "0902": can_vin(lambda f: can29(0x10, f)),
                      "03": [can29(0x10, [0x10, 0x0A, 0x43, 0x04, 0x01, 0x71, 0x01, 0x74]),
                             can29(0x10, [0x21, 0x03, 0x00, 0x04, 0x20, 0, 0, 0])],
                      "07": [can29(0x10, [0x04, 0x47, 0x01, 0x04, 0x42])], "0A": [can29(0x10, [0x02, 0x4A, 0x00])]},
        }
        for name, replies in cars.items():
            with self.subTest(name):
                md, rec = self.run_scan(replies)
                self.assertIn(f"VIN: {VIN}", md)
                self.assertIn("PCM: P0171, P0174, P0300, P0420", md)
                self.assertEqual(rec["vin"], VIN)
                self.assertEqual(rec["codes"]["stored"], ["P0171", "P0174", "P0300", "P0420"])
                self.assertEqual(rec["codes"]["pending"], ["P0442"])
                self.assertNotIn("dtc_undecoded", rec)


@unittest.skipUnless(HAVE_SERIAL, "needs the repo venv (pyserial)")
class LoggerAllProtocols(unittest.TestCase):
    """#39: obd_log read only header 7E8, so on 29-bit and non-CAN cars every PID came out unsupported."""

    class Fake:
        def __init__(self, replies):
            self.replies = replies

        def cmd(self, c, wait=5.0):
            return list(self.replies.get(c, ["NO DATA"]))

    def test_supported_and_query(self):
        import obd_log
        cases = {
            "can29": ({"0100": [can29(0x10, [0x06, 0x41, 0x00, 0xBE, 0x3F, 0xA8, 0x13])],
                       "010C05": [can29(0x10, [0x06, 0x41, 0x0C, 0x0B, 0xB8, 0x05, 0x7B])]}, 6),
            "j1850": ({"0100": [j1850(0x10, [0x41, 0x00, 0xBE, 0x3F, 0xA8, 0x13])],
                       "010C05": [j1850(0x10, [0x41, 0x0C, 0x0B, 0xB8])]}, 1),
        }
        for name, (replies, per) in cases.items():
            with self.subTest(name):
                e = self.Fake(replies)
                sup = obd_log.supported(e)
                self.assertTrue({0x05, 0x0C, 0x10} <= sup)
                self.assertEqual(obd_log.pids_per_request(e.cmd("0100")), per)
                q = obd_log.query(e, [0x0C, 0x05])
                self.assertEqual(q[0x0C], 750.0)
                if per == 6:
                    self.assertEqual(q[0x05], 0x7B - 40)


@unittest.skipUnless(HAVE_SERIAL, "needs the repo venv (pyserial)")
class RawGuardAllowList(unittest.TestCase):
    """#38: `raw` is an allow-list. Before the fix every AT/ST command passed and only some modes were refused."""

    def test_issue_bypasses_refused(self):
        for c in ["ATCAF0", "STPX D:04", "STPX H:7E0, D:2E F1 90 00", "STPXR", "85 02", "3001", "2C01",
                  "ATCAF0 0104"]:
            with self.subTest(c):
                self.assertIsNotNone(obd_tool.blocked(c))

    def test_writes_and_unknowns_refused(self):
        for c in ["04", "0 4", "14FFFFFF", "2E F1 90 00", "2F", "31 01", "10 03", "11 01", "27 01", "22 F1 90",
                  "08 01", "3B", "3D", "ATWM 81 13 F1 3E", "ATSD 00", "ATPP 0C SV 23", "ATFC SD 30", "ATMA",
                  "ATBRD 23", "STSBR 2000000", "STM", "ATCEA 10", "ZZ", "01XY", "0", "", "ATSH 3B3",
                  "ATSH 7E0", "ATSH 18DA10F1", "AT SH 7DF"]:
            with self.subTest(c):
                self.assertIsNotNone(obd_tool.blocked(c))

    def test_read_modes_and_info_commands_pass(self):
        for c in ["0100", "01 0C 0D", "010C1", "0201 00", "03", "0501", "0600", "07", "0902", "0A", "ATI",
                  "ATRV", "ATDP", "ATDPN", "ATH1", "ATH0", "ATS1", "ATE0", "ATZ", "ATSP0", "ATSP6", "ATCAF1",
                  "STI", "STDI", "STSN", "ati"]:
            with self.subTest(c):
                self.assertIsNone(obd_tool.blocked(c))

    def test_embedded_newline_cannot_smuggle_a_second_command(self):
        self.assertEqual(obd_tool.normalize("0100\r04"), "010004")  # sent as one mode-01 request
        self.assertIsNotNone(obd_tool.blocked("ATI\r04"))

    def test_refused_before_the_adapter_opens(self):
        from unittest import mock
        with mock.patch.object(obd_tool, "open_adapter", side_effect=AssertionError("port opened")), \
                mock.patch("sys.stdout"):
            with self.assertRaises(SystemExit):
                obd_tool.raw(["0100", "ATCAF0", "0104"])


class ReviewErrorReplies(unittest.TestCase):
    """Review of #39: error replies and truncated multi-frame replies are undecoded, never "none" or complete."""

    def test_error_status_lines_are_undecoded(self):
        for lines in (["CAN ERROR"], ["BUS ERROR"], ["UNABLE TO CONNECT"], ["STOPPED"], ["BUFFER FULL"], ["?"],
                      ["BUS INIT: ...ERROR"], ["7E8 06 43 02 04 30 04 57 <DATA ERROR"],
                      ["7E8 06 43 02 04 30 04 57", "7E9 06 43 01 07 31 00 <RX ERROR"],
                      ["SEARCHING...", "CAN ERROR"]):
            with self.subTest(lines=lines):
                self.assertTrue(sd.dtc_undecoded(lines))

    def test_truncated_isotp_is_undecoded_and_shown_partial(self):
        lines = ["7E8 10 0A 43 04 01 71 01 74"]  # count 4, first frame only: 2 of 4 codes arrived
        self.assertEqual(sd.decode_dtcs(lines), {"7E8": ["P0171", "P0174"]})
        self.assertTrue(sd.dtc_undecoded(lines))
        self.assertTrue(sd.dtc_undecoded(["7E8 10 0A 43 04 01 71 01 74", "BUFFER FULL"]))
        if HAVE_SERIAL:
            t = obd_tool.dtc_text(lines, sd.decode_dtcs(lines))
            self.assertTrue(t.startswith("PCM: P0171, P0174; couldn't decode the rest"), t)
            rec = sd.from_markdown(f"# Scan 2026-12-02_1200\nStored (confirmed)   {t}\n")
            self.assertEqual((rec["dtc_undecoded"], rec["codes"]["stored"]), (["03"], ["P0171", "P0174"]))

    def test_complete_replies_are_not_undecoded(self):
        self.assertFalse(sd.dtc_undecoded(["7E8 06 43 02 04 30 04 57", "7E9 10 08 43 03 07 00 07 31",
                                           "7E9 21 07 41 00 00 00 00 00"]))


def scan_rec(**kw):
    rec = sd.new_scan("2026-12-02_1200")
    rec.update(kw)
    return rec


class ReviewConsumers(unittest.TestCase):
    """Review of #39: every reader of the code lists treats an undecoded mode as unknown, never as no codes."""

    def test_misfire_not_ruled_out(self):
        import misfire
        rows = [{"mid": 0x21, "tid": 0x80, "index": 0, "value": 0.1, "min": 0, "max": 1, "units": "ratio",
                 "status": "PASS"}]
        base = dict(readiness={"MISFIRE_MONITORING": "complete"}, mode06=rows,
                    since_clear={"distance_km": 5000.0, "warmups": 100, "minutes": None})
        self.assertEqual(misfire.analyse(scan_rec(**base))["verdict"], "no_data")  # control: ruled out
        for modes in (["03"], ["07"], ["0A"]):
            with self.subTest(modes=modes):
                r = misfire.analyse(scan_rec(dtc_undecoded=modes, **base))
                self.assertEqual(r["verdict"], "codes_unreadable")
                self.assertFalse(r["misfires_ruled_out"])

    def test_clear_check_says_unreadable_not_no_clear(self):
        import clear_check
        ready = {"MISFIRE_MONITORING": "complete", "FUEL_SYSTEM_MONITORING": "complete",
                 "COMPONENT_MONITORING": "complete", "CATALYST_MONITORING": "incomplete"}
        seen = clear_check.verdict(scan_rec(readiness=ready, codes={"stored": [], "pending": [],
                                                                    "permanent": ["P0420"]}))
        self.assertEqual(seen["verdict"], "recent")  # control: permanent with no stored code, monitor not done
        r = clear_check.verdict(scan_rec(readiness=ready, dtc_undecoded=["0A"]))
        self.assertEqual(r["verdict"], "unknown")
        self.assertIn("unreadable", r["reason"])
        self.assertNotIn("no clear in the last few drives", r["text"]["buyer"])
        self.assertEqual(r["codes_unreadable"], ["permanent"])
        self.assertTrue(any("unreadable" in e for e in r["evidence"]))

    def test_cat_check_bank_never_ok_on_unreadable_codes(self):
        import cat_check
        scan = {"m06": [{"bank": 1, "mid": 0x21, "tid": 0x80, "index": 0, "value": 0.1, "limit": 1.0,
                         "status": "PASS", "used_pct": 10}], "codes": {"stored": [], "pending": [], "permanent": []}}
        self.assertEqual(cat_check.bank_verdicts(scan, [], None, {})[0]["verdict"], "ok")
        scan["codes_unreadable"] = ["stored"]
        b = cat_check.bank_verdicts(scan, [], None, {})[0]
        self.assertEqual(b["verdict"], "unknown")
        import json
        import tempfile
        with tempfile.TemporaryDirectory() as t:
            (Path(t) / "scans").mkdir()
            rec = scan_rec(file="scan_2026-12-02_1200", dtc_undecoded=["03", "07"])
            (Path(t) / "scans" / "scan_2026-12-02_1200.json").write_text(json.dumps(rec), encoding="utf-8")
            self.assertEqual(cat_check.scan_part(Path(t))["codes_unreadable"], ["pending", "stored"])

    def test_converter_gate_blocks_on_unreadable_codes(self):
        import tempfile
        import converter_gate
        with tempfile.TemporaryDirectory() as t:
            g = converter_gate.gate(t, scans=[scan_rec(file="scan_2026-12-02_1200", dtc_undecoded=["03"])])
        self.assertFalse(g["clear"])
        self.assertTrue(any("unreadable" in r for r in g["reasons"]))

    def test_evap_check_prints_unreadable(self):
        import contextlib
        import io
        import tempfile
        import evap_check
        md = ("# Scan 2026-12-02_1200\nStored (confirmed)   couldn't decode (reply under Raw DTC replies; codes "
              "unknown, NOT none)\nPending              none\nPermanent            none\n")
        with tempfile.TemporaryDirectory() as t:
            (Path(t) / "scans").mkdir()
            f = Path(t) / "scans" / "scan_2026-12-02_1200.md"
            f.write_text(md, encoding="utf-8")
            r = evap_check.scan_report(Path(t), f)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                evap_check.print_scan(r)
        self.assertEqual(r["codes_unreadable"], ["stored"])
        self.assertIn("codes unreadable", out.getvalue())
        self.assertNotIn("no evap codes", out.getvalue())

    def test_scorecard_pending_code_plus_unreadable_stored_is_not_warn(self):
        import scorecard
        sc = {"vehicle": {}, "listing": {}, "checks": [scorecard.new_check(r) for r in scorecard.STANDARD_CHECKS]}
        scan = {"vin": None, "dtcs": {"stored": [], "pending": ["P0442"], "permanent": []},
                "dtcs_undecoded": ["stored"], "mil": None, "monitors": {}, "distance_km": None, "warmups": None,
                "minutes_since_clear": None, "calid": None, "cvn": None, "mode06": [], "date": None}
        scorecard.apply_scan(sc, scan, 1)
        c = scorecard.check_map(sc)["stored_codes"]
        self.assertEqual(c["status"], "pending")
        self.assertIn("P0442", c["detail"])


class ReviewFixCheckPermanent(unittest.TestCase):
    """Review of #39: an undecoded permanent reply never reads as 'erased'."""

    def test_permanent_unreadable(self):
        import contextlib
        import io
        import json
        import shutil
        import tempfile
        import fix_check
        src = Path(__file__).resolve().parent / "fixtures" / "fix_check" / "held"
        with tempfile.TemporaryDirectory() as t:
            d = Path(t) / "held"
            shutil.copytree(src, d)
            data = fix_check.load_fixes(d)
            res = fix_check.evaluate(d, fix_check.pick_fix(data))
            self.assertTrue(res["permanent_cleared"])  # control: P0457 erased
            stem = sorted(p.stem for p in (d / "scans").glob("scan_*.json"))[-1]
            f = d / "scans" / f"{stem}.json"
            rec = json.loads(f.read_text())
            rec["dtc_undecoded"] = ["0A"]
            rec["codes"]["permanent"] = []
            f.write_text(json.dumps(rec))
            res = fix_check.evaluate(d, fix_check.pick_fix(data))
            self.assertEqual((res["permanent_cleared"], res["permanent"]), ([], []))
            self.assertTrue(res["permanent_unreadable"])
            txt = fix_check.render(res) + fix_check.one_line(res)
            self.assertNotIn("erased", txt)
            self.assertIn("can't tell", txt)


@unittest.skipUnless(HAVE_SERIAL, "needs the repo venv (pyserial)")
class ReviewLeakHunt(unittest.TestCase):
    """Review of #39: leak_hunt refuses a car without its PIDs and asks one PID per request on non-CAN."""

    class Fake:
        def __init__(self, sup_bits, per_pid):
            self.sup, self.per_pid, self.sent = sup_bits, per_pid, []

        def cmd(self, c, wait=5.0):
            self.sent.append(c)
            if c in ("0100", "0120", "0140"):
                return [j1850(0x10, [0x41, int(c[2:], 16)] + self.sup.get(c, [0, 0, 0, 0]))]
            if c.startswith("01") and len(c) == 4 and c[2:] in self.per_pid:
                return [j1850(0x10, [0x41, int(c[2:], 16)] + self.per_pid[c[2:]])]
            return ["NO DATA"] if c.startswith("01") else ["OK"]

        def close(self):
            pass

    def run_main(self, fake):
        import contextlib
        import io
        import os
        import tempfile
        from unittest import mock
        import leak_hunt
        cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as t:
            os.chdir(t)
            try:
                with mock.patch.object(leak_hunt, "open_adapter", lambda *a, **k: fake), \
                        mock.patch.object(leak_hunt, "say", lambda m: None), \
                        mock.patch.object(sys, "argv", ["leak_hunt", "0.002"]), \
                        contextlib.redirect_stdout(io.StringIO()):
                    leak_hunt.main()
            finally:
                os.chdir(cwd)

    def test_refuses_without_wideband(self):
        sup = {"0100": [0x1F, 0xB8, 0x80, 0x01]}  # 03-08, 0B-0D, 0F-10, 11, 20: no 34/38
        with self.assertRaises(SystemExit) as cm:
            self.run_main(self.Fake(sup, {}))
        self.assertIn("34 38", str(cm.exception))

    def test_noncan_one_pid_per_request(self):
        bits = {"0100": 0, "0120": 0}
        want = [0x0C, 0x10, 0x06, 0x08, 0x34, 0x38]
        sup = {}
        for base in (0x00, 0x20):
            v = sum(1 << (31 - (p - base - 1)) for p in want if base < p <= base + 32) | 1  # +next block
            sup[f"01{base:02X}"] = list(v.to_bytes(4, "big"))
        per = {"0C": [0x0B, 0xB8], "10": [0x01, 0xF4], "06": [0x80], "08": [0x80],
               "34": [0x80, 0x00, 0x80, 0x00], "38": [0x80, 0x00, 0x80, 0x00]}
        fake = self.Fake(sup, per)
        self.run_main(fake)
        reqs = [c for c in fake.sent if c.startswith("01") and c not in ("0100", "0120", "0140")]
        self.assertTrue(reqs)
        self.assertTrue(all(len(c) == 4 for c in reqs), reqs)


if __name__ == "__main__":
    unittest.main()
