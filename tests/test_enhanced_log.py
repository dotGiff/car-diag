"""#82: `obd_log --enhanced` / `drive start --enhanced`: the make profile's Mode 22 identifiers as extra log columns.

Every run is obd_log.main() on a fake car (tests/test_capture.py's FakeCar, CAN 11-bit, fake clock) that also
models the adapter's header state (ATSH, ATCRA, ATH0/1) and answers Mode 22 from the PCM (7E8) only while the
header is 7E0. Mode 22 replies are OBDb's Ford-Fusion 2010 samples (https://github.com/OBDb/Ford-Fusion,
CC BY-SA 4.0) where OBDb has one, else zero bytes of the profile's size. No serial port, no voice. Verified only on
these fakes, not on the car.

Run: python -m unittest discover -s tests
"""
import contextlib
import csv
import dataclasses
import io
import json
import os
import re
import shutil
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(ROOT / "tests"))
os.environ["CAR_DIAG_VOICE"] = "0"

import capture  # noqa: E402
import drive  # noqa: E402
import make_profile as mp  # noqa: E402
import obd_log  # noqa: E402
import test_capture as tc  # noqa: E402
from makes import ford  # noqa: E402

FORD = ford.PROFILE
FIX = ROOT / "tests" / "fixtures" / "obd_log"
GOLDEN = json.loads((FIX / "golden_off.json").read_text(encoding="utf-8"))
sys.path.insert(0, str(FIX))
import make_golden  # noqa: E402

RESTORE = ["ATCRA", "ATTP 6", "ATSH 7DF", "ATH0"]        # module's restore: end of run
BACK = ["ATCRA", "ATTP 6", "ATSH 7DF", "ATH1"]           # the logger's state after each batch (ATH1 sent, not assumed)
OBDB = {"1E1C": [0x05, 0x1B], "0382": [0x01], "0398": [0xF9], "0334": [0x18, 0x53], "1166": [0x0E, 0xF4],
        "0345": [0, 0, 0, 0]}  # OBDb 2010 samples: 81.6875 °C, 0.015625, -0.109375, 97.296875 °C, 11.682 %


class PcmCar(tc.FakeCar):
    """FakeCar plus the adapter's header state. dids(t, did) -> data bytes, or "nodata" / "nrc31" / "short" /
    an exception to raise. at[cmd] -> reply lines (or exception) for an adapter command, used once each.
    bad: every Mode 01/03/07 request sent while the adapter wasn't in the functional, headers-on state."""

    def __init__(self, clock, scenario, supported=tc.FUSION, dids=None, dpn="A6", at=None):
        super().__init__(clock, scenario, supported)
        self.dids = dids or (lambda t, d: OBDB.get(d, [0] * FORD.did(d).nbytes))
        self.dpn, self.at = dpn, dict(at or {})
        self.hdr, self.cra, self.h1, self.bad = None, None, False, []
        self.raise_on = {}   # command -> exception, raised once when sent after `after` fake seconds
        self.after = 0.0

    def _raise(self, c):
        ex = self.raise_on.get(c)
        if ex is not None and self.clock.t - self.t0 >= self.after:
            del self.raise_on[c]
            self.sent.append(c)
            raise ex

    def cmd(self, c, wait=5.0):
        self._raise(c)
        if c in self.at:
            r = self.at.pop(c)
            self.sent.append(c)
            self.clock.t += 0.12
            if isinstance(r, BaseException):
                raise r
            return list(r)
        if c == "ATDPN":   # no clock: so a run that only adds ATDPN keeps today's t_s
            self.sent.append(c)
            return [self.dpn]
        if c.startswith("ATSH "):
            self.hdr = c[5:]
        elif c == "ATCRA":
            self.cra = None
        elif c.startswith("ATCRA "):
            self.cra = c[6:]
        elif c in ("ATH1", "ATH0"):
            self.h1 = c == "ATH1"
        if c[:2] in ("01", "03", "07") and (self.hdr not in (None, "7DF") or self.cra or not self.h1):
            self.bad.append((c, self.hdr, self.cra, self.h1))
        if c.startswith("22"):
            self.sent.append(c)
            self.clock.t += 0.12
            did = c.replace(" ", "")[2:]
            if self.hdr != "7E0" or self.cra != "7E8":
                self.bad.append((c, self.hdr, self.cra, self.h1))
                return ["NO DATA"]
            r = self.dids(self.clock.t - self.t0, did)
            if isinstance(r, BaseException):
                raise r
            if r == "nodata":
                return ["NO DATA"]
            if r == "nrc31":
                return ["7E8 03 7F 22 31"]
            if r == "short":
                r = OBDB.get(did, [0] * FORD.did(did).nbytes)[:-1] or []
            return tc.can_frames([0x62] + list(bytes.fromhex(did)) + list(r))
        r = super().cmd(c, wait)
        if c[:2] in ("01", "03", "07") and not self.h1:   # headers off: the adapter drops the CAN ID
            r = [" ".join(ln.split()[1:]) if re.match(r"7E[89A-F] ", ln) else ln for ln in r]
        return r

    def reset(self):
        """The adapter reset itself (power dip): defaults, headers off."""
        self.hdr, self.cra, self.h1 = None, None, False


def ford_dir(d, supported=None, make="Ford", statuses=None):
    """A vehicle dir with `- Make: <make>` and a probe result: supported DIDs answered, the rest not_supported."""
    d = Path(d)
    (d / "profile.md").write_text(f"# test car\n- Make: {make}\n", encoding="utf-8")
    if supported is not None or statuses:
        res = [{"did": x.did, "module": x.module, "status": "ok" if x.did in (supported or ()) else "not_supported"}
               for x in FORD.dids]
        for r in res:
            r["status"] = (statuses or {}).get(r["did"], r["status"])
        mp.record_support(d, FORD, res, "2026-12-02")
    return d


def run(vdir, scenario=lambda t: {}, secs=60, name="warm_idle", supported=tc.FUSION, enhanced=True, car=None,
        **kw):
    """obd_log.main() on a PcmCar in vdir. Returns (csv path, car, stdout, exception raised or None)."""
    clock = tc.Clock()
    car = car or PcmCar(clock, scenario, supported, **kw)
    clock = car.clock
    car.when = []
    out = Path(vdir) / "logs" / f"2026-12-02_{name}.csv"
    argv = ["obd_log.py", name, str(secs), "--out", str(out)] + (["--enhanced"] if enhanced else [])
    cwd, err = os.getcwd(), None
    os.chdir(vdir)
    try:
        with mock.patch.object(sys, "argv", argv), mock.patch("obd_log.open_adapter", return_value=car), \
                mock.patch("obd_log.time", clock), mock.patch("capture.time", clock, create=True), \
                contextlib.redirect_stdout(buf := io.StringIO()):
            try:
                obd_log.main()
            except (OSError, RuntimeError) as ex:
                err = ex
    finally:
        os.chdir(cwd)
    return out, car, buf.getvalue(), err


def rows(log):
    with log.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def batches(sent):
    """The runs of commands from each ATSH 7E0 to the ATSH 7DF + ATH1 that put the logger's state back."""
    out, cur = [], None
    for c in sent:
        if c == "ATSH 7E0" and cur is None:
            cur = [c]
        elif cur is not None:
            cur.append(c)
            if c == "ATH1" and cur[-2] == "ATSH 7DF":
                out.append(cur)
                cur = None
    return out


# ------------------------------------------------------------------------------------------ profile
class ColumnsComeFromTheMakeProfile(unittest.TestCase):
    def test_ford_log_list_is_the_issues_list_with_its_column_names(self):
        self.assertEqual(FORD.log_dids, ("0382", "0388", "038A", "038B", "038C", "0398", "0345", "1E1C", "0334",
                                         "0403", "0404", "1166"))
        self.assertEqual([FORD.did(x).column for x in FORD.log_dids],
                         ["misf_c1", "misf_c2", "misf_c3", "misf_c4", "misf_c5", "misf_c6", "misf_events", "tft_C",
                          "cht_C", "knock1", "knock2", "purge22_pct"])

    def test_core_logger_has_no_ford_list(self):
        ids = {d.did for d in FORD.dids} | {m.request_id for m in FORD.modules} | \
              {m.response_id for m in FORD.modules} | {FORD.did(x).column for x in FORD.log_dids}
        for f in ("obd_log.py", "drive.py", "make_profile.py"):
            src = (TOOLS / f).read_text(encoding="utf-8")
            if f == "obd_log.py":   # the docstring names the Ford columns as an example of what the profile adds
                src = re.sub(r'"""(.|\n)*?"""', "", src, count=1)
            for x in ids:
                with self.subTest(file=f, id=x):
                    self.assertIsNone(re.search(rf"\b{x}\b", src, re.I))

    def test_columns_follow_whichever_profile_is_active(self):
        dummy = mp.MakeProfile(
            make="Dummy", names=("Dummy",), wmis=("ZZZ",), buses=(mp.Bus(name="BUS-A", protocol="6", default=True),),
            modules=(mp.Module(name="ENG", request_id="7E0", response_id="7E8", bus="BUS-A", confidence="reported",
                               source="test"),),
            dids=(mp.Did(did="1E1C", name="Oil temp", module="ENG", nbytes=2, unit="°C", confidence="reported",
                         source="test", div=16, signed=True, column="oil_C"),),
            services=("22",), log_dids=("1E1C",))
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "profile.md").write_text("- Make: Dummy\n", encoding="utf-8")
            mp.record_support(d, dummy, [{"did": "1E1C", "module": "ENG", "status": "ok"}], "2026-12-02")
            with mock.patch("makes.profiles", return_value=[FORD, dummy]):
                log, car, _, _ = run(d, secs=10)
            head = log.read_text(encoding="utf-8").splitlines()[0].split(",")
        self.assertEqual(head[-1], "oil_C")
        self.assertNotIn("tft_C", head)
        self.assertEqual([c for c in car.sent if c.startswith("22")][:1], ["22 1E1C"])

    def test_profile_log_list_is_checked_when_it_loads(self):
        base = dict(make="X", names=("X",), wmis=(), buses=(mp.Bus(name="B", protocol="6", default=True),),
                    modules=(mp.Module(name="M", request_id="7E0", response_id="7E8", bus="B", confidence="c",
                                       source="s"),),
                    services=("22",))
        d = lambda did, col: mp.Did(did=did, name="n", module="M", nbytes=1, unit="", confidence="c", source="s",
                                    column=col)
        for dids, log in [((d("0001", "a_x"),), ("0002",)),            # not in the table
                          ((d("0001", ""),), ("0001",)),               # no column
                          ((d("0001", "Bad Col"),), ("0001",)),        # not the CSV style
                          ((d("0001", "a_x"), d("0002", "a_x")), ("0001", "0002"))]:   # same column twice
            with self.subTest(log=log):
                with self.assertRaises(mp.ProfileError):
                    mp.validate(mp.MakeProfile(dids=dids, log_dids=log, **base))
        mp.validate(mp.MakeProfile(dids=(d("0001", "a_x"),), log_dids=("0001",), **base))


# ------------------------------------------------------------------------------------------ switch off
class SwitchOffIsToday(unittest.TestCase):
    """Against tests/fixtures/obd_log/golden_off.json: what obd_log sent and wrote before #82."""

    def compare(self, key, vdir=None, enhanced=False, drop=(), **kw):
        s = make_golden.SCENARIOS[key]
        with tempfile.TemporaryDirectory() as d:
            d = vdir or d
            log, car, out, _ = run(d, s["sc"], secs=s["secs"], name=s["name"], supported=s["supported"],
                                   enhanced=enhanced, **kw)
            csv_lines = make_golden.blank_wall(log.read_text(encoding="utf-8"))
            cs = [c.get("new_codes") for c in tc.caps(log)]
        g = GOLDEN[key]
        self.assertEqual([c for c in car.sent if c not in drop], g["sent"])
        self.assertEqual(csv_lines, g["csv"])
        self.assertEqual(cs, g["captures"])
        return out

    def test_switch_off_sends_and_writes_exactly_todays_log(self):
        for key in make_golden.SCENARIOS:
            with self.subTest(key=key):
                self.compare(key)

    def test_switch_off_on_a_probed_ford_is_still_today(self):
        with tempfile.TemporaryDirectory() as d:
            ford_dir(d, supported=FORD.log_dids)
            for key in make_golden.SCENARIOS:
                with self.subTest(key=key):
                    shutil.rmtree(Path(d) / "logs", ignore_errors=True)
                    self.compare(key, vdir=d)

    def test_switch_on_with_nothing_to_ask_is_today_and_says_why(self):
        cases = [("no make profile", lambda d: ford_dir(d, make="Toyota"), "no make profile"),
                 ("never probed", lambda d: ford_dir(d), "never probed"),
                 ("nothing supported", lambda d: ford_dir(d, supported=()), "none of the Ford log identifiers")]
        for label, setup, said in cases:
            for key in ("warm_idle_fusion", "drive_fusion_codes"):
                with self.subTest(case=label, key=key), tempfile.TemporaryDirectory() as d:
                    setup(d)
                    out = self.compare(key, vdir=d, enhanced=True)
                    self.assertIn(said, out)

    def test_not_can_11bit_asks_only_atdpn_and_logs_as_today(self):
        with tempfile.TemporaryDirectory() as d:
            ford_dir(d, supported=FORD.log_dids)
            out = self.compare("warm_idle_fusion", vdir=d, enhanced=True, drop=("ATDPN",), dpn="A3")
        self.assertIn("needs protocol 6", out)


# ------------------------------------------------------------------------------------------ switch on
class SwitchOn(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def test_only_supported_dids_are_asked_each_in_its_own_column_forward_filled(self):
        ford_dir(self.d, supported=("0382", "1E1C", "0334", "F43C"),   # F43C answers but isn't a log DID
                 statuses={"0388": "no_answer"})
        log, car, out, _ = run(self.d, secs=60)
        asked = {c[3:] for c in car.sent if c.startswith("22 ")}
        self.assertEqual(asked, {"0382", "1E1C", "0334"})
        rs = rows(log)
        head = list(rs[0].keys())
        self.assertEqual(head[-3:], ["misf_c1", "tft_C", "cht_C"])   # the profile's log order
        self.assertEqual(head[:-3], GOLDEN["warm_idle_fusion"]["csv"][0].split(","))  # Mode 01 columns unchanged
        for r in rs:
            self.assertEqual((float(r["misf_c1"]), float(r["tft_C"]), float(r["cht_C"])),
                             (0.015625, 81.6875, 97.296875))
        n22 = sum(1 for c in car.sent if c == "22 1E1C")
        self.assertEqual(n22, (len(rs) + 3) // 4)                      # slow rows only
        self.assertIn("not supported at the last probe", out)
        self.assertIn("misf_c1, tft_C, cht_C", out)

    def test_all_twelve_on_a_full_probe(self):
        ford_dir(self.d, supported=FORD.log_dids)
        log, car, _, _ = run(self.d, secs=20)
        head = log.read_text(encoding="utf-8").splitlines()[0].split(",")
        self.assertEqual(head[-12:], [FORD.did(x).column for x in FORD.log_dids])
        self.assertEqual(sum(1 for c in head if c.startswith("misf_c")), 6)
        self.assertEqual(car.bad, [])

    def test_failed_read_mid_run_is_blank_never_zero_and_the_run_goes_on(self):
        ford_dir(self.d, supported=("0382", "1E1C", "0345"))
        fails = {"nodata": (20, 25), "nrc31": (30, 35), "short": (40, 45)}

        def dids(t, did):
            for how, (a, b) in fails.items():
                if did == "1E1C" and a <= t < b:
                    return how
            return OBDB.get(did, [0] * FORD.did(did).nbytes)
        log, car, out, err = run(self.d, secs=60, dids=dids)
        self.assertIsNone(err)
        rs = rows(log)
        on = [r for r in rs if r["tft_C"]]
        blank = [r for r in rs if not r["tft_C"]]
        self.assertTrue(blank)
        self.assertTrue(all(float(r["tft_C"]) == 81.6875 for r in on))
        for how, (a, b) in fails.items():   # each failure blanked the rows it covered, and a good read came back
            self.assertTrue(any(a - 1 <= float(r["t_s"]) < b + 2 and not r["tft_C"] for r in rs), how)
        self.assertEqual(rs[-1]["tft_C"], "81.6875")
        self.assertTrue(all(r["misf_c1"] == "0.015625" for r in rs))   # other identifiers unaffected
        self.assertTrue(all(r["misf_events"] == "0" for r in rs))      # a real zero stays a zero
        off_log, _, _, _ = run(ford_dir(tempfile.mkdtemp(dir=self.d), supported=("0382", "1E1C", "0345")),
                               secs=60, enhanced=False)
        mode01 = GOLDEN["warm_idle_fusion"]["csv"][0].split(",")[2:]
        for r, o in zip(rs, rows(off_log)):                             # Mode 01 columns unaffected
            self.assertEqual([r[c] for c in mode01], [o[c] for c in mode01])
        self.assertIn("tft_C: blank", out)

    def test_setup_step_not_ok_blanks_that_batch_only(self):
        ford_dir(self.d, supported=("0382", "1E1C"))
        car = PcmCar(tc.Clock(), lambda t: {}, tc.FUSION)
        log, car, out, err = run(self.d, secs=30, car=car)
        n_ok = len(batches(car.sent))
        car2 = PcmCar(tc.Clock(), lambda t: {}, tc.FUSION)
        car2.raise_on = {}
        sent_atsh = []

        def odd_atsh(c, wait=5.0, _orig=car2.cmd):
            if c == "ATSH 7E0" and len([x for x in car2.sent if x == "ATSH 7E0"]) == 1:
                car2.sent.append(c)
                sent_atsh.append(c)
                return ["?"]
            return _orig(c, wait)
        car2.cmd = odd_atsh
        log2, car2, out2, err2 = run(ford_dir(tempfile.mkdtemp(dir=self.d), supported=("0382", "1E1C")), secs=30,
                                     car=car2)
        self.assertIsNone(err2)
        self.assertEqual(sent_atsh, ["ATSH 7E0"])
        rs = rows(log2)
        self.assertTrue(rs[0]["tft_C"])            # first batch fine
        blank = [r for r in rs if not r["tft_C"]]
        self.assertEqual(len(blank), 4)            # the second batch's four rows, then values again
        self.assertTrue(rs[-1]["tft_C"])
        self.assertIn("adapter setup failed", out2)
        self.assertEqual(car2.bad, [])
        self.assertGreater(n_ok, 3)


# ------------------------------------------------------------------------------------------ headers
class HeaderHandling(unittest.TestCase):
    """Choice: switch to the PCM's physical header around each batch of Mode 22 reads and restore after it. Mode
    01/03/07 always go out functional (7DF, no receive filter, headers on), so every ECU's codes are still heard."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = self.tmp.name
        ford_dir(self.d, supported=("0382", "1E1C"))

    def tearDown(self):
        self.tmp.cleanup()

    def test_every_batch_is_framed_and_obd_requests_are_functional(self):
        log, car, out, _ = run(self.d, secs=30)
        self.assertEqual(car.bad, [])
        bs = batches(car.sent)
        self.assertEqual(len(bs), (len(rows(log)) + 3) // 4)
        for b in bs:
            self.assertEqual(b, ["ATSH 7E0", "ATCRA 7E8", "22 0382", "22 1E1C"] + BACK)
        i = car.sent.index("ATSH 7E0")
        self.assertEqual(car.sent[i - 1], "ATH1")   # the link's own ATH1 before its header
        self.assertTrue({c[:2] for c in car.sent if not c.startswith("AT")} <= {"01", "22"})

    def test_other_ecus_codes_are_still_captured(self):
        s = make_golden.SCENARIOS["drive_fusion_codes"]
        log, car, _, _ = run(self.d, s["sc"], secs=s["secs"], name=s["name"], supported=s["supported"])
        self.assertEqual(car.bad, [])
        cs = tc.caps(log)
        self.assertEqual([c.get("new_codes") for c in cs], GOLDEN["drive_fusion_codes"]["captures"])
        self.assertIn("7E9", json.dumps(cs[0]))
        n07 = [c for c in car.sent if c == "07"]
        self.assertEqual(len(n07), sum(1 for c in GOLDEN["drive_fusion_codes"]["sent"] if c == "07"))

    def assert_restored_at_end(self, car, out):
        self.assertEqual(car.sent[-len(RESTORE):], RESTORE)
        self.assertIn("Adapter restored", out)

    def test_restored_after_a_normal_run(self):
        log, car, out, err = run(self.d, secs=30)
        self.assertIsNone(err)
        self.assert_restored_at_end(car, out)

    def test_restored_after_ctrl_c_during_a_mode_22_read(self):
        car = PcmCar(tc.Clock(), lambda t: {}, tc.FUSION)
        car.raise_on, car.after = {"22 1E1C": KeyboardInterrupt()}, 10
        log, car, out, err = run(self.d, secs=60, car=car)
        self.assertIsNone(err)
        i = len(car.sent) - 1 - car.sent[::-1].index("22 1E1C")
        self.assertEqual(car.sent[i + 1:i + 1 + len(BACK)], BACK)              # the batch restored at once
        self.assert_restored_at_end(car, out)
        self.assertLess(float(rows(log)[-1]["t_s"]), 15)           # stopped there, file kept
        self.assertEqual(car.bad, [])

    def test_restored_after_ctrl_c_between_batches(self):
        car = PcmCar(tc.Clock(), lambda t: {}, tc.FUSION)
        car.raise_on, car.after = {"010C1006070809": KeyboardInterrupt()}, 10
        log, car, out, err = run(self.d, secs=60, car=car)
        self.assertIsNone(err)
        self.assert_restored_at_end(car, out)

    def test_restored_after_an_adapter_error(self):
        for cmd in ("22 1E1C", "010C1006070809"):
            with self.subTest(cmd=cmd), tempfile.TemporaryDirectory() as d:
                ford_dir(d, supported=("0382", "1E1C"))
                car = PcmCar(tc.Clock(), lambda t: {}, tc.FUSION)
                car.raise_on, car.after = {cmd: OSError("device disconnected")}, 10
                log, car, out, err = run(d, secs=60, car=car)
                self.assertIsInstance(err, OSError)                   # the error still ends the run, as today
                self.assert_restored_at_end(car, out)
                self.assertTrue(rows(log))

    def test_restore_not_confirmed_mid_run_stops_enhanced_reads_and_pauses_captures(self):
        s = make_golden.SCENARIOS["drive_fusion_codes"]
        car = PcmCar(tc.Clock(), s["sc"], s["supported"])
        orig = car.cmd

        def flaky(c, wait=5.0):   # the second batch's ATSH 7DF isn't acknowledged
            if c == "ATSH 7DF" and car.sent.count("ATSH 7DF") == 1:
                car.sent.append(c)
                return ["?"]
            return orig(c, wait)
        car.cmd = flaky
        log, car, out, err = run(self.d, s["sc"], secs=s["secs"], name=s["name"], car=car)
        self.assertIsNone(err)
        self.assertIn("enhanced reads off", out)
        self.assertIn("captures paused", out)                                 # not ended: see below
        self.assertIn("captures on again", out)
        self.assertEqual(len([c for c in car.sent if c == "ATSH 7E0"]), 2)     # no batch after that
        rs = rows(log)
        self.assertTrue(rs[0]["tft_C"])
        self.assertTrue(all(not r["tft_C"] for r in rs[8:]))                  # never the last value after
        self.assertEqual(rs[-1]["rpm"], rs[0]["rpm"])                         # Mode 01 logging carried on
        caps = [json.loads(p.read_text()) for p in capture.captures_for(log)]
        self.assertEqual([c["new_codes"] for c in caps], [["P0301", "U0100"]])  # the code at 60 s, after it
        self.assertNotIn("wasn't answering", caps[0].get("codes_note") or "")
        self.assertEqual(car.sent[-len(RESTORE):], RESTORE)


# ------------------------------------------------------------------------------------------ review round 1
class Rotation(unittest.TestCase):
    """Each slow row asks the next PER_ROW (3) supported identifiers, profile order (misfire cylinders first)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def test_three_per_slow_row_in_turn_misfire_first_with_seven_commands(self):
        ford_dir(self.d, supported=FORD.log_dids)
        log, car, _, _ = run(self.d, secs=60)
        bs = batches(car.sent)
        self.assertEqual(obd_log.PER_ROW, 3)
        order = list(FORD.log_dids)
        for j, b in enumerate(bs):
            want = [order[(3 * j + i) % 12] for i in range(3)]
            self.assertEqual(b, ["ATSH 7E0", "ATCRA 7E8"] + [f"22 {x}" for x in want] + BACK, j)
        self.assertEqual(bs[0][2:5], ["22 0382", "22 0388", "22 038A"])          # misfire cylinders 1-3 first
        i = car.sent.index("ATSH 7E0")
        self.assertEqual(car.sent[i - 1], "ATH1")       # only the first batch adds the link's own ATH1
        self.assertEqual(car.sent.count("ATH1"), 2 + len(bs))   # obd_log's + the link's + one per batch restore
        self.assertEqual(car.bad, [])
        rs = rows(log)
        self.assertEqual([c for c in order if rs[0][FORD.did(c).column]], order[:3])   # before a first read: blank
        for r in rs[16:]:                               # after one rotation every column has a value
            self.assertTrue(all(r[FORD.did(x).column] != "" for x in order), r["t_s"])

    def test_rate_on_the_fake_car(self):
        ford_dir(self.d, supported=FORD.log_dids)
        on, car, _, _ = run(self.d, secs=300)
        off, _, _, _ = run(ford_dir(tempfile.mkdtemp(dir=self.d)), secs=300, enhanced=False)
        n_on, n_off = len(rows(on)), len(rows(off))
        # every command costs the fake 0.12 s: 9 more per slow row (3 identifiers + 6 framing) on top of ~15
        self.assertGreater(n_on / n_off, 0.55, (n_on, n_off))
        extra = [c for c in car.sent
                 if c.startswith("22") or c in ("ATSH 7E0", "ATCRA 7E8", "ATCRA", "ATTP 6", "ATSH 7DF", "ATH1", "ATH0")]
        slow = (n_on + 3) // 4
        self.assertLessEqual(len(extra), 9 * slow + 6)  # + obd_log's and the link's ATH1, the end-of-run restore

    def test_failed_read_blanks_only_its_own_column(self):
        ford_dir(self.d, supported=FORD.log_dids)

        def dids(t, did):
            if did == "1E1C" and 30 <= t < 50:
                return "nodata"
            return OBDB.get(did, [0] * FORD.did(did).nbytes)
        log, car, out, err = run(self.d, secs=90, dids=dids)
        self.assertIsNone(err)
        rs = rows(log)
        late = [r for r in rs if float(r["t_s"]) > 20]
        gap = [r for r in late if not r["tft_C"]]
        self.assertTrue(gap)
        for r in gap:   # everything else read before keeps its last good value
            self.assertTrue(all(r[FORD.did(x).column] != "" for x in FORD.log_dids if x != "1E1C"), r["t_s"])
        self.assertEqual(rs[-1]["tft_C"], "81.6875")
        self.assertIn("tft_C: blank", out)

    def test_only_the_default_bus_never_a_bus_switch(self):
        """#81 put MS-CAN modules in the Ford profile. A log DID on an MS-CAN module is never asked while
        logging, and no STP (bus switch) is ever sent."""
        ford_dir(self.d, supported=FORD.log_dids)
        log, car, out, err = run(self.d, secs=30)
        self.assertFalse([c for c in car.sent if c.upper().startswith("STP")])
        bus = FORD.default_bus().name
        self.assertTrue(all(FORD.module(FORD.did(x).module).bus == bus for x in FORD.log_dids))
        self.assertEqual({c for b in batches(car.sent) for c in b if c.startswith("ATSH")}, {"ATSH 7E0", "ATSH 7DF"})

    def test_only_not_supported_lets_the_batch_carry_on(self):
        """7F 22 31 is a clean answer from the PCM: the batch goes on. No answer ends it (straight to the
        restore) and the rest of its slice is asked first on the next slow row."""
        for kind, cut in (("nrc31", False), ("nodata", True), ("short", True)):
            with self.subTest(kind):
                d = tempfile.mkdtemp(dir=self.d)
                ford_dir(d, supported=FORD.log_dids)
                log, car, out, err = run(d, secs=20, dids=lambda t, did: kind if did == "0388" else
                                         OBDB.get(did, [0] * FORD.did(did).nbytes))
                self.assertIsNone(err)
                bs = batches(car.sent)
                if cut:
                    self.assertEqual(bs[0], ["ATSH 7E0", "ATCRA 7E8", "22 0382", "22 0388"] + BACK)
                    self.assertEqual(bs[1][2:5], ["22 038A", "22 038B", "22 038C"])
                else:
                    self.assertEqual(bs[0][2:5], ["22 0382", "22 0388", "22 038A"])
                    self.assertNotIn("ended early", out)
                self.assertEqual(rows(log)[0]["misf_c2"], "")

    def test_value_not_read_again_for_three_rotations_is_blanked(self):
        car = PcmCar(tc.Clock(), lambda t: {}, tc.FUSION)
        car.h1 = True
        four = [FORD.did(x) for x in ("0382", "0388", "038A", "1E1C")]   # 2 slow rows per rotation
        enh = obd_log.EnhancedLog(car, FORD, four)
        self.assertEqual(enh.stale_after, 6)
        first = enh.read()                              # asks 0382, 0388, 038A
        self.assertEqual(first["misf_c1"], 0.015625)
        self.assertIsNone(first["tft_C"])               # not asked yet: blank
        enh.good["misf_c3"] = (0.25, enh.slow - 4)      # next row (1E1C, 0382, 0388) is 5 rows on: still fresh
        self.assertEqual(enh.read()["misf_c3"], 0.25)
        enh.good["misf_c3"] = (0.25, enh.slow - 5)      # next row (038A, 1E1C, 0382) re-reads it: fresh value
        self.assertEqual(enh.read()["misf_c3"], first["misf_c3"])
        enh.good["misf_c3"] = (0.25, enh.slow - 5)      # next row (0388, 038A...) no: (0388, 038A, 1E1C)
        enh.good["tft_C"] = (80.0, enh.slow - 5)        # 1E1C is asked; 0382 is not and is 6 rows old
        enh.good["misf_c1"] = (0.5, enh.slow - 5)
        got = enh.read()
        self.assertIsNone(got["misf_c1"])
        self.assertIn("not read again", enh.blank["misf_c1"][1])


class HeadersLostMidRun(unittest.TestCase):
    """Review rounds 1-2: the adapter comes back without headers after a batch. Mode 01 replies without headers
    can't be read, so no row is written (drive_watch then says the data stopped) while the logger state is
    retried about once a second; Mode 01 is logged again once ATCRA, ATSH 7DF and ATH1 answer OK."""

    def test_no_rows_while_lost_and_retried_once_a_second(self):
        with tempfile.TemporaryDirectory() as d:
            ford_dir(d, supported=FORD.log_dids)
            car = PcmCar(tc.Clock(), lambda t: {}, tc.FUSION)
            orig, state = car.cmd, {"ath1_fails": 4}   # the batch restore's ATH1 + 3 retries
            failed_at = []

            def fail(c):
                car.sent.append(c)
                failed_at.append((c, car.clock.t))
                car.clock.t += 0.12
                return ["?"]

            def flaky(c, wait=5.0):
                if c == "ATSH 7DF" and car.sent.count("ATSH 7DF") == 1:   # second batch: the adapter resets
                    car.reset()
                    return fail(c)
                if c == "ATH1" and not car.h1 and car.sent.count("ATSH 7DF") >= 2 and state["ath1_fails"]:
                    state["ath1_fails"] -= 1
                    return fail(c)
                return orig(c, wait)
            car.cmd = flaky
            log, car, out, err = run(d, secs=40, car=car)
            rs = rows(log)
        self.assertIsNone(err)
        mode01 = GOLDEN["warm_idle_fusion"]["csv"][0].split(",")[2:]
        self.assertEqual([r["t_s"] for r in rs if all(r[c] == "" for c in mode01)], [])   # never a blank row
        self.assertTrue(all(r["rpm"] == "800.0" for r in rs))
        ts = [float(r["t_s"]) for r in rs]
        gaps = [b - a for a, b in zip(ts, ts[1:])]
        self.assertGreaterEqual(max(gaps), 3.0)           # 3 failed retries, 1 s apart: no rows meanwhile
        self.assertLess(sorted(gaps)[-2], 2.0)             # one outage only
        fails = [t for c, t in failed_at if c == "ATH1"]   # the batch restore's, then 3 retries
        self.assertEqual(len(fails), 4)
        retries = fails[1:]                                # the first retry comes at once, on the next row
        self.assertTrue(all(b - a >= 1.0 for a, b in zip(retries, retries[1:])), fails)
        self.assertEqual(out.count("No rows are logged until"), 1)
        self.assertIn("unplug and replug", out)
        self.assertIn("Mode 01 columns are logged again", out)
        self.assertEqual(car.bad, [])                     # no Mode 01 sent while headers were off
        self.assertEqual(car.sent.count("ATSH 7E0"), 2)   # enhanced reads stopped
        after = [r for r in rs if float(r["t_s"]) > ts[gaps.index(max(gaps))]]
        self.assertTrue(after and all(r["tft_C"] == "" for r in after))
        self.assertEqual(car.sent[-len(RESTORE):], RESTORE)

    def test_adapter_reset_between_two_reads_is_put_right_by_the_batch_restore(self):
        """Review round 2, finding 2: a power dip resets the adapter (headers off) between two 22 reads. The
        batch restore sends ATH1 instead of trusting its cached state, so Mode 01 keeps being read."""
        with tempfile.TemporaryDirectory() as d:
            ford_dir(d, supported=FORD.log_dids)
            car = PcmCar(tc.Clock(), lambda t: {}, tc.FUSION)
            orig, state = car.cmd, {"done": False}

            def flaky(c, wait=5.0):
                if not state["done"] and c == "22 1E1C":   # second batch, after its first read
                    state["done"] = True
                    car.reset()
                return orig(c, wait)
            car.cmd = flaky
            log, car, out, err = run(d, secs=60, car=car)
            rs = rows(log)
        self.assertIsNone(err)
        self.assertTrue(state["done"])
        self.assertEqual([r["t_s"] for r in rs if r["rpm"] == ""], [])   # Mode 01 never lost
        # only the read in flight went out on the reset adapter's default header; the batch ended there
        self.assertEqual([b[0] for b in car.bad], ["22 1E1C"])
        self.assertIn("tft_C: blank", out)                # the read the reset cut off is blank, not 0
        self.assertIn("1 batch(es) ended early", out)
        bs = batches(car.sent)
        i = car.sent.index("22 1E1C")
        self.assertEqual(car.sent[i + 1:i + 1 + len(BACK)], BACK)     # straight to the restore: no further 22 in that batch
        cut = [b for b in bs if "22 1E1C" in b][0]
        nxt = bs[bs.index(cut) + 1]
        self.assertEqual(nxt, ["ATSH 7E0", "ATCRA 7E8", "22 0334", "22 0403", "22 0404"] + BACK)   # normal again
        self.assertGreater(len(bs), 3)                    # enhanced reads carried on after the reset
        self.assertNotEqual(rs[-1]["misf_c1"], "")
        self.assertEqual(car.sent[-len(RESTORE):], RESTORE)


class CapturesAcrossAnOutage(unittest.TestCase):
    """Review round 3: while the adapter isn't answering the code watch is paused, not ended. When the adapter
    answers again it restarts with a fresh PID 01 + Mode 07/03 read: codes that set meanwhile are captured with a
    note, start codes stay start codes, later codes are captured as usual. An unreadable restart read keeps
    captures off and says so through drive_watch (the _codewatch_off.json file) and `drive stop`."""

    def drive(self, scenario, outage=(5.0,), restart_codes=None, supported=tc.FUSION, nth=2):
        """A drive log with one outage starting at the 2nd batch's restore, lasting outage[0] fake seconds.
        restart_codes: what Mode 03 answers on the first read after the outage ("garble" = unreadable)."""
        d = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(d, ignore_errors=True))
        ford_dir(d, supported=FORD.log_dids)
        st = {"until": None, "back": None, "after": None}

        def sc(t):
            out = dict(scenario(t))
            if restart_codes and st["back"] is not None and st["after"] is None and t >= st["back"]:
                out.update(restart_codes)
            return out
        car = PcmCar(tc.Clock(), sc, supported)
        orig = car.cmd

        def flaky(c, wait=5.0):
            if c == "ATSH 7DF" and car.sent.count("ATSH 7DF") == nth and st["until"] is None:
                car.reset()
                st["until"] = car.clock.t + outage[0]
                car.sent.append(c)
                car.clock.t += 0.12
                return ["?"]
            if c == "ATH1" and st["until"] and car.clock.t < st["until"]:
                car.sent.append(c)
                car.clock.t += 0.12
                return ["?"]
            if st["until"] and car.clock.t >= st["until"] and st["back"] is None:
                st["back"] = car.clock.t - car.t0
                st["lost_at"] = st["until"] - outage[0] - car.t0
            r = orig(c, wait)
            if c == "03" and st["back"] is not None and st["after"] is None:
                st["after"] = True   # the restart's stored read done: restart_codes applied to it only
            return r
        car.cmd = flaky
        log, car, out, err = run(d, sc, secs=200, name="test_drive_1200", supported=supported, car=car)
        self.assertIsNone(err)
        caps = [json.loads(p.read_text()) for p in capture.captures_for(log)]
        return log, out, caps, st

    NOTE = r"Set while the adapter wasn't answering or just before \(between "

    def test_pid01_in_the_every_row_request_keeps_the_restart_capture(self):
        # review round 4 #1: with PID 01 in the priority group the row's own PID 01 check ran after the restart
        # read and replaced its events: the code that set during the outage was never captured
        for name, sc, codes, reason in (
                ("new code", lambda t: {"pending": ["P0302"]} if t > 11.0 else {}, ["P0302"], "new pending"),
                ("light on", lambda t: {"stored": ["P0301"], "mil": True, "count": 1} if t > 11.0 else {},
                 ["P0301"], "check engine light came on")):
            with self.subTest(name):
                log, out, caps, st = self.drive(sc, outage=(6.0,), supported=tc.SIX_SECONDARY)
                self.assertIn("captures on again", out)
                self.assertEqual([c["new_codes"] for c in caps], [codes])
                self.assertTrue(any(reason in r for r in caps[0]["reasons"]), caps[0]["reasons"])
                self.assertRegex(caps[0]["codes_note"], self.NOTE)

    def test_a_light_with_only_a_start_code_carries_the_note(self):
        # round 4 #2: every event the restart read produces is noted, a light-only one too
        log, out, caps, st = self.drive(lambda t: {"stored": ["P0456"], "mil": t > 11.0, "count": 1},
                                        outage=(6.0,))
        self.assertEqual([c["reasons"] for c in caps], [["check engine light came on"]])
        self.assertRegex(caps[0]["codes_note"], self.NOTE)

    def test_a_later_step_of_an_earlier_capture_carries_the_note_as_a_later_step(self):
        holder = {}

        def sc(t):   # P0302 pending early (captured), stored + light during the outage
            if holder.get("lo") is not None and t > holder["lo"] + 2:
                return {"pending": ["P0302"], "stored": ["P0302"], "mil": True, "count": 1}
            return {"pending": ["P0302"]} if t > 3 else {}
        holder["lo"] = 43.0   # the 14th batch's restore: after the 30 s code read that captured P0302
        log, out, caps, st = self.drive(sc, outage=(6.0,), nth=14)
        self.assertLess(abs(st["lost_at"] - holder["lo"]), 1.5, st)
        self.assertEqual(len(caps), 1)
        self.assertNotRegex(caps[0]["codes_note"].split("Later step at")[0], self.NOTE)  # its own codes: no
        ups = caps[0]["followups"]
        self.assertEqual(len(ups), 1)
        self.assertRegex(ups[0]["note"], self.NOTE)
        self.assertRegex(caps[0]["codes_note"], r"Later step at \d\d:\d\d:\d\d: " + self.NOTE)

    def test_no_start_list_before_the_outage_is_not_taken_from_the_restart_read(self):
        # round 4 #3: Modes 07/03 unreadable from the start until the outage: the restart read isn't a silent
        # start list; the code is captured and noted as maybe old
        def sc(t):
            s = {"garble": {"03", "07"}} if t < 8 else {}
            return {**s, "pending": ["P0302"]} if t > 11.0 else s
        log, out, caps, st = self.drive(sc, outage=(6.0,))
        self.assertEqual([c["new_codes"] for c in caps], [["P0302"]])
        note = caps[0]["codes_note"]
        self.assertIn(capture.NOTE_NOBASE_OUTAGE, note)
        self.assertIn("between the start of the drive and", note)
        self.assertNotIn("count as start codes", note)   # would contradict the capture

    def test_a_code_after_a_recovered_outage_is_captured(self):
        log, out, caps, st = self.drive(lambda t: {"pending": ["P0302"]} if t > 100 else {})
        self.assertIsNotNone(st["back"])
        self.assertIn("captures on again", out)
        self.assertEqual([c["new_codes"] for c in caps], [["P0302"]])
        self.assertNotIn("adapter wasn't answering", caps[0].get("codes_note") or "")
        self.assertFalse(capture.codes_off_path(log).exists())

    def test_a_code_that_set_during_the_outage_is_captured_with_the_note(self):
        holder = {}

        def sc(t):   # P0302 sets in the middle of the outage
            return {"pending": ["P0302"]} if holder.get("mid") is not None and t > holder["mid"] else {}
        # the outage starts at the 2nd batch restore (~8 s on this fake) and lasts 6 s: P0302 sets at 11 s
        holder["mid"] = 11.0
        log, out, caps, st = self.drive(sc, outage=(6.0,))
        self.assertLess(st["lost_at"], 11.0)
        self.assertGreater(st["back"], 11.0, st)
        self.assertEqual([c["new_codes"] for c in caps], [["P0302"]])
        self.assertGreaterEqual(caps[0]["t_s"], st["back"] - 1)
        note = caps[0]["codes_note"]
        self.assertRegex(note, r"Set while the adapter wasn't answering or just before \(between \d\d:\d\d:\d\d, "
                               r"the last full code read, and \d\d:\d\d:\d\d\): exact time unknown")

    def test_a_start_code_is_not_captured_again_after_the_restart(self):
        log, out, caps, st = self.drive(lambda t: {"stored": ["P0456"], "mil": False, "count": 1})
        self.assertIn("captures on again", out)
        self.assertEqual(caps, [])

    def test_unreadable_restart_read_keeps_captures_off_and_says_so(self):
        log, out, caps, st = self.drive(lambda t: {"pending": ["P0302"]} if t > 100 else {},
                                        restart_codes={"garble": {"03", "07"}})
        self.assertIn("captures off: couldn't read the codes after the adapter came back", out)
        self.assertEqual(caps, [])     # P0302 at 100 s isn't captured: the watch is off
        off = capture.read_codes_off(log)
        self.assertRegex(off["say"], r"^Code watch off\. Codes after \d\d:\d\d aren't captured\.$")
        # drive_watch turns the file into a spoken alert
        import drive_watch
        w = drive_watch.Watch(dict(drive_watch.DEFAULTS), speak=True)
        with mock.patch("drive_watch.pu.voice_enabled", return_value=True), mock.patch("drive_watch.pu.speak") as sp, \
                contextlib.redirect_stdout(buf := io.StringIO()):
            w.codes_off(off)
        sp.assert_called_once_with(off["say"])
        self.assertIn("ALERT code watch off from", buf.getvalue())
        src = Path(drive_watch.__file__).read_text(encoding="utf-8")
        self.assertIn("capture.read_codes_off(a.csv)", src)   # the watch loop reads the file


class EngineModuleOnly(unittest.TestCase):
    """Review round 4 #5: the logger addresses only the engine module on the default bus. A profile whose
    log_dids name another module (an MS-CAN body module, an HS-CAN ABS) is refused at validation, and if one
    reached the logger anyway it is skipped: no bus switch, ATSH only to the engine module and 7DF."""

    def profile(self):
        ms = next(m for m in FORD.modules if m.bus == "MS-CAN")
        hs = next(m for m in FORD.modules if m.bus == "HS-CAN" and not mp.is_engine_module(FORD, m.name))
        extra = (dataclasses.replace(FORD.dids[0], did="DD01", module=ms.name, column="body_x"),
                 dataclasses.replace(FORD.dids[0], did="DD02", module=hs.name, column="abs_x"))
        return dataclasses.replace(FORD, dids=FORD.dids + extra, log_dids=("DD01", "DD02") + FORD.log_dids)

    def test_validate_refuses_a_log_did_off_the_engine_module(self):
        p = self.profile()
        for did in ("DD01", "DD02"):
            with self.subTest(did):
                one = dataclasses.replace(p, log_dids=(did,) + FORD.log_dids)
                with self.assertRaisesRegex(mp.ProfileError, f"log DID {did}: .* isn't the engine module"):
                    mp.validate(one)
        mp.validate(FORD)   # the shipped profile logs only the PCM

    def test_the_logger_skips_them_with_no_bus_switch(self):
        p = self.profile()
        d = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(d, ignore_errors=True))
        (Path(d) / "profile.md").write_text("# x\n- Make: Ford\n", encoding="utf-8")
        mp.record_support(Path(d), p, [{"did": x.did, "module": x.module, "status": "ok"} for x in p.dids],
                          "2026-12-02")
        # validate() refuses this profile (above), ModuleLink included: pass it through to reach setup()'s own filter
        with mock.patch.object(mp, "for_vehicle", return_value=(p, "test")), \
                mock.patch.object(mp, "validate", side_effect=lambda x: x):
            log, car, out, err = run(d, secs=30)
        self.assertIsNone(err)
        self.assertEqual([c for c in car.sent if c.startswith("STP")], [])
        self.assertEqual({c for c in car.sent if c.startswith("ATSH")}, {f"ATSH {mp.ENGINE_REQUEST_ID}", "ATSH 7DF"})
        self.assertFalse([c for c in car.sent if c.startswith("22 DD0")])
        line = next(x for x in out.splitlines() if x.startswith("--enhanced"))
        self.assertIn("not on the engine module: DD01, DD02", line)
        self.assertNotIn("DD01", line.split("not on the engine module")[0])   # not called "not supported"
        cols = rows(log)[0].keys()
        self.assertNotIn("body_x", cols)
        self.assertNotIn("abs_x", cols)


class HeartbeatThroughASilentAdapter(unittest.TestCase):
    """Review round 5 #1: an adapter that lost power answers nothing (every command waits its full 5 s). The
    heartbeat comes before each retry step, so it stays fresh for drive_watch; it isn't a capture step, so it
    is written with captures off too."""

    def drive(self, captures_fail=False):
        d = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(d, ignore_errors=True))
        ford_dir(d, supported=FORD.log_dids)
        car = PcmCar(tc.Clock(), lambda t: {}, tc.FUSION)
        orig, st = car.cmd, {"until": None}

        def silent(c, wait=5.0):
            if c == "ATSH 7DF" and st["until"] is None and car.sent.count("ATSH 7DF") == 2:
                st["until"] = car.clock.t + 120
                car.reset()
            if st["until"] and car.clock.t < st["until"]:
                car.sent.append(c)
                car.clock.t += wait        # no reply: the full wait
                return []
            return orig(c, wait)
        car.cmd = silent
        beats, real = [], capture.mark_paused
        patches = [mock.patch.object(capture, "mark_paused",
                                     side_effect=lambda log, since: (beats.append(car.clock.t), real(log, since)))]
        if captures_fail:
            patches.append(mock.patch.object(capture, "Recorder", side_effect=OSError("disk full")))
        with contextlib.ExitStack() as stack:
            for x in patches:
                stack.enter_context(x)
            log, car, out, err = run(d, secs=200, name="test_drive", car=car)
        self.assertIsNone(err)
        return beats, out

    def test_beats_stay_inside_the_freshness_window(self):
        beats, out = self.drive()
        self.assertGreater(len(beats), 10)
        gaps = [b - a for a, b in zip(beats, beats[1:])]
        self.assertLessEqual(max(gaps), 5.0 + 0.01)   # one command's full wait, at most
        self.assertLess(max(gaps), capture.PAUSED_FRESH_S / 2)

    def test_beats_with_captures_off(self):
        beats, out = self.drive(captures_fail=True)
        self.assertIn("captures off", out)
        self.assertGreater(len(beats), 10)


class InvalidProfileNeverStopsTheLog(unittest.TestCase):
    """Review round 5 #4: a make profile that fails validation (here a log DID on an MS-CAN module) turns
    --enhanced off with one line; the log runs with generic OBD-II only, no bus switch, no module header."""

    def test_invalid_profile_logs_generic_only(self):
        p = EngineModuleOnly.profile(None)
        d = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(d, ignore_errors=True))
        (Path(d) / "profile.md").write_text("# x\n- Make: Ford\n", encoding="utf-8")
        mp.record_support(Path(d), p, [{"did": x.did, "module": x.module, "status": "ok"} for x in p.dids],
                          "2026-12-02")
        with mock.patch.object(mp, "for_vehicle", return_value=(p, "test")):
            log, car, out, err = run(d, secs=30)
        self.assertIsNone(err)
        self.assertRegex(out, r"--enhanced: the make profile is invalid \(Ford profile: log DID DD01: .*\); "
                              r"enhanced off, logging generic OBD-II only\.")
        self.assertEqual([c for c in car.sent if c.startswith("STP")], [])
        self.assertEqual({c for c in car.sent if c.startswith("ATSH")} - {"ATSH 7DF"}, set())
        rs = rows(log)
        self.assertGreater(len(rs), 10)
        self.assertNotIn("misf_c1", rs[0])


class InvalidProfileInTheRegistry(unittest.TestCase):
    """Review round 6: loading the car's profile checks every make profile under tools/makes, so a bad one of
    any make used to crash --enhanced setup after the CSV was created (0-byte log, drive_watch waiting forever).
    Now it turns --enhanced off with one line and the log carries on, warm idle and drive logs alike."""

    def run_with(self, name, **patch):
        import makes
        d = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(d, ignore_errors=True))
        ford_dir(d, supported=FORD.log_dids)
        with mock.patch.object(makes, "profiles", **patch):
            log, car, out, err = run(d, secs=30, name=name)
            rs = rows(log)
        self.assertIsNone(err)
        self.assertGreater(len(rs), 10)
        self.assertNotIn("misf_c1", rs[0])
        self.assertEqual([c for c in car.sent if c.startswith("STP")], [])
        self.assertEqual({c for c in car.sent if c.startswith("ATSH")} - {"ATSH 7DF"}, set())
        return out

    def test_an_invalid_registry_profile_logs_generic_only(self):
        bad = EngineModuleOnly.profile(None)
        for name in ("warm_idle", "test_drive_1200"):   # obd_log, and the drive path `drive start` runs
            with self.subTest(name):
                out = self.run_with(name, return_value=[bad])
                self.assertRegex(out, r"--enhanced: the make profile is invalid \(Ford profile: log DID DD01: "
                                      r".*\); enhanced off, logging generic OBD-II only\.")

    def test_any_other_setup_error_logs_generic_only(self):
        out = self.run_with("test_drive_1200", side_effect=ImportError("makes/foo.py: boom"))
        self.assertIn("--enhanced: couldn't start (ImportError: makes/foo.py: boom); enhanced off", out)


# ------------------------------------------------------------------------------------------ drive start
class DriveStart(unittest.TestCase):
    def start(self, enhanced):
        calls = []

        def fake_spawn(argv, out_path, stdin=False):
            calls.append(argv)
            if "--out" in argv:
                Path(argv[argv.index("--out") + 1]).write_text("t_s,wall\n" + "1,10:59:00\n" * 40)
            return 4242 + len(calls)
        with tempfile.TemporaryDirectory() as d:
            cwd = os.getcwd()
            os.chdir(d)
            try:
                Path("logs").mkdir()
                a = types.SimpleNamespace(mic=None, hours=0.01, no_watch=False, evap=False, enhanced=enhanced)
                with mock.patch("drive.spawn", fake_spawn), mock.patch("drive.alive", return_value=True), \
                        mock.patch("drive.time.sleep"), mock.patch.dict(os.environ, {"OBD_PORT": "/dev/null-test"}), \
                        contextlib.redirect_stdout(io.StringIO()):
                    with contextlib.suppress(SystemExit):
                        drive.start(a)
            finally:
                os.chdir(cwd)
        return calls[0]

    def test_switch_passes_to_the_logger(self):
        self.assertIn("--enhanced", self.start(True))
        self.assertNotIn("--enhanced", self.start(False))

    def test_parser_has_the_switch(self):
        with mock.patch.object(sys, "argv", ["drive.py", "start", "--enhanced"]), \
                mock.patch("drive.start") as st:
            drive.main()
        self.assertTrue(st.call_args[0][0].enhanced)


# ------------------------------------------------------------------------------------------ analyzers
class AnalyzersReadTheNewColumns(unittest.TestCase):
    """The fixture log (make_enhanced_fixture.py) is lean_check's test-B fixture plus the twelve Ford columns,
    with blank stretches. Every analyzer must say exactly the same about it as about the log without them."""
    FIXTURE = FIX / "2026-12-02_warm_idle_2500_enhanced.csv"
    EXTRA = [FORD.did(x).column for x in FORD.log_dids]

    def pair(self, src, name):
        """Two vehicle dirs with the same log name: one with the enhanced columns, one without."""
        out = []
        with src.open(newline="", encoding="utf-8") as f:
            rs = list(csv.DictReader(f))
        for keep in (True, False):
            d = Path(self.tmp) / ("with" if keep else "without") / "car"   # same vehicle name in both
            d.mkdir(parents=True)
            (d / "logs").mkdir()
            missing = [c for c in self.EXTRA if c not in rs[0]]   # add the columns to a log that lacks them
            cols = [c for c in rs[0] if keep or c not in self.EXTRA] + (missing if keep else [])
            with (d / "logs" / name).open("w", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
                w.writeheader()
                for i, r in enumerate(rs):
                    extra = {c: ("" if 20 <= i < 28 else (i // 4) % 5) for c in missing}
                    w.writerow({**r, **extra} if keep else r)
            out.append(d)
        return out

    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def strip(self, x):
        """A report may list the log's columns: leave the new names out of lists and keys, nothing else."""
        if isinstance(x, dict):
            return {k: self.strip(v) for k, v in x.items() if k not in self.EXTRA}
        if isinstance(x, list):
            return [self.strip(v) for v in x if v not in self.EXTRA]
        return x

    def same(self, fn, src, name):
        a, b = self.pair(src, name)
        ra = json.dumps(self.strip(json.loads(json.dumps(fn(a, a / "logs" / name), default=str))),
                        sort_keys=True).replace(str(a), "D")
        rb = json.dumps(fn(b, b / "logs" / name), default=str, sort_keys=True).replace(str(b), "D")
        shutil.rmtree(a.parent), shutil.rmtree(b.parent)
        self.assertEqual(ra, rb)
        return json.loads(ra)

    def test_fixture_has_the_columns_and_blank_cells(self):
        rs = rows(self.FIXTURE)
        self.assertTrue(set(self.EXTRA) <= set(rs[0]))
        self.assertTrue(any(r["tft_C"] == "" for r in rs))

    def test_lean_check_on_the_fixture_log(self):
        import lean_check
        r = self.same(lambda d, f: lean_check.analyse_trims(f), self.FIXTURE, "2026-12-02_warm_idle_2500.csv")
        self.assertEqual(r["verdict"], lean_check.analyse_trims(ROOT / "tests/fixtures/lean_check/bank1_leak.csv")
                         ["verdict"])

    def test_every_log_analyzer_says_the_same_with_the_columns(self):
        import charging
        import cold_check
        import cooling_check
        import drive_notes
        import drive_watch
        import trend
        lean = ROOT / "tests/fixtures/lean_check"
        fusion = ROOT / "tests/fixtures/cooling/healthy_drive_fusion.csv"

        def watch(d, f):
            w = drive_watch.Watch(dict(drive_watch.DEFAULTS), evap=True)
            msgs = []
            with mock.patch("drive_watch.emit", msgs.append):
                for r in csv.DictReader(f.open(newline="", encoding="utf-8")):
                    w.add(r)
                w.summary(300)
            return [re.sub(r"\d\d:\d\d:\d\d", "T", m) for m in msgs]
        cases = [
            ("cold_check", lambda d, f: cold_check.analyse(f), lean / "cold_lean.csv", "2026-12-02_cold_start.csv"),
            ("cooling_check", lambda d, f: cooling_check.analyse(f), fusion, "2026-12-02_test_drive_1634.csv"),
            ("charging", lambda d, f: charging.analyse(f), ROOT / "tests/fixtures/charging/synthetic_healthy.csv",
             "2026-12-02_charging.csv"),
            ("drive_watch", watch, fusion, "2026-12-02_test_drive_1634.csv"),
            ("drive_notes", lambda d, f: [{k: v for k, v in r.items() if k not in self.EXTRA}
                                          for r in drive_notes.load_log(f)], fusion, "2026-12-02_test_drive_1634.csv"),
            ("trend", lambda d, f: trend.build(d, warn=lambda s: None), self.FIXTURE, "2026-12-02_warm_idle_2500.csv"),
            ("lean_check spray", lambda d, f: __import__("lean_check").analyse_spray(f, []),
             lean / "2026-01-01_spray_hunt_inline4.csv", "2026-12-02_spray_hunt.csv"),
        ]
        for label, fn, src, name in cases:
            with self.subTest(analyzer=label):
                self.same(fn, src, name)

    def test_capture_rows_carry_the_columns(self):
        rec_rows = rows(self.FIXTURE)[:5]
        self.assertTrue(all("tft_C" in r for r in rec_rows))
        trig = capture.load_triggers()
        self.assertTrue(trig)   # the shipped trigger list still loads; no rule names an enhanced column


class Docs(unittest.TestCase):
    def test_docs_say_what_the_logger_sends(self):
        doc = obd_log.__doc__
        self.assertNotIn("only sends mode 01", doc.lower())
        self.assertIn("--enhanced", doc)
        self.assertIn("Mode 22", doc)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        claude = (ROOT / "CLAUDE.md").read_text(encoding="utf-8")
        self.assertIn("### Enhanced log columns", readme)
        self.assertIn("drive start [--enhanced]", readme)
        row = next(ln for ln in claude.splitlines() if ln.startswith("| `obd_log <test>"))
        self.assertIn("--enhanced", row)
        self.assertIn("[--enhanced]", next(ln for ln in claude.splitlines() if ln.startswith("| `drive start")))
        self.assertIn("--enhanced", drive.__doc__)


if __name__ == "__main__":
    unittest.main()


# ----------------------------------------------------------------------------------------------- #101
BROADCAST = ["215 27 10 27 10 27 10 27 10", "200 26 B6 27 5F 27 5F 00 00", "073 1C 21 17 53 18 6B FF FE",
             "255 20 00 81 1E 7F 0C 00 00"]   # the Dec 5 log: other modules' frames, not OBD replies


class FilterCar(PcmCar):
    """The OBDLink's CAN hardware filter (FRPM Rev F p. 13): `ATCRA` with no argument resets it to its default
    state, which is only re-armed for OBD replies when ATSP, ATTP or STP is sent. While it's open the bus never
    goes quiet: a request reads broadcast frames until the host's wait runs out, and the next command interrupts
    that output, so its reply is the tail of the frames plus STOPPED (what ATSH 7E0 got on Dec 5)."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.open = False          # armed by the adapter's ATSP0 at startup
        self.streaming = False     # the previous request is still printing broadcast frames
        self.flooded = []          # requests that went out while the filter was open

    def cmd(self, c, wait=5.0):
        if self.streaming:   # this command interrupts it: its own reply is lost
            self.streaming = False
            self.sent.append(c)
            self.clock.t += 0.12
            if c.startswith("ATSH "):
                self.hdr = None   # never took effect
            return BROADCAST[:2] + ["STOPPED"]
        if c == "ATCRA":
            self.open = True
        elif re.fullmatch(r"AT(SP|TP) ?[0-9A-C]|STP \d+", c):
            self.open = False
        if self.open and c[:2] in ("01", "03", "07", "22"):
            self.flooded.append(c)
            self.sent.append(c)
            self.clock.t += wait            # never quiet: the host waits its full time
            self.streaming = True
            return BROADCAST * 3
        return super().cmd(c, wait)


class Issue101BroadcastFlood(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        ford_dir(self.d, supported=FORD.log_dids)

    def test_restore_rearms_the_filter_so_every_column_fills_and_no_reply_is_flooded(self):
        log, car, out, err = run(self.d, secs=120, car=FilterCar(tc.Clock(), lambda t: {}, tc.FUSION))
        self.assertIsNone(err)
        self.assertEqual(car.flooded, [])
        self.assertNotIn("adapter setup failed", out)
        rs = rows(log)
        for c in (d.column for d in FORD.dids if d.did in FORD.log_dids):
            self.assertTrue(any(r[c] for r in rs), c)
        for c in ("b1s1_lambda", "coolant_C"):   # the Mode 01 group that went blank on Dec 5
            self.assertTrue(sum(1 for r in rs if r[c]) > len(rs) // 8, c)

    def test_without_the_rearm_the_fake_shows_the_dec_5_failure(self):
        # proves the fake models the car: drop ATTP from the restore and the Dec 5 symptoms come back
        orig = mp.ModuleLink._step

        def no_attp(link, cmd, want):
            return None if cmd.startswith("ATTP") else orig(link, cmd, want)
        with mock.patch.object(mp.ModuleLink, "_step", no_attp):
            log, car, out, err = run(self.d, secs=120, car=FilterCar(tc.Clock(), lambda t: {}, tc.FUSION))
        self.assertTrue(car.flooded)
        self.assertRegex(out, r"ATSH 7E0: expected OK, got .*STOPPED")
        on, _, _, _ = run(ford_dir(tempfile.mkdtemp(dir=self.d), supported=FORD.log_dids), secs=120,
                          car=FilterCar(tc.Clock(), lambda t: {}, tc.FUSION))
        self.assertLess(len(rows(log)), len(rows(on)) * 0.6)   # the row rate collapses, as it did (0.3 vs 1.8 Hz)

    def test_attp_is_the_default_bus_protocol_and_only_can(self):
        self.assertTrue(mp.LINK_CMDS.fullmatch("ATTP 6"))
        for bad in ("ATTP 1", "ATTP 0", "ATTPA6", "ATSP 6", "ATTP 66"):
            self.assertFalse(mp.LINK_CMDS.fullmatch(bad), bad)
        p = FORD
        with self.assertRaises(mp.ProfileError):
            mp.validate(mp.MakeProfile(**dict(p.__dict__, buses=(
                mp.Bus(name="K-LINE", protocol="3", default=True),))))
