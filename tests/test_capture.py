"""Condition-triggered captures during a drive (issue #86): tools/capture.py, tools/triggers.json, and the
hooks in obd_log, drive_watch, drive stop, cloud plan and the diag file helpers.

Fixture drives run obd_log.main() against a scripted fake adapter (CAN 11-bit replies built from a scenario)
and a fake clock: no serial port, no voice.

Run: python -m unittest discover -s tests
"""
import contextlib
import io
import json
import os
import re
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT))
import capture  # noqa: E402
import cloud  # noqa: E402
import diag  # noqa: E402
import drive  # noqa: E402
import drive_watch  # noqa: E402
import obd_log  # noqa: E402

os.environ["CAR_DIAG_VOICE"] = "0"


# ------------------------------------------------------------------------------------------ fake car
def can_frames(payload, hdr="7E8"):
    """ISO-TP frames (ATH1 text lines) for one ECU message."""
    if len(payload) <= 7:
        return [f"{hdr} {len(payload):02X} " + " ".join(f"{b:02X}" for b in payload)]
    out = [f"{hdr} 10 {len(payload):02X} " + " ".join(f"{b:02X}" for b in payload[:6])]
    rest, seq = payload[6:], 1
    while rest:
        out.append(f"{hdr} {0x20 | seq:02X} " + " ".join(f"{b:02X}" for b in rest[:7]))
        rest, seq = rest[7:], (seq + 1) & 0xF
    return out


def dtc_bytes(code):
    kind = "PCBU".index(code[0])
    a = (kind << 6) | (int(code[1]) << 4) | int(code[2], 16)
    return [a, int(code[3:], 16)]


SUPPORTED = {0x01, 0x05, 0x0C, 0x0D}


class Clock:
    def __init__(self):
        self.t = 1000.0

    def time(self):
        return self.t

    monotonic = time  # obd_log times the log on time.monotonic: one clock for the whole logger

    def sleep(self, s):
        self.t += s


class FakeCar:
    """Answers like a CAN 11-bit car. scenario(t) -> dict(mil, count, stored, pending, garble=set of modes,
    partial=set of modes, nodata=set of modes). Codes are "P0301" (engine ECU 7E8) or "7E9:U0100" (another ECU;
    it answers only while it has codes). `supported` sets the PIDs the ECU reports (0100/0120/0140 bitmaps);
    any of them is answered with zeros sized from obd_log.PIDS. Every command advances the clock 0.12 s (so a
    row takes ~0.25-0.5 s, like the real logger)."""

    def __init__(self, clock, scenario, supported=SUPPORTED):
        self.clock, self.scenario, self.sent, self.t0 = clock, scenario, [], clock.t
        self.supported = set(supported)

    def state(self):
        s = {"mil": False, "count": 0, "stored": [], "pending": [], "garble": set(), "partial": set(),
             "nodata": set()}
        s.update(self.scenario(self.clock.t - self.t0))
        return s

    def codes(self, c, s):
        mode = "stored" if c == "03" else "pending"
        if c in s["garble"]:
            return ["CAN ERROR"]
        if c in s["nodata"]:
            return ["NO DATA"]
        per = {"7E8": []}
        for k in s[mode]:
            h, _, code = k.rpartition(":")
            per.setdefault(h or "7E8", []).append(code)
        sid, out = 0x43 if c == "03" else 0x47, []
        for h, codes in per.items():
            if c in s["partial"] and h == "7E8":  # count byte promises more than arrived (lost frames)
                out += [f"7E8 04 {sid:02X} {len(codes) + 1:02X} " + " ".join(f"{b:02X}" for b in dtc_bytes(codes[0]))
                        ] if codes else [f"7E8 03 {sid:02X} 02 01"]
                continue
            out += can_frames([sid, len(codes)] + [b for x in codes for b in dtc_bytes(x)], h)
        return out

    def cmd(self, c, wait=5.0):
        self.sent.append(c)
        if hasattr(self, "when"):
            self.when.append(self.clock.t - self.t0)
        self.clock.t += 0.12
        if c.startswith("AT"):
            return ["OK"]
        s = self.state()
        if c in ("03", "07"):
            return self.codes(c, s)
        if c.startswith("01"):
            pids = [int(c[i:i + 2], 16) for i in range(2, len(c), 2)]
            body = [0x41]
            for p in pids:
                if p in (0x00, 0x20, 0x40):
                    bits = sum(1 << (32 - (x - p)) for x in self.supported if p < x <= p + 32)
                    if p != 0x00 and not bits:
                        return ["NO DATA"]
                    body += [p] + list(bits.to_bytes(4, "big"))
                elif p == 0x01:
                    body += [1, (0x80 if s["mil"] else 0) | s["count"], 0x07, 0xE5, 0x00]
                elif p == 0x05:
                    body += [5, 130]
                elif p == 0x0C:
                    body += [0x0C, 0x0C, 0x80]
                elif p == 0x0D:
                    body += [0x0D, 80]
                elif p in self.supported:
                    body += [p] + [0] * obd_log.PIDS[p][1]
            return can_frames(body)
        return ["?"]

    def close(self):
        pass


def run_drive(vdir, scenario, secs=300, name="test_drive_1200", supported=SUPPORTED):
    """obd_log.main() on the fake car for `secs` fake seconds. Returns (csv path, car)."""
    clock = Clock()
    car = FakeCar(clock, scenario, supported)
    car.when = []  # fake seconds at which each command was sent
    out = Path(vdir) / "logs" / f"2026-12-02_{name}.csv"
    argv = ["obd_log.py", name, str(secs), "--out", str(out)]
    cwd = os.getcwd()
    os.chdir(vdir)
    try:
        with mock.patch.object(sys, "argv", argv), mock.patch("obd_log.open_adapter", return_value=car), \
                mock.patch("obd_log.time", clock), mock.patch("capture.time", clock, create=True), \
                contextlib.redirect_stdout(buf := io.StringIO()):
            obd_log.main()
    finally:
        os.chdir(cwd)
    car.out = buf.getvalue()
    return out, car


def caps(log):
    return [json.loads(p.read_text(encoding="utf-8")) for p in capture.captures_for(log)]


def misfire_at(t_on):
    def sc(t):
        if t >= t_on:
            return {"mil": True, "count": 1, "stored": ["P0301"], "pending": ["P0301"]}
        return {}
    return sc


class FixtureDrive(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.v = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_code_mid_drive_makes_exactly_one_capture_with_the_window(self):
        log, _ = run_drive(self.v, misfire_at(120))
        cs = caps(log)
        self.assertEqual(len(cs), 1, [c["reason"] for c in cs])
        c = cs[0]
        self.assertEqual(c["trigger"], "new_engine_code")
        self.assertEqual(c["status"], "complete")
        self.assertEqual(c["new_codes"], ["P0301"])
        self.assertEqual(c["codes_before"]["stored"], [])
        self.assertEqual(c["codes_after"]["stored"], ["P0301"])
        self.assertFalse(c["codes_before"]["mil"])
        self.assertTrue(c["codes_after"]["mil"])
        t = c["t_s"]
        self.assertGreater(t, 118)
        self.assertLess(t, 125)
        ts = [float(r[c["columns"].index("t_s")]) for r in c["rows"]]
        self.assertGreaterEqual(min(ts), t - 60.01)
        self.assertLess(min(ts), t - 59)       # nothing missing at the front
        self.assertLessEqual(max(ts), t + 60.01)
        self.assertGreater(max(ts), t + 59)    # the after-window was filled
        self.assertEqual(ts, sorted(ts))
        self.assertIn("rpm", c["columns"])
        self.assertIn("dtc_mil", c["columns"])
        self.assertEqual(c["log"], log.name)

    def test_no_change_makes_no_capture(self):
        log, _ = run_drive(self.v, lambda t: {})
        self.assertEqual(caps(log), [])

    def test_code_already_there_at_start_never_triggers(self):
        log, _ = run_drive(self.v, lambda t: {"mil": True, "count": 1, "stored": ["P0420"], "pending": ["P0420"]})
        self.assertEqual(caps(log), [])

    def test_known_code_reappearing_after_a_partial_reply_is_not_new(self):
        def sc(t):
            s = {"mil": True, "count": 1, "stored": ["P0420"], "pending": []}
            if 100 <= t < 110:   # count flickers and the reply comes back cut short: not "went away"
                s.update(count=2, partial={"03"})
            if t >= 110:
                s.update(count=1)
            return s
        log, _ = run_drive(self.v, sc)
        cs = caps(log)  # the count rise itself is evidence (one capture), but P0420 is never "new"
        self.assertEqual(len(cs), 1)
        self.assertEqual(cs[0]["new_codes"], [])
        self.assertIn("count rose 1 → 2", cs[0]["reason"])

    def test_unreadable_reply_is_not_a_new_code_but_a_readable_retry_is(self):
        def sc(t):
            s = {"mil": True, "count": 1, "stored": ["P0420"], "pending": []}
            if t >= 120:
                s.update(count=2, stored=["P0420", "P0171"])
            if 120 <= t < 124:
                s["garble"] = {"03", "07"}
            return s
        log, _ = run_drive(self.v, sc)
        cs = caps(log)
        self.assertEqual(len(cs), 1)
        self.assertEqual(cs[0]["new_codes"], ["P0171"])
        self.assertEqual(cs[0]["codes_before"]["stored"], ["P0420"])

    def test_unreadable_baseline_never_makes_a_start_code_new(self):
        def sc(t):
            s = {"mil": False, "count": 0, "stored": [], "pending": ["P0456"]}  # pending all along
            if t < 2:
                s["garble"] = {"07"}  # the start-of-drive read is unreadable; a retry reads it
            if t >= 120:
                s.update(mil=True, count=1, stored=["P0301"], pending=["P0456", "P0301"])
            return s
        log, _ = run_drive(self.v, sc)
        cs = caps(log)
        self.assertEqual(len(cs), 1)
        self.assertEqual(cs[0]["new_codes"], ["P0301"])

    def test_baseline_never_readable_reports_no_new_codes_only_the_light(self):
        def sc(t):
            s = {"mil": False, "count": 0, "stored": [], "pending": ["P0456"], "garble": {"07"}}
            if t >= 120:
                s.update(mil=True, count=1, stored=["P0301"], garble=set())
            return s
        log, _ = run_drive(self.v, sc)
        cs = caps(log)
        self.assertEqual(len(cs), 1)
        self.assertEqual(cs[0]["new_codes"], ["P0301"])  # stored is judged on its own (readable) baseline
        self.assertNotIn("P0456", cs[0]["new_codes"])     # pending never readable: P0456 is never "new"
        self.assertIn("check engine light", cs[0]["reason"])
        self.assertIsNone(cs[0]["codes_before"]["pending"])

    def test_mil_on_alone_triggers(self):
        def sc(t):
            if t >= 120:
                return {"mil": True, "count": 1, "stored": ["P0301"], "garble": {"03", "07"}}
            return {}
        log, _ = run_drive(self.v, sc)
        cs = caps(log)
        self.assertEqual(len(cs), 1)
        self.assertIn("check engine light", cs[0]["reason"])
        self.assertIsNone(cs[0]["codes_after"]["stored"])  # unreadable, never "none"

    def test_codes_read_late_join_the_light_capture_not_a_second_one(self):
        def sc(t):
            if t >= 120:
                return {"mil": True, "count": 1, "stored": ["P0301"], "pending": ["P0301"],
                        "garble": {"03", "07"} if t < 124 else set()}
            return {}
        log, _ = run_drive(self.v, sc)
        cs = caps(log)
        self.assertEqual(len(cs), 1)
        self.assertEqual(cs[0]["new_codes"], ["P0301"])
        self.assertIn("check engine light", cs[0]["reason"])
        self.assertIn("P0301", cs[0]["reason"])
        self.assertEqual(cs[0]["codes_after"]["stored"], ["P0301"])
        self.assertEqual(cs[0]["status"], "complete")

    def test_stop_before_the_after_window_says_cut_short(self):
        log, _ = run_drive(self.v, misfire_at(120), secs=150)
        cs = caps(log)
        self.assertEqual(len(cs), 1)
        c = cs[0]
        self.assertEqual(c["status"], "cut_short")
        self.assertLess(c["after_logged_s"], 60)
        self.assertGreater(c["after_logged_s"], 20)
        self.assertIn("cut short", c["note"])

    def test_only_modes_01_03_07_reach_the_car(self):
        _, car = run_drive(self.v, misfire_at(120))
        obd = {c[:2] for c in car.sent if not c.startswith("AT")}
        self.assertLessEqual(obd, {"01", "03", "07"})
        self.assertIn("03", obd)
        self.assertIn("07", obd)

    def test_codes_are_read_at_start_on_change_and_every_30_s(self):
        _, car = run_drive(self.v, misfire_at(120))
        n03 = sum(1 for c in car.sent if c == "03")   # baseline + the change + the 30 s polls
        self.assertIn(n03, range(300 // int(capture.PENDING_EVERY_S), 300 // int(capture.PENDING_EVERY_S) + 3))
        self.assertEqual(n03, sum(1 for c in car.sent if c == "07"))

    def test_pending_only_code_mid_drive_gives_one_capture(self):
        def sc(t):  # PID 01 never changes: no light, count 0
            return {"pending": ["P0171"]} if t >= 120 else {}
        log, _ = run_drive(self.v, sc)
        cs = caps(log)
        self.assertEqual(len(cs), 1, [c["reason"] for c in cs])
        self.assertEqual(cs[0]["new_codes"], ["P0171"])
        self.assertIn("new pending code P0171", cs[0]["reason"])
        self.assertGreater(cs[0]["t_s"], 120)
        self.assertLess(cs[0]["t_s"], 120 + capture.PENDING_EVERY_S + 3)
        self.assertEqual(cs[0]["status"], "complete")

    def test_pending_then_stored_is_one_event(self):
        def sc(t):
            if t >= 200:
                return {"mil": True, "count": 1, "stored": ["P0171"], "pending": ["P0171"]}
            return {"pending": ["P0171"]} if t >= 100 else {}
        log, _ = run_drive(self.v, sc, secs=400)
        cs = caps(log)
        self.assertEqual(len(cs), 1, [c["reason"] for c in cs])
        self.assertEqual(cs[0]["new_codes"], ["P0171"])
        ups = cs[0].get("followups") or []
        self.assertEqual(len(ups), 1)
        self.assertIn("check engine light came on", ups[0]["reason"])
        self.assertEqual(ups[0]["codes_after"]["stored"], ["P0171"])

    def test_partial_pending_reply_is_never_new_or_gone(self):
        def sc(t):
            s = {"pending": ["P0456"]}  # pending all along
            if 60 <= t < 100:
                s["garble"] = {"07"}
            return s
        log, _ = run_drive(self.v, sc)
        self.assertEqual(caps(log), [])

    def test_mode_07_cadence(self):
        _, car = run_drive(self.v, lambda t: {}, secs=300)
        at = [w for c, w in zip(car.sent, car.when) if c == "07"]
        gaps = [b - a for a, b in zip(at, at[1:])]
        self.assertTrue(all(g >= capture.PENDING_EVERY_S for g in gaps), gaps)
        self.assertTrue(all(g < capture.PENDING_EVERY_S + 3 for g in gaps), gaps)
        self.assertIn(len(at) - 1, (300 // capture.PENDING_EVERY_S - 1, 300 // capture.PENDING_EVERY_S))  # + baseline
        at03 = [w for c, w in zip(car.sent, car.when) if c == "03"]
        self.assertEqual(len(at03), len(at))   # 03 with every 07 (codes PID 01 doesn't count show there)
        for i, c in enumerate(car.sent):        # 07 then 03, right after a row's Mode 01 requests
            if c == "07":
                self.assertTrue(car.sent[i - 1].startswith("01"), car.sent[i - 1])
                self.assertEqual(car.sent[i + 1], "03")

    def test_non_drive_logs_take_no_captures_and_read_no_codes(self):
        log, car = run_drive(self.v, misfire_at(120), name="warm_idle")
        self.assertEqual(caps(log), [])
        self.assertNotIn("03", car.sent)
        self.assertNotIn("dtc_mil", log.read_text(encoding="utf-8").splitlines()[0])


# ------------------------------------------------------------------------------------------ trigger list
class TriggerList(unittest.TestCase):
    def test_shipped_list_has_one_live_rule_the_code_rule(self):
        ts = capture.load_triggers()
        live = [t for t in ts if t["enabled"]]
        self.assertEqual([t["name"] for t in live], ["new_engine_code"])
        self.assertEqual(live[0]["before_s"], 60)
        self.assertEqual(live[0]["after_s"], 60)
        self.assertEqual(live[0]["say"], "New engine code. Saved.")
        off = [t for t in ts if not t["enabled"]]
        self.assertGreaterEqual(len(off), 1)
        self.assertIn("all", off[0]["condition"])

    def test_bad_entries_are_refused(self):
        bad = [{"name": "x", "enabled": True, "condition": {"column": "rpm", "op": "~", "value": 1},
                "before_s": 1, "after_s": 1},
               {"name": "x", "enabled": True, "condition": {"codes": "new_or_mil_on"}, "before_s": -1, "after_s": 1},
               {"name": "Bad Name", "enabled": True, "condition": {"codes": "new_or_mil_on"}, "before_s": 1, "after_s": 1}]
        for b in bad:
            with self.assertRaises(ValueError):
                capture.validate([b])

    def test_a_column_rule_is_a_new_entry_not_new_code(self):
        rule = {"name": "volts_dip", "enabled": True, "before_s": 5, "after_s": 5, "say": "Low volts. Saved.",
                "condition": {"all": [{"column": "volts", "op": "<", "value": 12.8},
                                      {"column": "rpm", "op": ">", "value": 500}], "for_s": 2}}
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "x_drive.csv"
            rows = [{"t_s": i * 0.5, "wall": "12:00:00", "rpm": 800, "volts": 12.5 if 20 <= i < 30 else 14.0}
                    for i in range(60)]
            log.write_text("t_s,wall,rpm,volts\n", encoding="utf-8")
            rec = capture.Recorder(log, triggers=capture.validate([rule]))
            with open(log, "a", encoding="utf-8") as f:
                for r in rows:
                    f.write(f"{r['t_s']},{r['wall']},{r['rpm']},{r['volts']}\n")
                    f.flush()
                    rec.row(r)
            rec.close()
            cs = caps(log)
        self.assertEqual(len(cs), 1)
        self.assertEqual(cs[0]["trigger"], "volts_dip")
        self.assertAlmostEqual(cs[0]["t_s"], 12.0)  # held 2 s from 10.0
        self.assertEqual(cs[0]["status"], "complete")

    def test_readme_documents_the_trigger_list(self):
        text = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("triggers.json", text)
        for t in capture.load_triggers():
            self.assertIn(t["name"], text)


# ------------------------------------------------------------------------------------------ around the logger
def write_capture(vdir, status="collecting", name="2026-12-02_test_drive_1200"):
    log = Path(vdir) / "logs" / f"{name}.csv"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("t_s,wall,rpm\n" + "".join(f"{i},12:00:{i % 60:02d},800\n" for i in range(0, 100)),
                   encoding="utf-8")
    rec = capture.Recorder(log, triggers=capture.load_triggers())
    ev = {"reasons": ["new pending code P0301"], "new_codes": ["P0301"],
          "before": {"mil": False, "count": 0, "stored": [], "pending": []},
          "after": {"mil": False, "count": 0, "stored": [], "pending": ["P0301"]}}
    rec.code_event(ev, {"t_s": 90.0, "wall": "12:01:30"})
    return log, capture.captures_for(log)[0]


class AroundTheLogger(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.v = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_drive_watch_alerts_once_with_the_spoken_line(self):
        log = self.v / "logs" / "d_test_drive.csv"
        log.parent.mkdir()
        log.write_text("t_s,wall,rpm\n", encoding="utf-8")
        seen = capture.CaptureWatch(log)
        self.assertEqual(seen.new(), [])
        _, p = write_capture(self.v, name="d_test_drive")
        w = drive_watch.Watch(dict(drive_watch.DEFAULTS), speak=True)
        out = io.StringIO()
        with mock.patch("drive_watch.pu.voice_enabled", return_value=True), mock.patch("drive_watch.pu.speak") as sp, \
                contextlib.redirect_stdout(out):
            for c in seen.new():
                w.capture(c)
            for c in seen.new():  # second poll: nothing again
                w.capture(c)
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines), 2)   # the alert, then the spoken words as a CUE line (#103)
        self.assertTrue(lines[0].startswith("ALERT "))
        self.assertRegex(lines[1], r"^CUE \d\d:\d\d:\d\d New engine code\. Saved\.$")
        self.assertIn("P0301", lines[0])
        self.assertIn(p.name, lines[0])
        sp.assert_called_once_with("New engine code. Saved.")

    def test_drive_watch_does_not_speak_without_speak(self):
        log, _ = write_capture(self.v)
        w = drive_watch.Watch(dict(drive_watch.DEFAULTS), speak=False)
        with mock.patch("drive_watch.pu.speak") as sp, contextlib.redirect_stdout(io.StringIO()):
            for c in capture.CaptureWatch(log, from_end=False).new():
                w.capture(c)
        sp.assert_not_called()

    def test_drive_stop_lists_captures_and_finishes_open_ones(self):
        log, p = write_capture(self.v)
        state = {"started": "2026-12-02 12:00:00", "log": str(log.relative_to(self.v))}
        (self.v / "logs" / ".drive.json").write_text(json.dumps(state), encoding="utf-8")
        cwd, out = os.getcwd(), io.StringIO()
        os.chdir(self.v)
        try:
            with mock.patch("drive.pu.speak"), contextlib.redirect_stdout(out):
                drive.stop(types.SimpleNamespace(no_notes=True, apply=False, model=None))
        finally:
            os.chdir(cwd)
        text = out.getvalue()
        self.assertIn("Captures: 1", text)
        self.assertIn(p.name, text)
        self.assertIn("P0301", text)
        c = json.loads(p.read_text(encoding="utf-8"))
        self.assertEqual(c["status"], "cut_short")
        self.assertIn("cut short", text)

    def test_drive_stop_says_when_the_code_watch_stopped(self):
        log, _ = write_capture(self.v)
        capture.write_codes_off(log, "12:03:10", "couldn't read the codes after the adapter came back")
        state = {"started": "2026-12-02 12:00:00", "log": str(log.relative_to(self.v))}
        (self.v / "logs" / ".drive.json").write_text(json.dumps(state), encoding="utf-8")
        cwd, out = os.getcwd(), io.StringIO()
        os.chdir(self.v)
        try:
            with mock.patch("drive.pu.speak"), contextlib.redirect_stdout(out):
                drive.stop(types.SimpleNamespace(no_notes=True, apply=False, model=None))
        finally:
            os.chdir(cwd)
        self.assertIn("Captures stopped: code watch off from 12:03:10: couldn't read the codes after the adapter "
                      "came back. Codes that set after that weren't captured", out.getvalue())

    def test_cloud_plan_uploads_captures(self):
        _, p = write_capture(self.v)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cloud.plan(self.v, 100)
        rels = [json.loads(x).get("rel") for x in out.getvalue().splitlines()]
        self.assertIn(p.relative_to(self.v).as_posix(), rels)
        self.assertFalse(any(r and "/." in "/" + r for r in rels))  # no temp files

    def test_file_helpers_never_match_captures(self):
        log, p = write_capture(self.v)
        hits = diag.matches(self.v, "logs/*test_drive*")
        self.assertIn(log, hits)
        self.assertNotIn(p, hits)


# ------------------------------------------------------------------------------------------ review round 1
class Ecus:
    """A fake adapter answering Modes 03/07 with fixed reply lines (for read_codes)."""

    def __init__(self, replies):
        self.replies = replies

    def cmd(self, c, wait=5.0):
        return list(self.replies[c])


def reads(pending, stored, stored_n=None):
    d = {"pending": pending, "stored": stored}
    if stored_n is not None:
        d["stored_n"] = stored_n
    return lambda *_: dict(d)


class NoDataIsNotAList(unittest.TestCase):  # finding 1
    def test_no_data_on_can_is_unreadable_and_on_other_buses_is_marked(self):
        self.assertIsNone(capture._codes(["NO DATA"]))
        self.assertIs(capture._codes(["NO DATA"], can=False), capture.NODATA)
        self.assertEqual(capture._codes(["7E8 02 47 00"]), [])
        self.assertIsNone(capture._codes(["CAN ERROR"]))

    def test_transient_no_data_at_start_never_makes_a_start_code_new(self):
        w = capture.CodeWatch()
        self.assertEqual(w.pid01(False, 0, 0, reads(capture._codes(["NO DATA"]), [])), [])
        self.assertEqual(w.poll(31, reads(["P0301"], [])), [])  # first clean read is the pending baseline

    def test_non_can_baseline_needs_two_matching_no_data_reads(self):
        w = capture.CodeWatch()
        w.pid01(False, 0, 0, reads(capture.NODATA, []))
        self.assertEqual(w.poll(31, reads(["P0301"], [])), [])   # one NO DATA isn't a baseline: P0301 is old
        w = capture.CodeWatch()
        w.pid01(False, 0, 0, reads(capture.NODATA, []))
        w.poll(31, reads(capture.NODATA, []))                 # twice: the baseline is "none"
        [ev] = w.poll(62, reads(["P0301"], []))
        self.assertEqual(ev["new_codes"], ["P0301"])

    def test_no_data_never_replaces_a_known_list(self):
        w = capture.CodeWatch()
        w.pid01(False, 0, 0, reads(["P0456"], []))
        self.assertEqual(w.poll(31, reads(capture.NODATA, [])), [])
        self.assertEqual(w.known["pending"], ["P0456"])        # not "gone"
        self.assertEqual(w.poll(62, reads(["P0456"], [])), [])   # and not new when it's read again


class PerKindReadiness(unittest.TestCase):  # finding 2
    def test_pending_checks_run_while_stored_stays_unreadable(self):
        w = capture.CodeWatch()
        w.pid01(True, 1, 0, reads([], None))
        for t in range(2, 40, 2):
            w.pid01(True, 1, t, reads([], None))
        [ev] = w.poll(70, reads(["P0171"], None))
        self.assertEqual(ev["new_codes"], ["P0171"])

    def test_unreadable_kind_is_retried_on_the_slow_poll(self):
        w = capture.CodeWatch()
        w.pid01(True, 1, 0, reads([], None))
        for t in range(2, 40, 2):
            w.pid01(True, 1, t, reads([], None))
        asked = []
        w.poll(70, lambda kinds: asked.append(tuple(kinds)) or {"pending": [], "stored": ["P0420"]})
        self.assertIn("stored", asked[0])
        self.assertEqual(w.base["stored"], {"P0420"})

    def test_count_rise_without_a_stored_baseline_is_a_trigger(self):
        w = capture.CodeWatch()
        w.pid01(True, 1, 0, reads([], None))
        for t in range(2, 40, 2):
            w.pid01(True, 1, t, reads([], None))
        [ev] = w.pid01(True, 2, 80, reads([], ["P0300", "P0420"]))
        self.assertTrue(any("count rose 1 → 2" in r for r in ev["reasons"]), ev)
        self.assertIn("can't tell which stored code is new", ev["note"])

    def test_same_code_from_two_ecus_matches_the_count(self):
        e = Ecus({"03": ["7E8 04 43 01 01 33", "7E9 04 43 01 01 33"], "07": ["7E8 02 47 00", "7E9 02 47 00"]})
        r = capture.read_codes(e)
        self.assertEqual((r["stored"], r["stored_n"]), (["7E8:P0133", "7E9:P0133"], 2))   # one per ECU
        w = capture.CodeWatch()
        w.pid01(True, 2, 0, lambda *_: capture.read_codes(e))
        self.assertEqual(w.base["stored"], {"7E8:P0133", "7E9:P0133"})
        e.replies["07"] = ["7E8 04 47 01 01 71", "7E9 02 47 00"]
        [ev] = w.poll(70, lambda *_: capture.read_codes(e))
        self.assertEqual((ev["new_codes"], ev["new_codes_ecu"]), (["P0171"], ["7E8:P0171"]))

    def test_unreadable_start_is_said_once(self):
        log, car = run_drive(tempfile.mkdtemp(), lambda t: {"garble": {"03"}}, secs=120)
        self.assertEqual(car.out.count("captures limited: start codes unreadable"), 1)


class CountRiseIsEvidence(unittest.TestCase):  # finding 3
    def test_count_rise_with_light_on_and_codes_unreadable_saves_then_amends(self):
        def sc(t):
            s = {"mil": True, "count": 1, "stored": ["P0420"]}
            if t >= 120:
                s.update(count=2, stored=["P0171", "P0420"])
            if 120 <= t < 200:
                s["garble"] = {"03", "07"}
            return s
        with tempfile.TemporaryDirectory() as d:
            log, _ = run_drive(d, sc, secs=400)
            cs = caps(log)
        self.assertEqual(len(cs), 1, [c["reason"] for c in cs])
        c = cs[0]
        self.assertLess(c["t_s"], 125)
        self.assertIn("count rose 1 → 2", c["reason"])
        self.assertEqual(c["codes_after"]["stored"], ["P0171", "P0420"])  # amended by the clean re-read
        self.assertEqual(c["new_codes"], ["P0171"])


class PendingToStoredMerge(unittest.TestCase):  # finding 4
    def test_old_stored_code_in_baseline_still_merges(self):
        def sc(t):
            s = {"count": 1, "stored": ["P0456"]}
            if t >= 100:
                s["pending"] = ["P0301"]
            if t >= 200:
                s.update(mil=True, count=2, stored=["P0301", "P0456"])
            return s
        with tempfile.TemporaryDirectory() as d:
            log, _ = run_drive(d, sc, secs=400)
            cs = caps(log)
        self.assertEqual(len(cs), 1, [c["reason"] for c in cs])
        self.assertEqual(len(cs[0]["followups"]), 1)

    def test_unreadable_read_at_the_light_still_merges(self):
        def sc(t):
            s = {"pending": ["P0301"]} if t >= 100 else {}
            if t >= 200:
                s.update(mil=True, count=1, stored=["P0301"])
            if 200 <= t < 203:
                s["garble"] = {"03"}
            return s
        with tempfile.TemporaryDirectory() as d:
            log, _ = run_drive(d, sc, secs=400)
            cs = caps(log)
        self.assertEqual(len(cs), 1, [c["reason"] for c in cs])
        ups = cs[0]["followups"]
        self.assertEqual(len(ups), 1)
        self.assertEqual(ups[0]["codes_after"]["stored"], ["P0301"])  # filled in by the retry


class ShortBeforeWindow(unittest.TestCase):  # finding 5
    def test_trigger_early_in_the_log_says_the_before_window_is_short(self):
        with tempfile.TemporaryDirectory() as d:
            log, _ = run_drive(d, misfire_at(20), secs=200)
            c = caps(log)[0]
        self.assertLess(c["before_logged_s"], 25)
        self.assertGreater(c["before_logged_s"], 15)
        self.assertIn("before-window", c["note"])
        self.assertEqual(c["status"], "complete")

    def test_full_before_window_has_no_note(self):
        with tempfile.TemporaryDirectory() as d:
            log, _ = run_drive(d, misfire_at(120))
            c = caps(log)[0]
        self.assertGreater(c["before_logged_s"], 59)
        self.assertEqual(c["note"], "")


class MidnightOrder(unittest.TestCase):  # finding 6
    def test_captures_are_in_start_order_across_midnight(self):
        import csv as _csv
        import datetime as _dt
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "2026-12-02_test_drive_2359.csv"
            trig = capture.validate([{"name": "new_engine_code", "enabled": True, "before_s": 60, "after_s": 60,
                                      "condition": {"codes": "new_or_mil_on"}, "say": "x"}])
            r = capture.Recorder(log, trig)
            base = _dt.datetime(2026, 12, 2, 23, 59, 30)
            ev = {"action": "new", "reasons": ["new pending code P0171"], "new_codes": ["P0171"], "before": {},
                  "after": {}}
            fol = {"reasons": ["check engine light came on"], "new_codes": [], "before": {}, "after": {},
                   "action": "followup", "item": 2}
            with open(log, "w", newline="") as f:
                w = _csv.DictWriter(f, ["t_s", "wall", "rpm"])
                w.writeheader()
                for i in range(400):
                    t = i * 0.5
                    row = {"t_s": t, "wall": (base + _dt.timedelta(seconds=t)).strftime("%H:%M:%S"), "rpm": 800}
                    w.writerow(row)
                    f.flush()
                    if i in (4, 100):
                        r.code_event({**ev, "item": 1 if i == 4 else 2}, row)
                    if i == 150:
                        r.code_event(fol, row)
                    r.row(row)
            r.close()
            recs = [json.loads(p.read_text(encoding="utf-8")) for p in capture.captures_for(log)]
        self.assertEqual([c["t_s"] for c in recs], [2.0, 50.0])
        self.assertEqual(len(recs[1].get("followups") or []), 1)   # the newest capture, after midnight
        self.assertFalse(recs[0].get("followups"))


class CaptureNeverStopsTheLog(unittest.TestCase):  # finding 7
    def test_broken_trigger_list_logs_on_without_captures(self):
        with tempfile.TemporaryDirectory() as d:
            bad = Path(d) / "triggers.json"
            bad.write_text('{"triggers": [{"name": "Bad Name"}]}', encoding="utf-8")
            with mock.patch("capture.TRIGGERS_FILE", bad):
                log, car = run_drive(d, misfire_at(120), secs=200)
            rows = log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(caps(log), [])
        self.assertGreater(float(rows[-1].split(",")[0]), 195)
        self.assertEqual(car.out.count("captures off"), 1)

    def test_write_error_mid_drive_logs_on(self):
        real, calls = capture._write, []

        def flaky(path, rec):
            calls.append(path)
            if len(calls) >= 2:
                raise OSError(28, "No space left on device")
            return real(path, rec)
        with tempfile.TemporaryDirectory() as d:
            with mock.patch("capture._write", flaky):
                log, car = run_drive(d, misfire_at(120), secs=300)
            rows = log.read_text(encoding="utf-8").splitlines()
        self.assertGreater(float(rows[-1].split(",")[0]), 295)
        self.assertEqual(car.out.count("captures off"), 1)


# ------------------------------------------------------------------------------------------ review round 2
def R(d):
    """A reader for CodeWatch from one dict of lists (plus "stored_n": codes over all ECUs, when given)."""
    return lambda kinds: {k: d.get(k) for k in kinds} | \
        ({"stored_n": d["stored_n"]} if "stored_n" in d and "stored" in kinds else {})


def watch_drive(d, codes_at, secs=700, watch=None, reader=R):
    """CodeWatch + Recorder driven like obd_log's loop (PID 01 + poll on every 4th row, rows every 0.5 s).
    codes_at(t) -> (mil, count, {"pending": ..., "stored": ...}). Returns capture records, start order."""
    log = Path(d) / "2026-12-02_test_drive.csv"
    w, rec = watch or capture.CodeWatch(), capture.Recorder(log)
    with open(log, "w", encoding="utf-8") as f:
        f.write("t_s,wall,rpm\n")
        for i in range(int(secs * 2)):
            t = i * 0.5
            evs = []
            if i % 4 == 0:
                mil, count, c = codes_at(t)
                evs = w.pid01(mil, count, t, reader(c)) + w.poll(t, reader(c))
            wall = f"{12 + int(t) // 3600:02d}:{int(t) // 60 % 60:02d}:{int(t) % 60:02d}"
            f.write(f"{t},{wall},800\n")
            f.flush()
            row = {"t_s": t, "wall": wall}
            for ev in evs:
                rec.code_event(ev, row)
            rec.row(row)
        for ev in w.finish(t):
            rec.code_event(ev, row)
    rec.close()
    return [json.loads(p.read_text(encoding="utf-8")) for p in capture.captures_for(log)]


class AmendOnlyInsideTheWindow(unittest.TestCase):  # round 2, finding 1 (p4)
    def test_later_new_code_after_an_unreadable_capture_gets_its_own_file(self):
        def at(t):
            pend = ["P0171", "P0300"] if t >= 610 else ["P0171"] if t >= 70 else []
            return True, 1, {"pending": pend, "stored": None}
        with tempfile.TemporaryDirectory() as d:
            cs = watch_drive(d, at)
        self.assertEqual([c["new_codes"] for c in cs], [["P0171"], ["P0300"]])
        self.assertGreater(cs[1]["t_s"], 609)
        self.assertNotIn("P0300", cs[0]["reason"])
        self.assertTrue(all(c["status"] == "complete" for c in cs))

    def test_codewatch_expires_the_wait_when_the_window_closes(self):
        w = capture.CodeWatch()
        w.pid01(True, 1, 0, R({"pending": [], "stored": None}))
        for t in range(5, 40, 5):
            w.pid01(True, 1, t, R({"pending": [], "stored": None}))
        self.assertEqual([e["action"] for e in w.poll(70, R({"pending": ["P0171"], "stored": None}))], ["new"])
        self.assertEqual([e["action"] for e in w.poll(610, R({"pending": ["P0171", "P0300"], "stored": None}))],
                         ["new"])


class NoGuessedFollowup(unittest.TestCase):  # round 2, finding 2 (p2 case 4c)
    def test_light_with_unreadable_codes_then_a_different_code_is_one_new_capture(self):
        w = capture.CodeWatch()
        w.pid01(False, 0, 0, R({"pending": [], "stored": []}))
        self.assertEqual([e["action"] for e in w.poll(31, R({"pending": ["P0301"], "stored": []}))], ["new"])
        [hold] = w.pid01(True, 1, 50, R({"pending": None, "stored": None}))
        self.assertEqual(hold["action"], "hold")   # P0301 (pending) could explain the light: no file yet
        [ev] = w.pid01(True, 1, 55, R({"pending": ["P0301"], "stored": ["P0171"]}))
        self.assertEqual(ev["action"], "new")
        self.assertEqual(ev["item"], hold["item"])   # the held moment becomes the capture
        self.assertEqual(ev["new_codes"], ["P0171"])
        self.assertIn("check engine light came on", ev["reasons"])

    def test_in_a_drive_nothing_is_attached_to_the_old_capture(self):
        def at(t):
            if t >= 50:
                return True, 1, {"pending": ["P0301"], "stored": None if t < 55 else ["P0171"]}
            return False, 0, {"pending": ["P0301"] if t >= 20 else [], "stored": []}
        with tempfile.TemporaryDirectory() as d:
            cs = watch_drive(d, at, secs=200)
        self.assertEqual(len(cs), 2, [c["reason"] for c in cs])
        self.assertFalse(cs[0].get("followups"))
        self.assertEqual(cs[1]["new_codes"], ["P0171"])
        self.assertIn("check engine light came on", cs[1]["reason"])
        self.assertLess(abs(cs[1]["t_s"] - 50), 2.5)   # anchored at the light, not at the re-read

    def test_readable_reread_of_the_same_code_is_the_followup(self):
        w = capture.CodeWatch()
        w.pid01(False, 1, 0, R({"pending": [], "stored": ["P0456"]}))
        w.poll(31, R({"pending": ["P0301"], "stored": ["P0456"]}))
        first = w.owner["P0301"]
        [hold] = w.pid01(True, 2, 50, R({"pending": None, "stored": None}))
        self.assertEqual(hold["action"], "hold")
        evs = w.pid01(True, 2, 55, R({"pending": ["P0301"], "stored": ["P0301", "P0456"]}))
        self.assertEqual([e["action"] for e in evs], ["followup", "drop"])
        self.assertEqual(evs[0]["item"], first)          # on P0301's own capture
        self.assertEqual(evs[0]["anchor"], hold["item"])  # at the held moment

    def test_never_readable_is_its_own_unresolved_capture(self):
        w = capture.CodeWatch()
        w.pid01(False, 0, 0, R({"pending": [], "stored": []}))
        w.poll(31, R({"pending": ["P0301"], "stored": []}))
        evs = w.pid01(True, 1, 50, R({"pending": None, "stored": None}))
        for t in range(52, 50 + int(capture.REREAD_S) + 4, 2):
            evs += w.pid01(True, 1, t, R({"pending": None, "stored": None}))
        self.assertEqual([e["action"] for e in evs], ["hold", "new"])
        self.assertEqual(evs[1]["item"], evs[0]["item"])
        self.assertIn("can't tell whether this is a new code or P0301", evs[1]["note"])
        self.assertIsNone(evs[1]["after"]["stored"])


class OneCodeOneCapture(unittest.TestCase):  # round 2, finding 3 (p3 C1/C2)
    def test_count_rise_then_light_with_the_code_fills_the_first_capture(self):
        w = capture.CodeWatch()
        w.pid01(False, 0, 0, R({"pending": [], "stored": []}))
        [first] = w.pid01(False, 1, 10, R({"pending": None, "stored": None}))
        self.assertEqual(first["action"], "new")
        [ev] = w.pid01(True, 1, 15, R({"pending": [], "stored": ["P0300"]}))
        self.assertEqual((ev["action"], ev["item"]), ("update", first["item"]))
        self.assertEqual(ev["new_codes"], ["P0300"])
        self.assertIn("check engine light came on", ev["reasons"])
        self.assertIn("can't tell", ev["note"])   # a note is never cleared by a later step
        self.assertIn("best guess", ev["note"])   # the count rise and the light both settled by one read

    def test_in_a_drive_it_is_one_file(self):
        def at(t):
            if t >= 15:
                return True, 1, {"pending": [], "stored": ["P0300"]}
            if t >= 10:
                return False, 1, {"pending": None, "stored": None}
            return False, 0, {"pending": [], "stored": []}
        with tempfile.TemporaryDirectory() as d:
            cs = watch_drive(d, at, secs=200)
        self.assertEqual(len(cs), 1, [c["reason"] for c in cs])
        c = cs[0]
        self.assertEqual(c["new_codes"], ["P0300"])
        self.assertIn("check engine light came on", c["reason"])
        self.assertIn("count rose 0 → 1", c["reason"])
        self.assertEqual(c["codes_after"]["stored"], ["P0300"])



# ------------------------------------------------------------------------------------------ review round 3
def drive_caps(codes_at, secs=700, watch=None, reader=R):
    with tempfile.TemporaryDirectory() as d:
        return watch_drive(d, codes_at, secs, watch, reader)


def ups(c):
    return c.get("followups") or []


class FollowupGoesToTheCodesOwnFile(unittest.TestCase):  # round 3, finding 1 (p1 A, p5)
    def test_followup_lands_on_the_first_code_not_the_newest_capture(self):
        def a(t):
            p = ["P0301", "P0420"] if t >= 110 else ["P0301"] if t >= 50 else []
            st, mil, n = (["P0301"], True, 1) if t >= 300 else ([], False, 0)
            return mil, n, {"pending": p, "stored": st}
        cs = drive_caps(a)
        self.assertEqual([c["new_codes"] for c in cs], [["P0301"], ["P0420"]])
        self.assertEqual(len(ups(cs[0])), 1)
        self.assertEqual(ups(cs[0])[0]["codes"], ["P0301"])
        self.assertFalse(ups(cs[1]))

    def test_in_a_logged_drive(self):  # p5
        def s(t):
            r = {}
            if t >= 50:
                r = {"pending": ["P0301"]}
            if t >= 110:
                r = {"pending": ["P0301", "P0420"]}
            if t >= 300:
                r = {"pending": ["P0301", "P0420"], "stored": ["P0301"], "mil": True, "count": 1}
            return r
        with tempfile.TemporaryDirectory() as d:
            log, _ = run_drive(d, s, secs=450)
            cs = caps(log)
        self.assertEqual([c["new_codes"] for c in cs], [["P0301"], ["P0420"]])
        self.assertEqual([len(ups(c)) for c in cs], [1, 0])
        self.assertIn("check engine light came on", ups(cs[0])[0]["reason"])


class UnresolvedItems(unittest.TestCase):  # round 3, findings 2 and 3 (p1 B/C, p2, p3 E)
    @staticmethod
    def b(t):
        p, st, n = [], [], 0
        if t >= 100:
            n, st = 1, None
        if t >= 300:
            p = ["P0420"]
        if t >= 400:
            st = ["P0171"]
        return False, n, {"pending": p, "stored": st}

    @staticmethod
    def c(t):
        p, st, n, mil = [], [], 0, False
        if t >= 100:
            n, st = 1, None
        if t >= 200:
            n, st = 0, None
        if t >= 500:
            n, st, mil = 1, ["P0300"], True
        return mil, n, {"pending": p, "stored": st}

    def test_b_stored_code_goes_to_the_count_rise_and_the_pending_code_gets_its_own(self):
        cs = drive_caps(self.b)
        self.assertEqual([c["new_codes"] for c in cs], [["P0171"], ["P0420"]])
        self.assertEqual(cs[0]["t_s"], 100.0)
        self.assertIn("count rose 0 → 1", cs[0]["reason"])
        self.assertIn("can't tell", cs[0]["codes_note"])   # never cleared
        self.assertEqual(cs[0]["codes_after"]["stored"], ["P0171"])
        self.assertIn("best guess", cs[0]["codes_note"])   # P0171 and P0420 were first read together
        self.assertIn("best guess", cs[1]["codes_note"])

    def test_b_codewatch_events_name_their_items(self):  # p2 B
        w, evs = capture.CodeWatch(), []
        for i in range(0, 1400, 4):
            t = i * 0.5
            mil, n, c = self.b(t)
            evs += [(t, e) for e in w.pid01(mil, n, t, R(c)) + w.poll(t, R(c))]
        news = [(t, e) for t, e in evs if e["action"] == "new"]
        self.assertEqual([e["new_codes"] for _, e in news], [[], ["P0420"]])
        upd = [e for _, e in evs if e["action"] == "update" and e.get("new_codes")]
        self.assertEqual([(e["item"], e["new_codes"]) for e in upd], [(news[0][1]["item"], ["P0171"])])

    def test_c_count_drop_closes_the_claim(self):
        cs = drive_caps(self.c)
        self.assertEqual([c["new_codes"] for c in cs], [[], ["P0300"]])
        self.assertIn("dropped back", cs[0]["codes_note"])   # honest: never read
        self.assertGreaterEqual(cs[1]["t_s"], 500)
        self.assertIn("check engine light came on", cs[1]["reason"])

    def test_c_codewatch(self):  # p2 C
        w, news = capture.CodeWatch(), []
        for i in range(0, 1400, 4):
            t = i * 0.5
            mil, n, c = self.c(t)
            news += [e for e in w.pid01(mil, n, t, R(c)) + w.poll(t, R(c)) if e["action"] == "new"]
        self.assertEqual(len(news), 2)
        self.assertNotEqual(news[0]["item"], news[1]["item"])
        self.assertEqual(news[1]["new_codes"], ["P0300"])

    def test_claim_expires_after_claim_s(self):
        def at(t):
            n, st = 0, []
            if t >= 100:
                n, st = 1, None
            if t >= 100 + capture.CLAIM_S + 20:
                st = ["P0171"]
            return False, n, {"pending": [], "stored": st}
        cs = drive_caps(at, secs=900)
        self.assertEqual(len(cs), 2, [c["reason"] for c in cs])
        self.assertEqual(cs[0]["new_codes"], [])
        self.assertIn("codes_note", cs[0])              # keeps its honest note
        self.assertEqual(cs[1]["new_codes"], ["P0171"])

    def test_e_each_count_rise_gets_one_code(self):  # p3 E
        def e(t):
            st, n = [], 0
            if t >= 100:
                n, st = 1, None
            if t >= 500:
                n, st = 2, ["P0171", "P0300"]
            return False, n, {"pending": [], "stored": st}
        cs = drive_caps(e)
        self.assertEqual(len(cs), 2)
        self.assertEqual(cs[0]["t_s"], 100.0)
        self.assertEqual([len(c["new_codes"]) for c in cs], [1, 1])
        self.assertEqual(sorted(cs[0]["new_codes"] + cs[1]["new_codes"]), ["P0171", "P0300"])
        for c in cs:   # read together at 500 s: which came first can't be known, and the files say so
            self.assertIn("best guess", c["codes_note"])

    def test_second_unreadable_rise_is_a_second_item(self):  # finding 3 (B): never overwrites the first
        def at(t):
            n, st = 0, []
            if t >= 100:
                n, st = 1, None
            if t >= 200:
                n = 2
            if t >= 400:
                st = ["P0171", "P0300"]
            return False, n, {"pending": [], "stored": st}
        cs = drive_caps(at)
        self.assertEqual([c["t_s"] for c in cs], [100.0, 200.0])
        self.assertEqual([len(c["new_codes"]) for c in cs], [1, 1])
        self.assertTrue(all("best guess" in c["codes_note"] for c in cs))


class TwoCodesTwoCaptures(unittest.TestCase):  # round 3, finding 4 (p3 F, G, G2)
    def test_pending_codes(self):
        for gap in (10, 90):
            def f(t, gap=gap):
                p = ["P0301", "P0302"] if t >= 100 + gap else ["P0301"] if t >= 100 else []
                return False, 0, {"pending": p, "stored": []}
            cs = drive_caps(f)
            got = sorted(c for x in cs for c in x["new_codes"])
            self.assertEqual(got, ["P0301", "P0302"], gap)   # each code once
            if gap == 90:
                self.assertEqual(len(cs), 2)   # different reads: different captures (10 s apart can share a read)

    def test_stored_codes(self):
        for gap in (10, 90):
            for unread in (False, True):
                def g(t, gap=gap, unread=unread):
                    st, n, mil = [], 0, False
                    if t >= 100:
                        st, n, mil = ["P0301"], 1, True
                    if t >= 100 + gap:
                        st, n = ["P0301", "P0302"], 2
                    if unread and (100 <= t < 125 or 100 + gap <= t < 125 + gap):
                        st = None
                    return mil, n, {"pending": [], "stored": st}
                cs = drive_caps(g)
                self.assertEqual([c["new_codes"] for c in cs], [["P0301"], ["P0302"]], (gap, unread))
                self.assertEqual([c["t_s"] for c in cs], [100.0, 100.0 + gap], (gap, unread))
                if gap == 10 and unread:   # both first read together at 135 s: the split is a guess, said so
                    self.assertTrue(all("best guess" in c["codes_note"] for c in cs))
                else:
                    self.assertTrue(all("best guess" not in c.get("codes_note", "") for c in cs), (gap, unread))
                    self.assertEqual(["can't tell" in c.get("codes_note", "") for c in cs], [unread, unread])


class PendingToStoredWhileUnreadable(unittest.TestCase):  # round 3, finding 5 (p1 D, p4)
    def test_one_capture_one_followup_for_any_unreadable_stretch(self):
        for dur in (0, 20, 45, 70, 200):
            def d(t, dur=dur):
                p, st, n, mil = [], [], 0, False
                if t >= 50:
                    p = ["P0301"]
                if t >= 200:
                    n, mil, st = 1, True, ["P0301"]
                if 200 <= t < 200 + dur:
                    p = st = None
                return mil, n, {"pending": p, "stored": st}
            cs = drive_caps(d)
            self.assertEqual(len(cs), 1, (dur, [c["reason"] for c in cs]))
            self.assertEqual(len(ups(cs[0])), 1, dur)
            self.assertEqual(ups(cs[0])[0]["t_s"], 200.0, dur)       # at the light, not at the re-read
            self.assertEqual(ups(cs[0])[0]["codes_after"]["stored"], ["P0301"], dur)

    def test_in_a_logged_drive(self):  # p4
        for dur in (0, 20, 45, 70, 200):
            def sc(t, dur=dur):
                r = {}
                if t >= 50:
                    r = {"pending": ["P0301"]}
                if t >= 200:
                    r = {"pending": ["P0301"], "stored": ["P0301"], "mil": True, "count": 1}
                if 200 <= t < 200 + dur:
                    r["garble"] = {"03", "07"}
                return r
            with tempfile.TemporaryDirectory() as d:
                log, car = run_drive(d, sc, secs=500)
                cs = caps(log)
                hdr = log.read_text(encoding="utf-8").splitlines()[0]
            self.assertEqual(len(cs), 1, (dur, [c["reason"] for c in cs]))
            self.assertEqual(len(ups(cs[0])), 1, dur)
            self.assertLess(abs(ups(cs[0])[0]["t_s"] - 200), 3, dur)
            self.assertEqual(ups(cs[0])[0]["codes_after"]["stored"], ["P0301"], dur)
            self.assertLessEqual({c[:2] for c in car.sent if not c.startswith("AT")}, {"01", "03", "07"})
            self.assertNotIn("Traceback", car.out)
            self.assertNotIn("captures off", car.out)
            self.assertNotIn("hold", hdr)

    def test_unreadable_past_reread_s_gets_an_honest_file_that_is_corrected(self):
        def d(t):
            p, st, n, mil = [], [], 0, False
            if t >= 50:
                p = ["P0301"]
            if t >= 200:
                n, mil, st = 1, True, ["P0301"]
            if 200 <= t < 200 + capture.REREAD_S + 60:
                p = st = None
            return mil, n, {"pending": p, "stored": st}
        cs = drive_caps(d)
        self.assertEqual(len(cs), 2)
        self.assertEqual(cs[1]["t_s"], 200.0)
        self.assertEqual(cs[1]["new_codes"], [])
        self.assertIn("P0301 was captured earlier this drive", cs[1]["codes_note"])  # corrected, not "can't tell"
        self.assertEqual(ups(cs[0])[0]["codes"], ["P0301"])


class StartCodesNeverTrigger(unittest.TestCase):  # round 3 (p3 H, I, J, K, L)
    def test_h_light_flapping_with_a_start_code(self):   # light off at the start: one capture, flaps follow it
        cs = drive_caps(lambda t: ((int(t) // 50) % 2 == 1, 1, {"pending": [], "stored": ["P0455"]}))
        self.assertEqual([(c["t_s"], c["new_codes"]) for c in cs], [(50.0, [])])
        self.assertEqual([u["t_s"] for u in ups(cs[0])], [150.0, 250.0, 350.0, 450.0, 550.0, 650.0])

    def test_h_light_flapping_with_a_start_code_lit_at_the_start(self):
        self.assertEqual(drive_caps(lambda t: ((int(t) // 50) % 2 == 0, 1, {"pending": [], "stored": ["P0455"]})), [])

    def test_i_start_code_cleared_then_back(self):
        def i(t):
            off = 200 <= t < 400
            return (not off, 0 if off else 1, {"pending": [], "stored": [] if off else ["P0455"]})
        self.assertEqual(drive_caps(i), [])

    def test_j_no_data_flaps_on_pending(self):
        self.assertEqual(drive_caps(lambda t: (False, 0, {"pending": None if int(t) % 60 < 10 else ["P0128"],
                                                          "stored": []})), [])

    def test_k_start_stored_unreadable_for_200_s(self):
        self.assertEqual(drive_caps(lambda t: (True, 1, {"pending": [], "stored": ["P0455"] if t >= 200 else None})),
                         [])

    def test_l_new_code_cleared_then_back_is_a_followup(self):
        def l(t):
            on = 100 <= t < 300 or t >= 450
            return on, int(on), {"pending": [], "stored": ["P0301"] if on else []}
        cs = drive_caps(l)
        self.assertEqual(len(cs), 1)
        self.assertEqual(len(ups(cs[0])), 1)
        self.assertEqual(ups(cs[0])[0]["t_s"], 450.0)


class ReReadCadence(unittest.TestCase):
    def test_fast_rereads_only_while_unresolved_then_30_s(self):
        def sc(t):
            if t >= 100:
                return {"count": 1, "mil": True, "stored": ["P0171"], "garble": {"03"}}
            return {}
        with tempfile.TemporaryDirectory() as d:
            _, car = run_drive(d, sc, secs=700)
        at = [w for c, w in zip(car.sent, car.when) if c == "03"]
        fast = [b - a for a, b in zip(at, at[1:]) if 105 <= a < 100 + capture.REREAD_S - 10]
        slow = [b - a for a, b in zip(at, at[1:]) if a > 100 + capture.REREAD_S + 5]
        self.assertTrue(fast and all(g < capture.RETRY_EVERY_S + 3 for g in fast), fast)
        self.assertTrue(slow and all(g >= capture.PENDING_EVERY_S - 0.5 for g in slow), slow)
        self.assertGreater(len(fast), 40)

    def test_no_extra_reads_once_settled(self):
        def sc(t):
            if t >= 100:
                return {"count": 1, "mil": True, "stored": ["P0171"], "garble": {"03"} if t < 120 else set()}
            return {}
        with tempfile.TemporaryDirectory() as d:
            _, car = run_drive(d, sc, secs=400)
        at = [w for c, w in zip(car.sent, car.when) if c == "03"]
        late = [b - a for a, b in zip(at, at[1:]) if a > 130]   # settled at ~120: back to the 30 s poll
        self.assertTrue(late and all(g >= capture.PENDING_EVERY_S - 0.5 for g in late), at)


class HeldItemTakesItsOwnCode(unittest.TestCase):  # round 4, finding 1
    @staticmethod
    def e(t):   # P0171 pending at 50, stored with the light at 100; codes unreadable 100-290; P0300 stored at 250
        p = ["P0171"] if t >= 50 else []
        st, n = [], 0
        if t >= 100:
            st, n = ["P0171"], 1
        if t >= 250:
            st, n, p = ["P0171", "P0300"], 2, p + ["P0300"]
        if 100 <= t < 290:
            return n > 0, n, {"pending": None, "stored": None}
        return n > 0, n, {"pending": p, "stored": st}

    def test_known_code_explains_the_light_and_the_new_code_is_not_moved_earlier(self):
        cs = drive_caps(self.e)
        by = {c["new_codes"][0]: c for c in cs}
        self.assertEqual(sorted(by), ["P0171", "P0300"])
        self.assertEqual([u["t_s"] for u in ups(by["P0171"])], [100.0])   # its light, at the light
        self.assertEqual(ups(by["P0171"])[0]["codes"], ["P0171"])
        self.assertGreaterEqual(by["P0300"]["t_s"], 250)                   # never before it could appear
        self.assertFalse(ups(by["P0300"]))

    def test_codes_set_inside_one_reread_gap(self):   # hand.py H5
        def h(t):
            p = ["P0171"] if t >= 50 else []
            st, n = [], 0
            if t >= 100:
                st, n = ["P0171"], 1
            if t >= 103:
                p, st, n = p + ["P0300"], ["P0171", "P0300"], 2
            if 100 <= t < 103:
                return n > 0, n, {"pending": p, "stored": None}
            return n > 0, n, {"pending": p, "stored": st}
        cs = drive_caps(h)
        by = {c["new_codes"][0]: c for c in cs}
        self.assertEqual([u["t_s"] for u in ups(by["P0171"])], [100.0])
        self.assertGreaterEqual(by["P0300"]["t_s"], 103)

    def test_known_codes_go_to_events_in_first_seen_order(self):
        w = capture.CodeWatch()
        w.pid01(False, 0, 0, R({"pending": [], "stored": []}))
        w.poll(31, R({"pending": ["P0300"], "stored": []}))
        w.poll(61, R({"pending": ["P0300", "P0171"], "stored": []}))     # P0300 seen first, P0171 later
        [h1] = w.pid01(True, 1, 70, R({"pending": None, "stored": None}))
        [h2] = w.pid01(True, 2, 80, R({"pending": None, "stored": None}))
        evs = w.pid01(True, 2, 85, R({"pending": ["P0171", "P0300"], "stored": ["P0171", "P0300"]}))
        fu = {e["codes"][0]: e["anchor"] for e in evs if e["action"] == "followup"}
        self.assertEqual(fu, {"P0300": h1["item"], "P0171": h2["item"]})

    def test_three_known_codes_go_in_first_seen_order_not_by_name(self):
        w = capture.CodeWatch()
        w.pid01(False, 0, 0, R({"pending": [], "stored": []}))
        seen = []
        for t, c in ((31, "P0300"), (61, "P0171"), (91, "P0420")):   # neither alphabetical nor reversed
            seen.append(c)
            w.poll(t, R({"pending": list(seen), "stored": []}))
        hs = [w.pid01(True, n, t, R({"pending": None, "stored": None}))[0]["item"]
              for n, t in ((1, 100), (2, 110), (3, 120))]
        evs = w.pid01(True, 3, 125, R({"pending": seen, "stored": sorted(seen)}))
        fu = {e["codes"][0]: e["anchor"] for e in evs if e["action"] == "followup"}
        self.assertEqual(fu, dict(zip(seen, hs)))

    def test_unknown_order_keeps_a_note(self):
        w = capture.CodeWatch()
        w.pid01(False, 0, 0, R({"pending": [], "stored": []}))
        a = w.pid01(True, 1, 10, R({"pending": None, "stored": None}))
        b = w.pid01(True, 2, 20, R({"pending": None, "stored": None}))
        evs = w.pid01(True, 2, 25, R({"pending": [], "stored": ["P0171", "P0300"]}))
        self.assertEqual([e["action"] for e in a + b], ["new", "new"])
        filled = [e for e in evs if e.get("new_codes")]
        self.assertEqual(len(filled), 2)
        self.assertTrue(all("best guess" in e["note"] for e in filled))


class CodesArePerEcu(unittest.TestCase):  # round 4, finding 2
    @staticmethod
    def sc(t):   # the TCM (7E9) has U0100 all drive; the ECM (7E8) sets U0100 with the light at 120 s
        s = {"stored": ["7E9:U0100"], "pending": ["7E9:U0100"]}
        if t >= 120:
            s.update(mil=True, count=1, stored=["7E9:U0100", "U0100"], pending=["7E9:U0100", "U0100"])
        return s

    def test_same_code_from_another_ecu_is_a_new_code(self):
        with tempfile.TemporaryDirectory() as d:
            log, car = run_drive(d, self.sc)
            cs = caps(log)
        self.assertEqual(len(cs), 1, [c["reason"] for c in cs])
        c = cs[0]
        self.assertEqual(c["new_codes"], ["U0100"])
        self.assertEqual(c["new_codes_ecu"], ["7E8:U0100"])
        self.assertIn("U0100 (ECU 7E8)", c["reason"])
        self.assertGreater(c["t_s"], 118)
        self.assertEqual(car.out.count("CAPTURE"), 1)   # one alert

    def test_codewatch_keys_and_followups_name_the_ecu(self):
        w = capture.CodeWatch()
        w.pid01(False, 0, 0, R({"pending": ["7E9:U0100"], "stored": []}))
        [ev] = w.poll(31, R({"pending": ["7E9:U0100", "7E8:P0171"], "stored": []}))
        self.assertEqual(ev["new_codes_ecu"], ["7E8:P0171"])
        evs = w.pid01(True, 1, 40, R({"pending": ["7E9:U0100", "7E8:P0171"], "stored": ["7E8:P0171"]}))
        [fu] = [e for e in evs if e["action"] == "followup"]
        self.assertEqual((fu["codes"], fu["codes_ecu"]), (["P0171"], ["7E8:P0171"]))

    def test_count_rise_no_known_pair_explains_is_evidence(self):
        w = capture.CodeWatch()
        w.pid01(False, 1, 0, R({"pending": [], "stored": ["7E9:U0100"]}))
        [ev] = w.pid01(False, 2, 10, R({"pending": [], "stored": ["7E9:U0100", "7E8:U0100"]}))
        self.assertEqual((ev["action"], ev["new_codes"]), ("new", ["U0100"]))


class PartialReadIsNotAList(unittest.TestCase):  # round 4, finding 4: PID 01 count > codes that arrived
    def test_count_above_codes_read_is_unreadable(self):
        w = capture.CodeWatch()
        w.pid01(False, 0, 0, R({"pending": [], "stored": []}))
        [ev] = w.pid01(True, 2, 10, reads([], ["P0171"], 1))   # 2 counted, 1 arrived: lost frames
        self.assertEqual(ev["new_codes"], [])
        self.assertIsNone(ev["after"]["stored"])
        self.assertNotIn("P0171", w.seen)

    def test_full_read_is_a_list(self):
        w = capture.CodeWatch()
        w.pid01(False, 0, 0, R({"pending": [], "stored": []}))
        [ev] = w.pid01(True, 1, 10, reads([], ["P0171"], 1))
        self.assertEqual(ev["new_codes"], ["P0171"])


class NoDataBaseline(unittest.TestCase):  # round 4, finding 4 (seed 31)
    def test_two_no_data_retries_never_make_an_empty_baseline(self):
        w = capture.CodeWatch()
        nd = capture.NODATA
        evs = w.pid01(False, 0, 0, R({"pending": nd, "stored": []}))
        evs += w.pid01(False, 0, 5, R({"pending": nd, "stored": []}))
        evs += w.pid01(False, 0, 10, R({"pending": ["P0456"], "stored": []}))   # the start code, now read
        evs += w.poll(31, R({"pending": ["P0456"], "stored": []}))
        self.assertEqual(evs, [])
        self.assertEqual(w.base["pending"], {"P0456"})

    def test_no_data_for_30_s_is_a_baseline_with_a_note(self):
        w = capture.CodeWatch()
        nd = capture.NODATA
        w.pid01(False, 0, 0, R({"pending": nd, "stored": nd}))
        for t in range(5, 31, 5):
            w.pid01(False, 0, t, R({"pending": nd, "stored": nd}))
        w.poll(31, R({"pending": nd, "stored": nd}))
        self.assertEqual(w.base, {"pending": set(), "stored": set()})
        [ev] = w.poll(62, R({"pending": ["P0301"], "stored": nd}))
        self.assertEqual(ev["new_codes"], ["P0301"])
        self.assertIn("NO DATA", ev["note"])
        self.assertIn("may have been there at the start", ev["note"])

    def test_stored_no_data_with_a_count_is_never_empty(self):
        w = capture.CodeWatch()
        nd = capture.NODATA
        for t in range(0, 70, 5):
            w.pid01(True, 1, t, R({"pending": [], "stored": nd}))
        self.assertIsNone(w.base["stored"])   # PID 01 counts a stored code: NO DATA can't mean "none"


class LateBaseline(unittest.TestCase):  # round 4, finding 4: the documented t=0 limit
    def test_capture_made_before_a_late_start_list_says_so(self):
        def at(t):   # stored codes unreadable until 300 s; a pending code at 200 s, a second one at 400 s
            p = ["P0171", "P0300"] if t >= 400 else ["P0171"] if t >= 200 else []
            return False, 0, {"pending": p, "stored": None if t < 300 else []}
        cs = drive_caps(at)
        self.assertEqual([c["new_codes"] for c in cs], [["P0171"], ["P0300"]])
        self.assertIn("stored codes weren't readable yet", cs[0]["codes_note"])
        self.assertIn("count as start codes", cs[0]["codes_note"])
        self.assertNotIn("codes_note", cs[1])   # the start list was known by then

    def test_on_time_baseline_has_no_note(self):
        cs = drive_caps(lambda t: (t >= 200, int(t >= 200), {"pending": [], "stored": ["P0171"] if t >= 200 else []}))
        self.assertNotIn("codes_note", cs[0])


# Pre-feature request lists (before issue #86): non-drive logs must send exactly these.
PRE_PRIORITY = [0x0C, 0x10, 0x06, 0x07, 0x08, 0x09, 0x34, 0x38, 0x14, 0x18, 0x15, 0x19, 0x05, 0x0B]
PRE_SECONDARY = [0x03, 0x1F, 0x04, 0x0D, 0x0E, 0x0F, 0x11, 0x2E, 0x2F, 0x32, 0x33, 0x3C, 0x3D, 0x42, 0x44, 0x53,
                 0x54]
FUSION = {0x0C, 0x10, 0x06, 0x07, 0x08, 0x09, 0x34, 0x38, 0x15, 0x19, 0x05, 0x0B, 0x01, 0x03, 0x1F, 0x04, 0x0D,
          0x0E, 0x0F, 0x11, 0x2E, 0x2F, 0x32, 0x33, 0x3C, 0x3D, 0x42, 0x44}
NARROWBAND = {0x0C, 0x10, 0x06, 0x07, 0x14, 0x15, 0x05, 0x0B, 0x01, 0x03, 0x1F, 0x04, 0x0D, 0x0E, 0x0F, 0x11,
              0x2E, 0x2F, 0x33, 0x42, 0x44}
SIX_SECONDARY = {0x0C, 0x10, 0x06, 0x07, 0x14, 0x15, 0x05, 0x0B, 0x01, 0x03, 0x1F, 0x04, 0x0E, 0x0F, 0x42,
                 0x0D, 0x11}   # 6 slow PIDs once speed/throttle move up: no room in the slow group
SIX_BOTH = {0x0C, 0x10, 0x06, 0x07, 0x05, 0x0B, 0x01, 0x03, 0x1F, 0x04, 0x0E, 0x0F, 0x42}  # 6 + 6, no room


def mode01_requests(car):
    return [c for c in car.sent if c.startswith("01") and c not in ("0100", "0120", "0140")]


class Pid01CostsNoChunk(unittest.TestCase):  # round 4, finding 3
    def test_non_drive_log_is_unchanged(self):
        for sup in (FUSION, NARROWBAND, SIX_BOTH):
            with tempfile.TemporaryDirectory() as d:
                log, car = run_drive(d, lambda t: {}, secs=30, name="warm_idle", supported=sup)
                head = log.read_text(encoding="utf-8").splitlines()[0].split(",")
            pri = [p for p in PRE_PRIORITY if p in sup]
            sec = [p for p in PRE_SECONDARY if p in sup]
            self.assertEqual(head, ["t_s", "wall"] + obd_log.columns(pri) + obd_log.columns(sec))
            want, rows = [], 0
            fast = obd_log.chunks(pri, 6)
            slow = obd_log.chunks(sec, 6)
            reqs = mode01_requests(car)
            while len(want) < len(reqs):   # row n: priority chunks, then the slow chunks on every 4th row
                want += ["01" + "".join(f"{p:02X}" for p in c) for c in fast + (slow if rows % 4 == 0 else [])]
                rows += 1
            self.assertEqual(reqs, want[:len(reqs)])
            self.assertFalse({"03", "07"} & set(car.sent))

    def requests_per_row(self, sup, scenario=lambda t: {}, broken=False):
        with tempfile.TemporaryDirectory() as d:
            ctx = mock.patch("capture.Recorder", side_effect=ValueError("off")) if broken else contextlib.nullcontext()
            with ctx:
                log, car = run_drive(d, scenario, secs=120, supported=sup)
            rows = len(log.read_text(encoding="utf-8").splitlines()) - 1
        return mode01_requests(car), rows, car

    def test_drive_log_mode01_requests_are_the_same_with_and_without_captures(self):
        for sup in (FUSION, NARROWBAND, SIX_SECONDARY, SIX_BOTH):
            on, n_on, car = self.requests_per_row(sup)
            off, n_off, _ = self.requests_per_row(sup, broken=True)
            alone = [r for r in on if r == "0101"]
            per_on, per_off = len([r for r in on if r != "0101"]) / n_on, len(off) / n_off
            self.assertFalse([r for r in off if "01" in [r[i:i + 2] for i in range(2, len(r), 2)]])  # pre-#86
            self.assertAlmostEqual(per_on, per_off, delta=0.02, msg=sorted(f"{p:02X}" for p in sup))
            self.assertLessEqual(len(alone), 120 / capture.PENDING_EVERY_S + 2)   # only when the watch needs it
            self.assertTrue(any("01" in [r[i:i + 2] for i in range(2, len(r), 2)] for r in on))  # PID 01 is read

    def test_six_and_six_reads_pid_01_on_its_own_and_still_catches_the_light(self):
        with tempfile.TemporaryDirectory() as d:
            log, car = run_drive(d, misfire_at(120), supported=SIX_BOTH)
            cs = caps(log)
        self.assertIn("0101", car.sent)
        self.assertEqual([c["new_codes"] for c in cs], [["P0301"]])
        self.assertLess(cs[0]["t_s"], 120 + capture.PENDING_EVERY_S + 3)


class StartPendingCodeMatures(unittest.TestCase):  # PR #92 review: pending at the start, stored mid-drive
    @staticmethod
    def m(t, key="7E8:P0301", unread=()):
        on = t >= 100
        st = [key] if on else []
        if any(a <= t < b for a, b in unread):
            st = None
        return on, int(on), {"pending": [key], "stored": st}

    def test_codewatch_repro_gives_one_new_event(self):
        w = capture.CodeWatch()
        evs = []
        for t in range(0, 200, 2):
            mil, n, c = self.m(t)
            evs += w.pid01(mil, n, t, R(c)) + w.poll(t, R(c))
        self.assertEqual([e["action"] for e in evs], ["new"])
        self.assertIn("check engine light came on", evs[0]["reasons"])
        self.assertIn("pending code P0301 (ECU 7E8) confirmed: now stored", evs[0]["reasons"])

    def test_in_a_drive_one_capture_then_known(self):
        def m2(t):   # matures at 100, the light flaps after: one capture, never again
            on = t >= 100
            return on and (int(t) // 50) % 2 == 0, int(on), {"pending": ["P0301"], "stored": ["P0301"] if on else []}
        cs = drive_caps(m2)
        self.assertEqual([c["new_codes"] for c in cs], [["P0301"]])
        self.assertEqual(cs[0]["t_s"], 100.0)

    def test_per_ecu_key(self):
        cs = drive_caps(lambda t: self.m(t, "7E9:P0700"))
        self.assertEqual([cap_keys(c) for c in cs], [["7E9:P0700"]])

    def test_stored_unreadable_when_it_matures_is_captured_at_the_light(self):
        cs = drive_caps(lambda t: self.m(t, unread=[(100, 140)]))
        self.assertEqual([c["new_codes"] for c in cs], [["P0301"]])
        self.assertEqual(cs[0]["t_s"], 100.0)   # the held light, not the read

    def test_through_the_decoder_and_no_data(self):
        for noncan in (False, True):
            with self.subTest(noncan=noncan):
                def m3(t):
                    mil, n, c = self.m(t)
                    if noncan and not c["stored"]:
                        c["stored"] = capture.NODATA
                    return mil, n, c
                cs = drive_caps(m3, reader=decoded(noncan))
                self.assertEqual([cap_keys(c) for c in cs], [["7E8:P0301"]])

    def test_stored_at_the_start_is_never_a_new_code(self):
        self.assertEqual(drive_caps(lambda t: (t < 2 or t >= 100, 1, {"pending": ["P0301"], "stored": ["P0301"]})),
                         [])   # light on at the start: silent
        cs = drive_caps(lambda t: (t >= 100, 1, {"pending": ["P0301"], "stored": ["P0301"]}))
        self.assertEqual([(c["t_s"], c["new_codes"]) for c in cs], [(100.0, [])])   # the light, not the code

    def test_code_captured_as_pending_mid_drive_goes_stored_as_a_followup(self):
        def f(t):
            p = ["P0301"] if t >= 50 else []
            on = t >= 100
            return on, int(on), {"pending": p, "stored": ["P0301"] if on else []}
        cs = drive_caps(f)
        self.assertEqual(len(cs), 1)
        self.assertEqual([u["t_s"] for u in ups(cs[0])], [100.0])


class StartCodeLightsTheLamp(unittest.TestCase):  # PR #92 re-review: a start code lights the lamp mid-drive
    @staticmethod
    def s(t, mil0=False, unread=(), flaps=False):
        on = (int(t) // 50) % 2 == 0 if flaps and t >= 100 else t >= 100
        mil = mil0 if t < 2 else on
        st = ["7E8:P0301"]
        if any(a <= t < b for a, b in unread):
            st = None
        return mil, 1, {"pending": [], "stored": st}

    def run_watch(self, **kw):
        w, evs = capture.CodeWatch(), []
        for t in range(0, 300, 2):
            mil, n, c = self.s(t, **kw)
            evs += w.pid01(mil, n, t, R(c)) + w.poll(t, R(c))
        return evs + w.finish(300)

    def test_codewatch_repro_gives_one_capture(self):
        evs = self.run_watch()
        self.assertEqual([e["action"] for e in evs], ["new"])
        self.assertEqual(evs[0]["reasons"], ["check engine light came on"])
        self.assertEqual(evs[0]["new_codes"], [])
        self.assertIn("no new code: P0301 (ECU 7E8) was stored at the start with the light off", evs[0]["note"])

    def test_stored_unreadable_at_the_light_is_captured_then_explained(self):
        evs = self.run_watch(unread=[(100, 140)])
        self.assertEqual([e["action"] for e in evs], ["new", "update"])
        self.assertEqual(evs[1]["item"], evs[0]["item"])
        self.assertIn("no new code: P0301 (ECU 7E8) was stored at the start with the light off", evs[1]["note"])
        cs = drive_caps(lambda t: self.s(t, unread=[(100, 140)], flaps=True))
        self.assertEqual([c["t_s"] for c in cs], [100.0])   # at the light, not the read
        self.assertIn("with the light off", cs[0]["codes_note"])
        self.assertEqual([u["t_s"] for u in ups(cs[0])], [200.0, 300.0, 400.0, 500.0, 600.0])

    def test_held_with_a_start_pending_candidate_then_captured(self):
        # a start-pending code could explain the light, so it's held; the read shows only the stored start code
        def h(t):
            mil, n, c = self.s(t, unread=[(100, 140)])
            c["pending"] = ["7E8:P0171"] if c["stored"] is not None else None
            return mil, n, c
        w, evs = capture.CodeWatch(), []
        for t in range(0, 300, 2):
            mil, n, c = h(t)
            evs += w.pid01(mil, n, t, R(c)) + w.poll(t, R(c))
        self.assertEqual([e["action"] for e in evs], ["hold", "new"])
        self.assertEqual(evs[1]["item"], evs[0]["item"])
        self.assertIn("no new code: P0301 (ECU 7E8) was stored at the start with the light off", evs[1]["note"])
        cs = drive_caps(h)
        self.assertEqual([c["t_s"] for c in cs], [100.0])

    def test_flaps_are_followups_on_the_one_capture(self):
        evs = self.run_watch(flaps=True)
        self.assertEqual([e["action"] for e in evs], ["new", "followup"])
        self.assertTrue(all(e["item"] == evs[0]["item"] for e in evs))
        cs = drive_caps(lambda t: self.s(t, flaps=True))
        self.assertEqual(len(cs), 1)
        self.assertEqual([u["t_s"] for u in ups(cs[0])], [200.0, 300.0, 400.0, 500.0, 600.0])
        self.assertEqual(ups(cs[0])[0]["codes"], ["P0301"])

    def test_flap_with_codes_unreadable_is_a_followup(self):
        cs = drive_caps(lambda t: self.s(t, flaps=True, unread=[(200, 230)]))
        self.assertEqual(len(cs), 1)
        self.assertEqual([u["t_s"] for u in ups(cs[0])], [200.0, 300.0, 400.0, 500.0, 600.0])

    def test_light_already_on_at_the_start_stays_silent(self):
        self.assertEqual(self.run_watch(mil0=True), [])
        self.assertEqual(self.run_watch(mil0=True, flaps=True), [])
        self.assertEqual(drive_caps(lambda t: self.s(t, mil0=True, flaps=True)), [])

    def test_unknown_start_light_is_captured_with_a_note(self):
        evs = self.run_watch(mil0=None)
        self.assertEqual([e["action"] for e in evs], ["new"])
        self.assertIn("P0301 (ECU 7E8) was stored at the start", evs[0]["note"])
        self.assertIn("the light's state at the start is unknown", evs[0]["note"])

    def test_a_code_captured_this_drive_takes_the_light_as_a_followup(self):
        def c(t):   # P0442 stored at 50 (no light), then the light: P0442's file gets it, not a second capture
            st = ["7E8:P0301"] + (["7E8:P0442"] if t >= 50 else [])
            return t >= 100, 1, {"pending": [], "stored": st}
        cs = drive_caps(c)
        self.assertEqual([cap_keys(x) for x in cs], [["7E8:P0442"]])
        self.assertEqual([u["t_s"] for u in ups(cs[0])], [100.0])

    def test_a_new_code_with_the_light_is_still_the_reason(self):
        def n(t):
            mil, c, r = self.s(t)
            if t >= 100:
                r["stored"], c = r["stored"] + ["7E8:P0420"], 2
            return mil, c, r
        cs = drive_caps(n)
        self.assertEqual([cap_keys(c) for c in cs], [["7E8:P0420"]])
        self.assertNotIn("light off", cs[0].get("codes_note") or "")


class UnreadableFlapsFollowTheLightCapture(unittest.TestCase):  # PR #92 follow-up: stored codes unreadable
    s = staticmethod(StartCodeLightsTheLamp.s)   # P0301 stored at the start, light off; on at 100, flaps every 50 s

    def run_watch(self, secs=900, codes=None, **kw):
        w, evs = capture.CodeWatch(), []
        for t in range(0, secs, 2):
            mil, n, c = codes(t) if codes else self.s(t, **kw)
            evs += [dict(e, t=t) for e in w.pid01(mil, n, t, R(c)) + w.poll(t, R(c))]
        return evs + [dict(e, t=secs) for e in w.finish(secs)]

    def test_a_one_event_is_recorded_once(self):
        # unreadable across the first light-on (100 s) and the next flap (200 s): one file, the flap a followup
        evs = self.run_watch(flaps=True, unread=[(100, 230)])
        self.assertEqual([e["t"] for e in evs if e["action"] == "new"], [100])
        first = next(e["item"] for e in evs if e["action"] == "new")
        self.assertEqual([(e["t"], e["item"]) for e in evs if e["action"] == "followup"][0], (200, first))
        self.assertTrue(all(e["item"] == first for e in evs))
        cs = drive_caps(lambda t: self.s(t, flaps=True, unread=[(100, 230)]))
        self.assertEqual([c["t_s"] for c in cs], [100.0])
        self.assertEqual([u["t_s"] for u in ups(cs[0])], [200.0, 300.0, 400.0, 500.0, 600.0])
        self.assertIn("with the light off", cs[0]["codes_note"])   # settled once codes read
        self.assertNotIn("best guess", cs[0]["codes_note"])        # one event per read: nothing to split

    def test_b_unreadable_for_the_rest_of_the_drive_is_one_alert(self):
        evs = self.run_watch(flaps=True, unread=[(100, 10 ** 6)])
        self.assertEqual([e["t"] for e in evs if e["action"] == "new"], [100])
        self.assertEqual([e["t"] for e in evs if e["action"] == "followup"], [200, 300, 400, 500, 600, 700, 800])
        cs = drive_caps(lambda t: self.s(t, flaps=True, unread=[(100, 10 ** 6)]))
        self.assertEqual(len(cs), 1)
        self.assertEqual([u["t_s"] for u in ups(cs[0])], [200.0, 300.0, 400.0, 500.0, 600.0])

    def test_b_unreadable_after_the_light_capture_settled(self):   # the flaps were held, then each got a file
        evs = self.run_watch(flaps=True, unread=[(300, 10 ** 6)])
        self.assertEqual([e["t"] for e in evs if e["action"] == "new"], [100])
        self.assertNotIn("hold", [e["action"] for e in evs])
        self.assertEqual(len(drive_caps(lambda t: self.s(t, flaps=True, unread=[(300, 10 ** 6)]))), 1)

    def test_a_new_code_once_readable_still_gets_its_own_capture(self):
        def c(t):
            mil, n, r = self.s(t, flaps=True, unread=[(100, 230)])
            if t >= 400:
                r["stored"], n = r["stored"] + ["7E8:P0420"], 2
            return mil, n, r
        evs = self.run_watch(codes=c)
        self.assertEqual([(e["t"], e["new_codes"]) for e in evs if e["action"] == "new"], [(100, []), (400, ["P0420"])])
        cs = drive_caps(c)
        self.assertEqual([cap_keys(x) for x in cs], [[], ["7E8:P0420"]])


# ------------------------------------------------------------------------------------------ review round 5
def guess(ev):
    return "best guess" in (ev.get("note") or "")


class SharedReadIsAGuess(unittest.TestCase):  # round 5, findings 1 and 2
    def test_followup_and_the_file_it_lands_on_say_best_guess(self):   # guess.py
        w = capture.CodeWatch()
        w.pid01(False, 0, 0, R({"pending": [], "stored": []}))
        evs = w.pid01(True, 1, 50, R({"pending": None, "stored": None}))          # light: held? no code known yet
        evs += w.poll(55, R({"pending": ["P0300"], "stored": None}))
        w.next_poll = 55
        evs += w.poll(55, R({"pending": ["P0300"], "stored": None}))
        evs += w.pid01(True, 2, 60, R({"pending": ["P0300"], "stored": None}))
        evs += w.pid01(True, 2, 70, R({"pending": ["P0300"], "stored": ["P0300", "P0420"]}))
        for e in evs:
            if e["action"] == "followup":
                self.assertTrue(guess(e), e)
        notes = {}
        for e in evs:
            if e["action"] in ("new", "update") and "note" in e:
                notes.setdefault(e["item"], []).append(e["note"])
        for item, ns in notes.items():
            for a, b in zip(ns, ns[1:]):   # a later update never clears or shortens a note
                self.assertTrue(b and a in b if a else True, (item, ns))
        last = {}
        for e in evs:
            if e["action"] in ("new", "update"):
                last[e["item"]] = e.get("note", last.get(e["item"]))
        self.assertTrue(all("best guess" in (n or "") for n in last.values()), last)

    def test_in_a_logged_drive_the_followup_file_keeps_its_notes(self):
        def g(t):   # P0300 pending at 54 with stored unreadable; the light at 50; stored read at 70
            p = ["P0300"] if t >= 54 else []
            if t < 50:
                return False, 0, {"pending": [], "stored": []}
            return True, 2, {"pending": p if t >= 54 else None, "stored": ["P0300", "P0420"] if t >= 70 else None}
        cs = drive_caps(g, 300)
        p0300 = next(c for c in cs if "P0300" in c["new_codes"])
        self.assertIn("unreadable", p0300["codes_note"])   # its first note stays
        for f in ups(p0300):
            self.assertIn("best guess", f.get("note", ""))
            self.assertIn("best guess", p0300["codes_note"])

    def test_held_item_that_takes_a_code_says_best_guess(self):
        w = capture.CodeWatch()
        w.pid01(False, 0, 0, R({"pending": [], "stored": []}))
        w.poll(31, R({"pending": ["P0171"], "stored": []}))
        [h1] = w.pid01(True, 1, 70, R({"pending": None, "stored": None}))
        [h2] = w.pid01(True, 2, 80, R({"pending": None, "stored": None}))
        self.assertEqual((h1["action"], h2["action"]), ("hold", "hold"))
        evs = w.pid01(True, 2, 85, R({"pending": ["P0171"], "stored": ["P0171", "P0300"]}))
        [new] = [e for e in evs if e["action"] == "new"]
        [fu] = [e for e in evs if e["action"] == "followup"]
        self.assertEqual((new["item"], new["new_codes"]), (h2["item"], ["P0300"]))
        self.assertTrue(guess(new), new)
        self.assertTrue(guess(fu), fu)

    def test_file_item_explained_by_known_codes_says_best_guess(self):
        w = capture.CodeWatch()
        w.pid01(False, 1, 0, R({"pending": [], "stored": ["P0420"]}))
        [a] = w.pid01(True, 1, 10, R({"pending": None, "stored": None}))   # light, no count change: a file
        [b] = w.pid01(True, 2, 15, R({"pending": None, "stored": None}))
        self.assertEqual((a["action"], b["action"]), ("new", "new"))
        evs = w.pid01(True, 2, 20, R({"pending": [], "stored": ["P0300", "P0420"]}))
        mine = [e for e in evs if e["item"] == a["item"]]
        self.assertTrue(mine and all(guess(e) for e in mine), evs)
        self.assertTrue(all(guess(e) for e in evs if e["action"] in ("new", "update", "followup")), evs)

    def test_one_event_alone_is_not_a_guess(self):
        w = capture.CodeWatch()
        w.pid01(False, 0, 0, R({"pending": [], "stored": []}))
        w.pid01(True, 1, 10, R({"pending": None, "stored": None}))
        evs = w.pid01(True, 1, 15, R({"pending": [], "stored": ["P0300"]}))
        self.assertFalse(any(guess(e) for e in evs), evs)

    def test_recorder_never_drops_a_note(self):
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "2026-12-02_test_drive.csv"
            log.write_text("t_s,wall,rpm\n10,12:00:10,800\n", encoding="utf-8")
            r = capture.Recorder(log)
            row = {"t_s": 10.0, "wall": "12:00:10"}
            r.code_event({"action": "new", "item": 1, "reasons": ["x"], "new_codes": ["P0300"], "before": {},
                          "after": {}, "note": "first"}, row)
            r.code_event({"action": "update", "item": 1, "after": {}, "note": None}, row)
            r.code_event({"action": "followup", "item": 1, "anchor": 1, "reasons": ["y"], "codes": ["P0300"],
                          "after": {}, "note": "Second."}, row)
            [p] = capture.captures_for(log)
            rec = json.loads(p.read_text(encoding="utf-8"))
            self.assertIn("first", rec["codes_note"])
            self.assertIn("Second.", rec["codes_note"])
            self.assertEqual(rec["followups"][0]["note"], "Second.")


class NoDataNoteStays(unittest.TestCase):  # round 5, finding 2 (X5)
    def test_no_data_note_survives_a_second_no_data_read(self):
        w = capture.CodeWatch()
        nd = capture.NODATA
        w.pid01(False, 0, 0, R({"pending": nd, "stored": nd}))
        for t in range(5, 31, 5):
            w.pid01(False, 0, t, R({"pending": nd, "stored": nd}))
        w.poll(31, R({"pending": nd, "stored": nd}))
        self.assertEqual(w.poll(62, R({"pending": nd, "stored": nd})), [])   # still NO DATA after the baseline
        [ev] = w.poll(93, R({"pending": ["P0301"], "stored": nd}))
        self.assertIn("NO DATA", ev["note"])


def ecu_lines(kind, per):
    """CAN reply lines from {header: [DTCs]}: every listed ECU answers (an empty list is 43/47 00)."""
    sid = 0x43 if kind == "stored" else 0x47
    return [ln for h, cs in per.items() for ln in can_frames([sid, len(cs)] + [b for x in cs for b in dtc_bytes(x)], h)]


class EcuMissingAtTheStart(unittest.TestCase):  # round 5, finding 3 (hand.py S4)
    @staticmethod
    def drive(s, secs=400):
        def reader(c):
            e = Ecus({"03": ecu_lines("stored", c["stored"]), "07": ecu_lines("pending", c["pending"])})
            return lambda kinds: capture.read_kinds(e, kinds)
        return drive_caps(s, secs, reader=reader)

    @staticmethod
    def s4(miss, count=lambda t: 1):
        def s(t):   # the TCM (7E9) has U0100 all drive but doesn't always answer
            st = {"7E8": ["P0456"]} | ({} if miss(t) else {"7E9": ["U0100"]})
            return True, count(t), {"pending": {"7E8": []} | ({} if miss(t) else {"7E9": []}), "stored": st}
        return s

    def test_ecu_silent_at_the_first_read_gives_one_noted_capture_when_it_answers(self):
        for name, miss in (("first read", lambda t: t < 4), ("every other read", lambda t: int(t) % 4 == 0),
                           ("first 60 s", lambda t: t < 60)):
            with self.subTest(name):
                cs = self.drive(self.s4(miss))   # old or new can't be told: captured, said so, once
                self.assertEqual([cap_keys(c) for c in cs], [["7E9:U0100"]])
                self.assertIn("didn't answer at the start", cs[0]["codes_note"])
                self.assertIn("may be an old code", cs[0]["codes_note"])

    def test_late_ecu_codes_whatever_the_count_did(self):   # r86h late.py A, B and the rise-then-clear variant
        for name, count in (("flat", lambda t: 1), ("rose", lambda t: 2 if t >= 40 else 1),
                            ("rose then cleared", lambda t: 2 if 40 <= t < 50 else 1)):
            with self.subTest(name):
                cs = self.drive(self.s4(lambda t: t < 60, count=count))
                u = [c for c in cs if "7E9:U0100" in cap_keys(c)]
                self.assertEqual(len(u), 1)
                self.assertIn("didn't answer at the start", u[0]["codes_note"])

    def test_late_ecu_first_reply_is_one_capture_for_all_its_codes(self):
        def s(t):
            late = {} if t < 60 else {"7E9": ["U0100", "U0121", "P0700"]}
            return False, 0, {"pending": {"7E8": []} | ({} if t < 60 else {"7E9": []}), "stored": {"7E8": []} | late}
        cs = self.drive(s)
        self.assertEqual([sorted(cap_keys(c)) for c in cs], [["7E9:P0700", "7E9:U0100", "7E9:U0121"]])

    def test_ecu_with_no_codes_answers_and_a_new_code_from_it_is_new(self):
        def s(t):
            st = {"7E8": [], "7E9": ["U0100"] if t >= 100 else []}
            return False, 0, {"pending": {"7E8": [], "7E9": []}, "stored": st}
        cs = self.drive(s)
        self.assertEqual([cap_keys(c) for c in cs], [["7E9:U0100"]])
        self.assertNotIn("didn't answer", cs[0].get("codes_note", ""))

    def test_late_ecu_first_stored_reply_with_a_start_pending_code_is_noted(self):   # seed 10049
        def s(t):   # 7E9 answers 07 from the start (U0100 pending) but its first 03 reply comes at 60
            st = {"7E8": []} | ({} if t < 60 else {"7E9": ["U0100"]})
            return False, 0, {"pending": {"7E8": [], "7E9": ["U0100"]}, "stored": st}
        cs = self.drive(s)
        self.assertEqual([cap_keys(c) for c in cs], [["7E9:U0100"]])
        self.assertIn("didn't answer at the start", cs[0]["codes_note"])

    def test_silent_ecu_mid_drive_never_makes_its_codes_gone(self):
        w = capture.CodeWatch()
        both = lambda kinds: {"pending": ["7E9:U0100"], "stored": [], "stored_n": 0, "pending_ecus": ["7E8", "7E9"],
                              "stored_ecus": ["7E8", "7E9"]}
        one = lambda kinds: {"pending": [], "stored": [], "stored_n": 0, "pending_ecus": ["7E8"],
                             "stored_ecus": ["7E8"]}
        w.pid01(False, 0, 0, both)
        w.poll(31, one)
        self.assertEqual(w.known["pending"], ["7E9:U0100"])


class StartCodeBackAfterAClear(unittest.TestCase):  # round 5, finding 4 (seed 6103)
    def test_code_read_against_a_list_read_after_an_unread_clear_says_so(self):
        def s(t):   # P0300 stored at the start; codes unreadable to 200 s; cleared at 100; back at 300
            if t < 100:
                return True, 1, {"pending": None, "stored": None}
            if t < 200:
                return False, 0, {"pending": None, "stored": None}
            on = t >= 300
            return on, int(on), {"pending": ["P0300"] if on else [], "stored": ["P0300"] if on else []}
        cs = drive_caps(s)
        [c] = [c for c in cs if c["new_codes"]]
        self.assertEqual(c["new_codes"], ["P0300"])
        self.assertIn("start code returning after a clear", c["codes_note"])

    def test_no_clear_no_note(self):
        def s(t):
            if t < 200:
                return True, 1, {"pending": None, "stored": None}
            on = t >= 300
            return True, 1 + on, {"pending": ["P0300"] if on else [], "stored": ["P0171"] + (["P0300"] if on else [])}
        cs = drive_caps(s)
        self.assertFalse(any("returning after a clear" in c.get("codes_note", "") for c in cs))


# ------------------------------------------------------------------------------------------ randomized oracle
POOL = ["P0101", "P0128", "P0171", "P0174", "P0300", "P0301", "P0302", "P0303", "P0420", "P0430", "P0442",
        "P0455", "P0456", "P0133", "U0100", "U0121"]
NOMIL = {"P0442", "P0455", "P0456"}   # stored but never light the lamp or count in PID 01 (like small evap leaks)
SPAN_KINDS = ["03", "07", "both", "nodata07", "nodata03", "partial"]


def random_drive(seed, secs=900):
    """A seeded drive. Codes are keys "7E8:P0301" (engine ECU, counted in PID 01 unless NOMIL) or "7E9:U0100"
    (another ECU: never counted); the same DTC can be on both ECUs. Start codes, new codes (pending, maybe stored
    later or at once), clears and returns. Spans (some from t=0): unreadable 03/07/both, NO DATA on 07 or 03,
    cut-short 03 replies (only where PID 01's count shows the cut). Some drives are non-CAN: an empty list is
    answered NO DATA. MIL and the count follow the counted stored codes; stored_n counts all ECUs.
    Returns (codes_at, truth): truth = {"start", "fresh", "first": key -> first time on the car, "view": codes_at
    without the reader faults (for checks)}."""
    import random
    rng = random.Random(seed)
    pool = POOL[:]
    rng.shuffle(pool)
    noncan = rng.random() < 0.2

    def key(c):
        return ("7E9:" if rng.random() < 0.3 else "7E8:") + c
    start = [key(c) for c in pool[:rng.randint(0, 2)]]
    fresh = [key(c) for c in pool[2:2 + rng.randint(0, 3)]]
    if start and rng.random() < 0.2:   # the same DTC set by the other ECU mid-drive
        h, c = start[0].split(":")
        fresh.append(("7E8:" if h == "7E9" else "7E9:") + c)
    eps = {}   # key -> [[t_pending, t_stored or None, t_clear or None]]
    stored_only, vanish = set(), set()   # never pending / pending ends when it's stored
    for c in start:
        eps[c] = [[-1.0, -1.0 if rng.random() < 0.5 else None, None]]
    for c in fresh:
        tp = rng.uniform(20, secs - 250)
        ts = None
        if rng.random() < 0.65:
            ts = tp if rng.random() < 0.4 else tp + rng.uniform(5, 200)
            if ts == tp and rng.random() < 0.4:
                stored_only.add(c)
            elif rng.random() < 0.3:
                vanish.add(c)
        eps[c] = [[tp, ts, None]]
    clears = []
    if eps and rng.random() < 0.4:   # a clear: one code or all, maybe coming back later
        tc = rng.uniform(60, secs - 220)
        clears.append(tc)
        victims = list(eps) if rng.random() < 0.4 else [rng.choice(list(eps))]
        for c in victims:
            e = eps[c][-1]
            if e[0] <= tc and e[2] is None:
                e[2] = tc
                if rng.random() < 0.5:
                    back = tc + rng.uniform(20, 150)
                    eps[c].append([back, back if e[1] is not None else None, None])
    spans = []
    for i in range(rng.randint(0, 4)):
        a = 0.0 if i == 0 and rng.random() < 0.35 else rng.uniform(10, secs - 130)
        d = rng.choice([3, 10, 20, 45, 70, 200, 400])
        spans.append((a, min(a + d, secs - 120), rng.choice(SPAN_KINDS)))
    for es in eps.values():   # faults aimed at the hard moments: a code going stored, a clear
        for at in [e[1] for e in es if e[1] and e[1] > 0] + [e[2] for e in es if e[2]]:
            if rng.random() < 0.35:
                a = max(0.0, at - rng.uniform(0, 10))
                spans.append((a, min(a + rng.choice([10, 45, 200, 400]), secs - 120),
                              rng.choice(["03", "both", "nodata03", "partial"])))

    def on(es, t, k):
        return any(e[k] is not None and e[k] <= t and (e[2] is None or t < e[2]) for e in es)

    def pending(c, es, t):
        if c in stored_only:
            return False
        if c in vanish:
            return any(e[0] <= t and (e[1] is None or t < e[1]) and (e[2] is None or t < e[2]) for e in es)
        return on(es, t, 0)

    counted = {"7E8:"}   # ECUs whose codes PID 01 counts (some cars count the TCM's too: set below)
    lit = {"t": float("-inf")}   # the light stays off until then (a start code that lights it mid-drive: set below)

    def view(t):
        pend = sorted(c for c, es in eps.items() if pending(c, es, t))
        stor = sorted(c for c, es in eps.items() if on(es, t, 1))
        count = sum(1 for c in stor if c[:4] in counted and c[4:] not in NOMIL)
        return count > 0 and t >= lit["t"], count, pend, stor

    def faults(t):
        mil, count, p, st = view(t)
        if noncan:
            p, st = p or capture.NODATA, st or capture.NODATA
        for a, b, kind in spans:
            if a <= t < b:
                if kind in ("07", "both"):
                    p = None
                if kind in ("03", "both"):
                    st = None
                if kind == "nodata07":
                    p = capture.NODATA if noncan else None
                if kind == "nodata03":
                    st = capture.NODATA if noncan else None
                if kind == "partial" and isinstance(st, list) and st and len(st) - 1 < count:
                    st = st[:-1]
        out = {"pending": p, "stored": st}
        if isinstance(st, list):
            out["stored_n"] = len(st)
        return mil, count, out

    # ECUs that answer Modes 03/07 (with 43/47 00 when they have no codes), and an "ECU silent for N reads"
    # fault. Drawn from their own generator so the drives above stay what they were for each seed.
    r2 = random.Random(f"{seed}-ecus")
    ecus = {"7E8"} | ({"7E9"} if any(k.startswith("7E9:") for k in eps) or r2.random() < 0.5 else set())
    if "7E9" in ecus and r2.random() < 0.25:
        counted.add("7E9:")
    matured = {}   # a code pending at the start that goes stored mid-drive (two-trip logic: the light comes on)
    for c in sorted(start):
        e = eps[c][0]
        if len(eps[c]) == 1 and e[1] is None and e[2] is None and r2.random() < 0.5:
            e[1] = matured[c] = r2.uniform(30, secs - 250)
    silent = []
    if "7E9" in ecus and r2.random() < 0.35:
        a = 0.0 if r2.random() < 0.5 else r2.uniform(10, secs - 130)
        silent.append((a, a + r2.choice([4, 60, 200, 400] if a == 0 else [2, 4, 10, 30, 60, 200])))
    if clears and any(es[0][1] == -1.0 for es in eps.values()) and r2.random() < 0.5:   # a clear of start codes
        spans.append((0.0, min(clears[0] + r2.uniform(5, 150), secs - 120), "both"))   # before they were read
    # A start code stored with the light off that lights it mid-drive, before any other code is stored or a clear
    # (a code captured this drive and stored by then would explain the light: a followup on its file).
    lights = [c for c in start if eps[c][0][1] == -1.0 and c[:4] in counted and c[4:] not in NOMIL]
    later = [e[1] for es in eps.values() for e in es if e[1] is not None and e[1] >= 0] + clears + [secs - 250]
    if lights and min(later) > 40 and r2.random() < 0.5:
        lit["t"] = r2.uniform(20, min(later) - 10)

    def codes_at(t):
        mil, count, out = faults(t)
        quiet = {"7E9"} if any(a <= t < b for a, b in silent) else set()
        for k in ("pending", "stored"):
            if quiet and isinstance(out[k], list):
                out[k] = [c for c in out[k] if not c.startswith("7E9:")] or (capture.NODATA if noncan else [])
        if isinstance(out["stored"], list):
            out["stored_n"] = len(out["stored"])
        else:
            out.pop("stored_n", None)
        out["ecus"] = ecus - quiet
        return mil, count, out

    first = {c: min(e[0] for e in es) for c, es in eps.items()}   # pending or stored, whichever first
    truth = {"start": set(start), "fresh": set(fresh), "first": first, "view": view, "noncan": noncan,
             "spans": spans, "silent": silent, "ecus": ecus, "counted": counted, "matured": matured,
             "lit": lit["t"] if lit["t"] > 0 else None}
    return codes_at, truth


def cap_keys(c):
    return c.get("new_codes_ecu") or c["new_codes"]


def reply_lines(kind, v, ecus=("7E8",)):
    """CAN reply lines for one Mode 03/07 answer: v = keys ("7E9:U0100"), None (garbled) or NODATA. Every ECU in
    ecus answers, with 43/47 00 when it has no codes."""
    if v is None:
        return ["CAN ERROR"]
    if v == capture.NODATA:
        return ["NO DATA"]
    per = {h: [] for h in sorted(ecus)}
    for k in v:
        h, code = k.split(":")
        per.setdefault(h, []).append(code)
    sid = 0x43 if kind == "stored" else 0x47
    return [ln for h, cs in per.items() for ln in can_frames([sid, len(cs)] + [b for x in cs for b in dtc_bytes(x)], h)]


def decoded(noncan):
    """A CodeWatch reader that sends the sim's lists through real reply lines and capture.read_kinds."""
    def reader(c):
        ecus = c.get("ecus", ("7E8",))
        e = Ecus({"03": reply_lines("stored", c["stored"], ecus), "07": reply_lines("pending", c["pending"], ecus)})
        return lambda kinds: capture.read_kinds(e, kinds, can=not noncan)
    return reader


def oracle(cs, truth, w, codes_at, secs=900, read_at=None):
    """Invariant violations for one drive's captures (empty list = fine). w: the drive's CodeWatch. read_at: the
    times the watcher read codes (stored included), when known."""
    bad, count = [], {}
    grid = [t * 2.0 for t in range(int(secs // 2))]   # watch_drive reads on these
    reads = {t: codes_at(t) for t in grid}

    def readable(t, k):
        v = reads.get(t)
        return v is not None and isinstance(v[2][k], list) and \
            (k != "stored" or v[2].get("stored_n", len(v[2]["stored"])) >= v[1])

    def no_data_start(k):   # the documented non-CAN limit: NO DATA (never a list) for 30 s from the start
        run = []
        for t in grid:
            if readable(t, k):
                return False
            if reads[t][2][k] == capture.NODATA and not (k == "stored" and reads[t][1]):
                run.append(t)
                if run[-1] - run[0] >= capture.PENDING_EVERY_S - 4:
                    return True
            elif reads[t][2][k] == capture.NODATA:
                run = []
        return False

    def first_readable(k):
        return next((t for t in grid if readable(t, k)), float("inf"))
    late = {k: first_readable(k) for k in ("pending", "stored") if first_readable(k) > 12 and not no_data_start(k)}
    count0 = reads[grid[0]][1]

    def cleared_first(k):   # PID 01's count dropped before this kind's start list was first read
        bt = w.base_t[k]
        return bt is not None and isinstance(count0, int) and count0 > 0 and \
            any(reads[b][1] < reads[a][1] for a, b in zip(grid, grid[1:]) if b <= bt)
    returning = [k for k in ("pending", "stored") if cleared_first(k)]

    def heard_at(k, key):   # when this key's ECU first answered with this kind's list (its start list)
        h = key.split(":")[0]
        return next((t for t in (sorted(read_at) if read_at is not None else grid)   # the watcher's reads
                     if t >= w.base_t[k] and readable(t, k) and h in reads[t][2].get("ecus", {h})), w.base_t[k])
    for c in cs:
        note = c.get("codes_note") or ""
        for key in cap_keys(c):
            count[key] = count.get(key, 0) + 1
            ft = w.first_t.get(key, c["t_s"])   # cleared before a start list read before it showed up
            gone_at_base = any(key not in truth["view"](heard_at(k, key))[2 if k == "pending" else 3]
                               for k in ("pending", "stored") if w.base_t[k] is not None and heard_at(k, key) <= ft)
            if key in truth["start"] and not gone_at_base and \
                    not ("NO DATA" in note and any(map(no_data_start, ("pending", "stored")))) and \
                    not ("didn't answer at the start" in note and key.startswith("7E9:")) and \
                    not ("returning after a clear" in note and returning) and \
                    not (key in truth["matured"] and (c["t_s"] >= truth["matured"][key] - 0.5 or "best guess" in note)):
                bad.append(f"start code {key} called new")
            elif key not in truth["start"] and key not in truth["fresh"]:
                bad.append(f"{key} was never on the car")
            if key in truth["first"] and c["t_s"] < truth["first"][key] - 0.5 and "best guess" not in note:
                bad.append(f"{key} captured at {c['t_s']}, before it appeared ({truth['first'][key]:.1f})")
            ft = w.first_t.get(key)
            for k in returning:   # first read against a start list read after an unread clear: must say so
                if ft in reads and readable(ft, k) and key in reads[ft][2][k] and "returning after a clear" not in note:
                    bad.append(f"{key} first read at {ft} against a {k} list read after a clear, without the note")
        if c["new_codes"] and any(f > c["t_s"] for f in late.values()) and "weren't readable yet" not in note:
            bad.append(f"capture at {c['t_s']} before a late start list ({late}) without the note")
        if not c["new_codes"]:
            t = c["t_s"]
            if not note:
                bad.append(f"capture at {t} has no new code and no note")
            elif "no stored code that explains" in note:
                bad.append(f"capture at {t}: a count rise in the sim always has its code: {note}")
            elif readable(t, "stored") and readable(t - 2.0, "stored") and not \
                    (w.base_t["stored"] is not None and w.base_t["stored"] >= t and "before this were unreadable" in note) \
                    and not (LIT_NOTE.search(note) and not reads[grid[0]][0] and reads[t][0]):
                bad.append(f"no-code capture at {t} but stored codes were readable there: {note}")
        if c["status"] == "complete" and (c.get("codes_after") or {}).get("stored") is None and not note:
            bad.append(f"capture at {c['t_s']} complete with unreadable codes and no note")
        for f in ups(c):
            for k in f.get("codes_ecu") or f.get("codes", []):
                if k not in cap_keys(c) and not (k in truth["start"] and LIT_NOTE.search(c.get("codes_note") or "")):
                    bad.append(f"followup for {k} on the capture of {cap_keys(c)}")
    for key, n in count.items():
        if n > 1:
            bad.append(f"{key} in {n} captures")
    at = [c["t_s"] for c in cs]
    if len(set(at)) < len(at):   # one file per event: two captures never share a moment
        bad.append(f"two captures at one moment: {sorted(at)}")
    for c in cs:   # a light flap is recorded once: never a light-only capture of its own and a followup on another
        for f in ups(c):
            if any(o is not c and o["t_s"] == f["t_s"] and o["reasons"] == ["check engine light came on"]
                   and not o["new_codes"] and "best guess" not in (f.get("note") or "") for o in cs):
                bad.append(f"event at {f['t_s']} is both a capture and a followup on the capture at {c['t_s']}")
    lit_on = sorted(c["t_s"] for c in cs if "check engine light came on" in c["reasons"])
    for c in cs:   # stored unreadable: a light flap after a light-on capture is a followup, not a new alert
        if lit_on and c["t_s"] > lit_on[0] and not c["new_codes"] and c["reasons"] == ["check engine light came on"] \
                and not readable(c["t_s"], "stored"):
            bad.append(f"light flap at {c['t_s']} with stored unreadable is a new capture after the light-on "
                       f"capture at {lit_on[0]}")
    if read_at is not None:   # entries settled by one stored read: 2+ of them is a split, a guess on each
        def complete(t):   # a stored list the watcher takes: readable, or non-CAN NO DATA over a known "none"
            if readable(t, "stored"):
                return True
            last = next((reads[g][2]["stored"] for g in sorted(read_at, reverse=True) if g < t and readable(g, "stored")),
                        [])
            return reads[t][2]["stored"] == capture.NODATA and reads[t][1] == 0 and not last and \
                w.base_t["stored"] is not None and w.base_t["stored"] <= t
        stored_reads = sorted(t for t in read_at if complete(t))
        groups = {}
        for c in cs:
            for e in [c] + ups(c):
                s = next((r for r in stored_reads if r >= e["t_s"]), None)
                closed = e is c and "dropped back before the codes were read" in (c.get("codes_note") or "")
                if s is not None and not closed and s - e["t_s"] < capture.CLAIM_S:   # still claiming at s
                    groups.setdefault(s, []).append((e, c))
        for s, es in groups.items():
            split = isinstance(reads[s][2]["stored"], list) and reads[s][2]["stored"] or any(c["new_codes"] and c["t_s"] == s for _, c in es)   # codes to split
            if split and len({e["t_s"] for e, _ in es}) >= 2 and any(e["t_s"] < s for e, _ in es):   # 2+ moments
                for e, c in es:
                    if e is not c and "best guess" not in (e.get("note") or ""):
                        bad.append(f"followup at {e['t_s']} settled at {s} with others, no guess note")
                    if "best guess" not in (c.get("codes_note") or ""):
                        bad.append(f"capture at {c['t_s']} settled at {s} with others, no guess note")
    def in_start_read(key):   # the only exemption: the key was in a kind's start-of-drive read itself
        return any(w.base_t[k] is not None and readable(w.base_t[k], k) and key in reads[w.base_t[k]][2][k]
                   for k in ("pending", "stored"))
    if read_at is not None:   # a late ECU's first reply: every code in it not read before is in a noted capture
        before = set()
        heard = {}
        for t in sorted(read_at):
            for k in ("pending", "stored"):
                if not readable(t, k):
                    continue
                hs = reads[t][2].get("ecus", set())
                if w.base_t[k] is not None and t > w.base_t[k] and not w.nodata_base[k]:
                    if "7E9" in hs and "7E9" not in heard.setdefault(k, set()) and heard[k]:
                        for key in reads[t][2][k]:
                            if key.startswith("7E9:") and key not in before and not in_start_read(key) and not any(
                                    key in cap_keys(c) and "didn't answer at the start" in (c.get("codes_note") or "")
                                    for c in cs):
                                bad.append(f"{key} in ECU 7E9's first reply ({k}, {t} s) without a noted capture")
                if w.base_t[k] is not None and t >= w.base_t[k]:
                    heard.setdefault(k, set()).update(hs)
            for k in ("pending", "stored"):
                if readable(t, k):
                    before |= set(reads[t][2][k])
    def in_stored_start(key):
        bt = w.base_t["stored"]
        return bt is not None and readable(bt, "stored") and key in reads[bt][2]["stored"]
    lit = [c for c in cs if LIT_NOTE.search(c.get("codes_note") or "")]
    if len(lit) > 1:   # the light coming on for start codes: one capture per drive, flaps are followups
        bad.append(f"{len(lit)} captures for start codes lighting the lamp: {[c['t_s'] for c in lit]}")
    if lit and reads[grid[0]][0]:
        bad.append(f"capture at {lit[0]['t_s']} for a start code lighting the lamp, but it was on at the start")
    if truth["lit"] is not None:   # a light-off start code lights the lamp: exactly one capture at that moment
        t_on = next(t for t in grid if t >= truth["lit"])
        at_on = [c for c in cs if c["t_s"] == t_on]
        # a captured code (a late ECU's start code, or one a shared read paired with it) may take the light as a
        # followup on its file
        fol = [f for c in cs for f in ups(c)
               if f["t_s"] == t_on and "check engine light came on" in (f.get("reason") or f.get("reasons") or "")]
        if not at_on and len(fol) == 1:
            pass
        elif len(at_on) != 1 or "check engine light came on" not in at_on[0]["reason"]:
            bad.append(f"start code lit the lamp at {t_on}: captures there {[c['reason'] for c in at_on]}")
    must = [(key, ("pending", "stored")) for key in truth["fresh"] if not in_start_read(key)] + \
        [(key, ("stored",)) for key in truth["matured"] if not in_stored_start(key)]   # its stored step is new
    for key, kinds in must:   # readable for a poll interval after its kind's baseline: must be caught, once
        for k in kinds:
            bt = w.base_t[k]
            if bt is None or w.base[k] is None:
                continue
            seen = [t for t in grid if t >= bt and readable(t, k) and key in reads[t][2][k]]
            if seen and seen[-1] - seen[0] >= capture.PENDING_EVERY_S + 2 and count.get(key, 0) != 1:
                bad.append(f"{key} readable {seen[0]:.0f}-{seen[-1]:.0f} s in {count.get(key, 0)} captures")
                break
    return bad


ORACLE_SEEDS = range(300)
LIT_NOTE = re.compile(r"(was|were) stored at the start (with the light off|; the light's state)")


def oracle_run(seed, secs=900):
    codes_at, truth = random_drive(seed, secs)
    w, read_at, dec = capture.CodeWatch(), set(), decoded(truth["noncan"])

    def timed(t):
        mil, count, c = codes_at(t)
        return mil, count, {**c, "_t": t}

    def reader(c):   # records when the watcher read stored codes (a fact about the drive, not its verdicts)
        r = dec(c)
        return lambda kinds: (set(kinds) == {"pending", "stored"} and read_at.add(c["_t"])) or r(kinds)
    cs = drive_caps(timed, secs, w, reader)
    return cs, oracle(cs, truth, w, codes_at, secs, read_at)


class RandomDrives(unittest.TestCase):
    def test_oracle_over_seeded_drives(self):
        failed, noted = {}, {"best guess": 0, "returning after a clear": 0, "didn't answer at the start": 0}
        for seed in ORACLE_SEEDS:
            cs, bad = oracle_run(seed)
            if bad:
                failed[seed] = bad
            for k in noted:
                noted[k] += any(k in (c.get("codes_note") or "") for c in cs)
        self.assertEqual(failed, {})
        self.assertTrue(noted["best guess"] >= 10 and noted["returning after a clear"] >= 3
                        and noted["didn't answer at the start"] >= 5, noted)   # the required notes are exercised

    def test_the_simulator_covers_the_hard_cases(self):
        n = {k: 0 for k in ("unreadable", "unreadable_at_0", "nodata", "nodata03", "partial", "clear", "count_rise",
                            "start_codes", "two_new", "other_ecu", "same_dtc_two_ecus", "count_not_len", "noncan",
                            "ecu_silent", "ecu_silent_at_0", "code_free_ecu", "tcm_in_pid01", "start_pending_matures",
                            "start_code_lights")}
        for seed in ORACLE_SEEDS:
            codes_at, truth = random_drive(seed)
            seen = [codes_at(t) for t in range(0, 900, 2)]
            n["unreadable"] += any(c["stored"] is None or c["pending"] is None for _, _, c in seen)
            n["unreadable_at_0"] += any(a == 0 for a, _, _ in truth["spans"])
            n["nodata"] += any(c["pending"] == capture.NODATA for _, _, c in seen)
            n["nodata03"] += any(k == "nodata03" for _, _, k in truth["spans"])
            n["partial"] += any(isinstance(c["stored"], list) and len(c["stored"]) < cnt for _, cnt, c in seen)
            n["clear"] += any(b[1] < a[1] for a, b in zip(seen, seen[1:]))
            n["count_rise"] += any(b[1] > a[1] for a, b in zip(seen, seen[1:]))
            n["start_codes"] += bool(truth["start"])
            n["two_new"] += len(truth["fresh"]) >= 2
            keys = truth["start"] | truth["fresh"]
            n["other_ecu"] += any(k.startswith("7E9:") for k in keys)
            n["same_dtc_two_ecus"] += len({k[4:] for k in keys}) < len(keys)
            n["count_not_len"] += any(len(truth["view"](t)[3]) != truth["view"](t)[1] for t in range(0, 900, 10))
            n["noncan"] += truth["noncan"]
            n["ecu_silent"] += bool(truth["silent"])
            n["ecu_silent_at_0"] += any(a == 0 for a, _ in truth["silent"])
            n["tcm_in_pid01"] += "7E9:" in truth["counted"]
            n["start_pending_matures"] += bool(truth["matured"])
            n["start_code_lights"] += truth["lit"] is not None
            n["code_free_ecu"] += "7E9" in truth["ecus"] and not any(k.startswith("7E9:") for k in keys)
        self.assertTrue(all(v >= 10 for v in n.values()), n)


if __name__ == "__main__":
    unittest.main()


class AdapterOutageRound4(unittest.TestCase):
    """Review round 4: #2 the outage window starts at the last full code read; #4 drive_watch stays on through
    a long outage while the logger is alive and retrying; #6 a capture's after-window counts only logged
    seconds and names the gap."""

    def test_the_resume_note_gets_the_last_full_code_read(self):
        w, seen = capture.CodeWatch(), []
        empty = R({"pending": [], "stored": []})
        for t in (0.0, 2.0, 30.0, 32.0):   # start read, then the 30 s poll
            w.pid01(False, 0, t, empty)
            w.poll(t, empty)
        evs = w.resume(70.0, False, 0, R({"pending": ["P0302"], "stored": []}),
                       lambda last: seen.append(last) or f"window from {last}")
        self.assertEqual(seen, [30.0])     # not the pause (say 50 s), not the start
        self.assertEqual([e["note"] for e in evs if e["action"] == "new"], ["window from 30.0"])

    def test_drive_watch_stays_on_while_the_logger_is_paused(self):
        import subprocess
        import threading
        import time as _t
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "2026-12-02_test_drive.csv"
            log.write_text("t_s,wall,rpm,coolant_C\n", encoding="utf-8")
            p = subprocess.Popen([sys.executable, str(ROOT / "tools" / "drive_watch.py"), str(log), "--watch",
                                  "stall=1", "end=2", "poll=0.2"],
                                 stdout=subprocess.PIPE, text=True, env={**os.environ, "CAR_DIAG_VOICE": "0"})
            try:
                for i in range(3):
                    with log.open("a") as f:
                        f.write(f"{i},12:00:0{i},800,90\n")
                    _t.sleep(0.4)
                stop = threading.Event()

                def beat():   # the logger's lost branch: one heartbeat per retry
                    while not stop.is_set():
                        capture.mark_paused(log, "12:00:03")
                        stop.wait(0.5)
                th = threading.Thread(target=beat)
                th.start()
                _t.sleep(5)    # the outage: no rows for well over end=2
                capture.write_codes_off(log, "12:00:03", "couldn't read the codes after the adapter came back")
                _t.sleep(1)
                alive = p.poll() is None
                stop.set()
                th.join()
                old = _t.time() - capture.PAUSED_FRESH_S - 1   # the logger died: its heartbeat goes stale
                os.utime(capture.paused_path(log), (old, old))
                try:
                    out = p.communicate(timeout=15)[0]
                except subprocess.TimeoutExpired:
                    p.kill()
                    out = "NOT ENDED\n" + p.communicate()[0]
            finally:
                if p.poll() is None:
                    p.kill()
        self.assertTrue(alive, out)
        self.assertIn("the adapter isn't answering and the logger keeps retrying", out)
        self.assertIn("ALERT code watch off from 12:00:03", out)   # said after a 5 s outage (end=2)
        self.assertLess(out.index("code watch off"), out.index("\nENDED "))

    def test_the_after_window_counts_only_logged_seconds_and_names_the_gap(self):
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "logs" / "2026-12-02_test_drive_1200.csv"
            log.parent.mkdir()
            ts = [i * 0.5 for i in range(0, 400) if not 50 <= i * 0.5 < 62]   # no rows 50-62 s (outage)
            log.write_text("t_s,wall,rpm\n" + "".join(f"{t},12:00:00,800\n" for t in ts), encoding="utf-8")
            rec = capture.Recorder(log, triggers=capture.load_triggers())
            rec.code_event({"reasons": ["new pending code P0301"], "new_codes": ["P0301"], "before": {},
                            "after": {}, "action": "new", "item": 1}, {"t_s": 40.0, "wall": "12:00:40"})
            c = capture.fill(capture.captures_for(log)[0], log, final=True)
        self.assertEqual(c["status"], "complete")
        self.assertAlmostEqual(c["after_logged_s"], 60 - 12.5, delta=0.6)
        self.assertRegex(c["note"], r"No rows for 1[23] s during an adapter outage \(50–62 s\)")


class AdapterOutageRound5(unittest.TestCase):
    """Review round 5: #2 "may be old" only when no read start list shows the code is new; #3 a gap before the
    trigger is named as a gap, not as logging starting late."""

    def test_a_code_new_against_the_other_kinds_start_list_is_not_maybe_old(self):
        w = capture.CodeWatch()
        start = R({"pending": None, "stored": []})   # pending start list unreadable, stored read (empty)
        for t in (0.0, 2.0):
            w.pid01(False, 0, t, start)
            w.poll(t, start)
        evs = w.resume(20.0, True, 1, R({"pending": ["7E8:P0302"], "stored": ["7E8:P0302"]}), "N")
        new = [e for e in evs if e["action"] == "new"]
        self.assertEqual(len(new), 1)
        self.assertNotIn(capture.NOTE_NOBASE_OUTAGE, new[0]["note"])
        # only in the unread kind: nothing shows it's new, so it is noted
        w = capture.CodeWatch()
        for t in (0.0, 2.0):
            w.pid01(False, 0, t, start)
            w.poll(t, start)
        evs = w.resume(20.0, False, 0, R({"pending": ["7E8:P0302"], "stored": []}), "N")
        self.assertIn(capture.NOTE_NOBASE_OUTAGE, [e for e in evs if e["action"] == "new"][0]["note"])

    def test_a_gap_before_the_trigger_is_not_a_late_start(self):
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "logs" / "2026-12-02_test_drive_1200.csv"
            log.parent.mkdir()
            ts = [i * 0.5 for i in range(0, 400) if not 20 <= i * 0.5 < 32]   # no rows 20-32 s
            log.write_text("t_s,wall,rpm\n" + "".join(f"{t},12:00:00,800\n" for t in ts), encoding="utf-8")
            rec = capture.Recorder(log, triggers=capture.load_triggers())
            rec.code_event({"reasons": ["new pending code P0301"], "new_codes": ["P0301"], "before": {},
                            "after": {}, "action": "new", "item": 1}, {"t_s": 60.0, "wall": "12:01:00"})
            c = capture.fill(capture.captures_for(log)[0], log, final=True)
        self.assertNotIn("Logging started", c["note"])
        self.assertRegex(c["note"], r"No rows for 1[23] s during an adapter outage \(20–32 s\)")
        self.assertAlmostEqual(c["before_logged_s"], 60 - 12.5, delta=0.6)
