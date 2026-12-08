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


class FakeElm:
    """Adapter stand-in for `raw`: replies[cmd] is a list of successive replies (the last repeats)."""

    def __init__(self, replies, late=None, clock=None, cmd_s=1.0):
        self.replies, self.sent, self.closed = {k: list(v) for k, v in replies.items()}, [], False
        self.late = list(late or [])     # successive Elm.more() replies ([] = nothing more)
        self.clock, self.cmd_s = clock, cmd_s

    def cmd(self, c, wait=5.0):
        self.sent.append(c)
        if self.clock is not None:
            self.clock[0] += self.cmd_s
        seq = self.replies.get(c, [["OK"]])
        return seq.pop(0) if len(seq) > 1 else seq[0]

    def more(self, wait=1.0):
        self.sent.append("<more>")
        return self.late.pop(0) if self.late else []

    def close(self):
        self.closed = True


KEY_OFF = ["SEARCHING...", "UNABLE TO CONNECT"]


@unittest.skipUnless(HAVE_SERIAL, "needs the repo venv (pyserial)")
class RawKeyOff(unittest.TestCase):
    """#103: a key-off batch says "key off" once, not UNABLE TO CONNECT per PID."""

    def run_raw(self, args, replies, late=None, cmd_s=1.0):
        import io
        from unittest import mock
        clock = [1000.0]   # fake monotonic clock: each request takes cmd_s, each sleep its seconds

        def sleep(s):
            slept.append(s)
            clock[0] += s
        e, out, slept = FakeElm(replies, late, clock, cmd_s), io.StringIO(), []
        with mock.patch.object(obd_tool, "open_adapter", return_value=e), \
                mock.patch.object(obd_tool.time, "monotonic", side_effect=lambda: clock[0]), \
                mock.patch.object(obd_tool.time, "sleep", side_effect=sleep), mock.patch("sys.stdout", out):
            try:
                obd_tool.raw(args)
                rc = 0
            except SystemExit as x:
                rc = x.code
        return rc, out.getvalue(), e, slept

    def test_key_off_one_message_rest_skipped_at_still_run(self):
        rc, out, e, _ = self.run_raw(["ATRV", "010C", "0105", "ATI", "010D"],
                                     {"ATRV": [["12.4V"]], "010C": [KEY_OFF], "ATI": [["ELM327 v1.4b"]]})
        self.assertEqual(rc, obd_tool.KEY_OFF_EXIT)
        self.assertNotEqual(rc, 0)
        self.assertEqual(out.count("KEY OFF:"), 1)
        self.assertEqual(out.count("UNABLE TO CONNECT"), 1)   # only inside the one key-off line
        self.assertIn("Turn the key on", out)
        self.assertEqual(e.sent, ["ATRV", "010C", "ATI"])     # 0105/010D never sent; AT commands still run
        self.assertIn("ATRV: ['12.4V']", out)
        self.assertIn("ATI: ['ELM327 v1.4b']", out)
        self.assertIn("Skipped (key off): 0105 010D", out)
        self.assertTrue(e.closed)

    def test_bus_init_error_is_key_off_no_data_is_not(self):
        self.assertTrue(obd_tool.key_off_reply(["BUS INIT: ...ERROR"]))
        self.assertTrue(obd_tool.key_off_reply(KEY_OFF))
        self.assertFalse(obd_tool.key_off_reply(["NO DATA"]))
        self.assertFalse(obd_tool.key_off_reply(["41 0C 0B B8"]))

    def test_key_on_batch_unchanged(self):
        rc, out, e, _ = self.run_raw(["010C", "0105"], {"010C": [["41 0C 0B B8"]], "0105": [["NO DATA"]]})
        self.assertEqual(rc, 0)
        self.assertEqual(out, "010C: ['41 0C 0B B8']\n0105: ['NO DATA']\n")

    def test_wait_until_key_on(self):
        rc, out, e, slept = self.run_raw(["--wait", "10", "010C", "0105"],
                                         {"010C": [KEY_OFF, KEY_OFF, ["41 0C 00 00"]], "0105": [["41 05 3C"]]})
        self.assertEqual(rc, 0)
        self.assertEqual(slept, [obd_tool.KEY_OFF_POLL_S] * 2)
        self.assertNotIn("KEY OFF:", out)
        self.assertIn("010C: ['41 0C 00 00']", out)
        self.assertIn("0105: ['41 05 3C']", out)

    def test_wait_gives_up_on_a_wall_clock_deadline(self):
        """Review: each re-ask takes up to 10 s with the key off, so --wait counts real time, not just sleeps."""
        rc, out, e, slept = self.run_raw(["--wait", "60", "010C", "0105"], {"010C": [KEY_OFF]}, cmd_s=10.0)
        self.assertEqual(rc, obd_tool.KEY_OFF_EXIT)
        self.assertEqual(out.count("KEY OFF:"), 1)
        self.assertNotIn("0105", e.sent)
        asks = e.sent.count("010C")
        # 60 s at 12 s per (2 s sleep + 10 s ask): 1 first ask + 5 re-asks, not 30 re-asks (sleep sum = 60)
        self.assertLessEqual(asks, 6)
        self.assertLess(sum(slept), 60)

    def test_wait_short_deadline(self):
        rc, out, e, slept = self.run_raw(["--wait", "4", "010C"], {"010C": [KEY_OFF]})
        self.assertEqual(rc, obd_tool.KEY_OFF_EXIT)
        self.assertLessEqual(sum(slept), 4)
        self.assertEqual(out.count("KEY OFF:"), 1)

    def test_searching_only_reads_the_late_reply(self):
        """Review: a reply that is only SEARCHING... (search outlasted the wait) is read on, so a late UNABLE TO
        CONNECT isn't lost and 0105 never goes to a busy adapter."""
        rc, out, e, _ = self.run_raw(["010C", "0105"], {"010C": [["SEARCHING..."]]}, late=[["UNABLE TO CONNECT"]])
        self.assertEqual(rc, obd_tool.KEY_OFF_EXIT)
        self.assertEqual(e.sent, ["010C", "<more>"])
        self.assertEqual(out.count("KEY OFF:"), 1)
        self.assertIn("Skipped (key off): 0105", out)

    def test_searching_only_late_data_is_printed(self):
        rc, out, e, _ = self.run_raw(["010C", "0105"], {"010C": [["SEARCHING..."]], "0105": [["41 05 7B"]]},
                                     late=[["41 0C 00 00"]])
        self.assertEqual(rc, 0)
        self.assertIn("010C: ['SEARCHING...', '41 0C 00 00']", out)
        self.assertIn("0105: ['41 05 7B']", out)

    def test_searching_with_nothing_late_asks_once_more_then_no_answer(self):
        rc, out, e, _ = self.run_raw(["010C", "0105"], {"010C": [["SEARCHING..."]]})
        self.assertEqual(rc, obd_tool.NO_ANSWER_EXIT)
        self.assertEqual(e.sent, ["010C", "<more>", "010C"])   # one retry, then the checks
        self.assertNotIn("KEY OFF:", out)
        self.assertEqual(out.count("NO ANSWER:"), 1)
        self.assertNotIn("0105", e.sent)

    def test_empty_reply_is_adapter_no_answer_not_key_off(self):
        """Review 2: an adapter that sends nothing is not "key off" (all() over [] was True)."""
        self.assertFalse(obd_tool.searching_only([]))
        rc, out, e, _ = self.run_raw(["010C", "0105"], {"010C": [[]]})
        self.assertEqual(rc, obd_tool.NO_ANSWER_EXIT)
        self.assertNotEqual(rc, obd_tool.KEY_OFF_EXIT)
        self.assertEqual(e.sent, ["010C", "<more>", "010C"])
        self.assertIn("NO ANSWER: the adapter didn't answer 010C (no reply", out)
        self.assertNotIn("KEY OFF", out)
        self.assertIn("Skipped (no answer): 0105", out)
        import car_checks as cc
        self.assertFalse(cc.raw_key_off(rc, out))
        self.assertEqual(cc.rpm_coolant(out), (None, None))

    def test_stopped_is_no_answer_not_data(self):
        for first in (["STOPPED"], ["SEARCHING...", "STOPPED"]):
            with self.subTest(first):
                rc, out, e, _ = self.run_raw(["010C"], {"010C": [first, first]})
                self.assertEqual(rc, obd_tool.NO_ANSWER_EXIT)
                self.assertNotIn("010C: [", out)
                self.assertEqual(e.sent, ["010C", "<more>", "010C"])
        rc, out, _, _ = self.run_raw(["010C"], {"010C": [["STOPPED"], ["41 0C 00 00"]]})   # the retry answers
        self.assertEqual(rc, 0)
        self.assertIn("010C: ['41 0C 00 00']", out)

    def test_wait_equals_form(self):
        self.assertEqual(obd_tool.raw_args(["--wait=120", "010C"]), (["010C"], 120.0))
        self.assertEqual(obd_tool.raw_args(["010C", "--wait", "30"]), (["010C"], 30.0))
        with self.assertRaises(SystemExit):
            obd_tool.raw_args(["--wait=x"])

    def test_gate_parser_reads_key_off_output(self):
        """car_checks' gate parses this output: no reply lines, so rpm/coolant are None and raw_key_off is True."""
        import car_checks as cc
        rc, out, _, _ = self.run_raw(["010C", "0105"], {"010C": [KEY_OFF]})
        self.assertEqual(cc.rpm_coolant(out), (None, None))
        self.assertTrue(cc.raw_key_off(rc, out))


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


class ReviewPartialDecodes(unittest.TestCase):
    """Round-2 review of #39: a code list that decoded only partly is never shown or used as complete."""

    def scorecard(self, stored, undecoded, permanent=()):
        import scorecard
        sc = {"vehicle": {}, "listing": {"asking_price": 5000},
              "checks": [scorecard.new_check(r) for r in scorecard.STANDARD_CHECKS]}
        scan = {"vin": None, "dtcs": {"stored": list(stored), "pending": [], "permanent": list(permanent)},
                "dtcs_undecoded": list(undecoded), "mil": None, "monitors": {}, "distance_km": None,
                "warmups": None, "minutes_since_clear": None, "calid": None, "cvn": None, "mode06": [], "date": None}
        scorecard.apply_scan(sc, scan, 1)
        return sc

    def test_clear_check_no_perm_only_from_partial_stored(self):
        import clear_check
        ready = {"MISFIRE_MONITORING": "complete", "FUEL_SYSTEM_MONITORING": "complete",
                 "COMPONENT_MONITORING": "complete", "CATALYST_MONITORING": "incomplete"}
        codes = {"stored": ["P0430", "P0457"], "pending": [], "permanent": ["P0455"]}
        self.assertEqual(clear_check.verdict(scan_rec(readiness=ready, codes=codes))["verdict"], "recent")  # control
        for modes in (["03"], ["07"]):
            with self.subTest(modes=modes):
                r = clear_check.verdict(scan_rec(readiness=ready, codes=codes, dtc_undecoded=modes))
                self.assertNotEqual(r["verdict"], "recent")
                self.assertEqual(r["verdict"], "unknown")
                self.assertFalse(any("P0455 with no stored code" in e for e in r["evidence"]), r["evidence"])
                self.assertTrue(any("can't be checked" in e for e in r["evidence"]), r["evidence"])
                for t in r["text"].values():
                    self.assertNotIn("P0455", t)
        rc = clear_check.verdict(scan_rec(readiness=ready, codes=codes, dtc_undecoded=["03"],
                                          since_clear={"distance_km": 8000.0, "warmups": 200, "minutes": None}))
        self.assertFalse(any("P0455 with no stored code" in e for e in rc["evidence"]), rc["evidence"])

    def test_scorecard_partial_stored_is_marked_and_provisional(self):
        import scorecard
        sc = self.scorecard(["P0430", "P0457"], ["stored"])
        c = scorecard.check_map(sc)["stored_codes"]
        self.assertEqual(c["status"], "fail")
        self.assertTrue(c["incomplete"])
        self.assertEqual(c["value"], "P0430, P0457 " + scorecard.PARTIAL)
        self.assertIn(scorecard.PARTIAL, c["detail"])
        full = scorecard.check_map(self.scorecard(["P0430", "P0457"], []))["stored_codes"]
        self.assertEqual((full["value"], full["incomplete"]), ("P0430, P0457", False))  # control
        p = scorecard.check_map(self.scorecard([], [], permanent=["P0455"]))["permanent_codes"]
        self.assertNotIn(scorecard.PARTIAL, p["value"])
        p = scorecard.check_map(self.scorecard([], ["permanent"], permanent=["P0455"]))["permanent_codes"]
        self.assertEqual(p["value"], "1 permanent " + scorecard.PARTIAL)

    def test_compare_handoff_sheet_keep_the_marker(self):
        import compare
        import handoff
        import scorecard
        sc = self.scorecard(["P0430", "P0457"], ["stored"])
        row = compare.car("x", sc)
        self.assertIn(row["status"], ("provisional", "walk_away"))
        self.assertTrue(any("code list incomplete" in w for w in row["pending"]), row["pending"])
        full = compare.car("x", self.scorecard(["P0430", "P0457"], []))
        self.assertFalse(any("code list incomplete" in w for w in full["pending"]))
        h = handoff.handoff_text(handoff.handoff_data(sc))
        self.assertIn(scorecard.PARTIAL, h)
        g = scorecard.compute_grade(sc)
        shown, _ = scorecard.sheet_flags(sc, g, limit=10)
        st = [f for f in shown if f["id"] == "stored_codes"]
        self.assertTrue(st and scorecard.PARTIAL in st[0]["value"], shown)

    def test_evap_check_marks_partial_list(self):
        import contextlib
        import io
        import tempfile
        import evap_check
        md = ("# Scan 2026-12-02_1200\nStored (confirmed)   PCM: P0455; couldn't decode the rest (reply incomplete, "
              "more codes may be missing; see Raw DTC replies)\nPending              none\nPermanent            none\n")
        with tempfile.TemporaryDirectory() as t:
            (Path(t) / "scans").mkdir()
            f = Path(t) / "scans" / "scan_2026-12-02_1200.md"
            f.write_text(md, encoding="utf-8")
            r = evap_check.scan_report(Path(t), f)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                evap_check.print_scan(r)
                evap_check.print_monitor(evap_check.monitor_report(Path(t)))
        self.assertIn("P0455 (couldn't decode the rest: more may be missing)", out.getvalue())
        self.assertIn("unreadable rest", out.getvalue())

    def test_response_pending_without_answer_is_undecoded(self):
        self.assertTrue(sd.dtc_undecoded(["7E8 03 7F 03 78"]))
        self.assertTrue(sd.dtc_undecoded(["7E8 03 7F 03 78", "7E9 02 43 00"]))  # PCM must not drop out silently
        self.assertTrue(sd.dtc_undecoded(["18 DA F1 10 03 7F 07 78"]))
        self.assertFalse(sd.dtc_undecoded(["7E8 03 7F 03 78", "7E8 06 43 02 04 30 04 57"]))  # answer came later
        for nrc in ("11", "12", "31"):
            with self.subTest(nrc=nrc):
                self.assertFalse(sd.dtc_undecoded([f"7E8 03 7F 0A {nrc}"]))  # really not supported

    def test_frame_shorter_than_its_length_is_undecoded(self):
        for lines in (["7E9 06"], ["7E8 02 43 00", "7EA 01"], ["7E8 06 43 02 04 30"],
                      ["7E8 10 0A 43 04 04 30 04 57"],
                      ["7E8 10 0E 43 06 01 71 01 74", "7E8 21 03 00 04 20 04 30"]):
            with self.subTest(lines=lines):
                self.assertTrue(sd.dtc_undecoded(lines))
        self.assertFalse(sd.dtc_undecoded(["7E8 10 08 43 03 07 00 07 31", "7E8 21 07 41 00 00 00 00 00"]))


class ReviewRound3Undecoded(unittest.TestCase):
    """Round-3 review of #39: negative replies, cut-short non-CAN lines and ISO-TP sequence gaps are undecoded."""

    def test_only_nrc_11_12_31_mean_not_supported(self):
        for lines in (["7E8 03 7F 03 21"], ["7E8 03 7F 03 21", "7E9 02 43 00"], ["7E8 03 7F 03 78", "7E8 03 7F 03 21"],
                      ["7E8 03 7F 03 22"], ["7E8 03 7F 03 10"], ["7E8 03 7F 03 7E"], ["48 6B 10 7F 03 00 21 12"],
                      ["18 DA F1 10 03 7F 07 21"]):
            with self.subTest(lines=lines):
                self.assertTrue(sd.dtc_undecoded(lines))
        for lines in (["7E8 03 7F 0A 11"], ["7E8 03 7F 0A 12"], ["7E8 03 7F 0A 31"], ["18 DA F1 10 03 7F 0A 12"],
                      ["48 6B 10 7F 0A 00 11 12"], ["7E8 03 7F 0A 11", "7E9 02 4A 00"]):
            with self.subTest(lines=lines):
                self.assertFalse(sd.dtc_undecoded(lines))

    def test_busy_pcm_is_never_ruled_out(self):
        import misfire
        lines = ["7E8 03 7F 03 21", "7E9 02 43 00"]
        rec = scan_rec(readiness={"MISFIRE_MONITORING": "complete"}, mode06=[],
                       since_clear={"distance_km": 5000.0, "warmups": 100, "minutes": None})
        sd.set_dtcs(rec, "03", sd.decode_dtcs(lines), lines, undecoded=sd.dtc_undecoded(lines))
        r = misfire.analyse(rec)
        self.assertEqual(r["verdict"], "codes_unreadable")
        self.assertFalse(r["misfires_ruled_out"])
        if HAVE_SERIAL:
            self.assertIn("couldn't decode the rest", obd_tool.dtc_text(lines, sd.decode_dtcs(lines)))

    def test_cut_short_noncan_line_is_undecoded(self):
        for lines in (["48 6B 10 43 01"], ["48 6B 10 43 01 33 7A"], ["48 6B 10 47 01 33 04 20 7A"],
                      ["86 F1 10 4A 01 33 7A"]):
            with self.subTest(lines=lines):
                self.assertTrue(sd.dtc_undecoded(lines))
        for lines in ([j1850(0x10, [0x43, 0x01, 0x33, 0x04, 0x20, 0, 0])],
                      [iso9141(0x10, [0x43, 0, 0, 0, 0, 0, 0])], [kwp(0x10, [0x47, 0x01, 0x33, 0, 0, 0, 0])],
                      ["BUS INIT: ...OK", "48 6B 10 43 00 00 00 00 00 00 12"]):
            with self.subTest(lines=lines):
                self.assertFalse(sd.dtc_undecoded(lines))

    def test_isotp_sequence_gaps_and_repeats_are_undecoded(self):
        ff = "7E8 10 0E 43 06 01 01 01 02"
        for lines in ([ff, "7E8 21 01 03 01 04 01 05", "7E8 21 01 03 01 04 01 05"],  # repeat: P0106 lost
                      [ff, "7E8 22 01 03 01 04 01 05", "7E8 23 01 06 00 00 00 00"],  # gap
                      ["7E8 21 01 03 01 04 01 05"]):                              # no first frame
            with self.subTest(lines=lines):
                self.assertTrue(sd.dtc_undecoded(lines))
        ok = [ff, "7E9 02 43 00", "7E8 21 01 03 01 04 01 05", "7E9 03 7F 03 11", "7E8 22 01 06 00 00 00 00"]
        self.assertFalse(sd.dtc_undecoded(ok))
        self.assertEqual(sd.decode_dtcs(ok)["7E8"], ["P0101", "P0102", "P0103", "P0104", "P0105", "P0106"])
        # 16+ frames: the sequence wraps 2F -> 20
        n = 2 + 2 * 50
        data = [0x43, 50] + [b for i in range(50) for b in (0x01, i)]
        frames = [f"7E8 1{n >> 8:X} {n & 0xFF:02X} " + " ".join(f"{b:02X}" for b in data[:6])]
        rest, sn = data[6:], 1
        while rest:
            chunk, rest = rest[:7], rest[7:]
            frames.append(f"7E8 2{sn:X} " + " ".join(f"{b:02X}" for b in chunk + [0] * (7 - len(chunk))))
            sn = (sn + 1) & 0xF
        self.assertFalse(sd.dtc_undecoded(frames))
        self.assertEqual(len(sd.decode_dtcs(frames)["7E8"]), 50)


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
