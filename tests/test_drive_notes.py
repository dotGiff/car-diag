"""tools/drive_notes.py: per-check suggestions (the tool suggests, Claude decides), --apply saving remarks without
setting checks, `decide` / `pending`, midnight-crossing drives, --log paths, and scorecard fill-obd keeping the drive
notes and decisions. All offline: synthetic notes/logs, no audio, no adapter."""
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


# Every phrase three review rounds saw falsely warn: the suggestion for the named check is neutral or ok.
REVIEW_PHRASES = [
    ("Hard brake, dead stop", "brakes"), ("Brakes fine, phone died", "brakes"),
    ("shifts smooth, signal is weak", "trans_shifts"), ("Steering fine, loose gravel", "steering_suspension"),
    ("Steering fine, the kid is loud", "steering_suspension"), ("brakes good, the light went out", "brakes"),
    ("shifts smooth, sticking to the speed limit", "trans_shifts"), ("brakes good, clicking the blinker", "brakes"),
    ("Hard brake. It stopped.", "brakes"), ("Brakes good, stuck in traffic", "brakes"),
    ("shifts smooth, heavy traffic", "trans_shifts"), ("shifts smooth, running late", "trans_shifts"),
    ("Steering is fine, pulling out of the lot", "steering_suspension"),
]
# Real complaints: each must still suggest issue for its check (pronoun carry-over, per-part words).
REAL_COMPLAINTS = [
    ("Brakes. They're grinding.", "brakes"), ("brakes are grinding", "brakes"),
    ("steering feels heavy", "steering_suspension"), ("transmission is stuck in second gear", "trans_shifts"),
    ("shift was late", "trans_shifts"), ("brakes are pulling", "brakes"), ("AC stopped", "electrics_ac"),
    ("pulls to the right when braking", "brakes"), ("the AC quit", "electrics_ac"),
    ("Brakes. It's grinding.", "brakes"), ("Shifts. That was harsh.", "trans_shifts"),
]
# Hedges, questions, complaints and past tense: never ok.
NEVER_OK = [("AC not working", "electrics_ac"), ("heater blows cold", "electrics_ac"), ("brakes seem ok?", "brakes"),
            ("brakes were fine", "brakes"), ("AC was fine until it got warm", "electrics_ac")]


class Suggestions(unittest.TestCase):
    """The suggestion `pending` proposes (Claude decides from context; this is the offline guess)."""

    def test_review_phrases_are_neutral_or_ok(self):
        for t, cid in REVIEW_PHRASES:
            self.assertIn(dn.check_polarity(t, cid), ("neutral", "ok"), (t, cid))
            self.assertNotIn("issue", dn.suggestions(t).values(), t)

    def test_real_complaints_suggest_issue(self):
        for t, cid in REAL_COMPLAINTS:
            self.assertEqual(dn.suggestions(t).get(cid), "issue", (t, dn.suggestions(t)))

    def test_hedges_questions_and_complaints_are_never_ok(self):
        for t, cid in NEVER_OK:
            self.assertNotEqual(dn.check_polarity(t, cid), "ok", t)

    def test_pronoun_carries_the_part_only_from_the_clause_right_before(self):
        self.assertEqual(dn.suggestions("Brakes. They're good."), {"brakes": "ok"})
        self.assertEqual(dn.suggestions("Brakes good. Stuck in traffic. It's grinding.").get("brakes"), "neutral")
        self.assertEqual(dn.suggestions("It's grinding."), {})  # names nothing: no check to suggest

    def test_stopped_quit_died_are_complaints_for_things_that_run(self):
        self.assertEqual(dn.check_polarity("Hard brake. It stopped.", "brakes"), "neutral")
        self.assertEqual(dn.check_polarity("Brakes. They died.", "brakes"), "neutral")
        for t in ("AC stopped", "the AC quit", "the heater died", "the radio is dead", "headlight went out"):
            self.assertEqual(dn.check_polarity(t, "electrics_ac"), "issue", t)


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

    def test_apply_sets_no_check_from_words(self):
        """The tool suggests, Claude decides: complaints, praise and narration all leave every check as it was."""
        phrases = ([t for t, _ in TIED_COMPLAINTS + PART_BOUND_ISSUES + PLAIN_PRAISE + REAL_COMPLAINTS] +
                   ["AC not working", "Transmission feels smooth", "brakes fine apart from the noise"] + HEDGED_PRAISE)
        remarks = [(dn.s_to_hms(10 * 3600 + 30 + 2 * i), t) for i, t in enumerate(phrases)]
        ids = ("electrics_ac", "trans_shifts", "brakes", "steering_suspension", "leaks")
        for csv_pol in (None, "issue", "ok"):
            _, C, sc, _ = self.run_apply(remarks, statuses={c: "pending" for c in ids}, csv_pol=csv_pol)
            for c in ids:
                self.assertEqual((C[c]["status"], C[c].get("set_by")), ("pending", None), (csv_pol, c, C[c]))
        notes = sc["drive"]["notes"]
        self.assertEqual(len(notes), len(phrases))
        self.assertTrue(all(n["decisions"] == {} for n in notes))
        grind = next(n for n in notes if n["text"] == "Brakes. They're grinding.")
        self.assertEqual(grind["suggested"], {"brakes": "issue"})
        self.assertEqual(sc["drive"]["notes_report"], "reports/2026-12-01_drive-notes.md")

    def test_undecided_remarks_add_no_red_flag(self):
        """A complaint nobody decided yet: no warn on the check, no red flag in the grade, "not yet read" in the
        report."""
        _, C, sc, _ = self.run_apply([("10:01:00", "brakes are grinding")], statuses={"brakes": "pending"})
        self.assertEqual(C["brakes"]["status"], "pending")
        g = scorecard.compute_grade(sc)
        self.assertNotIn("brakes", json.dumps(g.get("red_flags") or []))
        rep = (self.tmp / "reports" / "2026-12-01_drive-notes.md").read_text(encoding="utf-8")
        self.assertIn("brakes: not yet read (suggested: issue)", rep)
        self.assertNotIn("driver noticed", rep)

    def test_apply_flare_in_data_still_warns(self):
        """Data, not words: a flare in the log (RPM +500 while speed barely moves) → trans_shifts warn."""
        log = self.tmp / "logs" / "2026-12-01_test_drive.csv"
        with open(log, "w", encoding="utf-8") as f:
            f.write("t_s,wall,rpm,speed_kph,throttle_pct\n")
            for i in range(40):
                rpm = 2000 if i < 20 else 2600
                f.write(f"{i * 0.5},{dn.s_to_hms(36000 + i // 2)},{rpm},{30 / dn.MPH:.1f},70\n")
        notes = write_notes(self.tmp / "logs" / "notes.csv", [("10:00:05", "hard accelerate")])
        (self.tmp / "scorecard.json").write_text(json.dumps(card({"trans_shifts": "pending"})), encoding="utf-8")
        quiet(dn.analyze, str(self.tmp), str(notes), None, "none", True)
        C = scorecard.check_map(json.loads((self.tmp / "scorecard.json").read_text(encoding="utf-8")))
        self.assertEqual((C["trans_shifts"]["status"], C["trans_shifts"]["value"]), ("warn", "possible flare in data"))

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


class DecideAndPending(unittest.TestCase):
    """`decide` records Claude's reading of one remark for one check; `pending` lists what's left."""
    REMARKS = [("10:01:00", "Brakes. They're grinding."), ("10:02:00", "Hard brake. It stopped."),
               ("10:03:00", "shifts smooth, heavy traffic"), ("10:04:00", "AC works great")]

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "logs").mkdir()
        self.log = write_log(self.tmp / "logs" / "2026-12-01_test_drive.csv", 10 * 3600, 300)
        self.notes = write_notes(self.tmp / "logs" / "notes.csv", self.REMARKS)
        (self.tmp / "scorecard.json").write_text(json.dumps(card({c: "pending" for c in (
            "brakes", "trans_shifts", "electrics_ac", "steering_suspension")})), encoding="utf-8")
        self.apply()

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def apply(self):
        quiet(dn.analyze, str(self.tmp), str(self.notes), None, "none", True)

    def sc(self):
        return json.loads((self.tmp / "scorecard.json").read_text(encoding="utf-8"))

    def C(self, cid):
        return scorecard.check_map(self.sc())[cid]

    def decide(self, at, cid, as_, quote, **k):
        return quiet(dn.decide, str(self.tmp), at, cid, as_, quote, **k)

    def refused(self, *a, **k):
        with self.assertRaises(SystemExit) as e:
            self.decide(*a, **k)
        return str(e.exception.code)

    def note(self, at):
        return next(n for n in self.sc()["drive"]["notes"] if n["wall"] == at)

    def test_warn_sets_the_check_and_records_the_decision(self):
        self.decide("10:01:00", "brakes", "warn", "They're GRINDING", reason="they = the brakes")
        c = self.C("brakes")
        self.assertEqual((c["status"], c["value"], c["set_by"]), ("warn", "driver noticed", "drive_notes"))
        self.assertEqual(c["detail"], "10:01:00 “Brakes. They're grinding.”")
        d = self.note("10:01:00")["decisions"]["brakes"]
        self.assertEqual((d["as"], d["quote"], d["reason"], d["by"]), ("warn", "They're GRINDING", "they = the brakes",
                                                                         "claude"))
        self.assertTrue(d["at"] and d["changed"])
        rep = (self.tmp / "reports" / "2026-12-01_drive-notes.md").read_text(encoding="utf-8")
        self.assertIn("10:01:00 brakes: warn (“They're GRINDING”): they = the brakes", rep)
        self.assertIn("10:03:00 trans_shifts: not yet read (suggested: neutral)", rep)

    def test_warn_over_pass_and_na_but_never_fail(self):
        sc = self.sc()
        C = scorecard.check_map(sc)
        C["brakes"]["status"], C["trans_shifts"]["status"], C["electrics_ac"]["status"] = "pass", "na", "fail"
        (self.tmp / "scorecard.json").write_text(json.dumps(sc), encoding="utf-8")
        self.decide("10:01:00", "brakes", "warn", "grinding")
        self.decide("10:03:00", "trans_shifts", "warn", "shifts smooth")
        self.decide("10:04:00", "electrics_ac", "warn", "AC works")
        self.assertEqual([self.C(c)["status"] for c in ("brakes", "trans_shifts", "electrics_ac")],
                         ["warn", "warn", "fail"])

    def test_ok_only_fills_a_pending_check(self):
        self.decide("10:04:00", "electrics_ac", "ok", "AC works great")
        self.assertEqual((self.C("electrics_ac")["status"], self.C("electrics_ac")["value"]), ("pass", "driver: OK"))
        self.decide("10:01:00", "brakes", "warn", "grinding")
        self.decide("10:02:00", "brakes", "ok", "It stopped")  # never overrides a warn
        self.assertEqual(self.C("brakes")["status"], "warn")

    def test_ok_refused_over_a_walkthrough_concern(self):
        sc = self.sc()
        sc["inspection"] = {"steps": [{"id": "ac_vents", "check": "electrics_ac", "status": "concern", "history": [
            {"result": "concern", "evidence": "photo"}]}]}
        (self.tmp / "scorecard.json").write_text(json.dumps(sc), encoding="utf-8")
        with mock.patch("inspection.window", lambda st: st["history"]):
            msg = self.refused("10:04:00", "electrics_ac", "ok", "works great")
        self.assertIn("supersede", msg)
        self.assertEqual(self.C("electrics_ac")["status"], "pending")

    def test_neutral_changes_nothing(self):
        before = self.C("brakes")
        self.decide("10:02:00", "brakes", "neutral", "It stopped", reason="the car stopped, not the brakes")
        self.assertEqual(self.C("brakes"), before)
        self.assertEqual(self.note("10:02:00")["decisions"]["brakes"]["as"], "neutral")

    def test_refusals(self):
        self.assertIn("isn't in the remark", self.refused("10:01:00", "brakes", "warn", "squealing"))
        self.assertIn("no remark at 10:09:00", self.refused("10:09:00", "brakes", "warn", "grinding"))
        self.assertIn("unknown check", self.refused("10:01:00", "rotors", "warn", "grinding"))
        self.assertIn("HH:MM:SS", self.refused("ten", "brakes", "warn", "grinding"))
        self.assertTrue(all(n["decisions"] == {} for n in self.sc()["drive"]["notes"]))

    def test_any_check_can_be_decided(self):
        """Context can tie a remark to a check the words didn't name."""
        self.decide("10:02:00", "steering_suspension", "warn", "It stopped", reason="pulled hard on that stop")
        self.assertEqual(self.C("steering_suspension")["status"], "warn")

    def test_redecide_replaces_and_undoes(self):
        self.decide("10:01:00", "brakes", "warn", "grinding")
        self.decide("10:01:00", "brakes", "neutral", "grinding", reason="it was the gravel")
        c = self.C("brakes")
        self.assertEqual((c["status"], c["value"], c.get("set_by")), ("pending", None, None))
        d = self.note("10:01:00")["decisions"]["brakes"]
        self.assertEqual((d["as"], d["replaced"]["as"]), ("neutral", "warn"))
        self.assertNotIn("brakes", self.sc()["drive"].get("notes_checks", {}))
        self.decide("10:01:00", "brakes", "ok", "grinding")  # (a silly reading, but its effect is clean)
        self.assertEqual(self.C("brakes")["status"], "pass")
        self.decide("10:01:00", "brakes", "warn", "grinding")
        self.assertEqual(self.C("brakes")["status"], "warn")

    def test_two_warns_then_one_undone_keeps_the_other(self):
        self.decide("10:01:00", "brakes", "warn", "grinding")
        self.decide("10:02:00", "brakes", "warn", "Hard brake")
        self.assertIn("10:02:00", self.C("brakes")["detail"])
        self.decide("10:01:00", "brakes", "neutral", "grinding")
        c = self.C("brakes")
        self.assertEqual((c["status"], c["detail"]), ("warn", "10:02:00 “Hard brake. It stopped.”"))

    def test_milder_redecide_after_another_writer_needs_supersede(self):
        self.decide("10:01:00", "brakes", "warn", "grinding")
        quiet(scorecard.cmd_set, mock.Mock(dir=str(self.tmp), check_id="brakes", status="warn", value="seen on lift",
                                           detail="scored rotor", supersede=None))
        msg = self.refused("10:01:00", "brakes", "neutral", "grinding")
        self.assertIn("--supersede", msg)
        self.decide("10:01:00", "brakes", "neutral", "grinding", supersede="mechanic's call stands")
        c = self.C("brakes")
        self.assertEqual((c["status"], c["value"], c["set_by"]), ("warn", "seen on lift", "manual"))
        self.assertEqual(self.note("10:01:00")["decisions"]["brakes"]["supersede"], "mechanic's call stands")

    def test_decisions_survive_reapply_and_fill_obd(self):
        self.decide("10:01:00", "brakes", "warn", "grinding")
        self.decide("10:04:00", "electrics_ac", "ok", "works great")
        self.apply()  # same notes again
        self.assertEqual(self.note("10:01:00")["decisions"]["brakes"]["as"], "warn")
        self.assertEqual(self.note("10:04:00")["decisions"]["electrics_ac"]["as"], "ok")
        self.assertEqual(self.C("brakes")["status"], "warn")
        shutil.copytree(FUSION / "scans", self.tmp / "scans")
        quiet(scorecard.cmd_fill_obd, mock.Mock(dir=str(self.tmp), scan=None, log=str(self.log)))
        self.assertEqual(self.note("10:01:00")["decisions"]["brakes"]["as"], "warn")
        self.decide("10:01:00", "brakes", "neutral", "grinding")  # still owned: the undo still works
        self.assertEqual(self.C("brakes")["status"], "pending")

    def test_reapply_drops_nothing_decided(self):
        self.decide("10:01:00", "brakes", "warn", "grinding")
        self.notes = write_notes(self.tmp / "logs" / "notes.csv", self.REMARKS[1:])  # that remark is gone
        self.apply()
        self.assertEqual(self.note("10:01:00")["decisions"]["brakes"]["as"], "warn")

    def test_pending_lists_undecided_with_commands(self):
        self.decide("10:01:00", "brakes", "warn", "grinding")
        notes, rows = dn.pending(str(self.tmp))
        self.assertEqual(len(notes), 4)
        got = {(r["wall"], r["check"], r["suggested"]) for r in rows}
        self.assertEqual(got, {("10:02:00", "brakes", "neutral"), ("10:03:00", "trans_shifts", "neutral"),
                               ("10:04:00", "electrics_ac", "ok")})
        ac = next(r for r in rows if r["check"] == "electrics_ac")
        self.assertIn("drive_notes decide", ac["command"])
        self.assertIn("--at 10:04:00 --check electrics_ac --as ok --quote 'AC works great'", ac["command"])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            dn.print_pending(str(self.tmp), notes, rows)
        text = out.getvalue()
        self.assertIn("SUGGESTIONS ONLY", text)
        self.assertIn("[brakes: warn]", text)
        self.assertIn("3 undecided", text)
        with mock.patch.object(sys, "argv", ["drive_notes", "pending", str(self.tmp), "--json"]):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                dn.main()
        self.assertEqual(len(json.loads(out.getvalue())["pending"]), 3)


class FillObdKeepsNotes(unittest.TestCase):
    """#45: fill-obd --log rebuilds the log-derived drive keys but keeps drive_notes' remarks."""

    def test_notes_survive_fill_obd(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            shutil.copytree(FUSION / "scans", tmp / "scans")
            shutil.copytree(FUSION / "logs", tmp / "logs", ignore=shutil.ignore_patterns("*leak*", "*cruise*"))
            sc = card({})
            dec = {"steering_suspension": {"as": "warn", "quote": "clunk", "reason": None, "by": "claude",
                                           "at": "2026-12-01T16:50:00", "changed": True}}
            notes = [{"wall": "16:40:00", "text": "clunk over that bump", "suggested": {"steering_suspension": "issue"},
                      "decisions": dec}]
            own = {"steering_suspension": {"base": {"status": "pending"}, "wrote": {"status": "warn"}}}
            sc["drive"] = {"notes": notes, "notes_file": "n.csv", "notes_checks": own,
                           "lambda_cruise": [9.9, 9.9]}  # stale log key
            (tmp / "scorecard.json").write_text(json.dumps(sc), encoding="utf-8")
            args = mock.Mock(dir=str(tmp), scan=None, log=str(tmp / "logs" / "2026-12-01_test_drive.csv"))
            quiet(scorecard.cmd_fill_obd, args)
            d = json.loads((tmp / "scorecard.json").read_text(encoding="utf-8"))["drive"]
            self.assertEqual(d["notes"], notes)
            self.assertEqual(d["notes_file"], "n.csv")
            self.assertEqual(d["notes_checks"], own)  # what decisions wrote, so a re-decide can still undo it
            self.assertEqual(d["log"], "logs/2026-12-01_test_drive.csv")
            self.assertNotEqual(d.get("lambda_cruise"), [9.9, 9.9])  # log keys come from the new log only
        finally:
            shutil.rmtree(tmp)


if __name__ == "__main__":
    unittest.main()
