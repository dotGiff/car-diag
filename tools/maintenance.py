#!/usr/bin/env python3
"""Maintenance due list: what's due, overdue or unknown for this car's engine at the owner's odometer.
Read-only, no adapter, stdlib only, offline.

    ./diag <vehicle> maintenance due --odometer 162205 [--date YYYY-MM-DD] [--severe] [--explain] [--json]
    ./diag <vehicle> maintenance show                       # the schedule with its sources
    ./diag run maintenance due <dir> --odometer N [--log repair-log.csv] [--schedule maintenance.json]

The schedule is <dir>/maintenance.json (one per vehicle, built from the owner's manual with a source URL
for every interval; format in the file's _about and in examples/2012-ford-fusion/maintenance.json).
The history is <dir>/repair-log.csv. A row counts for an item only with positive evidence in work_done
that the work was DONE: one of the item's `done_forms` ("Oil change", "LOF", "Coolant flush", "Tire
rotation"), or one of its `nouns` with a done verb (replaced, changed, installed, flushed, rotated, new,
done, performed, serviced, R&R...) close by in the same clause ("Replaced spark plugs", "Air filter
replaced"). A part mentioned without that ("Spark plugs fouled", "Bought plugs") counts for nothing.
The latest matching row is the last time it was done (highest odometer when both rows have one, else
newest date). Log ONE done job per row, named plainly. A row that says declined, recommended, needed,
due, not / -n't, scheduled, next, todo, will, later, pending, bought, ordered, reinstalled, light, reset,
reminder and the like (ROW_VETO) counts for no item at all, even if it also names done work ("oil change;
declined coolant flush" counts nothing).
--explain prints which row each item matched, the rows that matched nothing, and the vetoed rows.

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
# ("oil change", "coolant flush", "LOF"), or one of its nouns ("spark plugs", "cabin filter") with a done
# verb close by in the same clause. A mention of a part alone counts for nothing (the safe direction).
DONE_VERBS = (r"replac\w*|chang\w*|install\w*|flush\w*|rotat\w*|swap\w*|renew\w*|put\s+in|new|done|"
              r"perform\w*|complet\w*|servic\w*|exchang\w*|R\s*&\s*R|drain(ed)?\s+and\s+(re)?fill\w*")
VERB_BEFORE = 4   # "Replaced coil packs and plugs": the verb may sit up to 4 words before the noun
VERB_AFTER = 3    # "Timing chain and guides replaced": or up to 3 words after it
CLAUSES = re.compile(r"[;,:]|\.\s")
# A verb AFTER the noun only counts when it ends the clause or is followed by a detail word, so
# "Coolant replaced the hose" doesn't count but "Spark plugs changed at 160k" does.
AFTER_OK = re.compile(r"^\s*($|(at|on|with|by|per|today|and|for|in|using|ok|good|fine|no)\b|[-(\d#@])", re.I)

# Row veto: a row that says a job was declined, recommended, planned, bought or not done counts for NO item,
# even if it also names done work. That can only under-count: log each done job on its own row.
NT = r"(did|do|does|was|were|wo|could|ca|have|has|had|would|is|are|should)n[’'`]?t"
ROW_VETO = re.compile(
    r"\b(declin\w*|recommend\w*|suggest\w*|advis\w*|quot\w*|estimate\w*|defer\w*|postpon\w*|skipped"
    r"|needs?|needed|not|never|refus\w*|waiv\w*|pending|scheduled|todo|to\s+do|will|later|next|reset|light"
    r"|reminders?|reinstall\w*|bought|ordered|on\s+order|purchased|parts\s+only|" + NT + r"|due(?!\s+to\b))\b"
    r"|-\s*(no|none)\s*\W*$", re.I)
NO_BEFORE = re.compile(r"\b(no|without)\s+(\S+\s+){0,3}$", re.I)   # "no oil change", "no new spark plugs"


def row_veto(text):
    """The not-done word that disqualifies the whole row, or None."""
    m = ROW_VETO.search(text or "")
    return m.group(0).strip() if m else None


def _verb_near(item, clause, m):
    verbs = DONE_VERBS + "".join("|" + v for v in item.get("verbs", []))
    rx = re.compile(r"(?<![\w&])(" + verbs + r")(?![\w&])", re.I)
    before = " ".join(re.findall(r"\S+", clause[:m.start()])[-VERB_BEFORE:])
    if rx.search(before):
        return True
    rest = clause[m.end():]
    words = list(re.finditer(r"\S+", rest))[:VERB_AFTER]
    window = rest[:words[-1].end()] if words else ""
    return any(AFTER_OK.match(rest[v.end():]) for v in rx.finditer(window))


def matches(item, text):
    """True when the work_done text carries done-evidence for this item's job (and no row veto)."""
    text = text or ""
    if row_veto(text) or any(re.search(x, text, re.I) for x in item.get("exclude", [])):
        return False
    for clause in CLAUSES.split(text):
        for kind in ("done_forms", "nouns"):
            for x in item.get(kind, []):
                for m in re.finditer(x, clause, re.I):
                    if NO_BEFORE.search(clause[:m.start()]):
                        continue
                    if kind == "done_forms" or _verb_near(item, clause, m):
                        return True
    return False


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
            "odometer": r["odometer"], "work_done": r["work_done"]}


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
    unmatched = [row_json(r) for r in rows if not row_veto(r["work_done"])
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
                lines.append(f"            {mark} {_row(r)}")
    if explain:
        lines += ["", "* = the row used as the last time it was done.",
                  "Repair-log rows that matched no item (fine for diagnostics and off-schedule repairs):"]
        lines += [f"  {_row(r)}" for r in res["unmatched"]] or ["  none"]
        for r in res["skipped"]:
            lines.append(f"  {_row(r)}\n    row skipped: says \"{r['veto']}\" (declined/recommended/not done)"
                         " - log done work on its own row")
    lines += ["", "unknown = no record in repair-log.csv: add a row when you find a receipt or sticker.",
              "Intervals are whichever comes first. Sources: `maintenance show`."]
    if res["schedule"] == "normal" and any(a["severe_note"] for a in res["items"]):
        lines.append("Dusty roads, towing or lots of idling? Re-run with --severe.")
    return "\n".join(lines)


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
