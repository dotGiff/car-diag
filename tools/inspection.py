#!/usr/bin/env python3
"""Inspection photo walkthrough for a used-car check: the things a scan tool can't see (fluids, leaks, tires,
rust, body, underside), one step at a time, each answered with a photo and written into scorecard.json.

    ./diag run inspection plan   <dir>            build (or refresh) the ordered checklist for this car
    ./diag run inspection next   <dir> [--json]   the next unanswered step: what to photograph, what to look for
    ./diag run inspection record <dir> <step> --result pass|concern|fail|not-checked --reason "one line"
                                              [--photo PATH.jpg | --by-eye] [--supersede "why"]
    ./diag run inspection status <dir> [--json]   every step: ✓ pass, ! concern, ✕ fail, ? not checked

Division of labour: Claude converts each photo (`./diag run photo`), looks at it and decides; this tool only
records the typed result. It never judges a photo and never turns a missing answer into a pass:
  - an unanswered step stays `not_checked`; a check with any step not checked (and no concern/fail) stays
    `pending` in the scorecard, so the report and `scorecard sheet` show it as not checked;
  - a pass needs a photo (`--photo`) or the buyer's own look (`--by-eye`, recorded as their word);
  - a photo too dark, blurry or of the wrong spot → `--result not-checked --reason "too dark"`.
Photos are copied to <dir>/inspection/<step>[_N].jpg with EXIF/GPS, XMP and comments removed (public repo).

The checklist: standard steps by zone (engine bay, outside, underneath, inside), plus AWD/4WD steps, plus one
step per model issue that has an explicit `inspect` block (Claude decides in /car-intake which weak spots a
photo can show; no keyword guessing), placed first in its zone. A malformed `inspect` is listed, never planned.
Rules: every writer stamps a check (`set_by`); whatever another writer left is the base, and the check is
combine(base, walkthrough): the walkthrough can only make a check worse or move it from pending to pass. A step's
answer is the worst in its history unless replaced with --supersede. Partial steps (brake rotor, dash lights,
every weak spot) never pass a check; brakes and electrics_ac never pass from photos. A re-plan never drops an
answered step. Schema: docs/purchase-check-spec.md §inspection.
Stdlib only; never touches the adapter.
"""
import argparse
import datetime as dt
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import photo  # noqa: E402  (strip_jpeg_metadata)
import scorecard  # noqa: E402  (load/save/resolve_dir/check_map, inspection_summary)

ZONES = ("engine bay", "outside", "underneath", "inside")
RESULTS = ("pass", "concern", "fail", "not-checked")
# step result → scorecard check status
CHECK_STATUS = {"pass": "pass", "concern": "warn", "fail": "fail"}
WORSE = {"pass": 0, "na": 0, "pending": 1, "warn": 2, "fail": 3}

# id, zone, check, title, ask (what to photograph), look_for (what Claude judges from the photo)
STANDARD_STEPS = [
    ("oil_dipstick", "engine bay", "oil_condition", "Engine oil on the dipstick",
     "Engine off. Pull the oil dipstick and wipe it on a white paper towel. Photo: the towel and the stick tip, in good light.",
     "Brown to black and between the marks: pass. Below the low mark or gritty: concern. Milky, tan or foamy: fail (coolant in the oil)."),
    ("oil_cap", "engine bay", "oil_condition", "Underside of the oil cap",
     "Unscrew the oil filler cap. Photo: the underside of the cap and the opening.",
     "Dry or a thin brown film: pass. Light tan sludge: concern. Thick mayonnaise-like sludge: fail if the dipstick is milky too, else concern."),
    ("coolant_tank", "engine bay", "coolant_condition", "Coolant overflow tank",
     "Photo: the coolant overflow tank from the side, MIN and MAX marks in view. Don't open any cap on a warm engine.",
     "Between the marks, clean color (orange, green, pink, blue): pass. Below MIN or murky: concern. Brown, rusty or oily film: fail."),
    ("engine_top", "engine bay", "leaks", "Engine from above",
     "Flashlight on. Photo: the engine from above, the valve cover edges and around the oil filter.",
     "Dry or dusty: pass. Wet oil or fresh drips: concern. Oil pooling or sprayed around: fail."),
    ("tire_front", "outside", "tires", "Front tire tread",
     "Turn the wheel for a clear view. Photo: a front tire's tread across its full width (a coin in a groove if you have one).",
     "Even wear, 4/32 in or more: pass. One edge worn (alignment) or 2–4/32 in: concern. Cords showing, bulge, under 2/32 in: fail."),
    ("tire_rear", "outside", "tires", "Rear tire tread",
     "Photo: a rear tire's tread across its full width.",
     "Same as the front: even and 4/32 in or more: pass; uneven or 2–4/32 in: concern; cords, bulge, under 2/32 in: fail."),
    ("tire_date", "outside", "tires", "Tire date code",
     "Photo: the DOT code on a tire sidewall, close enough to read the last 4 digits (week and year).",
     "Under 6 years old: pass. 6–10 years or small sidewall cracks: concern. Over 10 years or deep cracks: fail."),
    ("brake_rotor", "outside", "brakes", "Front brake rotor",
     "Photo through the spokes of a front wheel: the brake rotor face and its outer edge.",
     "Smooth face: pass. Grooves or a big lip at the edge: concern. Deep scoring or heavy rust on the face: fail."),
    ("body_sides", "outside", "body_accident", "Body sides",
     "Crouch at each corner and shoot down the length of the car at a low angle (one photo per side).",
     "Straight reflections, one paint shade: pass. A panel with a different shade or wavy reflection: concern. Overspray on trim, filler or crumpled metal: fail."),
    ("panel_gaps", "outside", "body_accident", "Panel gaps",
     "Photo: the gap between the hood and a front fender, and the trunk lid gap.",
     "Even and matching side to side: pass. Clearly uneven: concern. Misaligned panels with bent edges: fail."),
    ("ground_spot", "underneath", "leaks", "Ground where it was parked",
     "After the drive and idle, move the car forward a few feet. Photo: the ground where the engine and transmission were.",
     "Dry: pass (clear water from the A/C is normal). A few drops: concern; note the color (red = transmission or steering, green/orange/pink = coolant, brown/black = oil). A puddle: fail."),
    ("under_engine", "underneath", "leaks", "Under the engine and transmission",
     "Flashlight. Photo from the front, low: under the engine and transmission (oil pan, transmission pan, axle seals).",
     "Dry or dusty: pass. Damp or fresh drips: concern. Dripping or coated in wet oil/fluid: fail."),
    ("rust_rockers", "underneath", "rust", "Rocker panels and wheel arches",
     "Photo: the rocker panel below the doors and a rear wheel arch, each side if it looks different.",
     "Clean or light surface rust: pass. Bubbling paint or flaking rust: concern. Holes or rust-through: fail."),
    ("rust_subframe", "underneath", "rust", "Subframe and brake lines",
     "Flashlight. Photo underneath: the front subframe and a brake line where it runs along the floor.",
     "Surface rust only: pass. Flaking, scaling metal: concern. Holes, rotted mounts or a swollen, flaking brake line: fail."),
    ("dash_lights", "inside", "electrics_ac", "Dash warning lights",
     "Engine running. Photo: the instrument cluster with every warning light visible.",
     "No warning lights (other than codes already found): pass. ABS, airbag, traction or battery light on: concern. Several lights or flickering: fail."),
]

# extra steps by drivetrain
AWD_STEPS = [
    ("rear_diff", "underneath", "leaks", "Rear differential and transfer case",
     "Flashlight. Photo underneath at the back: the rear differential, and the transfer case behind the transmission.",
     "Dry: pass. Damp seals: concern. Dripping gear oil: fail."),
]

# Standard steps that see only part of their check: a rotor photo says nothing about pedal feel or pulsing
# (brakes), and the dash lights say nothing about A/C, heat or windows (electrics_ac). Weak-spot steps are
# always partial too. Partial steps can only make their check worse or leave it as it was.
PARTIAL_STEPS = {"brake_rotor", "dash_lights"}
# Checks a photo can speak to. A weak spot's `inspect.check` must be one of these.
VISUAL_CHECKS = ("oil_condition", "coolant_condition", "leaks", "tires", "brakes", "body_accident", "rust", "electrics_ac")
# Checks the walkthrough can never pass: they need the drive or hands (pedal feel, A/C, windows).
NEVER_PASS = {"brakes", "electrics_ac"}
FIELDS = ("status", "value", "detail")
ORDER = {"na": 0, "pending": 0, "pass": 1, "warn": 2, "fail": 3}
WHO = {"manual": "by hand", "obd": "from the OBD scan", "previsit": "from the seller or history report",
       "drive_notes": "from the drive notes", "listing": "from the listing", "unstamped": "by an edit"}


def slug(s):
    return re.sub(r"[^a-z0-9]+", "_", str(s).lower()).strip("_")[:40] or "issue"


def unique(sid, taken):
    """sid, or sid_2, sid_3 … whichever isn't taken yet."""
    n, out = 1, sid
    while out in taken:
        n += 1
        out = f"{sid}_{n}"
    return out


def issue_step(issue, checks=None):
    """(step, None) for a model weak spot with a valid explicit `inspect` block (Claude decided in /car-intake that
    a photo can show it); (None, None) for `inspect: false`; (None, why) for anything else. No defaults, no keyword
    guessing: a malformed block is reported, never planned on a guess.
    inspect = {check (one of VISUAL_CHECKS), zone, ask, look_for}. Weak spots are always partial."""
    if "inspect" not in issue:
        return None, "no inspect yet: add one, or inspect: false"
    ins = issue["inspect"]
    if ins is False:
        return None, None
    if not isinstance(ins, dict):
        return None, f"inspect must be an object or false, not {json.dumps(ins)}"
    why = []
    chk = ins.get("check")
    if not chk:
        why.append("no check")
    elif chk not in VISUAL_CHECKS:
        why.append(f"check '{chk}' isn't a photo check (one of {', '.join(VISUAL_CHECKS)})")
    elif checks is not None and chk not in checks:
        why.append(f"check '{chk}' isn't in this scorecard")
    if ins.get("zone") not in ZONES:
        why.append("zone must be one of: " + ", ".join(ZONES))
    ask, look = (" ".join(str(ins.get(k) or "").split()) for k in ("ask", "look_for"))
    if not ask:
        why.append("no ask")
    if not look:
        why.append("no look_for")
    if why:
        return None, "; ".join(why)
    return {"id": "issue_" + slug(issue.get("area")), "zone": ins["zone"], "check": chk,
            "title": f"Weak spot: {issue.get('area')}", "ask": ask, "look_for": look, "covers": "partial",
            "source": "model_issue", "issue": issue.get("area")}, None


def build_steps(sc):
    """The ordered checklist for this car: per zone, model weak spots first, then the standard steps.
    Returns (steps, invalid) where invalid = [(area, why)] for model issues that weren't planned."""
    v = sc.get("vehicle", {})
    rows = list(STANDARD_STEPS)
    if re.search(r"\b(awd|4wd|4x4|all[- ]wheel|four[- ]wheel)\b", str(v.get("drivetrain") or ""), re.I):
        rows += AWD_STEPS
    checks = scorecard.check_map(sc)
    std = [{"id": i, "zone": z, "check": c, "title": t, "ask": a, "look_for": lf,
            "covers": "partial" if i in PARTIAL_STEPS else "full", "source": "standard", "issue": None}
           for i, z, c, t, a, lf in rows if c in checks]
    taken = {s["id"] for s in std}
    weak, invalid = [], []
    for m in sc.get("model_issues") or []:
        s, why = issue_step(m, checks)
        if why:
            invalid.append((m.get("area"), why))
        elif s:
            s["id"] = unique(s["id"], taken)  # two areas with the same 40-char slug get _2, _3
            taken.add(s["id"])
            weak.append(s)
    out = []
    for zone in ZONES:
        out += [w for w in weak if w["zone"] == zone] + [s for s in std if s["zone"] == zone]
    return out, invalid


def blank(step):
    return dict(step, status="not_checked", reason=None, photos=[], evidence=None, recorded_at=None, history=[])


# ----------------------------------------------------------------------------- scorecard updates
def step_line(s):
    mark = {"pass": "✓", "concern": "!", "fail": "✕"}.get(s["status"], "?")
    why = f": {s['reason']}" if s.get("reason") else ""
    return f"{mark} {s['title']}{why}" + (" (kept from an earlier plan)" if s.get("orphaned") else "")


SEVERITY = {"not_checked": 0, "pass": 1, "concern": 2, "fail": 3}
MARK = {"pass": "✓", "concern": "!", "fail": "✕"}


def _start(h):
    return max((i for i, e in enumerate(h) if e.get("supersede")), default=0)


def window(step):
    """History entries that still count: from the last --supersede entry on (all of them if none)."""
    h = step.get("history") or []
    return h[_start(h):]


def effective(step):
    """The step's result is the worst entry in its window (latest wins a tie); not checked only if nothing else."""
    w = window(step)
    if not w:
        return None
    return max(reversed(w), key=lambda e: SEVERITY[e["result"]])


def superseded(step):
    """[(entry, why)]: concern/fail entries a later --supersede replaced, each labeled with the reason of the
    first supersede after it (shown in the check detail, never hidden)."""
    h = step.get("history") or []
    out = []
    for i, e in enumerate(h[:_start(h)]):
        if e["result"] in ("concern", "fail"):
            out.append((e, next(x["supersede"] for x in h[i + 1:] if x.get("supersede"))))
    return out


def strip_walkthrough(detail, wrote=None):
    """A detail without the walkthrough's own segment (it is rewritten on every record). With `wrote` (the detail
    the walkthrough last wrote) only that exact segment is cut, so text another writer appended after it (a
    drive_notes quote) is kept; otherwise everything from "Walkthrough: " on is the walkthrough's."""
    detail = detail or ""
    seg = None
    if wrote and "Walkthrough: " in wrote:
        seg = wrote[wrote.index("Walkthrough: "):]
    if seg and seg in detail:
        i = detail.index(seg)
        head, tail = detail[:i].rstrip(" ·;"), detail[i + len(seg):].lstrip(" ·;")
        return " · ".join(x for x in (head, tail) if x) or None
    i = detail.find("Walkthrough: ")
    return (detail[:i] if i >= 0 else detail).rstrip(" ·") or None


def refresh_base(sc, check_id):
    """The check as its other writers left it, kept in inspection.base[check]. Taken whenever the check's last
    writer (`set_by`) isn't the walkthrough: fill-obd, `scorecard set`, previsit, drive_notes, the listing. A check
    the walkthrough wrote that no longer matches what it wrote was changed by an unstamped writer (a hand edit of
    the JSON): that is a new base too. The walkthrough's own value and detail segment are dropped from a base.
    An override write (`scorecard set --supersede`, or a later set at that override's status) is never a base: it
    is recorded as the hand decision (`inspection.hand[check]` = override id) and, while that override stands, the
    effective base is its `to`. Once it is undone, the stored pre-override base counts again."""
    ins = sc["inspection"]
    ch = scorecard.check_map(sc).get(check_id)
    if ch is None:
        return None
    live = {k: ch.get(k) for k in FIELDS}
    wrote = (ins.get("applied") or {}).get(check_id)
    hand = scorecard.override_write(ch)
    if ch.get("set_by") == "walkthrough" and (wrote is None or live == wrote):
        pass  # the walkthrough's own result: nothing new
    elif hand:
        ins.setdefault("hand", {})[check_id] = hand["id"]
    elif ch.get("set_by") == "manual" and ch.get("override_write") is not None:
        pass  # an undone override's write: still no base, the pre-override base counts again
    else:
        new_base(ins, ch, check_id, live, wrote)
    hid = (ins.get("hand") or {}).get(check_id)
    ov = next((o for o in scorecard.standing_overrides(ch) if hid is not None and o.get("id") == hid), None)
    if ov:  # the hand decision: the override's status over the base's own text (the override's text stays on it)
        pre = (ins.get("base") or {}).get(check_id) or {}
        clean = not scorecard.is_assumed(pre)
        return {"status": ov["to"], "value": pre.get("value") if clean else None,
                "detail": pre.get("detail") if clean else None, "set_by": "manual",
                "set_at": ov.get("at"), "override": ov["id"]}
    return (ins.get("base") or {}).get(check_id)


def new_base(ins, ch, check_id, live, wrote):
    """Another writer's result becomes the base; it also ends any override hand decision."""
    (ins.get("hand") or {}).pop(check_id, None)
    b = dict(live, set_by=ch.get("set_by") if ch.get("set_by") != "walkthrough" else "unstamped",
             set_at=ch.get("set_at"))
    if wrote and b["value"] == wrote.get("value"):
        b["value"] = None  # `scorecard set leaks warn` keeps the walkthrough's value; it isn't the writer's
    b["detail"] = strip_walkthrough(b["detail"], (wrote or {}).get("detail"))
    ins.setdefault("base", {})[check_id] = b
    return b


def combine(base, wt):
    """Effective status from the base and the walkthrough's own verdict, order fail > warn > pass > pending:
    base pending (or na) → the walkthrough's; walkthrough pending → the base's; otherwise the worse of the two.
    So the walkthrough only makes a check worse, or moves it from pending to pass."""
    if wt == "pending":
        return base or "pending"
    if base in (None, "pending", "na"):
        return wt
    return max(base, wt, key=lambda x: ORDER[x])


def walkthrough_verdict(steps, check_id):
    """The walkthrough's own status for a check: fail if any step failed, warn if any concern; pass only when every
    step passed, some step covers the whole check, and the check isn't one photos can't settle; else pending."""
    res = [s["status"] for s in steps]
    full = any(s.get("covers") == "full" for s in steps) and check_id not in NEVER_PASS
    if "fail" in res:
        return "fail", full
    if "concern" in res:
        return "warn", full
    return ("pass" if full and all(r == "pass" for r in res) else "pending"), full


def undo_overrides(sc, check_id):
    """A new answer on a step a `scorecard set --supersede` overruled undoes that override: the photos count again.
    Marks it `undone` and returns one message per override undone (record prints them). Its hand decision stops
    counting: the check goes back to the pre-override base + the photos. A re-plan adds no answers, so it never
    undoes one."""
    ch = scorecard.check_map(sc).get(check_id)
    if not ch:
        return []
    steps = {s["id"]: s for s in sc["inspection"]["steps"]}
    out = []
    for ov in scorecard.standing_overrides(ch):
        new = [sid for sid in ov.get("steps", []) if sid in steps
               and len(steps[sid].get("history") or []) > (ov.get("seen") or {}).get(sid, 0)]
        if not new:
            continue
        ov["undone"] = {"at": dt.datetime.now().isoformat(timespec="seconds"), "by": "walkthrough", "steps": new}
        out.append(f"{check_id}: override undone" + (f" (\"{ov['reason']}\")" if ov.get("reason") else "")
                   + f": a newer answer on {', '.join(new)} counts again. Re-run `scorecard set ...`"
                   + ("" if ov.get("by_eye") else " --supersede") + " to overrule it again.")
    return out


def apply_to_check(sc, check_id):
    """Recompute one scorecard check: combine(base, walkthrough). Only checks with an answered step change.
    Orphaned steps (no longer in the plan) still count toward the check they were answered for."""
    ins = sc["inspection"]
    ch = scorecard.check_map(sc).get(check_id)
    steps = [s for s in ins["steps"] if s["check"] == check_id]
    if ch is None or not any(s["recorded_at"] for s in steps):
        return None
    base = refresh_base(sc, check_id) or {}
    # steps a standing `scorecard set --supersede` overruled (no new answer since) don't vote: the hand decides
    over = [s for s in steps if scorecard.override_covers(ch, s)]
    voting = [s for s in steps if s not in over]
    wt, full = walkthrough_verdict(voting, check_id) if voting else ("pending", False)
    res = [s["status"] for s in steps]
    done = sum(1 for r in res if r != "not_checked")
    flagged = [s for s in voting if s["status"] == "fail"] + [s for s in voting if s["status"] == "concern"]
    wt_value = scorecard.soft_lower(flagged[0]["title"]) if flagged else f"{done}/{len(steps)} checked"
    shown = flagged or [s for s in voting if s["status"] == "pass"]
    bits = [step_line(s) for s in shown[:3]]
    if over:
        bits.append("Overruled by hand: " + ", ".join(step_line(s) for s in over))
    for s in steps:
        for e, why in superseded(s):
            bits.append(f"Superseded {MARK[e['result']]} {s['title']}: {e['reason']} (replaced: {why})")
    missing = [s for s in steps if s["status"] == "not_checked"]
    if missing:
        bits.append("Not checked: " + ", ".join(scorecard.soft_lower(s["title"]) + (f" ({s['reason']})" if s["reason"] else "")
                                               for s in missing))
    if not full and wt == "pending" and all(s["status"] == "pass" for s in voting) and voting:
        bits.append("Photos cover only part of this check; finish it by hand")
    by_eye = [s for s in steps if s["evidence"] == "owner" and s["status"] != "not_checked"]
    if by_eye:
        bits.append("Buyer's word, no photo: " + ", ".join(scorecard.soft_lower(s["title"]) for s in by_eye))
    b_status = base.get("status")
    if scorecard.is_assumed({"status": b_status, "detail": base.get("detail")}):
        # "Not inspected; assume it passes" is no verdict: the walkthrough is the inspection, so the base is pending
        # and its detail is dropped (else the check would still read as assumed, or an unanswered step as a pass)
        b_status, base = "pending", dict(base, detail=None, value=None)
    status = combine(b_status, wt)
    wt_wins = wt != "pending" and (b_status in (None, "pending", "na") or ORDER[wt] > ORDER[b_status])
    who = WHO.get(base.get("set_by"), "elsewhere")
    if wt_wins or status == "pending":
        value, lead = wt_value, base.get("detail")
    else:  # the base decides: say who set it, even when they left no value or detail
        value = base.get("value") or f"set {who}"
        lead = base.get("detail") or f"{status.capitalize()} set {who}"
    detail = ((lead + " · ") if lead else "") + "Walkthrough: " + ". ".join(bits)
    ch["status"], ch["value"], ch["detail"] = status, value, detail
    scorecard.stamp(ch, "walkthrough")
    ins.setdefault("applied", {})[check_id] = {k: ch.get(k) for k in FIELDS}
    return ch


def apply_to_issue(sc, step):
    """A weak-spot step sets its model issue's `this_car`: concern/fail → yes, pass → no_sign (never over a yes).

    A yes the walkthrough set itself is stamped (`this_car_by: walkthrough`, with the value it replaced and the
    note it wrote), so a superseding pass can undo it. A yes from anyone else (seller, report, owner) stays."""
    if not step.get("issue"):
        return
    for m in sc.get("model_issues") or []:
        if m.get("area") == step["issue"]:
            ours = m.get("this_car_by") == "walkthrough" and m.get("this_car_note") == (m.get("this_car_prior") or {}).get("wrote")
            if step["status"] in ("concern", "fail"):
                if m.get("this_car") != "yes" or ours:
                    prior = m["this_car_prior"] if ours else {"this_car": m.get("this_car"), "note": m.get("this_car_note")}
                    m["this_car_by"], m["this_car_prior"] = "walkthrough", dict(prior, wrote=step["reason"])
                m["this_car"], m["this_car_note"] = "yes", step["reason"]
            elif step["status"] == "pass" and m.get("this_car") == "yes" and ours:
                prior = m.pop("this_car_prior")
                m.pop("this_car_by")
                if prior.get("this_car") in (None, "not_checked", "no_sign"):
                    m["this_car"], m["this_car_note"] = "no_sign", step["reason"]
                else:
                    m["this_car"], m["this_car_note"] = prior["this_car"], prior.get("note")
            elif step["status"] == "pass" and m.get("this_car") in (None, "not_checked", "no_sign"):
                m["this_car"], m["this_car_note"] = "no_sign", step["reason"]


# ----------------------------------------------------------------------------- commands
def cmd_plan(a):
    d = scorecard.resolve_dir(a.dir)
    sc = scorecard.load(d)
    ins = sc.get("inspection") or {}
    olds = ins.get("steps", [])
    old = {s["id"]: s for s in olds}
    new, invalid = build_steps(sc)
    by_id = {s["id"]: s for s in new}  # planned ids before any old step is matched
    # Each planned step takes over the old step for the same (issue, check), keeping that step's id and answers:
    # first the old step with its own id, then (weak spots) any old step for the same issue and check, answered
    # ones first. So a step re-planned under a new id (`issue_x_2` after its check changed) keeps that id (#66).
    key = lambda s: (s.get("issue"), s["check"])  # noqa: E731
    prev, used = {}, set()
    for s in new:
        o = old.get(s["id"])
        if o and key(o) == key(s):
            prev[id(s)] = o
            used.add(o["id"])
    for s in new:
        if id(s) in prev or not s.get("issue"):
            continue
        o = next((o for o in sorted(olds, key=lambda o: not o.get("history"))
                  if o["id"] not in used and o.get("issue") and key(o) == key(s)), None)
        if o:
            prev[id(s)] = o
            used.add(o["id"])
            s["id"] = o["id"]
    # An answered step never disappears on a re-plan: if it's no longer planned (inspect: false, area renamed) or now
    # planned for another check, it stays as an orphan and still counts toward the check it was answered for.
    orphans = []
    for o in olds:
        if not o.get("history") or o["id"] in used:
            continue
        n = next((s for s in new if o.get("issue") and s.get("issue") == o["issue"]), None) or by_id.get(o["id"])
        why = f"now planned for {n['check']}" if n else "no longer planned"
        orphans.append(dict(o, orphaned=True, orphan_why=why))
    taken = {o["id"] for o in orphans} | {s["id"] for s in new if id(s) in prev}
    for s in new:
        if id(s) not in prev:  # a new step gets an id no kept step has; an answered one keeps its own
            s["id"] = unique(s["id"], taken)
            taken.add(s["id"])
    steps = []
    for s in new:
        p = prev.get(id(s))
        keep = {k: p.get(k) for k in ("status", "reason", "photos", "evidence", "recorded_at", "history")} if p else {}
        steps.append(dict(blank(s), **keep))
    ordered = []
    for zone in ZONES:
        ordered += [s for s in steps if s["zone"] == zone] + [o for o in orphans if o.get("zone") == zone]
    ordered += [o for o in orphans if o.get("zone") not in ZONES]
    steps = ordered
    for k in ("prior", "outside"):  # round-1 fields, replaced by base/applied
        ins.pop(k, None)
    sc["inspection"] = dict(ins, created=ins.get("created") or dt.date.today().isoformat(), steps=steps)
    for cid in dict.fromkeys(s["check"] for s in steps):
        refresh_base(sc, cid)
        apply_to_check(sc, cid)
    scorecard.save(d, sc)
    v = sc.get("vehicle", {})
    name = " ".join(str(x) for x in (v.get("year"), v.get("make"), v.get("model")) if x)
    weak = [s for s in steps if s["source"] == "model_issue"]
    print(f"{name}: {len(steps)} photo steps" + (f", {len(weak)} known weak spot{'s' * (len(weak) != 1)}" if weak else ""))
    zone = None
    for n, s in enumerate(steps, 1):
        if s["zone"] != zone:
            zone = s["zone"]
            print(f"{zone.capitalize()}:")
        mark = {"pass": "✓", "concern": "!", "fail": "✕"}.get(s["status"], " ")
        print(f" {n:2d}. {mark} {s['title']}  [{s['id']} → {s['check']}" + (", partial" if s["covers"] == "partial" else "") + "]")
    kept = [s for s in steps if s.get("orphaned")]
    if kept:
        print("Kept from earlier: " + "; ".join(f"{s['title']} [{s['id']} → {s['check']}, {s['status']}] ({s['orphan_why']})"
                                                for s in kept))
    if invalid:
        print("Not planned / invalid: " + "; ".join(f"{a} ({why})" for a, why in invalid))


def need_plan(d):
    sc = scorecard.load(d)
    if not (sc.get("inspection") or {}).get("steps"):
        sys.exit(f"no walkthrough yet: run `./diag run inspection plan {d}` first")
    return sc


def cmd_next(a):
    d = scorecard.resolve_dir(a.dir)
    sc = need_plan(d)
    steps = sc["inspection"]["steps"]
    todo = [s for s in steps if not s["recorded_at"]]
    if a.json:
        nxt = todo[0] if todo else None
        print(json.dumps({"step": nxt, "number": steps.index(nxt) + 1 if nxt else None, "total": len(steps),
                          "left": len(todo)}, indent=2, ensure_ascii=False))
        return
    if not todo:
        print(f"All {len(steps)} steps answered.")
        print(scorecard.inspection_summary(sc)["line"])
        return
    s = todo[0]
    print(f"Step {steps.index(s) + 1}/{len(steps)} · {s['zone']} · {s['title']}" + ("  (known weak spot)" if s["issue"] else ""))
    print(f"Ask: {s['ask']}")
    print(f"Look for: {s['look_for']}")
    print(f"Record: ./diag run inspection record {a.dir} {s['id']} --result pass|concern|fail|not-checked "
          f"--reason \"...\" --photo <photo.jpg>")


def store_photo(d, step_id, src):
    src = Path(src).expanduser()
    if not src.is_file():
        sys.exit(f"no such photo: {src}")
    data = src.read_bytes()
    try:
        clean = photo.strip_jpeg_metadata(data)
    except ValueError:
        sys.exit(f"{src} isn't a JPEG. Convert it first: ./diag run photo {src} <out.jpg>")
    folder = d / "inspection"
    folder.mkdir(parents=True, exist_ok=True)
    n, dst = 1, folder / f"{step_id}.jpg"
    while dst.exists():
        n += 1
        dst = folder / f"{step_id}_{n}.jpg"
    dst.write_bytes(clean)
    return dst.relative_to(d).as_posix()


def record(d, step_id, result, reason, photo_path=None, by_eye=False, supersede=None):
    """Record one step's typed result. Returns (step, check or None). Raises SystemExit on bad input.

    Every answer is appended to the step's history; the step shows the worst answer since the last
    --supersede. A milder answer than the current one needs --supersede "why", and can't replace a
    photo-backed answer without a photo of its own."""
    sc = need_plan(d)
    steps = {s["id"]: s for s in sc["inspection"]["steps"]}
    if step_id not in steps:
        sys.exit(f"unknown step '{step_id}'. Steps: " + ", ".join(steps))
    if result not in RESULTS:
        sys.exit(f"--result must be one of {', '.join(RESULTS)}")
    reason = " ".join(str(reason or "").split())
    if not reason:
        sys.exit("--reason is required: one line saying what the photo shows (or why it couldn't be checked)")
    if len(reason) > 200:
        sys.exit(f"reason is over 200 characters ({len(reason)}): keep it to one line")
    if result == "pass" and not photo_path and not by_eye:
        sys.exit("a pass needs --photo (a photo you looked at) or --by-eye (the buyer looked and said so). "
                 "Not sure? Record --result not-checked with the reason.")
    s = steps[step_id]
    new = "not_checked" if result == "not-checked" else result
    cur = effective(s)
    supersede = " ".join(str(supersede or "").split()) or None
    milder = bool(cur) and new != "not_checked" and SEVERITY[new] < SEVERITY[cur["result"]]
    if milder:
        if not supersede:
            sys.exit(f"{step_id} is already {cur['result']} ({cur['reason']}). A milder answer doesn't replace it: "
                     f"add --supersede \"why\" (e.g. a clearer retake) to replace it.")
        if not photo_path and any(e.get("evidence") == "photo" and SEVERITY[e["result"]] > SEVERITY[new] for e in window(s)):
            sys.exit(f"{step_id}: a {cur['result']} backed by a photo can only be superseded with a new photo (--photo), not by eye.")
    else:
        supersede = None  # nothing milder to replace: a normal answer
    entry = {"result": new, "reason": reason, "evidence": "photo" if photo_path else ("owner" if by_eye else None),
             "photos": [store_photo(d, step_id, photo_path)] if photo_path else [],
             "at": dt.datetime.now().isoformat(timespec="seconds"), "supersede": supersede}
    s.setdefault("history", []).append(entry)
    eff = effective(s)
    s["status"], s["reason"], s["evidence"] = eff["result"], eff["reason"], eff["evidence"]
    s["photos"] = [ph for e in s["history"] for ph in e.get("photos") or []]
    s["recorded_at"] = entry["at"]
    notes = undo_overrides(sc, s["check"])
    for n in notes:
        print(n)
    ch = apply_to_check(sc, s["check"])
    apply_to_issue(sc, s)
    scorecard.save(d, sc)
    return s, ch


def cmd_record(a):
    d = scorecard.resolve_dir(a.dir)
    s, ch = record(d, a.step, a.result, a.reason, a.photo, a.by_eye, a.supersede)
    print(step_line(s) + (f"  (photo {s['photos'][-1]})" if a.photo else ""))
    if ch:
        print(f"{ch['id']}: {ch['status']}" + (f" ({ch['value']})" if ch.get("value") else ""))
    sc = scorecard.load(d)
    left = [x for x in sc["inspection"]["steps"] if not x["recorded_at"]]
    print(f"{len(left)} step{'s' * (len(left) != 1)} left" + (f". Next: {left[0]['title']}" if left else ""))


def cmd_status(a):
    d = scorecard.resolve_dir(a.dir)
    sc = need_plan(d)
    steps = sc["inspection"]["steps"]
    summ = scorecard.inspection_summary(sc)
    if a.json:
        print(json.dumps({"summary": summ, "steps": steps}, indent=2, ensure_ascii=False))
        return
    print(summ["line"])
    zone = None
    for s in steps:
        if s["zone"] != zone:
            zone = s["zone"]
            print(f"{zone.capitalize()}:")
        line = step_line(s)
        if s["status"] == "not_checked" and not s["reason"]:
            line += " (not answered)"
        print(" " + line)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest="cmd", required=True)
    p = sp.add_parser("plan", help="build or refresh the ordered checklist (keeps answers)")
    p.add_argument("dir")
    p.set_defaults(fn=cmd_plan)
    p = sp.add_parser("next", help="the next unanswered step")
    p.add_argument("dir")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_next)
    p = sp.add_parser("record", help="record one step's result (Claude read the photo)")
    p.add_argument("dir")
    p.add_argument("step")
    p.add_argument("--result", required=True, choices=RESULTS)
    p.add_argument("--reason", required=True, help="one line: what the photo shows, or why it couldn't be checked")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--photo", help="the JPEG you looked at (convert HEIC/PNG first with `photo`)")
    g.add_argument("--by-eye", action="store_true", help="no photo: the buyer looked and told you")
    p.add_argument("--supersede", metavar="WHY", help="replace a worse earlier answer for this step (e.g. a clearer "
                   "retake); the old one stays in the history and in the check detail")
    p.set_defaults(fn=cmd_record)
    p = sp.add_parser("status", help="every step and the not-checked list")
    p.add_argument("dir")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_status)
    a = ap.parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    main()
