#!/usr/bin/env python3
"""Maintenance due list: what's due, overdue or unknown for this car's engine at the owner's odometer.
`due` and `show` are read-only; `log` appends one row to repair-log.csv. No adapter, stdlib only, offline.

    ./diag <vehicle> maintenance due --odometer 162205 [--date YYYY-MM-DD] [--severe] [--explain] [--json]
    ./diag <vehicle> maintenance show                       # the schedule with its sources
    ./diag <vehicle> maintenance log <item> --odometer N [--date D] [--note TEXT]   # log done work exactly
    ./diag run maintenance due <dir> --odometer N [--log repair-log.csv] [--schedule maintenance.json]

The schedule is <dir>/maintenance.json (one per vehicle, built from the owner's manual with a source URL
for every interval; format in the file's _about and in examples/2012-ford-fusion/maintenance.json).
The history is <dir>/repair-log.csv. Rows written by `maintenance log` start with a `[maint:<item>]` tag
and are read exactly (the best way to log done work). Other rows go through a free-text reader. A row counts for an item only with positive evidence in work_done
that the work was DONE: one of the item's `done_forms` ("Oil change", "LOF", "Coolant flush", "Tire
rotation") standing as a record (only a remark after it), or one of its `nouns` with a PAST-TENSE done
verb (replaced, changed, installed, flushed, rotated, new, done, performed, serviced, R&R...) close by in
the same clause ("Replaced spark plugs", "Air filter replaced"). A part mentioned without that ("Spark
plugs fouled", "Bought plugs") or a to-do line ("Replace spark plugs", "Change oil and filter", "Rotate
tires") counts for nothing.
The latest matching row is the last time it was done (highest odometer when both rows have one, else
newest date). Log ONE done job per row, named plainly. A row that says declined, recommended, needed,
due, not / -n't, scheduled, next, todo, will, later, pending, bought, ordered, reinstalled, light, reset,
reminder, overdue, skip, requested, should, want, plan, ask, maybe, soon, tomorrow, wait, "in 3,000
miles", a "?" or an answer of no / N/A ("Coolant flush: no") and the like (ROW_VETO) counts for no item at all, even if it also names done work ("oil change;
declined coolant flush" counts nothing).
--explain prints which row each item matched, the rows that matched nothing (with a "not clearly done"
hint when they name an item), and the vetoed rows.

The odometer always comes from the owner (--odometer). It isn't available over OBD, and this tool never
takes it from a scan, the profile or the repair log. Without it, it stops and says to ask.

Each item reads:
  overdue   past the due mileage or date
  due       within DUE_SOON (1,000 mi / 30 days by default, `due_soon` in the schedule) of it, or at it
  ok        not due yet
  unknown   no record in repair-log.csv, and the car is past the first due point (or its age is unknown)
  no interval  nothing scheduled (e.g. a timing chain)
Intervals are "whichever comes first": miles from the last record's odometer, months from its date.
--severe uses the special operating conditions schedule where the manual gives one.
"""
import argparse
import csv
import datetime as dt
import functools
import json
import re
import sys
from pathlib import Path

DUE_SOON = {"miles": 1000, "days": 30}
AT_WINDOW = 3000  # a one-time service done within this many miles before its milestone counts (Ford: 3,000 mi)
ORDER = {"overdue": 0, "due": 1, "unknown": 2, "ok": 3, "no interval": 4}
LOG_HINT = ("Log done work with `./diag <vehicle> maintenance log <item> --odometer N [--date D]` "
            "so it's read exactly (items: `maintenance show`).")
LOG_COLUMNS = ["date", "odometer", "work_done", "codes_before", "codes_after", "parts_cost", "notes"]
ASK = ("Ask the owner for the odometer reading (it isn't available over OBD), then run:\n"
       "  ./diag <vehicle> maintenance due --odometer <miles>")


def parse_date(s):
    s = (s or "").strip()
    for fmt, n in (("%Y-%m-%d", 10), ("%Y-%m", 7)):
        try:
            return dt.datetime.strptime(s[:n], fmt).date()
        except ValueError:
            pass
    return None


def parse_miles(s):
    s = str(s or "").replace(",", "").strip()
    try:
        return int(float(s))
    except ValueError:
        return None


def add_months(d, months):
    if d is None or months is None:
        return None
    y, m = divmod(d.month - 1 + months, 12)
    y += d.year
    m += 1
    for day in (d.day, 30, 29, 28):
        try:
            return dt.date(y, m, day)
        except ValueError:
            continue


def load_schedule(path):
    with open(path, encoding="utf-8") as f:
        sched = json.load(f)
    srcs = sched.get("sources", {})
    for it in sched.get("items", []):
        for s in it.get("source", []):
            if s not in srcs or not srcs[s].get("url"):
                raise ValueError(f"{path}: item {it.get('id')} cites source '{s}' with no URL")
        if not it.get("source"):
            raise ValueError(f"{path}: item {it.get('id')} has no source")
    return sched


def load_log(path):
    rows = []
    if not Path(path).exists():
        return rows
    with open(path, newline="", encoding="utf-8") as f:
        for n, r in enumerate(csv.DictReader(f), start=2):  # line 1 is the header
            rows.append({"line": n, "date": parse_date(r.get("date")), "odometer": parse_miles(r.get("odometer")),
                         "work_done": (r.get("work_done") or "").strip()})
    return rows


# A row counts for an item only with positive evidence the work was done: one of the item's done forms
# ("oil change", "coolant flush", "LOF") standing as a record (nothing after it but a remark, no imperative
# before it), or one of its nouns ("spark plugs", "cabin filter") with a PAST-TENSE done verb close by in the
# same clause ("replaced", "changed", "new", "done", "R&R"). A mention of a part, or an imperative/to-do line
# ("Replace spark plugs", "Change oil and filter", "Rotate tires"), counts for nothing (the safe direction).
DONE_VERBS = (r"replac\w*|chang\w*|install\w*|flush\w*|rotat\w*|swap\w*|renew\w*|put\s+in|new|done|"
              r"perform\w*|complet\w*|servic\w*|exchang\w*|R\s*&\s*R|drain(ed)?\s+and\s+(re)?fill\w*")
VERB_BEFORE = 4   # "Replaced coil packs and plugs": the verb may sit up to 4 words before the noun
VERB_AFTER = 3    # "Timing chain and guides replaced": or up to 3 words after it
CLAUSES = re.compile(r"[;,:]|\.\s")
# A verb AFTER the noun only counts when it ends the clause or is followed by a detail word, so
# "Coolant replaced the hose" doesn't count but "Spark plugs changed at 160k" does.
# A done verb only counts in a done form: "replaced", "new", "done", "R&R", "drained and refilled".
# "Replace", "replacing", "replacement" are to-dos or nouns, not records.
DONE_TENSE = re.compile(r"(ed|done|new|put\s+in|R\s*&\s*R)$", re.I)
# An imperative/to-do verb before a done form: "Change oil and filter", "Rotate tires", "Flush coolant".
IMPERATIVE = re.compile(r"\b(replac(e|es|ing)|chang(e|es|ing)|install(s|ing)?|flush(es|ing)?|rotat(e|es|ing)"
                        r"|swap(s|ping)?|renew(s|ing)?|perform(s|ing)?|servic(e|es|ing)|exchang(e|es|ing)"
                        r"|drain(s|ing)?|inspect(s|ing)?|check(s|ing)?|do(es|ing)?)\b", re.I)
# What may follow a done form for it to stand as a record: the row/clause end, punctuation, a detail word, a
# past-tense verb ("Oil change done", "Radiator flush completed") or the rest of the service name.
DONE_TAIL = re.compile(r"^\s*($|[-\u2013\u2014,;:.()/&+#@\d]|(and|w/|with|at|on|by|per|today|for|in|using|ok"
                       r"|good|fine|no|change|service|plus|incl\w*|due\s+to)\b|\w+ed\b|done\b)", re.I)
AFTER_OK = re.compile(r"^\s*($|(at|on|with|by|per|today|and|for|in|using|ok|good|fine|no)\b|[-(\d#@&])", re.I)

# Row veto: a row that says a job was declined, recommended, planned, bought or not done counts for NO item,
# even if it also names done work. That can only under-count: log each done job on its own row.
NT = r"(did|do|does|was|were|wo|could|ca|have|has|had|would|is|are|should)n[’'`]?t"
ROW_VETO = re.compile(
    r"\b(declin\w*|recommend\w*|suggest\w*|advis\w*|quot\w*|estimate\w*|defer\w*|postpon\w*|skip\w*"
    r"|needs?|needed|not|never|refus\w*|waiv\w*|pending|scheduled|todo|to\s+do|will|later|next|reset|light"
    r"|reminders?|reinstall\w*|bought|ordered|on\s+order|purchased|parts\s+only|request\w*|(un)?decid\w*"
    r"|tbd|n\s*/\s*a|should|ought|wants?|wanted|plan\w*|ask\w*|maybe|soon|tomorrow|wait\w*|to\s+be"
    r"|(customer|cust|owner)\s+to\s+\w+|in\s+[\d,.]+\s*k?\s*(miles?|mi|km|months?|mos?|weeks?|wks?|days?"
    r"|years?|yrs?)|in\s+(the\s+)?(spring|summer|fall|autumn|winter)|" + NT + r"|(over)?due(?!\s+to\b))\b"
    r"|\?"   # a question is not a record: "Coolant flush?"
    # an answer after a separator: "Coolant flush: no", "Oil change? No.", "- none", "— N/A"
    r"|[-\u2013\u2014:?]\s*(no|none|nope|na)\b(?!\s*(issues?|leaks?|problems?|codes?|misfires?|noises?)\b)"
    r"|\bno\s*\W*$", re.I)
# Spans where a veto word doesn't mean "not done":
#   "next (due) (at) 172,000"             a sticker's next-service mileage
#   "(not coils)"                         ruling out another part, unless it says "(not done)" and the like
#   "reset oil life / maintenance reminder / oil change light", "oil life reset"
#                                         only when the row also has an oil done-form (OIL_DONE)
VETO_OK = [re.compile(r"\bnext\s+(due\s+)?(at\s+|@\s*)?\d[\d,]*\s*k?\b", re.I),
           re.compile(r"\(\s*not\s+(?!(done|perform|replac|chang|install|complet|flush|servic|yet|this|today)\w*)"
                      r"[^)]*\)", re.I)]
OIL_RESET = re.compile(r"\breset\s+(the\s+)?(oil\s+life(\s+monitor)?|IOLM|maintenance\s+reminders?"
                       r"|oil\s+(change\s+)?(light|reminders?))\b|\boil\s+life(\s+monitor)?\s+reset\b", re.I)
OIL_DONE = re.compile(r"\boil\s+change\b|\boil\s*(and|&|/)\s*filter\b|\bLOF\b|\b(changed?|replaced)\s+(the\s+)?"
                      r"(engine\s+)?oil\b(?!\s+\w)", re.I)
NO_BEFORE = re.compile(r"\b(no|not|without)\s+(\S+\s+){0,3}$", re.I)   # "no oil change", "(not the plugs)"
TAG = re.compile(r"^\s*\[maint:([\w-]+)\]", re.I)


def _blank_resets(text):
    """The text with "reset oil life / oil change light" spans blanked, so they never count as the job."""
    return OIL_RESET.sub(lambda m: " " * len(m.group(0)), text)


def row_veto(text):
    """The not-done word that disqualifies the whole row, or None."""
    text = text or ""
    if TAG.match(text):
        return None
    ok = [m.span() for rx in VETO_OK for m in rx.finditer(text)]
    if OIL_DONE.search(_blank_resets(text)):  # "Reset oil change light" alone is not an oil change
        ok += [m.span() for m in OIL_RESET.finditer(text)]
    for m in ROW_VETO.finditer(text):
        if not any(a <= m.start() and m.end() <= b for a, b in ok):
            return m.group(0).strip()
    return None


def _verbs(item):
    return re.compile(r"(?<![\w&])(" + DONE_VERBS + "".join("|" + v for v in item.get("verbs", [])) + r")(?![\w&])",
                      re.I)


def _is_head(item, rest):
    """The noun is the head of its phrase: nothing follows it but the clause end, and/&, a done verb or a
    detail word. "Replaced coolant degas bottle" isn't a coolant change."""
    if AFTER_OK.match(rest):
        return True
    m = _verbs(item).match(rest.lstrip())
    return bool(m)


def _done_tense(v):
    return bool(DONE_TENSE.search(v.group(0)))


def _verb_near(item, clause, m):
    rx = _verbs(item)
    before = " ".join(re.findall(r"\S+", clause[:m.start()])[-VERB_BEFORE:])
    if any(_done_tense(v) for v in rx.finditer(before)):
        return True
    rest = clause[m.end():]
    words = list(re.finditer(r"\S+", rest))[:VERB_AFTER]
    window = rest[:words[-1].end()] if words else ""
    return any(AFTER_OK.match(rest[v.end():]) and _done_tense(v) for v in rx.finditer(window))


def _done_form_stands(item, blanked, m):
    """A done-form match is a record: no not-done word, no imperative verb before it in its clause, its own
    leading verb (if any) in a done form, and only a remark after it."""
    clause_before = CLAUSES.split(blanked[:m.start()])[-1]
    if NO_BEFORE.search(clause_before):
        return False
    if IMPERATIVE.search(clause_before) or IMPERATIVE.match(m.group(0)):
        return False
    if re.search(r"\w+ed\b|\bdone\b", m.group(0), re.I):   # "Rotated and balanced tires": already a record
        return True
    return bool(DONE_TAIL.match(blanked[m.end():]))


def tag_of(text):
    m = TAG.match(text or "")
    return m.group(1).lower() if m else None


def matches(item, text):
    """True when the work_done text says this item's job was done: a `[maint:<id>]` tag (read exactly), or
    free text with done-evidence (and no row veto)."""
    text = text or ""
    tag = tag_of(text)
    if tag is not None:
        return tag == item["id"].lower()
    if row_veto(text) or any(re.search(x, text, re.I) for x in item.get("exclude", [])):
        return False
    blanked = _blank_resets(text)
    for x in item.get("done_forms", []):  # whole row, so a form may span a comma ("Tires, rotation")
        for m in re.finditer(x, blanked, re.I):
            if _done_form_stands(item, blanked, m):
                return True
    for clause in CLAUSES.split(blanked):
        for noun in item.get("nouns", []):
            rx, prev = (noun, None) if isinstance(noun, str) else (noun["rx"], noun.get("prev"))
            for m in re.finditer(rx, clause, re.I):
                before_words = re.findall(r"\S+", clause[:m.start()])
                if prev and before_words and not re.match(prev, before_words[-1], re.I):
                    continue  # "vacuum plugs", "cam plugs": another part's plugs
                if NO_BEFORE.search(clause[:m.start()]) or not _is_head(item, clause[m.end():]):
                    continue
                if _verb_near(item, clause, m):
                    return True
    return False


def mentions(item, text):
    """True when free text names this item's job or part at all (done or not): for --explain hints."""
    if tag_of(text) is not None:
        return False
    blanked = _blank_resets(text or "")
    rxs = list(item.get("done_forms", [])) + [n if isinstance(n, str) else n["rx"] for n in item.get("nouns", [])]
    return any(re.search(x, blanked, re.I) for x in rxs)


def _later(a, b):
    """cmp for repair-log rows: odometer when both have one, else date, else the one with an odometer."""
    def sign(x, y):
        return (x > y) - (x < y)
    if a["odometer"] is not None and b["odometer"] is not None:
        return sign(a["odometer"], b["odometer"]) or sign(a["date"] or dt.date.min, b["date"] or dt.date.min)
    if a["date"] is not None and b["date"] is not None:
        return sign(a["date"], b["date"])
    return sign(a["odometer"] is not None, b["odometer"] is not None)


def records(item, log):
    return [r for r in log if matches(item, r["work_done"])]


def last_record(item, log):
    hits = records(item, log)
    return max(hits, key=functools.cmp_to_key(_later)) if hits else None


def intervals(item, severe):
    """(first, then) as dicts with miles/months; severe overrides where the manual gives a number."""
    then = {"miles": item.get("miles"), "months": item.get("months")}
    sev = item.get("severe") or {}
    if severe:
        for k in ("miles", "months"):
            if sev.get(k) is not None:
                then[k] = sev[k]
    first = dict(then)
    if item.get("first"):
        first = {"miles": item["first"].get("miles"), "months": item["first"].get("months")}
        if severe:  # a severe interval shorter than the first one wins
            for k in ("miles", "months"):
                if sev.get(k) is not None and (first[k] is None or sev[k] < first[k]):
                    first[k] = sev[k]
    return first, then


def span(iv):
    """'10,000 mi or 12 months' from {'miles', 'months'}."""
    return " or ".join(x for x in (f"{iv['miles']:,} mi" if iv.get("miles") else "",
                                   f"{iv['months']} months" if iv.get("months") else "") if x)


def judge(odo, today, next_miles, next_date, soon):
    if (next_miles is not None and odo > next_miles) or (next_date is not None and today > next_date):
        return "overdue"
    if (next_miles is not None and odo >= next_miles - soon["miles"]) or \
       (next_date is not None and today >= next_date - dt.timedelta(days=soon["days"])):
        return "due"
    return "ok"


def row_json(r):
    return {"line": r.get("line"), "date": r["date"].isoformat() if r["date"] else None,
            "odometer": r["odometer"], "work_done": r["work_done"],
            "how": "tag" if tag_of(r["work_done"]) else "text"}


def assess(item, log, odo, today, severe=False, in_service=None, soon=DUE_SOON):
    rec = last_record(item, log)
    out = {"id": item["id"], "name": item["name"], "status": None, "next_miles": None, "next_date": None,
           "last": None, "why": "", "note": item.get("note", "")}
    if rec:
        out["last"] = row_json(rec)
    out["matched"] = [row_json(r) for r in records(item, log)]
    if item.get("interval") == "none":
        out["status"] = "no interval"
        out["why"] = "nothing scheduled"
        return out

    if item.get("at"):  # one-time services at fixed odometers
        done_at = rec["odometer"] if rec and rec["odometer"] is not None else None
        pending = [m for m in item["at"] if done_at is None or done_at < m - AT_WINDOW]
        if not pending:
            out["status"] = "ok"
            out["why"] = "all scheduled points done"
            return out
        out["next_miles"] = pending[0]
        if rec is not None and rec["odometer"] is None:
            out["status"] = "unknown"
            out["why"] = "last record has no odometer: add it to repair-log.csv"
            return out
        if rec is None and odo >= pending[0]:
            out["status"] = "unknown"
            out["why"] = "no record in repair-log.csv (at " + " and ".join(f"{m:,}" for m in item["at"]) + " mi)"
            return out
        out["status"] = judge(odo, today, pending[0], None, soon)
        return out

    first, then = intervals(item, severe)
    if rec:
        base_mi, base_date, iv = rec["odometer"], rec["date"], then
    else:
        base_mi, base_date, iv = 0, in_service, first
    out["next_miles"] = base_mi + iv["miles"] if base_mi is not None and iv["miles"] else None
    nd = add_months(base_date, iv["months"])
    out["next_date"] = nd.isoformat() if nd else None
    if rec is None:
        # unknown unless the car is clearly short of the first service on every count we can check
        short = out["next_miles"] is not None and odo < out["next_miles"] - soon["miles"]
        if iv["months"] and in_service is None:
            short = False
        if not short:
            out["status"] = "unknown"
            every = f"every {span(then)}"
            if first != then:
                every = f"first at {span(first)}, then {every}"
            out["why"] = f"no record in repair-log.csv ({every})"
            return out
    if rec and rec["odometer"] is None:
        if nd is None:
            out["status"] = "unknown"
            out["why"] = "last record has no odometer: add it to repair-log.csv"
            return out
        # The work happened at or after the highest odometer logged by that date. If the car has gone
        # more than one interval past even that, the miles may well be due: don't say OK.
        known = [r["odometer"] for r in log if r["odometer"] is not None and r["date"] and rec["date"]
                 and r["date"] <= rec["date"]]
        if known and iv["miles"] and odo - max(known) > iv["miles"]:
            out["status"] = "unknown"
            out["why"] = (f"last record ({rec['date'].isoformat()}) has no odometer; the car was at {max(known):,} mi "
                          f"by then, {odo - max(known):,} mi ago, more than the {iv['miles']:,} mi interval: "
                          "add the odometer to repair-log.csv")
            return out
        out["why"] = "last record has no odometer: judged by date only"
    elif rec and rec["date"] is None and iv["months"]:
        out["why"] = "judged by miles only (no date)"
    out["status"] = judge(odo, today, out["next_miles"], nd, soon)
    return out


def due_list(vdir, odometer, today=None, severe=False, schedule=None, log=None):
    vdir = Path(vdir)
    sched = load_schedule(schedule or vdir / "maintenance.json")
    rows = load_log(log or vdir / "repair-log.csv")
    today = today or dt.date.today()
    max_logged = max((r["odometer"] for r in rows if r["odometer"] is not None), default=None)
    if max_logged is not None and odometer < max_logged:
        raise ValueError(f"odometer {odometer:,} is below the repair log's {max_logged:,} mi: "
                         "check the reading with the owner")
    soon = {**DUE_SOON, **sched.get("due_soon", {})}
    in_service = parse_date(sched.get("in_service_date"))
    srcs = sched.get("sources", {})
    items = []
    for it in sched["items"]:
        a = assess(it, rows, odometer, today, severe, in_service, soon)
        a["sources"] = [srcs[s]["url"] for s in it.get("source", [])]
        sev = it.get("severe")
        a["severe_note"] = sev.get("when", "") if sev else ""
        items.append(a)
    items.sort(key=lambda a: ORDER[a["status"]])
    skipped = [dict(row_json(r), veto=row_veto(r["work_done"])) for r in rows if row_veto(r["work_done"])]
    unmatched = [dict(row_json(r), mentions=[it["id"] for it in sched["items"] if mentions(it, r["work_done"])])
                 for r in rows if not row_veto(r["work_done"])
                 and not any(matches(it, r["work_done"]) for it in sched["items"])]
    return {"unmatched": unmatched, "skipped": skipped, "vehicle": sched.get("vehicle"), "engine": sched.get("engine"), "odometer": odometer,
            "odometer_source": "owner (--odometer)", "date": today.isoformat(),
            "schedule": "severe" if severe else "normal", "items": items}


def fmt_next(a):
    parts = []
    if a["next_miles"] is not None:
        parts.append(f"{a['next_miles']:,} mi")
    if a["next_date"]:
        parts.append(a["next_date"])
    return " or ".join(parts)


def _row(r):
    odo = f"{r['odometer']:,} mi" if r["odometer"] is not None else "no odometer"
    return f"line {r['line']}: {r['date'] or 'no date'}, {odo}, \"{r['work_done']}\""


def render(res, explain=False):
    lines = [f"Maintenance: {res['vehicle']} ({res['engine']})",
             f"At {res['odometer']:,} mi (owner's reading), {res['date']}, {res['schedule']} schedule", ""]
    for a in res["items"]:
        lines.append(f"{a['status'].upper():<11} {a['name']}")
        if a["last"]:
            odo = f"{a['last']['odometer']:,} mi" if a["last"]["odometer"] is not None else "no odometer"
            lines.append(f"            last: {a['last']['date'] or 'no date'}, {odo}")
        nxt = fmt_next(a)
        if nxt and a["status"] not in ("no interval", "unknown"):
            lines.append(f"            next: {nxt}")
        if a["why"]:
            lines.append(f"            {a['why']}")
        if explain:
            if not a["matched"]:
                lines.append("            matched: no repair-log row")
            for r in a["matched"]:
                mark = "matched*" if a["last"] and r["line"] == a["last"]["line"] else "matched "
                src = " (from free text)" if r["how"] == "text" else ""
                lines.append(f"            {mark} {_row(r)}{src}")
    if explain:
        lines += ["", "* = the row used as the last time it was done.",
                  "Repair-log rows that matched no item (fine for diagnostics and off-schedule repairs):"]
        for r in res["unmatched"]:
            lines.append(f"  {_row(r)}")
            if r.get("mentions"):
                lines.append(f"    (not clearly done: log it with `maintenance log {'|'.join(r['mentions'])}`"
                             " --odometer N if it was)")
        if not res["unmatched"]:
            lines.append("  none")
        for r in res["skipped"]:
            lines.append(f"  {_row(r)}\n    row skipped: says \"{r['veto']}\" (declined/recommended/not done)"
                         " - log done work on its own row")
    if any(a["status"] == "unknown" or (a["last"] and a["last"]["how"] == "text") for a in res["items"]):
        lines += ["", LOG_HINT]
    lines += ["", "unknown = no record in repair-log.csv: add a row when you find a receipt or sticker.",
              "Intervals are whichever comes first. Sources: `maintenance show`."]
    if res["schedule"] == "normal" and any(a["severe_note"] for a in res["items"]):
        lines.append("Dusty roads, towing or lots of idling? Re-run with --severe.")
    return "\n".join(lines)


def log_service(vdir, item_id, odometer, when=None, note="", schedule=None, log=None):
    """Append a `[maint:<item>]` row to repair-log.csv. Returns (path, line number, work_done)."""
    vdir = Path(vdir)
    sched = load_schedule(schedule or vdir / "maintenance.json")
    items = {it["id"]: it for it in sched["items"]}
    if item_id not in items:
        raise ValueError(f"unknown item '{item_id}'. Valid items: " + ", ".join(items))
    path = Path(log or vdir / "repair-log.csv")
    if when is None and path.exists():
        top = max((r for r in load_log(path) if r["odometer"]), key=lambda r: r["odometer"], default=None)
        if top and odometer < top["odometer"]:
            on = top["date"].isoformat() if top["date"] else "no date"
            raise ValueError(f"{odometer:,} mi is below the log's highest ({top['odometer']:,} mi on {on}): "
                             "this is an old job, give its --date (from the receipt)")
    work = f"[maint:{item_id}] {items[item_id]['name']}"
    new = not path.exists() or path.stat().st_size == 0
    if not new:
        with open(path, "rb") as f:
            f.seek(-1, 2)
            needs_nl = f.read(1) not in (b"\n", b"\r")
    with open(path, "a", newline="", encoding="utf-8") as f:
        if not new and needs_nl:
            f.write("\n")
        w = csv.writer(f, lineterminator="\n")
        if new:
            w.writerow(LOG_COLUMNS)
        w.writerow([(when or dt.date.today()).isoformat(), odometer, work, "", "", "", note or ""])
    return path, len(load_log(path)) + 1, work


def show(sched):
    lines = [f"{sched.get('vehicle')}: {sched.get('engine')}, {sched.get('transmission', '')}", ""]
    for it in sched["items"]:
        if it.get("interval") == "none":
            iv = "no scheduled interval"
        elif it.get("at"):
            iv = "at " + ", ".join(f"{m:,}" for m in it["at"]) + " mi"
        else:
            iv = f"every {span(it)}"
            if it.get("first"):
                iv = f"first at {span(it['first'])}, then {iv}"
        lines.append(f"{it['name']}: {iv}")
        sev = it.get("severe")
        if sev:
            sv = f"{sev['miles']:,} mi" if sev.get("miles") else "see note"
            lines.append(f"  severe: {sv} ({sev.get('when', '')})")
        if it.get("note"):
            lines.append(f"  {it['note']}")
        lines.append("  source: " + ", ".join(it.get("source", [])))
    lines += ["", "Sources:"]
    for k, s in sched.get("sources", {}).items():
        lines.append(f"  {k}: {s['title']}\n    {s['url']}")
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("due", help="due / overdue / unknown list at the owner's odometer")
    d.add_argument("dir", nargs="?", default=".")
    d.add_argument("--odometer", help="current odometer in miles, from the owner (required)")
    d.add_argument("--date", help="today's date (YYYY-MM-DD), default today")
    d.add_argument("--severe", action="store_true", help="use the special operating conditions schedule")
    d.add_argument("--schedule", help="schedule JSON (default <dir>/maintenance.json)")
    d.add_argument("--log", help="repair log CSV (default <dir>/repair-log.csv)")
    d.add_argument("--explain", action="store_true", help="show which repair-log row each item matched")
    d.add_argument("--json", action="store_true")
    lg = sub.add_parser("log", help="append a done service as a [maint:<item>] repair-log row (read exactly)")
    lg.add_argument("args", nargs="+", metavar="[dir] item", help="item id from `maintenance show` / the schedule")
    lg.add_argument("--odometer", help="odometer when the work was done, from the owner or the receipt (required)")
    lg.add_argument("--date", help="date the work was done (YYYY-MM-DD), default today")
    lg.add_argument("--note", default="", help="free text for the notes column (shop, parts, price)")
    lg.add_argument("--schedule")
    lg.add_argument("--log")
    s = sub.add_parser("show", help="print the schedule with its sources")
    s.add_argument("dir", nargs="?", default=".")
    s.add_argument("--schedule")
    a = ap.parse_args(argv)

    if a.cmd == "show":
        path = Path(a.schedule or Path(a.dir) / "maintenance.json")
        if not path.exists():
            print(f"no schedule: {path}. Build one from the owner's manual (see examples/2012-ford-fusion/"
                  "maintenance.json).", file=sys.stderr)
            return 2
        print(show(load_schedule(path)))
        return 0

    if a.cmd == "log":
        if len(a.args) > 2:
            print("usage: maintenance log [dir] <item> --odometer N [--date D] [--note TEXT]", file=sys.stderr)
            return 2
        vdir, item_id = (a.args if len(a.args) == 2 else [".", a.args[0]])
        odo = parse_miles(a.odometer) if a.odometer is not None else None
        if odo is None or odo <= 0:
            print("--odometer is required: the reading when the work was done, from the owner or the receipt "
                  "(it isn't available over OBD).", file=sys.stderr)
            return 2
        when = parse_date(a.date) if a.date else None
        if a.date and when is None:
            print(f"--date must be YYYY-MM-DD, got {a.date!r}", file=sys.stderr)
            return 2
        path = Path(a.schedule or Path(vdir) / "maintenance.json")
        if not path.exists():
            print(f"no schedule: {path}", file=sys.stderr)
            return 2
        try:
            log_path, line, work = log_service(vdir, item_id, odo, when, a.note, path, a.log)
        except ValueError as e:
            print(str(e), file=sys.stderr)
            return 2
        print(f"Logged line {line} of {log_path}: {(when or dt.date.today()).isoformat()}, {odo:,} mi, {work}")
        return 0

    if a.odometer is None:
        print(ASK, file=sys.stderr)
        return 2
    odo = parse_miles(a.odometer)
    if odo is None or odo <= 0:
        print(f"--odometer must be a mileage like 162205, got {a.odometer!r}. " + ASK, file=sys.stderr)
        return 2
    path = Path(a.schedule or Path(a.dir) / "maintenance.json")
    if not path.exists():
        print(f"no schedule: {path}. Build one from the owner's manual (see examples/2012-ford-fusion/"
              "maintenance.json).", file=sys.stderr)
        return 2
    today = parse_date(a.date) if a.date else None
    if a.date and today is None:
        print(f"--date must be YYYY-MM-DD, got {a.date!r}", file=sys.stderr)
        return 2
    try:
        res = due_list(a.dir, odo, today, a.severe, path, a.log)
    except ValueError as e:
        print(str(e), file=sys.stderr)
        return 2
    print(json.dumps(res, indent=2) if a.json else render(res, a.explain))
    return 0


if __name__ == "__main__":
    sys.exit(main())
