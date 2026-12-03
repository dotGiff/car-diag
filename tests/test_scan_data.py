"""Structured scan records (tools/scan_data.py) and the live scan path in tools/obd_tool.py.

Run: python -m unittest discover -s tests
"""
import contextlib
import io
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import scan_data as sd  # noqa: E402

FIX = ROOT / "tests" / "fixtures" / "scan_data"
EXAMPLE_SCANS = ROOT / "examples" / "2012-ford-fusion" / "scans"
REAL = ["scan_2026-11-28_1127", "scan_2026-12-01_1714"]   # real Fusion scans (VIN masked in examples/)
SYNTH = "scan_2026-12-02_0900"                            # synthetic: two ECUs, multi-frame, newest format

try:
    import obd  # noqa: F401
    import serial  # noqa: F401
    HAVE_OBD = True
except ImportError:
    HAVE_OBD = False


def md_mode06_lines(text):
    return [l for l in text.splitlines() if l.startswith("  ") and " val=" in l]


class ConvertRealScans(unittest.TestCase):
    """The two bundled Fusion scans convert to the frozen expected records, value for value."""

    def test_matches_expected_fixture(self):
        for stem in REAL:
            with self.subTest(stem):
                got = sd.from_markdown((EXAMPLE_SCANS / f"{stem}.md").read_text(encoding="utf-8"), f"{stem}.md")
                want = json.loads((FIX / f"{stem}.expected.json").read_text(encoding="utf-8"))
                self.assertEqual(got, want)

    def test_examples_json_is_current(self):
        """examples/.../scans/*.json are what the converter makes today (re-run `scan_data convert --force`)."""
        for stem in REAL:
            with self.subTest(stem):
                self.assertEqual(sd.load_scan(EXAMPLE_SCANS / f"{stem}.json"),  # load_scan adds not_read [] (#80)
                                 dict(sd.from_markdown((EXAMPLE_SCANS / f"{stem}.md").read_text(encoding="utf-8"),
                                                       f"{stem}.md"), not_read=[]))

    def test_codes_readiness_counters(self):
        rec = sd.from_markdown((EXAMPLE_SCANS / "scan_2026-11-28_1127.md").read_text(encoding="utf-8"))
        self.assertEqual(rec["ecus"], {"PCM": {"header": "7E8", "stored": ["P0430", "P0457"],
                                               "pending": ["P0430", "P0457"],
                                               "permanent": ["P0455", "P0430", "P0457"]}})
        self.assertTrue(rec["mil"])
        self.assertEqual(rec["dtc_count"], 2)
        self.assertEqual(rec["ignition"], "spark")
        self.assertEqual(rec["readiness"]["EVAPORATIVE_SYSTEM_MONITORING"], "incomplete")
        self.assertEqual(rec["readiness"]["CATALYST_MONITORING"], "complete")
        self.assertEqual(rec["readiness"]["SECONDARY_AIR_SYSTEM_MONITORING"], "not_supported")
        self.assertEqual(sum(v == "complete" for v in rec["readiness"].values()), 7)
        self.assertEqual(rec["since_clear"], {"distance_km": 1649.0, "warmups": 61, "minutes": None})
        self.assertEqual(rec["mil_on"], {"distance_km": 1505.0, "minutes": None})
        self.assertIsNone(rec["vin_last6"])  # examples/ VIN is masked

    def test_mode06_values_exact(self):
        """Every val/min/max/unit on every Mode 06 line, and FAIL exactly where the .md says FAIL."""
        for stem in REAL:
            text = (EXAMPLE_SCANS / f"{stem}.md").read_text(encoding="utf-8")
            rows = sd.from_markdown(text)["mode06"]
            lines = md_mode06_lines(text)
            self.assertEqual(len(rows), len(lines))
            for row, line in zip(rows, lines):
                with self.subTest(stem=stem, line=line):
                    m = re.search(r"val=(\S+) (.+?) min=(\S+) .+? max=(\S+) ", line + " ")
                    self.assertEqual((row["value"], row["units"], row["min"], row["max"]),
                                     (float(m.group(1)), m.group(2), float(m.group(3)), float(m.group(4))))
                    self.assertEqual(row["status"] == "FAIL", "<-- FAIL" in line)
                    self.assertIsNotNone(row["mid"])
        rows = sd.from_markdown((EXAMPLE_SCANS / "scan_2026-12-01_1714.md").read_text(encoding="utf-8"))["mode06"]
        cat2 = [r for r in rows if r["mid"] == 0x22]
        self.assertEqual([(r["value"], r["max"], r["status"]) for r in cat2], [(0.546875, 0.44921875, "FAIL")])
        cyl3 = [r for r in rows if r.get("cylinder") == 3]
        self.assertEqual([r["tid"] for r in cyl3], [0x0B, 0x0C, None, None])
        self.assertEqual(sum(r["status"] == "NOT RUN" for r in rows), 7)  # 0.090" x1, 0.020" x3, purge x3

    def test_raw_replies_decode_to_same_codes(self):
        """Recorded raw ATH1 replies (incl. the multi-frame 0A) through the live decoder = the printed codes."""
        for stem in REAL:
            conv = sd.from_markdown((EXAMPLE_SCANS / f"{stem}.md").read_text(encoding="utf-8"))
            live = sd.new_scan(stem[5:])
            for mode, lines in conv["raw_dtc"].items():
                sd.set_dtcs(live, mode, sd.decode_dtcs(lines), lines)
            self.assertEqual(live["ecus"], conv["ecus"])
            self.assertEqual(live["codes"], conv["codes"])


class ConvertSyntheticScan(unittest.TestCase):
    """Synthetic two-ECU scan in the newest .md format ([MID xx TID yy] tags, (not run), Mode 09, EVAP block).
    Made by running obd_tool.scan() against the fakes below; frozen so the converter can't drift."""

    def setUp(self):
        self.rec = sd.from_markdown((FIX / f"{SYNTH}.md").read_text(encoding="utf-8"), f"{SYNTH}.md")

    def test_matches_expected_fixture(self):
        want = json.loads((FIX / f"{SYNTH}.expected.json").read_text(encoding="utf-8"))
        self.assertEqual(self.rec, want)

    def test_multi_ecu_multi_frame(self):
        self.assertEqual(self.rec["ecus"]["TCM"], {"header": "7E9", "stored": ["P0700", "P0731", "P0741"],
                                                   "pending": ["P0731"], "permanent": []})
        self.assertEqual(self.rec["ecus"]["PCM"]["permanent"], ["P0455", "P0430", "P0457"])
        self.assertEqual(self.rec["codes"]["stored"], ["P0430", "P0457", "P0700", "P0731", "P0741"])
        self.assertEqual(self.rec["calibration"]["calid"], {"PCM": ["TESTCAL-PCM-0001"]})

    def test_tags_give_mid_and_tid(self):
        rows = self.rec["mode06"]
        self.assertTrue(all(r["mid"] is not None and r["tid"] is not None for r in rows))
        self.assertEqual([r["status"] for r in rows if r["mid"] == 0x3A], ["PASS", "NOT RUN", "FAIL"])
        o2 = [r for r in rows if r["mid"] == 0x01]
        self.assertEqual([(r["tid"], r["tid_name"]) for r in o2],
                         [(0x01, "Rich to lean sensor threshold voltage"), (0x85, None)])
        self.assertEqual({r.get("cylinder") for r in rows if r["mid"] >= 0xA2}, {1, 2})


class Loader(unittest.TestCase):
    def test_prefers_json_then_converts(self):
        with tempfile.TemporaryDirectory() as t:
            scans = Path(t) / "scans"
            scans.mkdir()
            md = scans / "scan_2026-11-28_1127.md"
            md.write_text((EXAMPLE_SCANS / md.name).read_text(encoding="utf-8"), encoding="utf-8")
            only_json = sd.new_scan("2026-12-03_0800")
            sd.save(sd.finish(only_json), scans / "scan_2026-12-03_0800.json")
            self.assertEqual(sd.load_scan(md)["source"], "markdown")          # converted on the fly
            self.assertFalse(md.with_suffix(".json").exists())                # ...and nothing written
            recs = sd.load_scans(t)
            self.assertEqual([r["file"] for r in recs], ["scan_2026-11-28_1127", "scan_2026-12-03_0800"])
            with contextlib.redirect_stdout(io.StringIO()):
                sd.convert([t])
            self.assertTrue(md.with_suffix(".json").exists())
            j = md.with_suffix(".json")
            j.write_text(j.read_text(encoding="utf-8").replace('"markdown"', '"obd_tool"'), encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()) as out:
                sd.convert([t], force=True)                                   # never rewrites a live JSON
            self.assertIn("written by obd_tool", out.getvalue())


# ----------------------------------------------------------------------------- fakes for obd_tool.scan()
VIN = "1TESTVIN00X123456"  # synthetic
ELM = {  # ELM/STN command -> reply lines, as the adapter returns them
    "ATRV": ["14.4V"], "0100": ["41 00 BE 3F A8 13"], "ATDP": ["AUTO, ISO 15765-4 (CAN 11/500)"],
    "0902": ["7E8 10 14 49 02 01 " + " ".join(f"{ord(c):02X}" for c in VIN[:3]),  # ATH1, ISO-TP
             "7E8 21 " + " ".join(f"{ord(c):02X}" for c in VIN[3:10]),
             "7E8 22 " + " ".join(f"{ord(c):02X}" for c in VIN[10:])],
    "0904": ["7E8 10 13 49 04 01 54 45 53", "7E8 21 54 43 41 4C 2D 50 43", "7E8 22 4D 2D 30 30 30 31 00"],
    "0906": ["7E8 07 49 06 01 1A 2B 3C 4D"],
    "03": ["7E8 06 43 02 04 30 04 57", "7E9 10 08 43 03 07 00 07 31", "7E9 21 07 41 00 00 00 00 00"],
    "07": ["7E8 06 47 02 04 30 04 57", "7E9 04 47 01 07 31"],
    "0A": ["7E8 10 08 4A 03 04 55 04 30", "7E8 21 04 57 00 00 00 00 00", "7E9 02 4A 00"],
}
# Mode 06 raw test records [MID, TID, UAS, value(2), min(2), max(2)], decoded by python-OBD's own decoder
M06 = {0x01: [[0x01, 0x01, 0x0A, 0x0E, 0x66, 0x00, 0x00, 0xFF, 0xFF], [0x01, 0x85, 0x10, 0, 22, 0, 0, 0x01, 0x2C]],
       0x22: [[0x22, 0x83, 0x24, 0, 148, 0, 0, 0, 115]],
       0x3A: [[0x3A, 0x80, 0xFE, 0xFD, 0xF6, 0xF8, 0x36, 0x7F, 0xFF], [0x3A, 0x81, 0xFE, 0, 0, 0, 0, 0, 0],
              [0x3A, 0x82, 0xFE, 0xFD, 0xF6, 0x80, 0x00, 0xF8, 0x36]],
       0xA2: [[0xA2, 0x0B, 0x24, 0, 0, 0, 0, 0xFF, 0xFF], [0xA2, 0x0C, 0x24, 0, 3, 0, 0, 0xFF, 0xFF]],
       0xA3: [[0xA3, 0x0B, 0x24, 0, 0, 0, 0, 0xFF, 0xFF], [0xA3, 0x0C, 0x24, 0, 0, 0, 0, 0xFF, 0xFF]]}


class FakeElm:
    port, baud = "/dev/fake", 115200

    def cmd(self, c, wait=5.0):
        return list(ELM.get(c, []))

    def close(self):
        pass


def fake_obd_responses():
    import importlib
    import obd
    R = importlib.import_module("obd.OBDResponse")
    from obd.decoders import parse_monitor_test
    Q, C = obd.Unit.Quantity, obd.commands
    st = R.Status()
    st.MIL, st.DTC_count, st.ignition_type = True, 5, "spark"
    for name, done in [("MISFIRE_MONITORING", True), ("FUEL_SYSTEM_MONITORING", True),
                       ("COMPONENT_MONITORING", True), ("CATALYST_MONITORING", True),
                       ("EVAPORATIVE_SYSTEM_MONITORING", False), ("OXYGEN_SENSOR_MONITORING", True),
                       ("OXYGEN_SENSOR_HEATER_MONITORING", True), ("EGR_VVT_SYSTEM_MONITORING", True)]:
        setattr(st, name, R.StatusTest(name, True, done))
    resp = {C.STATUS: st, C.DISTANCE_SINCE_DTC_CLEAR: Q(312, "kilometer"),
            C.WARMUPS_SINCE_DTC_CLEAR: Q(14, "count"), C.TIME_SINCE_DTC_CLEARED: Q(420, "minute"),
            C.DISTANCE_W_MIL: Q(40, "kilometer"), C.COOLANT_TEMP: Q(21, "degree_Celsius"),
            C.RPM: Q(0.0, "revolutions_per_minute"), C.CONTROL_MODULE_VOLTAGE: Q(12.6, "volt"),
            C.FUEL_STATUS: ("", ""), C.FREEZE_DTC: ("P0700", "Transmission Control System Malfunction"),
            C.DTC_RPM: Q(1800.0, "revolutions_per_minute"), C.DTC_COOLANT_TEMP: Q(88, "degree_Celsius")}
    for mid, recs in M06.items():
        mon = R.Monitor()
        for b in recs:
            mon.add_test(parse_monitor_test(bytearray(b), mon))
        resp[next(c for c in C[6] if c is not None and int(c.command[2:4], 16) == mid)] = mon
    return resp


class FakeMsg:
    def __init__(self, data):
        self.data = bytearray(data)


class FakeResp:
    def __init__(self, value, messages=()):
        self.value = value
        self.messages = list(messages)

    def is_null(self):
        return self.value is None


class FakeOBD:
    def __init__(self, *a, **k):
        self.resp = fake_obd_responses()

    def is_connected(self):
        return True

    def supports(self, cmd):
        return cmd in self.resp

    def query(self, cmd, force=False):
        raw = M06.get(int(cmd.command[2:4], 16)) if cmd.command[:2] == b"06" else None
        return FakeResp(self.resp.get(cmd), [FakeMsg([0x46] + [x for rec in raw for x in rec])] if raw else ())

    def close(self):
        pass


def run_fake_scan(out_dir):
    import obd_tool
    with mock.patch.object(obd_tool, "open_adapter", lambda *a, **k: FakeElm()), \
            mock.patch.object(obd_tool, "OUT", Path(out_dir)), \
            mock.patch("obd.OBD", FakeOBD), \
            contextlib.redirect_stdout(io.StringIO()):
        obd_tool.scan()
    md = next(Path(out_dir).glob("scan_*.md"))
    return md, md.with_suffix(".json")


@unittest.skipUnless(HAVE_OBD, "needs the repo venv (python-OBD, pyserial)")
class LiveScanPath(unittest.TestCase):
    """obd_tool.scan() against a fake adapter: the .json holds exactly what the .md shows."""

    def test_json_matches_its_markdown(self):
        with tempfile.TemporaryDirectory() as t:
            md, js = run_fake_scan(t)
            live = json.loads(js.read_text(encoding="utf-8"))
            conv = sd.from_markdown(md.read_text(encoding="utf-8"), md.name)
            self.assertEqual(live.pop("source"), "obd_tool")
            conv.pop("source")
            # unit/scaling IDs come only from the live raw reply (the .md never had them)
            uas = [(r.pop("uas"), r.pop("signed")) for r in live["mode06"]]
            self.assertIn((0xFE, True), uas)    # 0x3A evap: signed pascal
            self.assertIn((0x0A, False), uas)   # 0x01: unsigned millivolt
            self.assertTrue(all("uas" not in r for r in conv["mode06"]))
            self.assertEqual(live, conv)
            self.assertEqual(live["vin_last6"], "123456")
            self.assertEqual(live["since_clear"], {"distance_km": 312.0, "warmups": 14, "minutes": 420.0})
            self.assertEqual(live["freeze_frame"]["pids"]["RPM"], {"value": 1800.0,
                                                                   "units": "revolutions_per_minute"})

    def test_markdown_unchanged_for_readers(self):
        """The .md the fake scan writes is byte-for-byte the frozen fixture (minus the stamp)."""
        with tempfile.TemporaryDirectory() as t:
            md, _ = run_fake_scan(t)
            stamp = md.stem[5:]
            got = md.read_text(encoding="utf-8").replace(stamp, "2026-12-02_0900")
            self.assertEqual(got, (FIX / f"{SYNTH}.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
