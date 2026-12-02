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
        self.assertFalse(sd.dtc_undecoded(["SEARCHING...", "UNABLE TO CONNECT"]))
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
                  "ATBRD 23", "STSBR 2000000", "STM", "ATCEA 10", "ZZ", "01XY", "0", ""]:
            with self.subTest(c):
                self.assertIsNotNone(obd_tool.blocked(c))

    def test_read_modes_and_info_commands_pass(self):
        for c in ["0100", "01 0C 0D", "010C1", "0201 00", "03", "0501", "0600", "07", "0902", "0A", "ATI",
                  "ATRV", "ATDP", "ATDPN", "ATH1", "ATH0", "ATS1", "ATE0", "ATZ", "ATSP0", "ATSP6", "ATCAF1",
                  "ATSH 7E0", "ATSH 18DA10F1", "STI", "STDI", "STSN", "ati"]:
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


if __name__ == "__main__":
    unittest.main()
