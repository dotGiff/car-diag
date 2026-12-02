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
photo can show; no keyword guessing), placed first in its zone. Rules: the walkthrough can only make a check
worse or move it from pending to pass, never lift a warn/fail set elsewhere; a step's answer is the worst in
its history unless replaced with --supersede; partial steps (brake rotor, dash lights) never pass a check. Schema: docs/purchase-check-spec.md §inspection.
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
# (brakes), and the dash lights say nothing about A/C, heat or windows (electrics_ac). They can only make
# their check worse or leave it pending; the rest of the check stays on the manual list.
PARTIAL_STEPS = {"brake_rotor", "dash_lights"}


def slug(s):
    return re.sub(r"[^a-z0-9]+", "_", str(s).lower()).strip("_")[:40] or "issue"


def issue_step(issue):
    """A step for a model weak spot, only when the issue has an explicit `inspect` block (Claude decided in
    /car-intake that a photo can show it). No keyword guessing. Returns None for `inspect: false` or no block.
    inspect = {check, zone, ask, look_for, covers?}; covers defaults to partial (a weak spot alone never passes a check)."""
    ins = issue.get("inspect")
    if not isinstance(ins, dict):
        return None
    zone = ins.get("zone") if ins.get("zone") in ZONES else "underneath"
    ask = ins.get("ask") or f"Photo: where this shows on this car. Look for: {issue.get('signs') or issue.get('problem')}."
    look = ins.get("look_for") or (f"Known problem on this model: {issue.get('problem')}. No sign of it: pass. "
                                   "Early signs: concern. Clear signs: fail.")
    return {"id": "issue_" + slug(issue.get("area")), "zone": zone, "check": ins.get("check") or "leaks",
            "title": f"Weak spot: {issue.get('area')}", "ask": ask, "look_for": look,
            "covers": "full" if ins.get("covers") == "full" else "partial",
            "source": "model_issue", "issue": issue.get("area")}


def unplanned_issues(sc):
    """Model issues with no `inspect` key at all: nobody has decided yet whether a photo can show them."""
    return [m.get("area") for m in sc.get("model_issues") or [] if "inspect" not in m]


def build_steps(sc):
    """The ordered checklist for this car: per zone, model weak spots first, then the standard steps."""
    v = sc.get("vehicle", {})
    rows = list(STANDARD_STEPS)
    if re.search(r"\b(awd|4wd|4x4|all[- ]wheel|four[- ]wheel)\b", str(v.get("drivetrain") or ""), re.I):
        rows += AWD_STEPS
    checks = scorecard.check_map(sc)
    std = [{"id": i, "zone": z, "check": c, "title": t, "ask": a, "look_for": lf,
            "covers": "partial" if i in PARTIAL_STEPS else "full", "source": "standard", "issue": None}
           for i, z, c, t, a, lf in rows if c in checks]
    weak = [s for s in (issue_step(m) for m in sc.get("model_issues") or []) if s and s["check"] in checks]
    seen, out = set(), []
    for zone in ZONES:
        for s in [w for w in weak if w["zone"] == zone] + [s for s in std if s["zone"] == zone]:
            if s["id"] in seen:
                continue
            seen.add(s["id"])
            out.append(s)
    return out


def blank(step):
    return dict(step, status="not_checked", reason=None, photos=[], evidence=None, recorded_at=None, history=[])


# ----------------------------------------------------------------------------- scorecard updates
def step_line(s):
    mark = {"pass": "✓", "concern": "!", "fail": "✕"}.get(s["status"], "?")
    why = f": {s['reason']}" if s.get("reason") else ""
    return f"{mark} {s['title']}{why}"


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
    """Concern/fail entries that a later --supersede replaced (shown in the check detail, never hidden)."""
    h = step.get("history") or []
    st = _start(h)
    return [e for e in h[:st] if e["result"] in ("concern", "fail")], (h[st].get("supersede") if st else None)


def outside_verdict(sc, check_id):
    """What the check says when it differs from what the walkthrough last wrote (or, before the walkthrough
    wrote anything, from the plan-time snapshot): a verdict from elsewhere, e.g. `scorecard set leaks warn`.
    Remembered in inspection.outside so later recomputes still see it."""
    ins = sc["inspection"]
    ch = scorecard.check_map(sc)[check_id]
    live = {k: ch.get(k) for k in ("status", "value", "detail")}
    base = (ins.get("applied") or {}).get(check_id) or (ins.get("prior") or {}).get(check_id)
    if live != base:
        ins.setdefault("outside", {})[check_id] = live
    return (ins.get("outside") or {}).get(check_id)


def floor(sc, check_id):
    """The status the walkthrough can't improve on: the worst warn/fail among the plan-time snapshot and any
    outside verdict (live check changed by someone else after the walkthrough last wrote it)."""
    out = outside_verdict(sc, check_id) or {}
    cands = [(sc["inspection"].get("prior") or {}).get(check_id) or {}, out]
    bad = [c for c in cands if c.get("status") in ("warn", "fail")]
    return max(bad, key=lambda c: WORSE[c["status"]]) if bad else None


def apply_to_check(sc, check_id):
    """Recompute one scorecard check from its walkthrough steps. Only checks with an answered step change.

    fail if any step failed, warn if any concern; pass only when every step passed and the steps cover the
    whole check (some step `covers: full`); otherwise pending. The walkthrough never lifts a warn/fail that
    came from elsewhere (see floor): it can only make a check worse, or move it from pending to pass."""
    ins = sc["inspection"]
    steps = [s for s in ins["steps"] if s["check"] == check_id]
    if not any(s["recorded_at"] for s in steps):
        return None
    ch = scorecard.check_map(sc)[check_id]
    keep = floor(sc, check_id)
    res = [s["status"] for s in steps]
    full = any(s.get("covers", "full") == "full" for s in steps)
    status = ("fail" if "fail" in res else "warn" if "concern" in res else
              "pass" if full and all(r == "pass" for r in res) else "pending")
    done = sum(1 for r in res if r != "not_checked")
    flagged = [s for s in steps if s["status"] == "fail"] + [s for s in steps if s["status"] == "concern"]
    value = scorecard.soft_lower(flagged[0]["title"]) if flagged else f"{done}/{len(steps)} checked"
    shown = flagged or [s for s in steps if s["status"] == "pass"]
    bits = [step_line(s) for s in shown[:3]]
    for s in steps:
        old, why = superseded(s)
        for e in old:
            bits.append(f"Superseded {MARK[e['result']]} {s['title']}: {e['reason']} (replaced: {why})")
    missing = [s for s in steps if s["status"] == "not_checked"]
    if missing:
        bits.append("Not checked: " + ", ".join(scorecard.soft_lower(s["title"]) + (f" ({s['reason']})" if s["reason"] else "")
                                               for s in missing))
    if not full and status == "pending" and all(r == "pass" for r in res):
        bits.append("Photos cover only part of this check; finish it by hand")
    by_eye = [s for s in steps if s["evidence"] == "owner" and s["status"] != "not_checked"]
    if by_eye:
        bits.append("Buyer's word, no photo: " + ", ".join(scorecard.soft_lower(s["title"]) for s in by_eye))
    detail = "Walkthrough: " + ". ".join(bits)
    out = (ins.get("outside") or {}).get(check_id) or {}
    if status == "pending" and out.get("status") == "pass" and not keep:
        # a pass set by hand after/around the walkthrough (e.g. brakes from the drive) isn't undone by photos
        # that can't settle the check; record that the walkthrough left it alone
        ins.setdefault("applied", {})[check_id] = {k: ch.get(k) for k in ("status", "value", "detail")}
        return ch
    if keep and WORSE[keep["status"]] >= WORSE[status]:
        status, value = keep["status"], keep.get("value") or value
        detail = (keep.get("detail") or "") + (" · " if keep.get("detail") else "") + detail
    elif keep and keep.get("detail"):
        detail += " · Earlier: " + keep["detail"]
    ch["status"], ch["value"], ch["detail"] = status, value, detail
    ins.setdefault("applied", {})[check_id] = {"status": status, "value": value, "detail": detail}
    return ch


def apply_to_issue(sc, step):
    """A weak-spot step sets its model issue's `this_car`: concern/fail → yes, pass → no_sign (never over a yes)."""
    if not step.get("issue"):
        return
    for m in sc.get("model_issues") or []:
        if m.get("area") == step["issue"]:
            if step["status"] in ("concern", "fail"):
                m["this_car"], m["this_car_note"] = "yes", step["reason"]
            elif step["status"] == "pass" and m.get("this_car") in (None, "not_checked", "no_sign"):
                m["this_car"], m["this_car_note"] = "no_sign", step["reason"]


# ----------------------------------------------------------------------------- commands
def cmd_plan(a):
    d = scorecard.resolve_dir(a.dir)
    sc = scorecard.load(d)
    old = {s["id"]: s for s in (sc.get("inspection") or {}).get("steps", [])}
    steps = []
    for s in build_steps(sc):
        prev = old.get(s["id"])
        keep = {k: prev.get(k) for k in ("status", "reason", "photos", "evidence", "recorded_at", "history")} if prev else {}
        steps.append(dict(blank(s), **keep))
    C = scorecard.check_map(sc)
    ins = sc.get("inspection") or {}
    prior = ins.get("prior") or {}
    for cid in dict.fromkeys(s["check"] for s in steps):
        if cid not in prior:  # snapshot what the check said before the walkthrough first touched it
            prior[cid] = {k: C[cid].get(k) for k in ("status", "value", "detail")}
    sc["inspection"] = dict(ins, created=ins.get("created") or dt.date.today().isoformat(), steps=steps, prior=prior)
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
    todo = unplanned_issues(sc)
    if todo:
        print("Not planned (add inspect to the model issue, or inspect: false): " + "; ".join(str(t) for t in todo))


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
    entry = {"result": new, "reason": reason[:200], "evidence": "photo" if photo_path else ("owner" if by_eye else None),
             "photos": [store_photo(d, step_id, photo_path)] if photo_path else [],
             "at": dt.datetime.now().isoformat(timespec="seconds"), "supersede": supersede}
    s.setdefault("history", []).append(entry)
    eff = effective(s)
    s["status"], s["reason"], s["evidence"] = eff["result"], eff["reason"], eff["evidence"]
    s["photos"] = [ph for e in s["history"] for ph in e.get("photos") or []]
    s["recorded_at"] = entry["at"]
    ch = apply_to_check(sc, s["check"])
    apply_to_issue(sc, s)
    scorecard.save(d, sc)
    return s, ch


def cmd_record(a):
    d = scorecard.resolve_dir(a.dir)
    s, ch = record(d, a.step, a.result, a.reason, a.photo, a.by_eye, a.supersede)
    print(step_line(s) + (f"  (photo {s['photos'][-1]})" if a.photo else ""))
    if ch:
        print(f"{ch['id']}: {ch['status']} ({ch['value']})")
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
