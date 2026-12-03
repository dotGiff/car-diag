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

    def sleep(self, s):
        self.t += s


class FakeCar:
    """Answers like an engine ECU on CAN. scenario(t) -> dict(mil, count, stored, pending, garble=set of modes).
    Every command advances the clock 0.12 s (so a row takes ~0.25-0.5 s, like the real logger)."""

    def __init__(self, clock, scenario):
        self.clock, self.scenario, self.sent, self.t0 = clock, scenario, [], clock.t

    def state(self):
        s = {"mil": False, "count": 0, "stored": [], "pending": [], "garble": set(), "partial": set()}
        s.update(self.scenario(self.clock.t - self.t0))
        return s

    def cmd(self, c, wait=5.0):
        self.sent.append(c)
        if hasattr(self, "when"):
            self.when.append(self.clock.t - self.t0)
        self.clock.t += 0.12
        if c.startswith("AT"):
            return ["OK"]
        s = self.state()
        if c in ("03", "07"):
            mode = "stored" if c == "03" else "pending"
            if c in s["garble"]:
                return ["CAN ERROR"]
            codes = s[mode]
            if c in s["partial"]:  # count byte promises more than arrived (lost frames)
                return [f"7E8 04 {0x43 if c == '03' else 0x47:02X} {len(codes) + 1:02X} " +
                        " ".join(f"{b:02X}" for b in dtc_bytes(codes[0]))] if codes else ["7E8 03 43 02 01"]
            body = [0x43 if c == "03" else 0x47, len(codes)] + [b for x in codes for b in dtc_bytes(x)]
            return can_frames(body)
        if c.startswith("01"):
            pids = [int(c[i:i + 2], 16) for i in range(2, len(c), 2)]
            body = [0x41]
            for p in pids:
                if p in (0x00, 0x20, 0x40):
                    if p != 0x00:
                        return ["NO DATA"]
                    bits = sum(1 << (32 - x) for x in SUPPORTED)
                    body += [p] + list(bits.to_bytes(4, "big"))
                elif p == 0x01:
                    body += [1, (0x80 if s["mil"] else 0) | s["count"], 0x07, 0xE5, 0x00]
                elif p == 0x05:
                    body += [5, 130]
                elif p == 0x0C:
                    body += [0x0C, 0x0C, 0x80]
                elif p == 0x0D:
                    body += [0x0D, 80]
            return can_frames(body)
        return ["?"]

    def close(self):
        pass


def run_drive(vdir, scenario, secs=300, name="test_drive_1200"):
    """obd_log.main() on the fake car for `secs` fake seconds. Returns (csv path, car)."""
    clock = Clock()
    car = FakeCar(clock, scenario)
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

    def test_codes_are_read_only_at_start_and_on_change(self):
        _, car = run_drive(self.v, misfire_at(120))
        self.assertEqual(sum(1 for c in car.sent if c == "03"), 2)  # baseline + the change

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
        self.assertEqual(sum(1 for c in car.sent if c == "03"), 1)  # 03 only at the start
        # 07 polls ride on slow rows only (the request right before is the slow-group Mode 01 one)
        for i, c in enumerate(car.sent):
            if c == "07" and i > 0 and car.sent[i - 1] != "07":
                self.assertTrue(car.sent[i - 1].startswith("0101"), car.sent[i - 1])

    def test_non_drive_logs_take_no_captures_and_read_no_codes(self):
        log, car = run_drive(self.v, misfire_at(120), name="warm_idle")
        self.assertEqual(caps(log), [])
        self.assertNotIn("03", car.sent)
        self.assertIn("dtc_mil", log.read_text(encoding="utf-8").splitlines()[0])  # PID 01 still logged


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
        with mock.patch("drive_watch.pu.speak") as sp, contextlib.redirect_stdout(out):
            for c in seen.new():
                w.capture(c)
            for c in seen.new():  # second poll: nothing again
                w.capture(c)
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("ALERT "))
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
        self.assertIsNone(w.pid01(False, 0, 0, reads(capture._codes(["NO DATA"]), [])))
        self.assertIsNone(w.poll(31, reads(["P0301"], [])))  # first clean read is the pending baseline

    def test_non_can_baseline_needs_two_matching_no_data_reads(self):
        w = capture.CodeWatch()
        w.pid01(False, 0, 0, reads(capture.NODATA, []))
        self.assertIsNone(w.poll(31, reads(["P0301"], [])))   # one NO DATA isn't a baseline: P0301 is old
        w = capture.CodeWatch()
        w.pid01(False, 0, 0, reads(capture.NODATA, []))
        w.poll(31, reads(capture.NODATA, []))                 # twice: the baseline is "none"
        ev = w.poll(62, reads(["P0301"], []))
        self.assertEqual(ev["new_codes"], ["P0301"])

    def test_no_data_never_replaces_a_known_list(self):
        w = capture.CodeWatch()
        w.pid01(False, 0, 0, reads(["P0456"], []))
        self.assertIsNone(w.poll(31, reads(capture.NODATA, [])))
        self.assertEqual(w.known["pending"], ["P0456"])        # not "gone"
        self.assertIsNone(w.poll(62, reads(["P0456"], [])))   # and not new when it's read again


class PerKindReadiness(unittest.TestCase):  # finding 2
    def test_pending_checks_run_while_stored_stays_unreadable(self):
        w = capture.CodeWatch()
        w.pid01(True, 1, 0, reads([], None))
        for t in range(2, 40, 2):
            w.pid01(True, 1, t, reads([], None))
        ev = w.poll(70, reads(["P0171"], None))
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
        ev = w.pid01(True, 2, 80, reads([], ["P0300", "P0420"]))
        self.assertTrue(any("count rose 1 → 2" in r for r in ev["reasons"]), ev)

    def test_same_code_from_two_ecus_matches_the_count(self):
        e = Ecus({"03": ["7E8 04 43 01 01 33", "7E9 04 43 01 01 33"], "07": ["7E8 02 47 00", "7E9 02 47 00"]})
        r = capture.read_codes(e)
        self.assertEqual((r["stored"], r["stored_n"]), (["P0133"], 2))
        w = capture.CodeWatch()
        w.pid01(True, 2, 0, lambda *_: capture.read_codes(e))
        self.assertEqual(w.base["stored"], {"P0133"})
        self.assertEqual(w.poll(70, reads(["P0171"], ["P0133"], 2))["new_codes"], ["P0171"])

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
            ev = {"reasons": ["new pending code P0171"], "new_codes": ["P0171"], "before": {}, "after": {}}
            fol = {"reasons": ["check engine light came on"], "new_codes": [], "before": {}, "after": {},
                   "action": "followup"}
            with open(log, "w", newline="") as f:
                w = _csv.DictWriter(f, ["t_s", "wall", "rpm"])
                w.writeheader()
                for i in range(400):
                    t = i * 0.5
                    row = {"t_s": t, "wall": (base + _dt.timedelta(seconds=t)).strftime("%H:%M:%S"), "rpm": 800}
                    w.writerow(row)
                    f.flush()
                    if i in (4, 100):
                        r.code_event(ev, row)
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
    return lambda kinds: {k: d.get(k) for k in kinds}


def watch_drive(d, codes_at, secs=700):
    """CodeWatch + Recorder driven like obd_log's loop (PID 01 + poll on every 4th row, rows every 0.5 s).
    codes_at(t) -> (mil, count, {"pending": ..., "stored": ...}). Returns capture records, start order."""
    log = Path(d) / "2026-12-02_test_drive.csv"
    w, rec = capture.CodeWatch(), capture.Recorder(log)
    with open(log, "w", encoding="utf-8") as f:
        f.write("t_s,wall,rpm\n")
        for i in range(int(secs * 2)):
            t = i * 0.5
            ev = None
            if i % 4 == 0:
                mil, count, c = codes_at(t)
                ev = w.pid01(mil, count, t, R(c)) or w.poll(t, R(c))
            wall = f"12:{int(t) // 60:02d}:{int(t) % 60:02d}"
            f.write(f"{t},{wall},800\n")
            f.flush()
            row = {"t_s": t, "wall": wall}
            if ev:
                rec.code_event(ev, row)
            rec.row(row)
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
        self.assertEqual(w.poll(70, R({"pending": ["P0171"], "stored": None}))["action"], "new")
        self.assertEqual(w.poll(610, R({"pending": ["P0171", "P0300"], "stored": None}))["action"], "new")


class NoGuessedFollowup(unittest.TestCase):  # round 2, finding 2 (p2 case 4c)
    def test_light_with_unreadable_codes_then_a_different_code_is_one_new_capture(self):
        w = capture.CodeWatch()
        w.pid01(False, 0, 0, R({"pending": [], "stored": []}))
        self.assertEqual(w.poll(31, R({"pending": ["P0301"]}))["action"], "new")
        self.assertEqual(w.pid01(True, 1, 50, R({"pending": None, "stored": None}))["action"], "hold")
        ev = w.pid01(True, 1, 55, R({"pending": ["P0301"], "stored": ["P0171"]}))
        self.assertEqual(ev["action"], "new")
        self.assertTrue(ev.get("from_hold"))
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
        w.poll(31, R({"pending": ["P0301"]}))
        self.assertEqual(w.pid01(True, 2, 50, R({"pending": None, "stored": None}))["action"], "hold")
        ev = w.pid01(True, 2, 55, R({"pending": ["P0301"], "stored": ["P0301", "P0456"]}))
        self.assertEqual(ev["action"], "followup")
        self.assertTrue(ev.get("from_hold"))

    def test_never_readable_is_its_own_unresolved_capture(self):
        w = capture.CodeWatch()
        w.pid01(False, 0, 0, R({"pending": [], "stored": []}))
        w.poll(31, R({"pending": ["P0301"]}))
        evs = [w.pid01(True, 1, 50, R({"pending": None, "stored": None}))]
        for t in range(55, 120, 5):
            evs.append(w.pid01(True, 1, t, R({"pending": None, "stored": None})))
        evs = [e for e in evs if e]
        self.assertEqual([e["action"] for e in evs], ["hold", "new"])
        self.assertTrue(evs[1].get("from_hold"))
        self.assertIn("unreadable", evs[1]["note"])
        self.assertIsNone(evs[1]["after"]["stored"])


class OneCodeOneCapture(unittest.TestCase):  # round 2, finding 3 (p3 C1/C2)
    def test_count_rise_then_light_with_the_code_fills_the_first_capture(self):
        w = capture.CodeWatch()
        w.pid01(False, 0, 0, R({"pending": [], "stored": []}))
        self.assertEqual(w.pid01(False, 1, 10, R({"pending": None, "stored": None}))["action"], "new")
        ev = w.pid01(True, 1, 15, R({"pending": [], "stored": ["P0300"]}))
        self.assertEqual(ev["action"], "update")
        self.assertEqual(ev["new_codes"], ["P0300"])
        self.assertIn("check engine light came on", ev["reasons"])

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


if __name__ == "__main__":
    unittest.main()
