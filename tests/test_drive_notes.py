"""tools/drive_notes.py: remark polarity (what --apply may write), midnight-crossing drives, --log paths,
and scorecard fill-obd keeping the drive notes. All offline: synthetic notes/logs, no audio, no adapter."""
import contextlib
import csv
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import drive_notes as dn  # noqa: E402
import scorecard  # noqa: E402

FUSION = ROOT / "examples" / "2012-ford-fusion"
FIELDS = ["wall", "audio_s", "end_s", "text", "label", "checks", "polarity", "kind"]


def quiet(fn, *a, **k):
    with contextlib.redirect_stdout(io.StringIO()):
        return fn(*a, **k)


def write_notes(path, remarks, polarity_from_csv=None):
    """remarks: [(wall, text)] classified the way transcribe does (or with a forced CSV polarity)."""
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        for wall, text in remarks:
            label, checks, pol, kind = dn.classify(text)
            w.writerow({"wall": wall, "audio_s": 0, "end_s": 0, "text": text, "label": label,
                        "checks": " ".join(checks), "polarity": polarity_from_csv or pol, "kind": kind})
    return path


def write_log(path, start_sod, secs, mph=0.0):
    """A plain drive log, one row a second from start_sod (wraps past midnight like the real logger)."""
    with open(path, "w", newline="", encoding="utf-8") as f:
        f.write("t_s,wall,rpm,speed_kph,throttle_pct\n")
        for i in range(secs):
            f.write(f"{i}.0,{dn.s_to_hms(start_sod + i)},750,{mph / dn.MPH:.1f},15\n")
    return path


def card(statuses):
    sc = {"vehicle": {}, "listing": {}, "checks": [scorecard.new_check(r) for r in scorecard.STANDARD_CHECKS]}
    for c in sc["checks"]:
        if c["id"] in statuses:
            c["status"], c["value"], c["detail"] = statuses[c["id"]], None, ""
    return sc


class Polarity(unittest.TestCase):
    """#46: word boundaries and negation. Unclear must never come out 'ok'."""

    def test_issue_words_need_a_word_start(self):
        self.assertEqual(dn.polarity("Transmission feels smooth"), "ok")   # "miss" inside "transmission"
        self.assertNotEqual(dn.polarity("human voice on the radio"), "issue")  # "hum" inside "human"

    def test_negated_praise_is_an_issue(self):
        for t in ("AC not working", "shifts are not smooth", "steering not right", "Steering doesn't feel right",
                  "radio doesn't work", "the brakes aren't great"):
            self.assertEqual(dn.polarity(t), "issue", t)

    def test_negated_complaint_is_ok(self):
        for t in ("no clunk", "didn't hear any clunk", "Brakes good, no pulsing", "no problems",
                  "never stalled", "without any hesitation"):
            self.assertEqual(dn.polarity(t), "ok", t)

    def test_complaints_stay_issues(self):
        for t in ("clunk over that bump", "pulls left", "idle feels rough", "it's missing at idle", "slipping"):
            self.assertEqual(dn.polarity(t), "issue", t)

    def test_unclear_negation_is_never_ok(self):
        for t in ("not sure about the brakes", "brakes feel fine, not sure about the steering",
                  "AC isn't blowing cold", "heater doesn't blow hot"):
            self.assertNotEqual(dn.polarity(t), "ok", t)

    def test_csv_and_text_must_agree_before_ok(self):
        self.assertEqual(dn.safe_polarity({"text": "AC not working", "polarity": "ok"}), "issue")  # old notes file
        self.assertEqual(dn.safe_polarity({"text": "AC works", "polarity": "neutral"}), "neutral")  # hand-set
        self.assertEqual(dn.safe_polarity({"text": "AC works", "polarity": "ok"}), "ok")


HEDGED_PRAISE = [
    "the AC barely works", "shifts are far from smooth", "AC hardly works", "the shifts are anything but smooth",
    "the transmission is far from smooth", "brakes less than perfect", "the transmission lacks smoothness",
    "AC was fine until it got warm", "the transmission used to be smooth", "the radio works sometimes",
    "AC works only on high", "the AC is neither cold nor working", "is the transmission smooth?",
    "the transmission should be smooth", "hard to say, the steering feels fine", "steering fine, I think",
    "shifts kind of smooth", "steering mostly fine", "the brakes are fine but the AC isn't",
]


class HedgedPraise(unittest.TestCase):
    """Review of #46: ok is an allowlist (plain, unhedged praise in the clause about the check)."""

    def test_hedged_praise_is_never_ok(self):
        for t in HEDGED_PRAISE:
            self.assertNotEqual(dn.polarity(t), "ok", t)
            for cid in dn.classify(t)[1] or ["electrics_ac"]:
                self.assertNotEqual(dn.check_polarity(t, cid), "ok", (t, cid))

    def test_praise_attaches_only_to_its_own_clause(self):
        t = "the brakes are fine but the AC isn't"
        self.assertNotEqual(dn.check_polarity(t, "electrics_ac"), "ok")
        t = "clunk over the bump, transmission smooth"
        self.assertEqual(dn.check_polarity(t, "steering_suspension"), "issue")
        self.assertNotEqual(dn.check_polarity(t, "trans_shifts"), "ok")  # every clause must be plain praise

    def test_plain_praise_still_ok(self):
        for t, cid in (("Transmission feels smooth", "trans_shifts"), ("AC works", "electrics_ac"),
                       ("shifts feel smooth", "trans_shifts"), ("no clunk", "steering_suspension")):
            self.assertEqual(dn.check_polarity(t, cid), "ok", t)

    def test_common_complaints_are_issues(self):
        for t in ("AC isn't blowing cold", "AC blows warm", "not shifting", "won't shift", "wheel shakes",
                  "dies at idle"):
            self.assertEqual(dn.polarity(t), "issue", t)


# Round-2 review of #46: phrasings a hedge list would miss. OK is a template match, so all stay neutral.
UNTEMPLATED = [
    "the seller says the AC is fine", "shifts are smooth for the most part", "steering is fine on smooth roads",
    "the AC might be fine", "the AC could be fine", "the AC must be fine", "the AC is supposedly fine",
    "the AC is apparently fine", "the AC looks fine", "the AC appears fine", "the AC is great in theory",
    "AC is fine-ish", "AC is good enough", "AC usually fine", "AC generally fine", "AC fine overall",
    "AC is fine most days", "shifts fine at low speed", "transmission smooth on the highway", "AC fine in the front",
    "AC works on driver side", "the AC is good, relatively", "transmission fine, 2nd gear aside",
    "transmission fine besides the 2-3 shift", "shifting is fine as long as you baby it", "the AC is fine now",
    "the AC is fine again", "the AC finally works", "AC works now that it's recharged", "the AC was fine yesterday",
    "AC worked fine", "the AC is fine I suppose", "AC fine I reckon", "AC fine I'd guess", "AC fine, idk",
    "AC fine lol", "transmission fine as far as I can tell", "transmission seems smooth to me",
]
# Round-3 review: a negated complaint passes only with a plain ending, a fixed noun or "at all"/"whatsoever".
NEGATED_TRAILING = [
    "no clunk usually", "no clunk mostly", "no clunk hopefully", "no clunk sometimes", "no clunk anymore",
    "no clunk until", "no slipping cold", "no slipping initially", "never slips usually", "no smoke hopefully",
    "no smoke today", "no shudder supposedly", "no hesitation apparently", "no hard shifts usually",
    "didn't hear any clunk mostly", "didn't feel any slipping initially", "had no clunk before", "no clunk-ish",
    "no warning lights mostly", "no slipping, usually",
]
NEW_COMPLAINTS = [
    "AC quit", "radio stopped working", "AC stopped", "AC is out", "AC is weak", "brakes are mushy",
    "steering is loose", "steering is heavy", "shifts late", "window stuck", "heater blows cold", "heater is cold",
    "AC ain't cold",
]
PLAIN_PRAISE = [
    ("transmission feels smooth", "trans_shifts"), ("shifts are smooth", "trans_shifts"),
    ("AC works great", "electrics_ac"), ("the AC is fine", "electrics_ac"), ("the AC blows cold", "electrics_ac"),
    ("AC is ice cold", "electrics_ac"), ("heater is hot", "electrics_ac"), ("the heater blows warm", "electrics_ac"),
    ("brakes feel solid", "brakes"), ("brakes are firm", "brakes"), ("brakes stop straight", "brakes"),
    ("brakes good", "brakes"), ("it's okay", "brakes"), ("no problems", "brakes"),
]


class TemplateOk(unittest.TestCase):
    def test_untemplated_praise_is_neutral(self):
        for t in UNTEMPLATED:
            self.assertNotEqual(dn.polarity(t), "ok", t)
            for cid in dn.classify(t)[1]:
                self.assertNotEqual(dn.check_polarity(t, cid), "ok", (t, cid))

    def test_plain_praise_passes(self):
        for t, cid in PLAIN_PRAISE:
            self.assertEqual(dn.check_polarity(t, cid), "ok", t)

    def test_praise_words_are_per_part(self):
        self.assertNotEqual(dn.check_polarity("the AC is warm", "electrics_ac"), "ok")
        self.assertNotEqual(dn.check_polarity("heater is cold", "electrics_ac"), "ok")

    def test_negated_complaint_with_trailing_word_is_neutral(self):
        for t in NEGATED_TRAILING:
            self.assertNotEqual(dn.polarity(t), "ok", t)
            for cid in dn.classify(t)[1]:
                self.assertNotEqual(dn.check_polarity(t, cid), "ok", (t, cid))

    def test_negated_complaint_plain_forms_pass(self):
        for t, cid in (("no clunk", "steering_suspension"), ("no clunks", "steering_suspension"),
                       ("no hard shifts", "trans_shifts"), ("no warning lights at all", "electrics_ac"),
                       ("no clunk whatsoever", "steering_suspension"), ("didn't hear any clunk", "steering_suspension")):
            self.assertEqual(dn.check_polarity(t, cid), "ok", t)

    def test_new_complaints_are_issues(self):
        for t in NEW_COMPLAINTS:
            self.assertEqual(dn.polarity(t), "issue", t)
            for cid in dn.classify(t)[1]:
                self.assertEqual(dn.check_polarity(t, cid), "issue", (t, cid))
        self.assertNotEqual(dn.polarity("stopped at a light"), "issue")

    def test_brakes_topic_alone(self):
        self.assertEqual(dn.classify("brakes feel solid")[1], ["brakes"])
        self.assertEqual(dn.check_polarity("brakes feel solid", "brakes"), "ok")
        self.assertEqual(dn.check_polarity("brakes fine apart from the noise", "brakes"), "issue")


# PR #72 review: a part-bound complaint word (stuck, heavy, late, pull, stopped) is an issue only when it is tied
# to a part in the same clause. Ordinary narration about traffic, the lot, time or the car stopping stays neutral.
NOT_ISSUES = [
    ("Hard brake. It stopped.", "brakes"), ("Brakes good, stuck in traffic", "brakes"),
    ("shifts smooth, heavy traffic", "trans_shifts"), ("shifts smooth, running late", "trans_shifts"),
    ("Steering is fine, pulling out of the lot", "steering_suspension"),
    ("brakes fine, pulled over", "brakes"), ("steering fine, got stuck behind a truck", "steering_suspension"),
    ("shifts smooth, late for work", "trans_shifts"), ("brakes fine, heavy rain", "brakes"),
    ("the steering was fine and then we got stuck", "steering_suspension"),
]
# Re-review of PR #72: complaint words that are also narration ("dead stop", "phone died", "loose gravel") in a
# clause that names no part. Such a clause may stop an ok, but it never warns a check named elsewhere.
LOOSE_NARRATION = [t for t, _ in NOT_ISSUES[:5]] + [
    "Hard brake, dead stop", "Brakes good, came to a dead stop", "Brakes fine, phone died",
    "shifts smooth, signal is weak", "Steering fine, loose gravel", "Steering fine, the kid is loud",
    "brakes good, the light went out", "shifts smooth, sticking to the speed limit", "brakes good, clicking the blinker",
]
# True complaints with the part in the same clause: each warns its check.
TIED_COMPLAINTS = [
    ("brakes are weak", "brakes"), ("the AC quit", "electrics_ac"), ("steering is loose", "steering_suspension"),
    ("clicking when turning", "steering_suspension"), ("brakes grinding", "brakes"),
    ("transmission slipping", "trans_shifts"), ("it pulls to the right when braking", "brakes"),
    ("the radio is dead", "electrics_ac"), ("the AC went out", "electrics_ac"),
]
PART_BOUND_ISSUES = [
    ("brakes are pulling", "brakes"), ("pulls to the left", "steering_suspension"),
    ("it pulls to the right when braking", "brakes"), ("it pulls to the right when braking", "steering_suspension"),
    ("Brakes. Pulls to the left.", "brakes"), ("Steering, pulls to the right", "steering_suspension"),
    ("transmission is stuck", "trans_shifts"), ("transmission stuck in second gear", "trans_shifts"),
    ("shift was late", "trans_shifts"), ("the 2-3 shift is late", "trans_shifts"), ("shifts late", "trans_shifts"),
    ("steering feels heavy", "steering_suspension"), ("steering is heavy", "steering_suspension"),
    ("window stuck", "electrics_ac"), ("driver window is stuck down", "electrics_ac"), ("AC stopped", "electrics_ac"),
    ("the radio stopped", "electrics_ac"), ("pulls when braking", "brakes"),
]


class PartBoundComplaints(unittest.TestCase):
    def test_narration_is_not_an_issue(self):
        for t, cid in NOT_ISSUES:
            self.assertNotEqual(dn.polarity(t), "issue", t)
            for c in set(dn.classify(t)[1]) | {cid}:
                self.assertNotEqual(dn.check_polarity(t, c), "issue", (t, c))

    def test_part_bound_words_tied_to_a_part_are_issues(self):
        for t, cid in PART_BOUND_ISSUES:
            self.assertEqual(dn.polarity(t), "issue", t)
            self.assertIn(cid, dn.classify(t)[1], t)
            self.assertEqual(dn.check_polarity(t, cid), "issue", (t, cid))

    def test_tied_word_is_an_issue_only_for_its_own_part(self):
        self.assertEqual(dn.check_polarity("steering heavy, shifts smooth", "steering_suspension"), "issue")
        self.assertNotEqual(dn.check_polarity("steering heavy, shifts smooth", "trans_shifts"), "issue")
        self.assertEqual(dn.check_polarity("steering heavy when braking", "steering_suspension"), "issue")
        self.assertNotEqual(dn.check_polarity("steering heavy when braking", "brakes"), "issue")

    def test_negated_part_bound_word(self):
        self.assertEqual(dn.check_polarity("no pulling", "steering_suspension"), "neutral")  # names no part
        self.assertNotEqual(dn.check_polarity("steering isn't heavy", "steering_suspension"), "issue")


class ApplyAndMidnight(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "logs").mkdir()

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def run_apply(self, remarks, start_sod=10 * 3600, secs=300, statuses=None, csv_pol=None, log_arg=None):
        log = write_log(self.tmp / "logs" / "2026-12-01_test_drive.csv", start_sod, secs)
        notes = write_notes(self.tmp / "logs" / "notes.csv", remarks, csv_pol)
        (self.tmp / "scorecard.json").write_text(json.dumps(card(statuses or {})), encoding="utf-8")
        res = quiet(dn.analyze, str(self.tmp), str(notes), log_arg, "none", True)
        sc = json.loads((self.tmp / "scorecard.json").read_text(encoding="utf-8"))
        return res, scorecard.check_map(sc), sc, log

    def test_apply_never_passes_a_negated_praise(self):
        """#46: "AC not working" (even from an old notes file that says ok) → warn, never pass."""
        _, C, _, _ = self.run_apply([("10:01:00", "AC not working")], statuses={"electrics_ac": "pending"},
                                    csv_pol="ok")
        self.assertEqual(C["electrics_ac"]["status"], "warn")

    def test_apply_never_passes_hedged_praise(self):
        """Review of #46 end to end: hedged praise leaves pending checks pending (even if the file says ok)."""
        remarks = [(f"10:0{i // 6}:{i % 6}0", t) for i, t in enumerate(HEDGED_PRAISE)]
        ids = ("electrics_ac", "trans_shifts", "brakes", "steering_suspension")
        for csv_pol in (None, "ok"):
            _, C, _, _ = self.run_apply(remarks, statuses={c: "pending" for c in ids}, csv_pol=csv_pol)
            for c in ids:
                self.assertNotEqual(C[c]["status"], "pass", (csv_pol, c, C[c]))

    def test_apply_never_passes_untemplated_praise(self):
        remarks = [(f"10:0{i // 6}:{i % 6}0", t) for i, t in enumerate(UNTEMPLATED)]
        ids = ("electrics_ac", "trans_shifts", "brakes", "steering_suspension")
        _, C, _, _ = self.run_apply(remarks, statuses={c: "pending" for c in ids})
        for c in ids:
            self.assertNotEqual(C[c]["status"], "pass", (c, C[c]))

    def test_apply_never_passes_negated_complaint_with_trailing_word(self):
        remarks = [(f"10:0{i // 6}:{i % 6}0", t) for i, t in enumerate(NEGATED_TRAILING)]
        ids = ("trans_shifts", "steering_suspension", "leaks", "electrics_ac")
        _, C, _, _ = self.run_apply(remarks, statuses={c: "pending" for c in ids})
        for c in ids:
            self.assertNotEqual(C[c]["status"], "pass", (c, C[c]))

    def test_apply_brakes_complaint_after_praise_warns(self):
        _, C, _, _ = self.run_apply([("10:01:00", "brakes fine apart from the noise")], statuses={"brakes": "pending"})
        self.assertEqual(C["brakes"]["status"], "warn")

    def test_apply_narration_never_warns(self):
        """PR #72 review: traffic, lot and time talk on --apply leaves each check as it was (or passes it)."""
        ids = ("brakes", "trans_shifts", "steering_suspension")
        for t, cid in NOT_ISSUES[:5]:
            _, C, _, _ = self.run_apply([("10:01:00", t)], statuses={c: "pending" for c in ids})
            for c in ids:
                self.assertNotEqual(C[c]["status"], "warn", (t, c, C[c]))

    def test_apply_loose_narration_never_warns(self):
        """Re-review of PR #72: a complaint clause naming no part never warns; checks it shares a remark with
        stay pending (it only blocks their ok)."""
        ids = ("brakes", "trans_shifts", "steering_suspension", "electrics_ac", "leaks")
        for t in LOOSE_NARRATION:
            _, C, _, _ = self.run_apply([("10:01:00", t)], statuses={c: "pending" for c in ids})
            for c in ids:
                self.assertEqual(C[c]["status"], "pending", (t, c, C[c]))

    def test_apply_tied_complaints_warn(self):
        for t, cid in TIED_COMPLAINTS:
            _, C, _, _ = self.run_apply([("10:01:00", t)], statuses={cid: "pending"})
            self.assertEqual(C[cid]["status"], "warn", (t, C[cid]))

    def test_apply_engine_died_warns_nothing_it_has_no_check(self):
        """"engine died at the light" is a complaint (the notes say issue), but drive_notes has no engine check."""
        self.assertEqual(dn.polarity("engine died at the light"), "issue")
        ids = ("brakes", "trans_shifts", "steering_suspension", "electrics_ac", "leaks")
        _, C, _, _ = self.run_apply([("10:01:00", "engine died at the light")], statuses={c: "pending" for c in ids})
        self.assertEqual({C[c]["status"] for c in ids}, {"pending"})

    def test_apply_part_bound_complaint_warns(self):
        for t, cid in (("brakes are pulling", "brakes"), ("transmission is stuck", "trans_shifts"),
                       ("steering feels heavy", "steering_suspension"), ("Brakes. Pulls to the left.", "brakes")):
            _, C, _, _ = self.run_apply([("10:01:00", t)], statuses={cid: "pending"})
            self.assertEqual(C[cid]["status"], "warn", (t, C[cid]))

    def test_apply_smooth_transmission_is_not_a_warning(self):
        _, C, _, _ = self.run_apply([("10:01:00", "Transmission feels smooth")],
                                    statuses={"trans_shifts": "pending"})
        self.assertEqual((C["trans_shifts"]["status"], C["trans_shifts"]["value"]), ("pass", "driver: OK"))

    def test_apply_unclear_remark_leaves_pending(self):
        _, C, _, _ = self.run_apply([("10:01:00", "brakes feel fine, not sure about the steering")],
                                    statuses={"steering_suspension": "pending"})
        self.assertEqual(C["steering_suspension"]["status"], "pending")

    def test_note_after_midnight_is_in_the_log(self):
        """#51: log 23:58 → 00:03, remark at 00:01:00 is inside the log and annotates the 00:01:00 row."""
        res, _, _, log = self.run_apply([("23:59:00", "idle"), ("00:01:00", "clunk over that bump")],
                                        start_sod=23 * 3600 + 58 * 60, secs=300)
        self.assertTrue(all(r["in_log"] for r in res), res)
        self.assertEqual([r["wall"] for r in res], ["23:59:00", "00:01:00"])
        with open(log.with_name(log.stem + "_annotated.csv"), encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        noted = {r["wall"]: r["note"] for r in rows if r["note"]}
        self.assertEqual(noted, {"23:59:00": "idle", "00:01:00": "clunk over that bump"})

    def test_midnight_log_times_are_monotonic_without_t_s(self):
        p = self.tmp / "old.csv"
        p.write_text("wall,rpm\n23:59:59,700\n00:00:00,700\n00:00:01,700\n", encoding="utf-8")
        w = [r["w"] for r in dn.load_log(p)]
        self.assertEqual(w, sorted(w))
        self.assertEqual(w[-1] - w[0], 2)

    def test_log_relative_to_vehicle_dir(self):
        """#52: --log logs/<file> from another cwd resolves against the vehicle dir."""
        res, _, _, _ = self.run_apply([("10:01:00", "idle")], log_arg="logs/2026-12-01_test_drive.csv")
        self.assertTrue(res[0]["in_log"])

    def test_missing_log_still_exits(self):
        notes = write_notes(self.tmp / "n.csv", [("10:00:00", "idle")])
        with self.assertRaises(SystemExit):
            quiet(dn.analyze, str(self.tmp), str(notes), "logs/nope.csv", "none", False)


class FillObdKeepsNotes(unittest.TestCase):
    """#45: fill-obd --log rebuilds the log-derived drive keys but keeps drive_notes' remarks."""

    def test_notes_survive_fill_obd(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            shutil.copytree(FUSION / "scans", tmp / "scans")
            shutil.copytree(FUSION / "logs", tmp / "logs", ignore=shutil.ignore_patterns("*leak*", "*cruise*"))
            sc = card({})
            notes = [{"wall": "16:40:00", "text": "clunk over that bump", "polarity": "issue"}]
            sc["drive"] = {"notes": notes, "notes_file": "n.csv", "lambda_cruise": [9.9, 9.9]}  # stale log key
            (tmp / "scorecard.json").write_text(json.dumps(sc), encoding="utf-8")
            args = mock.Mock(dir=str(tmp), scan=None, log=str(tmp / "logs" / "2026-12-01_test_drive.csv"))
            quiet(scorecard.cmd_fill_obd, args)
            d = json.loads((tmp / "scorecard.json").read_text(encoding="utf-8"))["drive"]
            self.assertEqual(d["notes"], notes)
            self.assertEqual(d["notes_file"], "n.csv")
            self.assertEqual(d["log"], "logs/2026-12-01_test_drive.csv")
            self.assertNotEqual(d.get("lambda_cruise"), [9.9, 9.9])  # log keys come from the new log only
        finally:
            shutil.rmtree(tmp)


if __name__ == "__main__":
    unittest.main()
