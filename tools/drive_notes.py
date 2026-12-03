#!/usr/bin/env python3
"""Driver narration for test drives: transcribe a voice memo, line it up with the OBD log,
check each spoken event against the data, and record what the driver felt.

  ./diag run drive_notes transcribe <audio> --out <notes.csv> [--start HH:MM:SS] [--model small.en]
  ./diag run drive_notes analyze <vehicle_dir> --notes <notes.csv> [--log <csv>] [--align auto|none] [--apply]
  ./diag run drive_notes run <vehicle_dir> <audio> [--start HH:MM:SS] [--apply]     # both steps
  ./diag run drive_notes pending <vehicle_dir> [--json]      # undecided readings + ready `decide` lines
  ./diag run drive_notes decide <vehicle_dir> --at HH:MM:SS --check <id> --as warn|ok|neutral --quote "their words"
                                [--reason "..."] [--supersede "why"]
  (Windows cmd/PowerShell: .\\diag.cmd run drive_notes ...)

The driver starts a voice recording on their phone (any voice recorder app: iPhone Voice Memos,
Android Recorder, ...) before pulling out and talks normally: "idle", "hard accelerate",
"braking hard", "backing up", "cruising at 60", "clunk over that bump", "shifts feel smooth".
Copy the file to the laptop any way (AirDrop, USB cable, cloud drive). Any format ffmpeg reads works.

Timing: the recording's wall-clock start comes from --start (read it off the recorder app's list),
else the file's creation_time metadata, else the file's creation time on disk (macOS/Windows; Linux
has only the modified time) with a warning, since copying the file can change it. With --align auto,
events the log can see (idle, hard accelerate, hard brake) refine the offset by up to ±120 s.

Outputs: notes CSV (transcribe); <vehicle>/reports/<date>_drive-notes.md, an annotated copy of the log
(<log>_annotated.csv with a `note` column).

The tool suggests, Claude decides. Meaning comes from context ("Brakes. They're grinding." vs "Hard brake. It
stopped."), which word lists can't read. So each remark gets a per-check suggestion (issue / ok / neutral), and
--apply only saves the remarks into scorecard.json `drive.notes` (each with `suggested` and an empty `decisions`);
words never set a check. The one exception is data: a flare in the log → trans_shifts warn. Then Claude runs
`pending`, reads the whole transcript and records each reading with `decide`:
  - the remark must be in drive.notes (--at its time); the check must be in the scorecard (any check, named or not);
    --quote must be part of that remark's text (case and spacing ignored): the evidence.
  - warn: a pending/pass/na check → warn, value "driver noticed", detail quoting time + words.
  - ok: only a pending check → pass, value "driver: OK" (never over a warn, concern or fail; refused over a
    walkthrough concern/fail: that needs `scorecard set --supersede`).
  - neutral: recorded, changes nothing.
  The check is settled from its base (what it was before any decision) plus every decision on it, so a re-decide
  replaces the earlier one and undoes its effect. Once someone else writes the check, that write is the new base;
  then making an earlier warn milder needs --supersede "why" and leaves the check as it is.
Undecided readings change nothing and show as "not yet read (suggested: …)" in the report. Decisions survive
`scorecard fill-obd` and a re-run of --apply on the same notes (same time and text).
Read-only with respect to the car: this tool never talks to the adapter.
"""
import argparse
import csv
import datetime as dt
import json
import re
import shlex
import statistics as st
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from platform_util import MidnightUnwrap, nearest_day  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
MPH = 0.621371

# ---------- classification ----------
# Primes whisper toward drive words (otherwise short commands come out as "Heartbreak", "Heart accelerate")
VOCAB = ("Test drive notes: Idle. Hard accelerate. Hard brake. Backing up. Reverse. Cruising at 60. "
         "Turning. Clunk over a bump. Shifts feel smooth. Brakes pulsing. Pulls left. Burning smell.")
EVENTS = [  # (label, regex) — first match wins
    ("mark", r"\bmark\b"),
    ("reverse", r"revers|back(ing)? (it )?up|backing out"),
    ("hard_accel", r"(hard|heart) acc|floor(ed|ing)? it|\bfloor(ing)?\b|full throttle|wide open|\bgun(ning)? it|on-?ramp|accelerat|punch(ing)? it"),
    ("hard_brake", r"brak|heart ?break|hard ?break|\bbreak(ing)?\b|panic stop|stopping hard|hard stop"),
    ("idle", r"\bidl(e|ing)\b|\bstopped\b|at a ?(red )?light|at a stop|sitting (still|here)|in park"),
    ("cruise", r"cruis|steady|highway|freeway|holding \d+|at \d+ (mph|miles)"),
    ("turn", r"\bturn(ing)?\b|full lock|u-?turn|parking lot"),
    ("start", r"cold start|start(ing|ed)? (it|the (engine|car))|engine on"),
]
OBS = [  # (check_id, regex for the topic: a clause that matches names that check's part)
    ("trans_shifts", r"shift|slip|flare|transmission|\btrans\b|downshift|upshift|hesitat|shudder|lurch|delay"),
    ("brakes", r"\bbrak|pedal|rotor"),
    ("steering_suspension", r"clunk|knock|rattle|bump|pothole|wander|pull(s|ing|ed)? (to the )?(left|right)|vibrat|wobble|shimmy|\bshak|steering|alignment|play in"
                            r"|click\w* (when|while|on) turn"),
    ("leaks", r"smell|smoke|burning|steam|drip"),
    # a bare "the light" is usually a traffic light: only named lights are the car's
    ("electrics_ac", r"\ba/?c\b|air condition|heater|\bheat\b|window|radio|wipers?|blower|(head|tail|dash|warning|dome|interior"
                     r"|brake|check engine) ?lights?|lights? (are|is) (out|on)"),
]
# ---- Complaint words, per check. Word stems, matched from a word start (so "miss" never fires inside
# "transmission", "hum" inside "human"); short ones that would hit other words are whole words. A complaint counts
# for a check only in a clause that names that check's part, or that carries it over with a pronoun ("Brakes.
# They're grinding."). A clause that names nothing ("dead stop", "phone died", "loose gravel") is neutral for every
# check. Words that are also everyday narration ("stuck in traffic", "running late") are PART_BOUND below.
GENERIC_NEG = (r"nois|weird|strange|funny|bad\b|wrong\b|problem|issue|broke|loud|rough|clunk|knock|rattl|squeal|squeak"
               r"|grind|whin(e|ing)\b|hum(s|ming)?\b|vibrat|shak|shudder|sluggish|warning|stopped working")
CHECK_NEG = {
    "brakes": r"puls|soft|spongy|mushy|weak|fad(e|es|ing)\b|sink|drag|wobbl|shimmy|sticking|metal",
    "trans_shifts": r"slip|flare|harsh|hard shift|bang|jerk|lurch|delay|hesitat|slam|stall|surg|bog(s|ging|ged)?\b",
    "steering_suspension": r"wander|wobbl|shimmy|loose|play\b|stiff|bounc|float|creak|click",
    "leaks": r"smell|smok|burn|steam|drip|leak|puddle",
    # "stopped/quit/died/went out" are complaints for things that run (AC, heater, lights), never for brakes
    "electrics_ac": r"quit(s|ting)?\b|di(es|ed|ing)\b|dead\b|(is|are|went) out\b|weak|flicker|dim\b|sticking|mushy",
}
# Any complaint word, for a remark that names no check ("idle feels rough", "engine died at the light") and for
# the "no clunk" form of ok.
NEG_WORDS = (r"\b(" + GENERIC_NEG + "|" + "|".join(CHECK_NEG.values()) +
             r"|stall|miss(es|ing|ed)?\b|misfir|surg|jerk|leak|problem|issue|stopped working)")
# Praise words, shared by the plain list and the "negated praise is a complaint" list.
PRAISE_WORDS = ["smooth", "fine", "good", "great", "clean", "solid", "quiet", "normal", "perfect", "tight", "crisp",
                r"works?\b", "working", r"okay\b", "responsive"]
# Complaints when negated: "not right", "won't shift", "isn't blowing cold" — but "turn right" is not praise.
NEGATABLE_WORDS = PRAISE_WORDS + [r"ok\b", r"right\b", "straight", "strong", "firm", "correct", "happy", r"work(ed)?\b",
                                  "shift", "blow", "cool", "cold", "heat", "start", "engag", "charg", "turn",
                                  r"go(es|ing)?\b", "come", "stop"]
POS_WORDS = r"\b(" + "|".join(PRAISE_WORDS) + ")"
NEGATED_POS = r"\b(" + "|".join(NEGATABLE_WORDS) + ")"
NEGATORS = (r"no|not|ain't|never|without|zero|nothing|isn't|aren't|wasn't|weren't|doesn't|don't|didn't|won't|can't|cannot"
            r"|hasn't|haven't|wouldn't|couldn't")
# A negator, an optional verb ("doesn't feel", "didn't hear") and an optional filler ("any", "a", "too"),
# then the word it negates.
NEGATED = re.compile(rf"\b({NEGATORS})\s+((feel|seem|sound|look|hear|notice|see|smell|get|have|"
                     r"seen|heard|felt|noticed)(s|ed|ing)?\s+)?((any|a|an|too|very|really|quite|so|that|all|much)\s+)?"
                     r"(?P<word>[\w'-]+(\s+shift)?)")
# Anything that makes praise less than plain: limiters, conditions, hedges, contrast, a question. A remark with
# any of these is never 'ok' (it can still be an issue). Allowlist logic: ok needs plain, unhedged praise.
CONTRAST = r"\b(?:but|except|though|although|however|whereas|while|yet)\b"
# A clause whose subject is one of these, right after a clause naming a part, is about that part.
PRONOUNS = r"it|they|that|those|these"
CARRY = re.compile(rf"\s*((and|so|now|also|still|yeah|oh)\s+)*({PRONOUNS})\b")

# ---- OK is a template match, not "praise word present": a clause passes only when, after removing the check's
# own topic words, it is exactly [subject] [present-tense verb] [intensifier] PRAISE [too], or a plain negated
# complaint ("no clunk", "never stalled"). Any other word (a hedge, a condition, a past tense, a second topic)
# leaves the remark neutral. Safe direction: unknown phrasing never passes a check.
TOPICS = {
    "trans_shifts": r"transmission|trans|gearbox|gear ?changes?|gears?|(up|down)?shift(s|ing)?",
    "brakes": r"brake pedal|brakes?|braking|pedal|rotors?",
    "steering_suspension": r"steering wheel|steering|wheel|suspension|ride|alignment|handling",
    "leaks": r"engine bay|engine|underneath|exhaust",
    "electrics_ac": r"air conditioning|air conditioner|air con|a/?c|heater|heat|radio|windows?|dash lights?|lights?",
}
GENERIC_PRAISE = r"fine|good|great|smooth|smoothly|perfect|ok|okay|works|working"
PRAISE = {
    "brakes": r"solid|firm|straight|strong|stops? straight",
    "electrics_ac": None,  # depends on which part the clause names (below)
}
SUBJ = r"(the|my|its|it|they|this|that|these|those|both)"
VERB = r"(is|are|feels?|works?|shifts?|drives?|stops?|blows?)"
INTENS = r"(very|really|super|totally)"
NEG_LEAD = (r"(" + SUBJ + r"\s+)?((has|have)\s+)?(no|never|without|zero|(didn't|don't|doesn't)\s+"
            r"(hear|feel|notice|have|make)s?)\s+(any\s+|a\s+)?")


def _ok_clause(clause, cid):
    """True when this clause is plain, unhedged praise (or a plain negated complaint) for check cid."""
    c = re.sub(r"\s+", " ", clause).strip()
    if not c:
        return None  # nothing here (e.g. "Brakes, good" → the bare topic clause)
    m = re.fullmatch(NEG_LEAD + r"(?P<w>.+)", c)
    # the complaint word (with a plain ending), one fixed noun, a true intensifier — and nothing else
    if m and re.fullmatch(NEG_WORDS + r"\w*( (shifts?|lights?|noises?|sounds?))?( (at all|whatsoever))?", m["w"]):
        return True  # "no clunk", "never stalled", "no hard shifts", "no warning lights at all"
    praise = GENERIC_PRAISE
    if cid == "electrics_ac":
        if re.search(r"\b(air con\w*|a/?c)\b", c):
            praise += r"|cold|ice cold"
        elif re.search(r"\bheat(er)?\b", c):
            praise += r"|hot|warm"
    elif PRAISE.get(cid):
        praise += "|" + PRAISE[cid]
    if cid in TOPICS:
        c = re.sub(rf"\b({TOPICS[cid]})\b", " ", c)
        c = re.sub(r"\s+", " ", c).strip()
        if not c:
            return None
    return bool(re.fullmatch(rf"({SUBJ} )?({VERB} )?({INTENS} )?({praise})( (too|as well))?", c))


def clause_polarity(clause):
    """One clause: 'issue' (a complaint, or negated praise such as "not smooth"), else 'other'."""
    if re.search(r"\b(air con\w*|a/?c)\b", clause) and not re.search(r"\bheat", clause) \
            and re.search(r"\b(warm|hot)\b", NEGATED.sub(" ", clause)):
        return "issue"  # "AC blows warm" (a heater blowing warm is fine)
    if re.search(r"\bheat(er)?\b", clause) and not re.search(r"\b(air con\w*|a/?c)\b", clause) \
            and re.search(r"\bcold\b", NEGATED.sub(" ", clause)):
        return "issue"  # "heater blows cold"
    for m in NEGATED.finditer(clause):
        if not re.match(NEG_WORDS, m["word"]) and re.match(NEGATED_POS, m["word"]):
            return "issue"
    return "issue" if re.search(NEG_WORDS, NEGATED.sub(" ", clause)) else "other"


def _norm(text):
    t = (text or "").lower().replace("’", "'")
    return re.sub(r"\b(it|that|he|she|there|what)'s\b", r"\1 is", re.sub(r"(\w)'re\b", r"\1 are",
                  re.sub(r"(\w)'s\b(?! \w+ing)", r"\1 is", t)))


# ---- Part-bound complaints: words that are also everyday narration ("stuck in traffic", "heavy traffic", "running
# late", "pulling out of the lot", "it stopped" after a hard brake). One counts only when it is tied to a part: the
# part (or a pronoun carrying it over) right before it, joined by linking words only ("steering feels heavy",
# "transmission is stuck", "shift was late", "brakes are pulling", "AC stopped", "Brakes. They're pulling."), and
# followed by nothing but a direction, a stuck position, a degree or a condition ("stuck in second gear", "pulls to
# the right when braking"). A pull with a direction is a steering pull on its own, and also a brake pull when the
# clause or the one before names the brakes ("Brakes. Pulls to the left.").
PART_BOUND = {  # word → the checks whose parts it can complain about
    r"pull(s|ing|ed)?": ("steering_suspension", "brakes"),
    r"stuck": ("trans_shifts", "electrics_ac", "brakes", "steering_suspension"),
    r"heavy": ("steering_suspension", "brakes"),
    r"late": ("trans_shifts",),
    r"stopped": ("electrics_ac",),
}
PARTS = {cid: rx + (r"|fan|blower|wipers?" if cid == "electrics_ac" else "") for cid, rx in TOPICS.items()}
LINK = (r"(\s+(is|are|was|were|feels?|felt|seems?|seemed|gets?|got|getting|keeps?|kept|still|always|sometimes|a bit"
        r"|a little|kind of|really|very|too|so|pretty|quite|slightly|definitely|totally))*\s+")
DIRECTION = r"(\s+(to|toward|towards)( the)?)?\s+(left|right)\b"
TAIL = (rf"({DIRECTION})?(\s+(in (park|gear|neutral|drive|reverse|first|second|third|fourth|\w+ gear)|open|closed"
        r"|shut|down|up))?(\s+(a bit|a little|slightly|hard|badly))?(\s+(when|while|under|during|on)\s+.+)?\s*")


def _tied(clause, prev_ids=(), carried=()):
    """The checks a part-bound complaint word in this clause is tied to (empty when it names no part)."""
    out = set()
    for rx, allowed in PART_BOUND.items():
        for m in re.finditer(rf"\b{rx}\b", clause):
            tail = clause[m.end():]
            if not re.fullmatch(TAIL, tail):
                continue  # "stuck in traffic", "pulling out of the lot", "late for work"
            before = re.search(rf"\b(?P<part>{'|'.join(PARTS.values())}|{PRONOUNS}){LINK}$", clause[:m.start()])
            if before and re.fullmatch(PRONOUNS, before["part"]):
                out |= {cid for cid in allowed if cid in carried}  # "Brakes. They're pulling."
            elif before:
                out |= {cid for cid in allowed if re.fullmatch(PARTS[cid], before["part"])}
            if rx.startswith("pull"):
                if re.match(DIRECTION, tail):
                    out.add("steering_suspension")
                    if "brakes" in prev_ids and not before:
                        out.add("brakes")  # "Brakes. Pulls to the left."
                if re.search(rf"\b({PARTS['brakes']})\b", tail):
                    out.add("brakes")  # "pulls (to the right) when braking"
    return out


def _complains(clause, cid):
    """True when this clause holds a complaint word for check cid (its own words or a generic one), negated praise
    ("not smooth", "won't shift", "AC not working"), or a wrong temperature (AC warm, heater cold)."""
    bare = NEGATED.sub(" ", clause)
    if re.search(rf"\b({GENERIC_NEG}|{CHECK_NEG[cid]})" if cid in CHECK_NEG else rf"\b({GENERIC_NEG})", bare):
        return True
    if cid == "electrics_ac":
        if re.search(r"\b(air con\w*|a/?c)\b", clause) and not re.search(r"\bheat", clause) \
                and re.search(r"\b(warm|hot)\b", bare):
            return True  # "AC blows warm" (a heater blowing warm is fine)
        if re.search(r"\bheat(er)?\b", clause) and not re.search(r"\b(air con\w*|a/?c)\b", clause) \
                and re.search(r"\bcold\b", bare):
            return True  # "heater blows cold"
    return any(not re.match(NEG_WORDS, m["word"]) and re.match(NEGATED_POS, m["word"])
               for m in NEGATED.finditer(clause))


def clauses(text):
    """[(clause, [check ids it is about], 'issue'|'other', {checks it complains about})], split on sentence ends,
    commas, colons, contrast. A clause that names no part but starts with a pronoun ("it", "they", "that"...) is
    about the part(s) the clause right before it named. 'issue'|'other' is the remark-level reading (any complaint
    word at all), used only when a remark names no check."""
    out, prev = [], ()
    for c in re.split(rf"[.;:!?,]|{CONTRAST}", _norm(text)):
        if not c.strip():
            continue
        own = [cid for cid, rx in OBS if re.search(rx, c)]
        carried = () if own else (prev if CARRY.match(c) else ())
        tied = _tied(NEGATED.sub(" ", c), prev, carried)
        ids = [cid for cid, _ in OBS if cid in own or cid in carried or cid in tied]
        about = {cid for cid in ids if cid in tied or _complains(c, cid)}
        out.append((c, ids, clause_polarity(c), about))
        prev = ids
    return out


def check_polarity(text, cid):
    """The suggested reading of one remark for one inspection check: 'issue', 'ok' or 'neutral'. A suggestion only:
    Claude reads the transcript and records the decision (`decide`). An issue needs a complaint in a clause about
    this check's part (named, or carried over by a pronoun). 'ok' only when every clause is plain praise in the
    template (see _ok_clause) and nothing is hedged, contrasted or asked."""
    cl = clauses(text)
    if any(cid in about for _, _, _, about in cl):
        return "issue"
    if "?" in (text or "") or re.search(CONTRAST, _norm(text)):
        return "neutral"
    verdicts = [_ok_clause(c, cid) for c, _, _, _ in cl]
    return "ok" if True in verdicts and False not in verdicts else "neutral"


def polarity(text):
    """'issue', 'ok' or 'neutral' for one remark as a whole (the notes file). A remark that names a check is an
    issue only when one of its checks is ("Brakes fine, phone died" is neutral); one that names no check is an
    issue when any clause complains ("idle feels rough", "engine died at the light")."""
    cl = clauses(text)
    ids = list(dict.fromkeys(cid for _, i, _, _ in cl for cid in i))
    if not ids:
        return "issue" if any(p == "issue" for _, _, p, _ in cl) else (
            "ok" if check_polarity(text, None) == "ok" else "neutral")
    pols = [check_polarity(text, cid) for cid in ids]
    return "issue" if "issue" in pols else ("ok" if all(p == "ok" for p in pols) else "neutral")


def classify(text):
    t = text.lower()
    label = next((l for l, rx in EVENTS if re.search(rx, t)), None)
    named = {cid for _, ids, _, _ in clauses(t) for cid in ids}  # topic words, carried-over parts, tied parts
    checks = [c for c, _ in OBS if c in named]
    pol = polarity(t)
    kind = "observation" if checks and pol != "neutral" else ("event" if label else ("observation" if checks else "note"))
    return label or "", checks, pol, kind


def suggestions(text):
    """{check: 'issue'|'ok'|'neutral'} for every check the remark is about: what `pending` proposes."""
    return {cid: check_polarity(text, cid) for cid in classify(text)[1]}


# ---------- time helpers ----------
def hms_to_s(s):
    h, m, sec = (s.split(":") + ["0"])[:3]
    return int(h) * 3600 + int(m) * 60 + float(sec)


def s_to_hms(s):
    s = int(round(s)) % 86400
    return f"{s // 3600:02d}:{s // 60 % 60:02d}:{s % 60:02d}"


def audio_start(path, override):
    """Wall-clock start (seconds since local midnight) + date + how we know it."""
    if override:
        return hms_to_s(override), None, "given with --start"
    try:
        import av
        with av.open(str(path)) as c:
            md = {k.lower(): v for k, v in (c.metadata or {}).items()}
            for s in c.streams:
                md.update({k.lower(): v for k, v in (s.metadata or {}).items() if k.lower() not in md})
        for key in ("com.apple.quicktime.creationdate", "creation_time", "date"):
            if key in md and len(md[key]) >= 16:
                ts = dt.datetime.fromisoformat(md[key].replace("Z", "+00:00"))
                if ts.tzinfo:
                    ts = ts.astimezone()  # local time
                return ts.hour * 3600 + ts.minute * 60 + ts.second, ts.date(), f"file metadata ({key})"
    except Exception as ex:  # noqa: BLE001
        print(f"  (couldn't read audio metadata: {ex})", file=sys.stderr)
    st_ = Path(path).stat()
    # creation time where the OS has one: st_birthtime (macOS; Windows on Python 3.12+), st_ctime on
    # Windows (creation time there, unlike Unix), else the modified time (Linux)
    ts = getattr(st_, "st_birthtime", None)
    if ts is None:
        ts = st_.st_ctime if sys.platform == "win32" else st_.st_mtime
    born = dt.datetime.fromtimestamp(ts)
    return (born.hour * 3600 + born.minute * 60 + born.second, born.date(),
            "file time on disk (unreliable after copying it over: pass --start)")


# ---------- transcribe ----------
def transcribe(audio, out, start=None, model="small.en"):
    from faster_whisper import WhisperModel

    t0, day, how = audio_start(audio, start)
    print(f"Recording start {s_to_hms(t0)} ({how}). Transcribing with {model}…", file=sys.stderr)
    m = WhisperModel(model, device="cpu", compute_type="int8")
    # decode ourselves: faster-whisper's own decoder breaks on PyAV ≥ 15 (metadata_errors kwarg)
    import shutil
    import subprocess
    import numpy as np
    if not shutil.which("ffmpeg"):
        sys.exit("ffmpeg not found on PATH. Install it: macOS `brew install ffmpeg`, Linux "
                 "`sudo apt install ffmpeg`, Windows `winget install Gyan.FFmpeg` (then open a new terminal).")
    pcm = subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-i", str(audio), "-f", "s16le",
                          "-ac", "1", "-ar", "16000", "-"], capture_output=True, check=True).stdout
    samples = np.frombuffer(pcm, np.int16).astype(np.float32) / 32768.0
    # VAD first, then transcribe each speech chunk on its own: exact start times, no remarks glued
    # together across long silences, and the minutes of road noise are skipped entirely.
    from faster_whisper.vad import VadOptions, get_speech_timestamps
    SR = 16000
    spans = get_speech_timestamps(samples, VadOptions(min_silence_duration_ms=1500, speech_pad_ms=300))
    merged = []  # join chunks < 1.5 s apart into one remark
    for sp in spans:
        if merged and sp["start"] - merged[-1]["end"] < 1.5 * SR:
            merged[-1]["end"] = sp["end"]
        else:
            merged.append(dict(sp))
    remarks = []
    for sp in merged:
        segs, _ = m.transcribe(samples[sp["start"]:sp["end"]], vad_filter=False, condition_on_previous_text=False,
                               language="en", beam_size=5, initial_prompt=VOCAB)
        text = " ".join(x.text.strip() for x in segs).strip()
        if text and not re.fullmatch(r"[\W_]*|(thank you|you|bye)\.?", text.lower()):  # whisper silence hallucinations
            remarks.append((sp["start"] / SR, sp["end"] / SR, text))
    duration = len(samples) / SR
    rows = []
    for a, b, text in remarks:
        label, checks, pol, kind = classify(text)
        rows.append({"wall": s_to_hms(t0 + a), "audio_s": round(a, 1), "end_s": round(b, 1),
                     "text": text, "label": label, "checks": " ".join(checks), "polarity": pol, "kind": kind})
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()) if rows else ["wall", "audio_s", "end_s", "text", "label", "checks", "polarity", "kind"])
        w.writeheader()
        w.writerows(rows)
    print(f"Saved {out}: {len(rows)} remarks over {duration:.0f} s of audio", file=sys.stderr)
    for r in rows:
        print(f"  {r['wall']}  [{r['label'] or r['kind']}{'/' + r['polarity'] if r['polarity'] != 'neutral' else ''}]  {r['text']}")
    return out


# ---------- log ----------
def load_log(path):
    rows, last, unwrap = [], {}, MidnightUnwrap()
    with open(path, encoding="utf-8") as f:
        for r in csv.DictReader(f):
            d = {"wall": r["wall"], "w": unwrap(hms_to_s(r["wall"]))}
            for k, v in r.items():
                if k in ("wall",):
                    continue
                try:
                    d[k] = float(v)
                    last[k] = d[k]
                except (TypeError, ValueError):
                    d[k] = last.get(k)  # forward-fill slow PIDs (old logs)
            d["mph"] = (d.get("speed_kph") or 0) * MPH
            rows.append(d)
    # sub-second time from t_s relative to first wall stamp
    if rows and rows[0].get("t_s") is not None:
        base = rows[0]["w"] - rows[0]["t_s"]
        for d in rows:
            d["w"] = base + d["t_s"]
    return rows


def window(rows, a, b):
    return [r for r in rows if a <= r["w"] <= b]


def vals(rows, k, lo=None, hi=None):
    out = [r[k] for r in rows if r.get(k) is not None]
    if lo is not None:
        out = [v for v in out if lo <= v <= hi]
    return out


def total_trim(rows, b):
    v = [r[f"stft{b}_pct"] + r[f"ltft{b}_pct"] for r in rows
         if r.get(f"stft{b}_pct") is not None and r.get(f"ltft{b}_pct") is not None]
    return round(st.mean(v), 1) if v else None


def decel_max(rows, span=2.0):
    best = 0.0
    for i, r in enumerate(rows):
        for q in rows[i + 1:]:
            if q["w"] - r["w"] >= span:
                best = max(best, (r["mph"] - q["mph"]) / (q["w"] - r["w"]))
                break
    return round(best, 1)


# ---------- per-event checks ----------
def check_event(label, rows, t):
    f, flags = {}, []
    if label == "idle":
        w = [r for r in window(rows, t, t + 30) if r["mph"] < 1]
        if len(w) < 5:
            return {"note": "not stopped in the log here"}, ["no idle found within 30 s (check timing)"]
        rpm = vals(w, "rpm")
        f.update(rpm_avg=round(st.mean(rpm)), rpm_sd=round(st.pstdev(rpm)), trim_b1=total_trim(w, 1), trim_b2=total_trim(w, 2),
                 maf=round(st.mean(vals(w, "maf_gps")), 2) if vals(w, "maf_gps") else None)
        if f["rpm_sd"] > 60:
            flags.append(f"idle unsteady (RPM varies ±{f['rpm_sd']})")
        for b in (1, 2):
            v = f.get(f"trim_b{b}")
            if v is not None and abs(v) > 10:
                flags.append(f"bank {b} fuel trim {v:+.0f}% at idle")
    elif label == "hard_accel":
        w = window(rows, t - 2, t + 12)
        if not w:
            return {}, ["no log data here"]
        thr = vals(w, "throttle_pct")
        f.update(throttle_max=max(thr) if thr else None, rpm=[round(min(vals(w, "rpm"))), round(max(vals(w, "rpm")))],
                 mph=[round(w[0]["mph"]), round(max(r["mph"] for r in w))])
        wot = [r for r in w if (r.get("throttle_pct") or 0) > 60]
        cmd = vals(wot, "cmd_lambda", 0.5, 1.5)
        meas = vals(wot, "b1s1_lambda", 0.5, 1.9) + vals(wot, "b2s1_lambda", 0.5, 1.9)
        if cmd and meas and min(cmd) < 0.98:  # ECU asked for power enrichment: did it get it?
            f.update(lambda_cmd=round(st.median(cmd), 3), lambda_meas=round(st.median(meas), 3))
            if f["lambda_meas"] - f["lambda_cmd"] > 0.05:
                flags.append(f"lean under full throttle (λ {f['lambda_meas']:.2f} vs {f['lambda_cmd']:.2f} commanded): fuel delivery or MAF")
        elif wot:
            f["note"] = "no power enrichment commanded (short or partial throttle); use a longer full-throttle pull to test fueling"
        if f["throttle_max"] is not None and f["throttle_max"] < 40:
            flags.append(f"throttle only reached {f['throttle_max']:.0f}% (not a hard acceleration in the data)")
        # flare/slip: RPM jumps while speed barely moves, at throttle, once moving
        for i, r in enumerate(w):
            for q in w[i + 1:]:
                dt_ = q["w"] - r["w"]
                if dt_ > 1.6:
                    break
                if dt_ >= 0.7 and r["mph"] > 3 and (r.get("throttle_pct") or 0) > 35 \
                        and (q["rpm"] or 0) - (r["rpm"] or 0) >= 450 and q["mph"] - r["mph"] < 1.5:
                    flags.append(f"possible transmission flare/slip at {s_to_hms(r['w'])} "
                                 f"(RPM +{q['rpm'] - r['rpm']:.0f} while speed +{q['mph'] - r['mph']:.1f} mph)")
                    break
            if any("flare" in x for x in flags):
                break
    elif label == "hard_brake":
        w = window(rows, t - 3, t + 10)
        if not w:
            return {}, ["no log data here"]
        f.update(decel_mph_s=decel_max(w), mph=[round(max(r["mph"] for r in w)), round(min(r["mph"] for r in w))],
                 rpm_min=round(min(vals(w, "rpm"))))
        if f["rpm_min"] < 400:
            flags.append(f"RPM dropped to {f['rpm_min']} (near stall) while braking")
        if f["decel_mph_s"] < 3:
            flags.append(f"only {f['decel_mph_s']} mph/s of braking in the data (check timing)")
    elif label == "reverse":
        w = window(rows, t - 2, t + 15)
        if w:
            f.update(rpm=[round(min(vals(w, "rpm"))), round(max(vals(w, "rpm")))], mph_max=round(max(r["mph"] for r in w)))
            if f["rpm"][0] < 450:
                flags.append(f"RPM dipped to {f['rpm'][0]} engaging reverse")
        f["note"] = "speed has no direction over OBD; engagement delay and clunk are judged by feel"
    elif label == "cruise":
        w = window(rows, t, t + 60)
        w = [r for r in w if r["mph"] > 25]
        if len(w) < 10:
            return {}, ["not cruising in the log here"]
        rpm = vals(w, "rpm")
        f.update(mph=round(st.mean(r["mph"] for r in w)), rpm_avg=round(st.mean(rpm)), rpm_sd=round(st.pstdev(rpm)),
                 trim_b1=total_trim(w, 1), trim_b2=total_trim(w, 2))
        lam = [st.median(vals(w, k, 0.5, 1.9)) for k in ("b1s1_lambda", "b2s1_lambda") if vals(w, k, 0.5, 1.9)]
        f["lambda"] = [round(x, 3) for x in lam]
        sp = [r["mph"] for r in w]
        if st.pstdev(sp) < 3 and f["rpm_sd"] > 60:
            flags.append(f"RPM unsteady at steady speed (±{f['rpm_sd']}): possible torque-converter shudder")
        for b in (1, 2):
            v = f.get(f"trim_b{b}")
            if v is not None and abs(v) > 10:
                flags.append(f"bank {b} fuel trim {v:+.0f}% at cruise")
    return f, flags


ALIGNABLE = {"idle", "hard_accel", "hard_brake"}


def align_score(label, rows, t):
    if label == "idle":
        w = window(rows, t, t + 6)
        return sum(r["mph"] < 1 for r in w) / len(w) if w else 0
    if label == "hard_accel":
        w = window(rows, t - 2, t + 6)
        thr = vals(w, "throttle_pct")
        return min(1, max(thr) / 70) if thr else 0
    if label == "hard_brake":
        w = window(rows, t - 2, t + 6)
        return min(1, decel_max(w) / 6) if w else 0
    return 0


def best_offset(notes, rows, span=120):
    ev = [(n["label"], nearest_day(hms_to_s(n["wall"]), rows[0]["w"], rows[-1]["w"])) for n in notes
          if n["label"] in ALIGNABLE]
    if len(ev) < 2:
        return 0, None
    score = lambda off: sum(align_score(l, rows, t + off) for l, t in ev)  # noqa: E731
    base = score(0)
    best = max(range(-span, span + 1), key=lambda o: (score(o), -abs(o)))
    return (best if score(best) > base + 0.5 else 0), (round(base, 2), round(score(best), 2), len(ev))


# ---------- analyze ----------
def resolve_dir(p):
    for c in (Path(p), ROOT / p, ROOT / "vehicles" / p):
        if c.is_dir():
            return c.resolve()
    sys.exit(f"No vehicle dir: {p}")


def newest(d, pattern):
    files = sorted((x for x in d.glob(pattern) if not x.stem.endswith("_annotated")), key=lambda x: x.stat().st_mtime)
    return files[-1] if files else None


# ---------- remarks in the scorecard: suggestions, decisions ----------
AS = {"issue": "warn", "ok": "ok", "neutral": "neutral"}  # suggestion → the `decide --as` it proposes
READING = "## What you said about the inspection checks"


def _key(text):
    """Text compared case- and space-insensitively (and with straight quotes): remark matching and --quote."""
    return re.sub(r"\s+", " ", (text or "").lower().replace("’", "'").replace("‘", "'")).strip()


def merge_notes(new, old):
    """Carry each recorded decision from the scorecard's notes (`old`) onto the same remark in `new`: same wall time
    and text, else the same text when it is unique on both sides. A decided remark that no longer appears is kept,
    so a check it set still has its reason. Returns (notes, number kept that are not in `new`)."""
    decided = [n for n in old or [] if n.get("decisions")]
    count = lambda ns, t: sum(_key(n.get("text")) == t for n in ns)  # noqa: E731
    used = set()
    for n in new:
        k = _key(n["text"])
        m = next((o for o in decided if id(o) not in used and o.get("wall") == n["wall"] and _key(o.get("text")) == k),
                 None)
        if m is None and count(new, k) == 1 and count(decided, k) == 1:
            m = next((o for o in decided if id(o) not in used and _key(o.get("text")) == k), None)
        if m is not None:
            used.add(id(m))
            n["decisions"] = m["decisions"]
    left = [o for o in decided if id(o) not in used]
    return new + left, len(left)


def reading(note, cid):
    """How a remark reads for one check, for the report: the decision, else 'not yet read (suggested: …)'."""
    d = (note.get("decisions") or {}).get(cid)
    if d:
        return f"{d['as']} (“{d['quote']}”)" + (f": {d['reason']}" if d.get("reason") else "")
    return f"not yet read (suggested: {(note.get('suggested') or {}).get(cid, 'neutral')})"


def reading_lines(notes):
    """The report section: every remark × check, decided or not. Undecided ones change nothing in the scorecard."""
    out = [READING, "",
           "Only a recorded decision (`drive_notes decide`) changes a check; the suggestions are the tool's guess "
           "from the words. Undecided remarks add no red flag."]
    rows = [(n, cid) for n in notes for cid in dict.fromkeys(list(n.get("suggested") or {}) +
                                                              list(n.get("decisions") or {}))]
    if not rows:
        return out + ["", "No remark named an inspection check."]
    out.append("")
    out += [f"- {n['wall']} {cid}: {reading(n, cid)} · “{n['text']}”" for n, cid in rows]
    return out


def write_reading(path, notes):
    """Replace (or add) the report's reading section."""
    p = Path(path)
    if not p.exists():
        return
    text = p.read_text(encoding="utf-8")
    i = text.find("\n" + READING)
    text = (text[:i] if i >= 0 else text.rstrip("\n")) + "\n\n" + "\n".join(reading_lines(notes)) + "\n"
    p.write_text(text, encoding="utf-8")


def _old_notes(vdir):
    p = vdir / "scorecard.json"
    if not p.exists():
        return None
    return ((json.loads(p.read_text(encoding="utf-8")).get("drive") or {}).get("notes")) or []


def analyze(vdir, notes_path, log_path=None, align="auto", apply=False):
    vdir = resolve_dir(vdir)
    log_path = Path(log_path) if log_path else newest(vdir / "logs", "*test_drive*.csv")
    if log_path and not log_path.is_absolute() and not log_path.exists():
        log_path = vdir / log_path  # --log relative to the vehicle dir
    if not log_path or not log_path.exists():
        sys.exit("No drive log found (pass --log).")
    rows = load_log(log_path)
    if not rows:
        sys.exit(f"No rows in {log_path}.")
    with open(notes_path, encoding="utf-8") as f:
        notes = list(csv.DictReader(f))
    if not notes:
        sys.exit("No remarks in the notes file.")

    off, info = (0, None)
    if align == "auto":
        off, info = best_offset(notes, rows)
    log_a, log_b = rows[0]["w"], rows[-1]["w"]
    results = []
    for n in notes:
        t = nearest_day(hms_to_s(n["wall"]), log_a, log_b) + off
        # the checks and their suggested readings come from today's reading of the text (the notes file's columns
        # may be from an older version); they are suggestions only
        r = {"wall": s_to_hms(t), "t": t, "text": n["text"], "label": n["label"], "kind": n["kind"],
             "in_log": log_a <= t <= log_b, "suggested": suggestions(n["text"])}
        r["checks"] = list(r["suggested"])
        if n["label"] in ("idle", "hard_accel", "hard_brake", "reverse", "cruise") and r["in_log"]:
            r["data"], r["flags"] = check_event(n["label"], rows, t)
        else:
            r["data"], r["flags"] = {}, []
        results.append(r)

    # annotated log copy
    ann = log_path.with_name(log_path.stem + "_annotated.csv")
    with open(log_path, encoding="utf-8") as f_in, open(ann, "w", newline="", encoding="utf-8") as f_out:
        rd = csv.DictReader(f_in)
        w = csv.DictWriter(f_out, fieldnames=rd.fieldnames + ["note"])
        w.writeheader()
        pending = sorted(results, key=lambda r: r["t"])
        i = 0
        unwrap = MidnightUnwrap()
        for raw in rd:
            ws = unwrap(hms_to_s(raw["wall"]))
            note = []
            while i < len(pending) and round(pending[i]["t"]) <= ws:
                note.append(pending[i]["text"])
                i += 1
            raw["note"] = " | ".join(note)
            w.writerow(raw)

    # remarks as the scorecard keeps them, with any decisions already recorded for the same remark
    saved = [{k: r[k] for k in ("wall", "text", "label", "checks", "suggested", "flags", "data")} | {"decisions": {}}
             for r in results]
    old = _old_notes(vdir)
    saved, orphans = merge_notes(saved, old)

    # report
    day = log_path.name[:10] if re.match(r"\d{4}-\d{2}-\d{2}", log_path.name) else dt.date.today().isoformat()
    out = vdir / "reports" / f"{day}_drive-notes.md"
    out.parent.mkdir(exist_ok=True)
    lines = [f"# Drive notes {day}", "",
             f"Log `{log_path.relative_to(vdir) if log_path.is_relative_to(vdir) else log_path}` · notes `{Path(notes_path).name}`"]
    if info:
        lines.append(f"Alignment: {'shifted ' + format(off, '+d') + ' s' if off else 'no shift needed'} "
                     f"(match score {info[0]} → {info[1]} over {info[2]} events)")
    lines += ["", "| Time | You said | Data | Flags |", "|---|---|---|---|"]
    for r in results:
        data = ", ".join(f"{k} {v}" for k, v in r["data"].items() if v is not None and k != "note")
        if r["data"].get("note"):
            data = (data + "; " if data else "") + r["data"]["note"]
        if not r["in_log"]:
            data = "outside the log"
        flags = "; ".join(r["flags"]) or ("✓" if r["label"] and r["in_log"] else "")
        lines.append(f"| {r['wall']} | {r['text']} | {data} | {flags} |")
    lines += [""] + reading_lines(saved)
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # print phone-readable summary
    print(f"Log {log_path.name}: {s_to_hms(log_a)}–{s_to_hms(log_b)}" + (f" · shifted notes {off:+d} s to match the data" if off else ""))
    for r in results:
        tag = r["label"] or r["kind"]
        fl = ("  ⚠ " + "; ".join(r["flags"])) if r["flags"] else ""
        print(f"  {r['wall']} [{tag}] {r['text']}{fl}")
    print(f"Saved {out}\nSaved {ann}")

    if apply:
        sc_path = vdir / "scorecard.json"
        if old is None:
            print("No scorecard.json; skipped --apply.")
            return results
        sc = json.loads(sc_path.read_text(encoding="utf-8"))
        d = sc.setdefault("drive", {})
        d["notes"], d["notes_file"] = saved, str(Path(notes_path).name)
        d["notes_report"] = out.relative_to(vdir).as_posix()
        changed = []
        # Words never set a check here (Claude reads them and runs `decide`). Only the data can: a flare in the log.
        checks = {c["id"]: c for c in sc.get("checks", [])}
        for r in results:
            if "flare" in " ".join(r["flags"]):
                c = checks.get("trans_shifts")
                if c and c["status"] != "fail":
                    c["status"], c["value"] = "warn", "possible flare in data"
                    c["detail"] = "; ".join(x for x in [c.get("detail") if "assume" not in (c.get("detail") or "") else "", r["flags"][0]] if x)
                    changed.append("trans_shifts → warn (data)")
                    c["set_by"], c["set_at"] = "drive_notes", dt.datetime.now().isoformat(timespec="seconds")
        sc_path.write_text(json.dumps(sc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        todo = sum(1 for n in saved for cid in n.get("suggested") or {} if cid not in (n.get("decisions") or {}))
        print("Scorecard: notes saved" + (", " + ", ".join(changed) if changed else ", no check changed")
              + (f"; kept {orphans} decided remark(s) no longer in the notes" if orphans else ""))
        if todo:
            print(f"{todo} remark × check reading(s) not decided yet: they change nothing until decided. Next: "
                  f"./diag run drive_notes pending {vdir}")
    return results


# ---------- decide / pending ----------
SNAP = ("status", "value", "detail", "set_by", "set_at", "override_write")


def _snap(ch):
    return {k: ch.get(k) for k in SNAP}


def _quote_of(note):
    return f"{note['wall']} “{note['text']}”"


def settle(sc, cid, notes, fresh=None):
    """The check's state from its base plus every recorded decision on it, and whether the decisions own it.
    The base is what the check was before any decision touched it, while the check still holds exactly what
    decisions last wrote (`drive.notes_checks[cid]`); once anyone else writes it, that write is the new base.
    warn: a pending/pass/na base → warn ("driver noticed", quoting each remark). ok: a pending base → pass
    ("driver: OK"), only with no warn. neutral changes nothing. Returns (target, base, owned)."""
    import scorecard as S  # noqa: E402  (lazy: only decide needs it)
    ch = S.check_map(sc)[cid]
    rec = ((sc.get("drive") or {}).get("notes_checks") or {}).get(cid)
    owned = bool(rec) and _snap(ch) == rec.get("wrote")
    base = dict(rec["base"]) if owned else _snap(ch)
    decs = [(n, (n.get("decisions") or {}).get(cid)) for n in notes]
    warns = [_quote_of(n) for n, d in decs if d and d["as"] == "warn"]
    oks = [_quote_of(n) for n, d in decs if d and d["as"] == "ok"]
    target = dict(base)
    if warns and base["status"] in ("pending", "pass", "na"):
        keep = base.get("detail") if base.get("detail") and "assume" not in base["detail"] else None
        target.update(status="warn", value="driver noticed", detail="; ".join(([keep] if keep else []) + warns))
    elif oks and not warns and base["status"] == "pending":
        target.update(status="pass", value="driver: OK", detail="; ".join(oks))
    return target, base, owned


def decide(vdir, at, cid, as_, quote, reason=None, by="claude", supersede=None):
    """Record Claude's reading of one remark for one check and settle the check (see settle). Refusals exit."""
    import scorecard as S  # noqa: E402
    d = S.resolve_dir(vdir)
    sc = S.load(d)
    notes = (sc.get("drive") or {}).get("notes") or []
    if not notes:
        sys.exit("no drive notes in scorecard.json: run `drive_notes run|analyze ... --apply` first")
    C = S.check_map(sc)
    if cid not in C:
        sys.exit(f"unknown check '{cid}'. Known: " + ", ".join(C))
    try:
        wall = s_to_hms(hms_to_s(at))
    except ValueError:
        sys.exit(f"--at takes HH:MM:SS, not {at!r}")
    here = [n for n in notes if n.get("wall") == wall]
    if not here:
        sys.exit(f"no remark at {wall}. Remarks: " + ", ".join(n["wall"] for n in notes))
    q = _key(quote)
    if not q:
        sys.exit("--quote is the remark's own words that show the reading (evidence)")
    hits = [n for n in here if q in _key(n.get("text"))]
    if not hits:
        sys.exit(f"--quote {quote!r} isn't in the remark at {wall}: " + " | ".join(f"“{n['text']}”" for n in here))
    if len(hits) > 1:
        sys.exit(f"{len(hits)} remarks at {wall} contain that quote: quote more of the one you mean")
    note = hits[0]
    reason = " ".join(str(reason or "").split()) or None
    supersede = " ".join(str(supersede or "").split()) or None
    ch = C[cid]
    prior = (note.get("decisions") or {}).get(cid)
    before = _snap(ch)
    # A milder re-decide whose earlier warn may still be on a check someone else has since written: we can't
    # tell its warn from theirs, so (like `scorecard set` over a photo) it needs a reason and leaves the check.
    owned = settle(sc, cid, notes)[2]
    milder = prior and prior["as"] == "warn" and as_ != "warn" and prior.get("changed")
    if milder and not owned and ch["status"] == "warn" and not supersede:
        sys.exit(f"{cid} was written by {ch.get('set_by') or 'someone else'} after the {wall} warn decision, so its "
                 f"warn may still come from that decision. Add --supersede \"why\" to record this reading (the check "
                 f"stays as it is; change it with `scorecard set`), or re-run with the same --as.")
    entry = {"as": as_, "quote": quote, "reason": reason, "by": by, "at": dt.datetime.now().isoformat(timespec="seconds")}
    if supersede:
        entry["supersede"] = supersede
    if prior:
        entry["replaced"] = {k: v for k, v in prior.items() if k != "replaced"}
    note.setdefault("decisions", {})[cid] = entry
    target, base, _ = settle(sc, cid, notes)
    if as_ == "ok" and target["status"] == "pass" and before["status"] != "pass" and (
            S.photo_backed(sc, ch, "pass") or S.eye_backed(sc, ch, "pass")):
        sys.exit(f"{cid}: a walkthrough answer saw something, so a driver's OK can't pass it. Record --as neutral, or "
                 f"overrule the walkthrough with `scorecard set {cid} pass --supersede \"why\"`.")
    if S.SET_RANK.get(target["status"], 0) < S.SET_RANK.get(ch["status"], 0) and S.photo_backed(sc, ch, target["status"]):
        sys.exit(f"{cid}: going back to {target['status']} would overrule a photo-backed walkthrough answer; use "
                 f"`scorecard set {cid} {target['status']} --supersede \"why\"`.")
    own = sc["drive"].setdefault("notes_checks", {})
    if target == base:  # no decision moves it: the check is exactly its base again
        if owned:
            for k in SNAP:
                if base.get(k) is None and k in ("set_by", "set_at", "override_write"):
                    ch.pop(k, None)  # never written before the decisions: unstamped again
                else:
                    ch[k] = base.get(k)
        own.pop(cid, None)
    elif not (owned and all(ch.get(k) == target[k] for k in ("status", "value", "detail"))):
        for k in ("status", "value", "detail"):
            ch[k] = target[k]
        ch.pop("override_write", None)  # a drive-notes result, not an override's hand decision (as scorecard.setc)
        S.stamp(ch, "drive_notes")
        own[cid] = {"base": base, "wrote": _snap(ch)}
    entry["changed"] = _snap(ch) != before
    rep = sc["drive"].get("notes_report")
    S.save(d, sc)
    if rep:
        write_reading(d / rep, notes)
    print(f"{wall} {cid}: {as_}  “{quote}”" + (f"  ({reason})" if reason else ""))
    if entry["changed"]:
        print(f"   → {cid} {before['status']} → {ch['status']}" + (f" ({ch['value']})" if ch.get("value") else ""))
    else:
        print(f"   → {cid} stays {ch['status']}" + ("" if as_ == "neutral" else
              " (warn applies to a pending/pass/na check, ok only to a pending one)"))
    left = [1 for n in notes for c in n.get("suggested") or {} if c not in (n.get("decisions") or {})]
    print(f"{len(left)} reading(s) still undecided" if left else "Every remark × check is decided.")
    return entry


def pending(vdir):
    """Every remark in time order, and for each check it seems to be about but has no decision: the text, the
    suggestion and a ready `decide` command. Writes nothing."""
    import scorecard as S  # noqa: E402
    d = S.resolve_dir(vdir)
    notes = (S.load(d).get("drive") or {}).get("notes") or []
    rows = []
    for n in notes:
        for cid, sug in (n.get("suggested") or {}).items():
            if cid in (n.get("decisions") or {}):
                continue
            cmd = (f"./diag run drive_notes decide {shlex.quote(str(vdir))} --at {n['wall']} --check {cid} "
                   f"--as {AS.get(sug, 'neutral')} --quote {shlex.quote(n['text'])}")
            rows.append({"wall": n["wall"], "text": n["text"], "check": cid, "suggested": sug, "command": cmd})
    return notes, rows


def print_pending(vdir, notes, rows):
    if not notes:
        print("No drive notes in scorecard.json: run `drive_notes run|analyze ... --apply` first.")
        return
    print("SUGGESTIONS ONLY (nothing written). Read the whole transcript, decide each reading from context, trim "
          "--quote to the words that show it, and run it. Any check can be decided, named or not.")
    todo = {}
    for r in rows:
        todo.setdefault((r["wall"], r["text"]), []).append(r)
    for n in notes:
        done = n.get("decisions") or {}
        tags = "".join(f"  [{c}: {v['as']}]" for c, v in done.items())
        print(f"\n{n['wall']}  “{n['text']}”{tags}")
        for r in todo.get((n["wall"], n["text"]), []):
            print(f"   {r['check']}: suggested {r['suggested']}\n   {r['command']}")
    print(f"\n{len(rows)} undecided" if rows else "\nEvery remark × check is decided.")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("transcribe")
    t.add_argument("audio")
    t.add_argument("--out", required=True)
    t.add_argument("--start")
    t.add_argument("--model", default="small.en")
    a = sub.add_parser("analyze")
    a.add_argument("vehicle_dir")
    a.add_argument("--notes", required=True)
    a.add_argument("--log")
    a.add_argument("--align", default="auto", choices=["auto", "none"])
    a.add_argument("--apply", action="store_true", help="save the remarks (with suggestions) into scorecard.json")
    r = sub.add_parser("run")
    r.add_argument("vehicle_dir")
    r.add_argument("audio")
    r.add_argument("--start")
    r.add_argument("--log")
    r.add_argument("--model", default="small.en")
    r.add_argument("--align", default="auto", choices=["auto", "none"])
    r.add_argument("--apply", action="store_true", help="save the remarks (with suggestions) into scorecard.json")
    p = sub.add_parser("decide", help="record the reading of one remark for one check (sets the check)")
    p.add_argument("vehicle_dir")
    p.add_argument("--at", required=True, metavar="HH:MM:SS", help="the remark's time, as `pending` shows it")
    p.add_argument("--check", required=True, help="a scorecard check id")
    p.add_argument("--as", dest="as_", required=True, choices=["warn", "ok", "neutral"])
    p.add_argument("--quote", required=True, help="the remark's own words that show this reading")
    p.add_argument("--reason", help="why, in a few words (e.g. 'they = the brakes, said right before')")
    p.add_argument("--supersede", metavar="WHY", help="needed to make an earlier warn milder after someone else "
                                                      "wrote the check")
    p = sub.add_parser("pending", help="undecided remark × check readings with ready `decide` commands (writes nothing)")
    p.add_argument("vehicle_dir")
    p.add_argument("--json", action="store_true")
    x = ap.parse_args()
    if x.cmd == "transcribe":
        transcribe(x.audio, x.out, x.start, x.model)
    elif x.cmd == "analyze":
        analyze(x.vehicle_dir, x.notes, x.log, x.align, x.apply)
    elif x.cmd == "decide":
        decide(x.vehicle_dir, x.at, x.check, x.as_, x.quote, x.reason, supersede=x.supersede)
    elif x.cmd == "pending":
        notes, rows = pending(x.vehicle_dir)
        if x.json:
            print(json.dumps({"remarks": notes, "pending": rows}, indent=1, ensure_ascii=False))
        else:
            print_pending(x.vehicle_dir, notes, rows)
    else:
        vdir = resolve_dir(x.vehicle_dir)
        stem = Path(x.audio).stem.replace(" ", "_")
        prefix = "" if re.match(r"\d{4}-\d{2}-\d{2}", stem) else f"{dt.date.today()}_"
        notes = vdir / "logs" / f"{prefix}{stem}_notes.csv"
        transcribe(x.audio, notes, x.start, x.model)
        analyze(vdir, notes, x.log, x.align, x.apply)


if __name__ == "__main__":
    main()
