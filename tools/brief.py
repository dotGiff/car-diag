#!/usr/bin/env python3
"""Pre-job "bring this" brief: what to have ready before a hands-on test. Read-only, no adapter.

    ./diag run brief <test> [<test> ...]     the brief(s), short enough to read on a phone
    ./diag run brief list                    test ids, time, and the skills that show each one
    ./diag run brief check                   validate tools/briefs.json and every .claude/skills/*/SKILL.md
    --json                                   the raw definitions instead of text

One shared definition per test type lives in tools/briefs.json (tools, consumables, helper, time, the state
the car must be in, one safety line, and the skills that show it). A skill shows a brief by telling Claude to
run `./diag run brief <id>` before its first hands-on step; `check` (and tests/test_brief.py) fails when:
  - a skill runs `brief <id>` for an id with no definition,
  - a skill listed under a brief's `skills` (or a `planned` one that now exists) never shows that brief,
  - a skill dir shows no brief at all and isn't in `no_hands_on`,
  - a skill's first brief comes after its first hands-on step (obd_log, leak_hunt, a coil swap, charging
    log/guide, cue),
  - a definition is missing a field, has more than one safety line, or renders too long for a phone.
`./diag run brief <placeholder>` in angle brackets (e.g. `<test>`) counts as showing a brief (a skill that
re-runs whichever test found the fault). Stdlib only.
"""
import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = Path(__file__).resolve().parent / "briefs.json"
SKILLS = ROOT / ".claude" / "skills"

FIELDS = ("title", "time", "car", "tools", "consumables", "helper", "optional", "safety", "skills", "planned",
          "source")
LIST_FIELDS = ("tools", "consumables", "optional", "skills", "planned")
MAX_LINES = 7          # one brief, including the "Always" line
MAX_CHARS = 600        # about one phone screen
MAX_SAFETY = 110       # the safety line is one short sentence or two
SUBCOMMANDS = ("list", "check")
ID_RE = re.compile(r"^[a-z][a-z0-9-]*$")
# `./diag run brief a b` or `./diag <v> brief a` (in backticks): the ids up to the closing backtick
REF_RE = re.compile(r"\bdiag(?:\.cmd)?\s+\S+\s+brief((?:[ \t]+(?:<[^>`\n]+>|[a-z][a-z0-9-]*))+)")
# first hands-on step in a skill (searched after its first "## 1" heading, so the rules section doesn't count)
HANDS_ON_RE = re.compile(r"obd_log \w|leak_hunt \d|\$V leak_hunt|→ \*\*LH\*\*|swap its coil|charging (?:log|guide)"
                         r"|\bcue \"|spray_hunt")


def load(path=DATA):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


# ---------------------------------------------------------------------------------------------- render
def render(bid, b, always=None):
    """Phone-readable text for one brief. `always` adds the shared base line (laptop, adapter, phone)."""
    bring = list(b["tools"]) + list(b["consumables"])
    lines = [f"BRING THIS: {b['title']} · {b['time']}",
             f"Car: {b['car']}",
             "Bring: " + (" · ".join(bring) if bring else "nothing extra"),
             f"Helper: {b['helper']}"]
    if b["optional"]:
        lines.append("Optional: " + " · ".join(b["optional"]))
    if always:
        lines.append(f"Always: {always}")
    lines.append(f"SAFETY: {b['safety']}")
    return "\n".join(lines)


def render_many(data, ids):
    if len(ids) == 1:
        return render(ids[0], data["briefs"][ids[0]], data["always"])
    parts = [render(i, data["briefs"][i]) for i in ids]
    return "\n\n".join(parts) + f"\nAlways: {data['always']}"


# ----------------------------------------------------------------------------------------------- check
def skill_refs(text):
    """Brief ids (and <placeholders>) a SKILL.md shows, with the offset of each."""
    out = []
    for m in REF_RE.finditer(text):
        for tok in m.group(1).split():
            if tok in SUBCOMMANDS or tok.startswith("-"):
                continue
            out.append((tok, m.start()))
    return out


def first_hands_on(text):
    """Offset of the first hands-on command after the first numbered section, or None."""
    m = re.search(r"^## 1\b", text, re.M)
    start = m.start() if m else 0
    h = HANDS_ON_RE.search(text, start)
    return h.start() if h else None


def check_data(data):
    errs = []
    if not isinstance(data.get("always"), str) or not data["always"].strip():
        errs.append("briefs.json: 'always' (the base line) is missing")
    briefs = data.get("briefs") or {}
    if not briefs:
        errs.append("briefs.json: no briefs")
    for bid, b in briefs.items():
        if not ID_RE.match(bid) or bid in SUBCOMMANDS:
            errs.append(f"{bid}: id must be lowercase-with-dashes and not {'/'.join(SUBCOMMANDS)}")
        bad = False
        for f in FIELDS:
            if f not in b:
                errs.append(f"{bid}: missing field '{f}'")
            elif f in LIST_FIELDS and not isinstance(b[f], list):
                errs.append(f"{bid}: '{f}' must be a list")
            elif f not in LIST_FIELDS and (not isinstance(b[f], str) or not b[f].strip()):
                errs.append(f"{bid}: '{f}' must be a non-empty string")
            else:
                continue
            bad = True
        if bad:  # don't render a brief whose fields failed validation
            continue
        if "\n" in b["safety"] or len(b["safety"]) > MAX_SAFETY:
            errs.append(f"{bid}: safety must be one line of {MAX_SAFETY} characters or less")
        if not b["skills"] and not b["planned"]:
            errs.append(f"{bid}: no skill shows it (skills and planned are both empty)")
        text = render(bid, b, data.get("always"))
        if text.count("\n") + 1 > MAX_LINES or len(text) > MAX_CHARS:
            errs.append(f"{bid}: too long for a phone ({text.count(chr(10)) + 1} lines, {len(text)} chars; "
                        f"max {MAX_LINES} lines, {MAX_CHARS} chars)")
    return errs


def check_skills(data, skills_dir=SKILLS):
    """Errors tying the definitions to the skills. Returns (errors, {skill: [ids shown]})."""
    errs = []
    briefs = data.get("briefs") or {}
    exempt = set(data.get("no_hands_on") or [])
    dirs = sorted(p.parent.name for p in Path(skills_dir).glob("*/SKILL.md"))
    shown = {}
    for name in dirs:
        text = (Path(skills_dir) / name / "SKILL.md").read_text(encoding="utf-8")
        refs = skill_refs(text)
        shown[name] = list(dict.fromkeys(r for r, _ in refs))
        for ref, _ in refs:
            if not ref.startswith("<") and ref not in briefs:
                errs.append(f"{name}: shows brief '{ref}', but tools/briefs.json has no such test type")
        if not refs and name not in exempt:
            errs.append(f"{name}: shows no brief. Add `./diag run brief <id>` before its first hands-on step, "
                        f"or list it under no_hands_on in tools/briefs.json")
        if refs:
            hands = first_hands_on(text)
            if hands is not None and min(pos for _, pos in refs) > hands:
                errs.append(f"{name}: its first brief comes after its first hands-on step; move it earlier")
    for bid, b in briefs.items():
        for name in list(b.get("skills") or []) + list(b.get("planned") or []):
            if name in shown and bid not in shown[name]:
                errs.append(f"{name}: should show brief '{bid}' (tools/briefs.json lists it) but doesn't")
            elif name not in shown and name in (b.get("skills") or []):
                errs.append(f"{bid}: lists skill '{name}', which doesn't exist (move it to planned)")
    for name in exempt:
        if name in shown and shown[name]:
            errs.append(f"{name}: is under no_hands_on but shows a brief; take it out of no_hands_on")
    return errs, shown


def check(data, skills_dir=SKILLS):
    errs = check_data(data)
    serrs, shown = check_skills(data, skills_dir)
    return errs + serrs, shown


# ------------------------------------------------------------------------------------------------- CLI
def main(argv=None):
    ap = argparse.ArgumentParser(description="Pre-job 'bring this' brief for a hands-on test.")
    ap.add_argument("what", nargs="+", help="test id(s), or 'list', or 'check'")
    ap.add_argument("--json", action="store_true", help="raw definitions (or check results) as JSON")
    a = ap.parse_args(argv)
    data = load()
    briefs = data.get("briefs") or {}

    subs = [w for w in a.what if w in SUBCOMMANDS]
    if subs and len(a.what) > 1:
        print(f"'{subs[0]}' takes no test ids. Usage: brief <test> [<test> ...] | brief list | brief check",
              file=sys.stderr)
        return 2

    if a.what == ["check"]:
        errs, shown = check(data)
        if a.json:
            print(json.dumps({"ok": not errs, "errors": errs, "skills": shown}, indent=2))
        else:
            for name, ids in shown.items():
                print(f"{name:14} {' '.join(ids) if ids else '(no hands-on step)'}")
            print("\n".join(f"ERROR {e}" for e in errs) if errs else f"OK: {len(briefs)} briefs, {len(shown)} skills")
        return 1 if errs else 0

    if a.what == ["list"]:
        if a.json:
            print(json.dumps(briefs, indent=2, ensure_ascii=False))
            return 0
        for bid, b in briefs.items():
            who = ", ".join(b["skills"] + [f"{p} (planned)" for p in b["planned"]])
            print(f"{bid:15} {b['time']:50} {who}")
        return 0

    unknown = [w for w in a.what if w not in briefs]
    if unknown:
        print(f"no brief for: {', '.join(unknown)}. Known: {', '.join(briefs)}", file=sys.stderr)
        return 2
    if a.json:
        print(json.dumps({"always": data["always"], "briefs": {w: briefs[w] for w in a.what}},
                         indent=2, ensure_ascii=False))
    else:
        print(render_many(data, a.what))
    return 0


if __name__ == "__main__":
    sys.exit(main())
