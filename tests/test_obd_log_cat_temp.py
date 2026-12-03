"""#83: cat_b1_C and cat_b2_C are identical in every Fusion log. Does the logger's multi-PID path mix up PIDs
3C (catalyst temp bank 1 sensor 1) and 3D (bank 2 sensor 1)? SAE J1979: both (256A + B) / 10 - 40 deg C.

No adapter: a scripted request -> reply fake answers in ELM327 CAN 11-bit format (ATH1, ATS1), with ISO-TP
multi-frame replies (first frame 10 LL, consecutive frames 21, 22 ...) the way a PCM answers a 6-PID request.
The values are synthetic. If these pass, the logger keeps distinct 3C and 3D values apart in the request,
the reply walk, the forward-fill and the CSV columns, so identical columns come from the car's replies.

Real replies: tests/fixtures/cat_temp/README.md has the capture step. Once a capture is saved there, the
RealCapture test checks the logger decodes the car's own paired reply exactly like the single-PID replies.
"""
import ast
import csv
import itertools
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

try:
    import obd_log
    HAVE_SERIAL = True
except ImportError:  # obd_log imports pyserial
    HAVE_SERIAL = False

CAPTURES = ROOT / "tests" / "fixtures" / "cat_temp"


def hx(bs):
    return " ".join(f"{b:02X}" for b in bs)


def isotp(payload, hdr="7E8"):
    """ELM327 lines (ATH1, CAN 11-bit, ATCAF1 padding off) for one ECU message: a single frame up to 7 bytes,
    else a first frame and consecutive frames."""
    if len(payload) <= 7:
        return [f"{hdr} " + hx([len(payload)] + payload)]
    lines = [f"{hdr} " + hx([0x10 | (len(payload) >> 8), len(payload) & 0xFF] + payload[:6])]
    rest, seq = payload[6:], 1
    while rest:
        lines.append(f"{hdr} " + hx([0x20 | (seq & 0xF)] + rest[:7]))
        rest, seq = rest[7:], seq + 1
    return lines


def raw_of(value_c):
    """J1979 3C/3D encoding of a temperature: (A, B) with (256A + B) / 10 - 40 = value_c."""
    n = round((value_c + 40) * 10)
    return [n >> 8, n & 0xFF]


def bitmap(base, pids):
    bits = 0
    for p in pids:
        if base < p <= base + 32:
            bits |= 1 << (32 - (p - base))
    return [(bits >> s) & 0xFF for s in (24, 16, 8, 0)]


# The Fusion's supported PIDs as its logs show them (columns of 2026-11-28_cruise.csv, no 03/1F/53/54).
FUSION_PIDS = {0x04, 0x05, 0x06, 0x07, 0x08, 0x09, 0x0B, 0x0C, 0x0D, 0x0E, 0x0F, 0x10, 0x11, 0x15, 0x19,
               0x2E, 0x2F, 0x32, 0x33, 0x34, 0x38, 0x3C, 0x3D, 0x42, 0x44}

# Plausible bytes for every other PID the logger may ask for (values don't matter, lengths do).
OTHER = {0x03: [2, 0], 0x04: [0x40], 0x05: [0x7B], 0x06: [0x80], 0x07: [0x82], 0x08: [0x7E], 0x09: [0x81],
         0x0B: [0x22], 0x0C: [0x0B, 0xB8], 0x0D: [0x00], 0x0E: [0x90], 0x0F: [0x3C], 0x10: [0x01, 0x90],
         0x11: [0x20], 0x14: [0x5A, 0xFF], 0x15: [0x8C, 0xFF], 0x18: [0x5A, 0xFF], 0x19: [0x78, 0xFF],
         0x1F: [0, 60], 0x2E: [0x10], 0x2F: [0x80], 0x32: [0xFF, 0xF0], 0x33: [0x55],
         0x34: [0x80, 0x00, 0x80, 0x00], 0x38: [0x80, 0x10, 0x80, 0x00], 0x42: [0x38, 0x40], 0x44: [0x80, 0x00],
         0x53: [0x41, 0x1A], 0x54: [0xFF, 0xF0]}


class FakePCM:
    """Scripted ELM327 + PCM: answers 0100/0120/0140 from `pids`, and any Mode 01 request (1-6 PIDs) with one
    ISO-TP message carrying each asked PID in request order. Bank 1 and bank 2 catalyst temps come from two
    separate sequences, so every read of 3C differs from 3D. Records every request."""

    def __init__(self, pids, cat_b1, cat_b2):
        self.pids, self.sent = set(pids), []
        self.b1, self.b2 = iter(cat_b1), iter(cat_b2)
        self.last = {}

    def cmd(self, c, wait=5.0):
        self.sent.append(c)
        if not c.startswith("01"):
            return ["OK"]
        asked = [int(c[i:i + 2], 16) for i in range(2, len(c), 2)]
        if len(asked) == 1 and asked[0] in (0x00, 0x20, 0x40):
            return isotp([0x41, asked[0]] + bitmap(asked[0], self.pids | {0x20, 0x40}))
        payload = [0x41]
        for p in asked:
            if p not in self.pids:
                continue
            if p == 0x3C:
                self.last[p] = next(self.b1)
                data = raw_of(self.last[p])
            elif p == 0x3D:
                self.last[p] = next(self.b2)
                data = raw_of(self.last[p])
            else:
                data = OTHER[p]
            payload += [p] + data
        return isotp(payload) if len(payload) > 1 else ["NO DATA"]

    def close(self):
        pass


@unittest.skipUnless(HAVE_SERIAL, "needs the repo venv (pyserial)")
class MultiPidReply(unittest.TestCase):
    """The reply walk: each PID's bytes go to that PID, by the PID byte the PCM sent, not by request order."""

    def test_fusion_secondary_chunk_keeps_3c_and_3d_apart(self):
        # The Fusion's second secondary request (2026-11-28 logs): 2F 32 33 3C 3D 42, a 17-byte 3-frame reply.
        e = FakePCM(FUSION_PIDS, [450.0], [512.3])
        q = obd_log.query(e, [0x2F, 0x32, 0x33, 0x3C, 0x3D, 0x42])
        self.assertEqual(e.sent, ["012F32333C3D42"])
        self.assertEqual(q[0x3C], 450.0)
        self.assertEqual(q[0x3D], 512.3)
        self.assertEqual(q[0x42], 0x3840 / 1000)  # the PID after 3D still lines up: the walk didn't slip

    def test_drive_chunk_and_reply_in_other_order(self):
        # Test drive (speed/throttle fast): 33 3C 3D 42 44. And a PCM that answers 3D before 3C.
        e = FakePCM(FUSION_PIDS, [401.5], [777.7])
        q = obd_log.query(e, [0x33, 0x3C, 0x3D, 0x42, 0x44])
        self.assertEqual((q[0x3C], q[0x3D]), (401.5, 777.7))
        swapped = isotp([0x41, 0x3D] + raw_of(600.0) + [0x3C] + raw_of(300.0) + [0x42, 0x38, 0x40])
        e2 = mock.Mock(cmd=lambda c, wait=5.0: swapped)
        q2 = obd_log.query(e2, [0x3C, 0x3D, 0x42])
        self.assertEqual((q2[0x3C], q2[0x3D]), (300.0, 600.0))

    def test_split_requests_one_pid_each(self):
        # Non-CAN cars ask one PID per request: 3C and 3D arrive in separate replies.
        e = FakePCM(FUSION_PIDS, [420.0], [430.0])
        vals = {}
        for c in obd_log.chunks([0x3C, 0x3D], 1):
            vals.update(obd_log.query(e, c))
        self.assertEqual(e.sent, ["013C", "013D"])
        self.assertEqual((vals[0x3C], vals[0x3D]), (420.0, 430.0))

    def test_columns_and_flatten_map_each_pid_to_its_own_column(self):
        self.assertEqual(obd_log.columns([0x3C, 0x3D]), ["cat_b1_C", "cat_b2_C"])
        self.assertEqual(obd_log.flatten({0x3C: 1.0, 0x3D: 2.0}), {"cat_b1_C": 1.0, "cat_b2_C": 2.0})
        self.assertIsNot(obd_log.PIDS[0x3C][2], obd_log.PIDS[0x3D][2])


@unittest.skipUnless(HAVE_SERIAL, "needs the repo venv (pyserial)")
class WholeLogger(unittest.TestCase):
    """obd_log main() end to end against the fake PCM: request, reply walk, forward-fill, CSV."""

    def run_logger(self, test, rows):
        b1 = (400.0 + 10 * i for i in itertools.count())
        b2 = (700.0 - 10 * i for i in itertools.count())
        e = FakePCM(FUSION_PIDS, b1, b2)
        clock = itertools.count(0, 0.5)  # every time.time() call moves 0.5 s
        tmp = Path(tempfile.mkdtemp())
        out = tmp / f"{test}.csv"
        secs = rows * 0.5 * 2  # generous; the loop stops on time
        argv = ["obd_log", test, str(secs), "--out", str(out)]
        with mock.patch.object(obd_log, "open_adapter", return_value=e), \
                mock.patch.object(obd_log.time, "time", side_effect=lambda: next(clock)), \
                mock.patch.object(obd_log.time, "sleep"), mock.patch.object(sys, "argv", argv), \
                mock.patch("sys.stdout"):
            obd_log.main()
        with out.open(newline="", encoding="utf-8") as f:
            return e, list(csv.DictReader(f))

    def test_columns_differ_in_every_row(self):
        for test in ("warm_idle_2500", "test_drive"):
            with self.subTest(test):
                e, rows = self.run_logger(test, 12)
                self.assertGreaterEqual(len(rows), 5)
                reqs = [c for c in e.sent if "3C" in c[2:] or "3D" in c[2:]]
                self.assertTrue(reqs and all("3C3D" in c for c in reqs), reqs)  # asked together, 3C then 3D
                self.assertTrue(all(r["cat_b1_C"] and r["cat_b2_C"] for r in rows))  # forward-filled
                self.assertTrue(all(r["cat_b1_C"] != r["cat_b2_C"] for r in rows), rows[:3])
                # values come from the fake's own sequences: bank 1 rises, bank 2 falls
                b1 = [float(r["cat_b1_C"]) for r in rows]
                b2 = [float(r["cat_b2_C"]) for r in rows]
                self.assertEqual(b1[0], 400.0)
                self.assertEqual(b2[0], 700.0)
                self.assertGreater(b1[-1], b1[0])
                self.assertLess(b2[-1], b2[0])

    def test_forward_fill_carries_each_bank_its_own_last_value(self):
        e, rows = self.run_logger("cruise", 9)
        for i, r in enumerate(rows):
            read = i // 4  # secondary PIDs are read on rows 0, 4, 8 ...
            self.assertEqual(float(r["cat_b1_C"]), 400.0 + 10 * read)
            self.assertEqual(float(r["cat_b2_C"]), 700.0 - 10 * read)


# ----------------------------------------------------------------------------- real capture (from the car)
LINE = re.compile(r"^\s*(0[0-9A-Fa-f]+|AT\w+):\s*(\[.*\])\s*$")


def load_capture(path):
    """`obd_tool raw` output (one `<cmd>: ['line', ...]` per request) -> [(cmd, lines)]."""
    out = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        m = LINE.match(line)
        if m:
            out.append((m.group(1).upper(), ast.literal_eval(m.group(2))))
    return out


def decode_cat(lines):
    """{0x3C/0x3D: deg C} straight from the reply bytes (independent of obd_log.query)."""
    from scan_data import pcm_payload
    p, out, i = pcm_payload(lines, 0x41), {}, 1
    while i + 2 < len(p) and p[i] in (0x3C, 0x3D):
        out[p[i]] = round((256 * p[i + 1] + p[i + 2]) / 10 - 40, 1)
        i += 3
    return out


@unittest.skipUnless(HAVE_SERIAL, "needs the repo venv (pyserial)")
class RealCapture(unittest.TestCase):
    """Runs on every capture saved in tests/fixtures/cat_temp/*.txt (none until the car is checked)."""

    def test_logger_decodes_real_replies_like_the_bytes_say(self):
        caps = sorted(CAPTURES.glob("*.txt"))
        if not caps:
            self.skipTest("no capture yet: see tests/fixtures/cat_temp/README.md (needs the car)")
        for cap in caps:
            with self.subTest(cap.name):
                pairs = [(c, l) for c, l in load_capture(cap) if c in ("013C", "013D", "013C3D")]
                self.assertTrue(any(c == "013C3D" for c, _ in pairs), "capture has no paired 013C3D reply")
                for c, lines in pairs:
                    want = decode_cat(lines)
                    got = obd_log.query(mock.Mock(cmd=lambda _c, wait=5.0, _l=lines: _l),
                                        [int(c[i:i + 2], 16) for i in range(2, len(c), 2)])
                    self.assertEqual(got, want, f"{c}: {lines}")


if __name__ == "__main__":
    unittest.main()
