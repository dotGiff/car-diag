#!/usr/bin/env python3
"""Before the trip: a seller message, a title / history-report checklist, and the seller's answers in the scorecard.

    ./diag run previsit draft  <dir> [--json]                        message + checklist → scorecard.json, printed
    ./diag run previsit answer <dir> [--topic T] [--from seller|report] "pasted answer" ["more lines" ...]
    ./diag run previsit answer <dir> --file answers.txt              (one answer per line; '-' reads stdin)

`draft` writes `seller_message` and `history_checks` (statuses and answers already recorded are kept) and prints
a short, phone-sendable message drafted from the listing and `model_issues[]`. It never includes the buyer's name,
phone, email or address. `answer` sorts each pasted line into a topic (title, codes_cleared, accident, mileage,
price, service_records, known_issues), writes it to `seller_answers[]`, updates checks, history checks,
model issues and repairs, then re-grades and prints the ladder before → after.

What an answer can change (pre-drive):
  title          salvage / flood / junk / total loss / "rebuilt title" / no title → title_clean fail (dealbreaker, F);
                 lien → warn; title not in the seller's name → warn.
  codes_cleared  "cleared yesterday", "3 weeks ago", "50 miles ago", "disconnected the battery last week":
                 estimated miles and warm-ups since the clear go through clear_check's thresholds
                 (tools/clear_check.py, the only copy): recent → codes_not_cleared fail (dealbreaker), fairly
                 recent → warn. An old clear or "never" stays pending: only the key-on scan proves it.
  accident       airbags / frame / structural → body_accident fail; any other accident → warn.
  mileage        TMU / not actual / exempt / cluster replaced / rolled back → mileage_consistent fail (dealbreaker).
  price          "I'd take $2,400" → listing.asking_price (the grade moves along the ladder).
  service_records, known_issues
                 matched to model_issues[] by keywords: an admitted problem marks the issue `yes` and adds its
                 `repair` estimate to repairs[] (the ladder moves down); work done marks it `fixed`.
                 An unmatched problem is listed under "Not priced yet".
`--from report` marks answers that come from a history report (NMVTIS, Carfax, AutoCheck): clean findings
then set the matching history checks to `ok` (a seller's word alone never does).

Schema additions (additive, docs/purchase-check-spec.md "Pre-visit"): seller_message, history_checks[],
seller_answers[], and optional model_issues[].seller_question / keywords / repair. Stdlib only.
"""
import argparse
import datetime as dt
import json
import math
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import clear_check  # noqa: E402  (FAIL_*/WARN_* thresholds: the one place)
import scorecard as S  # noqa: E402

DEFAULT_MI_PER_DAY = 30      # when the car's own average can't be worked out (age or mileage unknown)
WARMUPS_PER_DAY = 1          # a car driven daily gets about one cold start that fully warms up per day
MAX_MESSAGE_CHARS = 700      # one phone screen in a messaging app
MAX_QUESTIONS = 6            # the four required ones + VIN, one model-specific or a listing claim

SRC = {
    "nmvtis": {"label": "NMVTIS: understanding a vehicle history report",
               "url": "https://vehiclehistory.bja.ojp.gov/nmvtis_understandingvhr"},
    "nmvtis_tips": {"label": "NMVTIS: used car buying tips (NICB free flood/theft check)",
                    "url": "https://vehiclehistory.bja.ojp.gov/nmvtis_buyingtips"},
    "oregon": {"label": "Oregon DMV: buying or selling a vehicle (title, lien release)",
               "url": "https://www.oregon.gov/odot/dmv/pages/vehicle/buysell.aspx"},
    "ftc": {"label": "FTC: Buying a Used Car (history report vs inspection, recalls)",
            "url": "https://www.bulkorder.ftc.gov/sites/bulkorder.ftc.gov/files/publications/539a_buying_a_used_car_en_aug2023_508.pdf"},
}

# id, topic, item, look_for, dealbreaker, sources
GENERIC_CHECKS = [
    ("title_brand", "title", "Title brands",
     "Salvage, rebuilt, flood, junk or total-loss brand on the paper title or in the NMVTIS report, from any state",
     "Any brand: walk away (severe past damage; hard to insure and resell)", ["nmvtis", "oregon"]),
    ("title_in_name", "title", "Title in the seller's name, VIN matches",
     "Seller's name on the title; title VIN = dash and door-jamb VIN",
     "No title, or a name the seller can't explain (then you need a bill of sale from that person)", ["oregon"]),
    ("lien", "title", "Lienholder on the title",
     "A lender listed on the title, and whether it has signed a release",
     "Not by itself: pay through the lender and get the release. Walk if the seller won't", ["oregon"]),
    ("odometer", "mileage", "Odometer history",
     "Each reading higher than the last and close to the listing's {miles}; 'not actual' or 'exempt' brands",
     "A past reading higher than today's, or a not-actual-mileage brand", ["nmvtis"]),
    ("total_loss_flood", "accident", "Total loss, flood or theft records",
     "Insurance total-loss and junk/salvage records (NMVTIS); the free NICB check for flood and theft",
     "Any total-loss, flood or theft record", ["nmvtis", "nmvtis_tips"]),
    ("accidents", "accident", "Accidents and damage",
     "Airbag deployment, frame or structural damage, repeat damage reports",
     "Airbags deployed or frame damage, unless a known shop's repair papers come with it", ["ftc"]),
    ("recalls", None, "Open safety recalls by VIN",
     "Open campaigns for this VIN (history reports don't list recalls: check the maker or NHTSA by VIN)",
     "No: recall repairs are free at a dealer", ["nmvtis", "ftc"]),
]

TOPICS = ("title", "codes_cleared", "accident", "mileage", "price", "service_records", "known_issues", "other")
TOPIC_RE = [  # first match wins
    ("title", r"\btitle\b|\bsalvage|\bflood|\bjunk(ed)?\b|\bbranded\b|total(led|ed)?\b|total loss|\blien\b|"
              r"still owe|\bpink slip\b"),
    ("codes_cleared", r"\bclear(ed|ing)?\b|\bcodes?\b|check engine|\bcel\b|\bmil\b|engine light|battery"),
    ("accident", r"accident|\bwreck|collision|\bairbags?\b|\bframe\b|fender.?bender|rear.?ended|body ?work|\bhit\b"),
    ("mileage", r"odometer|\btmu\b|true miles|actual mile|\bexempt\b|cluster|rolled back|mileage"),
    ("price", r"\$\s?\d|\b(take|accept|lowest|firm|obo|price|negotiable)\b"),
    ("service_records", r"record|receipt|service|oil change|maintenance|replaced|\bdone\b|\bnew\b|invoice|"
                        r"\bat \d+k\b|dealer maintained"),
    ("known_issues", r"issue|problem|leak|noise|slip|rattle|light (is )?on|nothing wrong|runs (great|good|fine)|"
                     r"\bneeds?\b|broken|warning"),
]
NEG_RE = r"\b(no|never|none|not|nothing|without|zero)\b|n't\b"
DONE_RE = r"\b(replaced|new|done|fixed|rebuilt|serviced|changed|flushed|installed|repaired)\b"
PROBLEM_RE = (r"\b(leaks?|leaking|slips?|slipping|harsh|hard|rough|jerks?|jerky|flares?|delay\w*|noise|rattles?|"
              r"whines?|grinds?|clunks?|"
              r"broken|bad|failing|fails|needs?|light (is )?on|stalls?|hesitat\w*|overheat\w*|drips?)\b")
NUM_WORDS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
             "eight": 8, "nine": 9, "ten": 10, "couple": 2, "few": 3}
UNIT_DAYS = {"day": 1, "week": 7, "month": 30, "year": 365}


# ----------------------------------------------------------------------------- helpers
def lc_first(s):
    """'Water pump' → 'water pump', but '6F35 transmission' and 'PCV' stay as they are."""
    return s[:1].lower() + s[1:] if s[:1].isupper() and s[1:2].islower() else s


def car_name(v):
    return " ".join(str(x) for x in (v.get("year"), v.get("make"), v.get("model"), v.get("trim")) if x)


def negated(text, start):
    """True if a negation word sits in the ~4 words before position `start` (same clause)."""
    before = re.split(r"[.;,!?]| but ", text[:start])[-1]
    words = before.split()[-4:]
    return bool(re.search(NEG_RE, " ".join(words)))


def has_unnegated(pattern, text):
    for m in re.finditer(pattern, text):
        if not negated(text, m.start()):
            return m
    return None


def issue_keywords(mi):
    if mi.get("keywords"):
        return [k.lower() for k in mi["keywords"]]
    stop = {"and", "the", "in", "of", "on", "a", "body", "system", "electronic", "electric", "valve", "power",
            "front", "rear", "left", "right", "and", "with"}
    words = re.findall(r"[a-z0-9]{3,}", mi.get("area", "").lower())
    return [w for w in words if w not in stop]


def match_issues(sc, text):
    t = text.lower()
    out = []
    for mi in sc.get("model_issues") or []:
        for kw in issue_keywords(mi):
            m = re.search(r"\b" + re.escape(kw), t)
            if m:
                out.append((mi, m.start()))
                break
    return out


def mi_per_day(sc, today=None):
    v = sc.get("vehicle", {})
    today = today or dt.date.today()
    try:
        years = max(1.0, today.year - int(v["year"]) + 0.5)
        return max(5.0, float(v["mileage"]) / (years * 365))
    except (KeyError, TypeError, ValueError):
        return float(DEFAULT_MI_PER_DAY)


def parse_since(text):
    """(days, miles) since an event described in plain words; either may be None. None, None = no time found."""
    t = text.lower()
    m = re.search(r"(\d[\d,]*)\s*(mi|miles)\b", t)
    if m and re.search(r"\b(ago|since|back)\b", t):
        return None, int(m.group(1).replace(",", ""))
    if re.search(r"\b(today|this morning|tonight|just now|just (cleared|reset|did|disconnected))\b", t):
        return 0, None
    if re.search(r"\byesterday\b", t):
        return 1, None
    if re.search(r"\blast night\b", t):
        return 1, None
    m = re.search(r"\b(\d+|a|an|one|two|three|four|five|six|seven|eight|nine|ten|couple|few)\s+(?:of\s+)?"
                  r"(day|week|month|year)s?\b", t)
    if m:
        n = int(m.group(1)) if m.group(1).isdigit() else NUM_WORDS[m.group(1)]
        return n * UNIT_DAYS[m.group(2)], None
    m = re.search(r"\b(last|this past)\s+(week|month|year)\b", t)
    if m:
        return UNIT_DAYS[m.group(2)], None
    m = re.search(r"\b(last|this past)\s+(monday|tuesday|wednesday|thursday|friday|saturday|sunday|weekend)\b", t)
    if m:
        return 4, None
    return None, None


def classify(line):
    t = line.lower()
    for topic, pat in TOPIC_RE:
        if re.search(pat, t):
            return topic
    return "other"


def hc_map(sc):
    return {h["id"]: h for h in sc.get("history_checks") or []}


def set_hc(sc, hid, status, answer):
    h = hc_map(sc).get(hid)
    if h:
        h["status"] = status
        h["answer"] = answer


def setc(sc, cid, status, value, detail):
    S.setc(S.check_map(sc)[cid], status, value, detail)


# ----------------------------------------------------------------------------- draft
def seller_questions(sc):
    v, lst = sc.get("vehicle", {}), sc.get("listing", {})
    issues = sc.get("model_issues") or []
    areas = [lc_first(mi["area"]) for mi in issues[:2] if mi.get("area")]
    qs = ["Has the check engine light been on lately, or were codes cleared or the battery disconnected? When?",
          "Do you have service records?" + (f" Especially the {' and the '.join(areas)}." if areas else ""),
          "Any known problems, warning lights, leaks or noises?",
          "Is the title clean and in your name, with no lien? Any accidents?"]
    if not v.get("vin"):
        qs.append("Could you send me the VIN?")
    specific = next((mi["seller_question"] for mi in issues if mi.get("seller_question")), None)
    if specific:
        qs.append(specific)
    claim = next((c for c in lst.get("claims") or [] if re.search(DONE_RE, c.lower())), None)
    if claim:
        qs.append(f'You mentioned "{claim}": do you have a receipt?')
    return qs[:MAX_QUESTIONS]


def seller_message(sc):
    v = sc.get("vehicle", {})
    name = " ".join(str(x) for x in (v.get("year"), v.get("make"), v.get("model")) if x) or "car"
    qs = seller_questions(sc)
    lines = [f"Hi! I'm interested in your {name}. A few quick questions before I come see it:"]
    lines += [f"{i}. {q}" for i, q in enumerate(qs, 1)]
    lines.append("Also, please don't start it before I get there: I'd like to see a cold start. Thanks!")
    text = "\n".join(lines)
    while len(text) > MAX_MESSAGE_CHARS and len(qs) > 4:  # drop optional questions, never the four required
        qs = qs[:-1]
        text = "\n".join([lines[0]] + [f"{i}. {q}" for i, q in enumerate(qs, 1)] + [lines[-1]])
    return text, qs


def history_checklist(sc):
    v = sc.get("vehicle", {})
    miles = f"{v['mileage']:,} mi" if v.get("mileage") else "listed mileage"
    out = []
    for hid, topic, item, look, db, srcs in GENERIC_CHECKS:
        out.append({"id": hid, "topic": topic, "item": item, "look_for": look.format(miles=miles),
                    "dealbreaker": db, "source": [SRC[s] for s in srcs]})
    for mi in sc.get("model_issues") or []:
        if mi.get("this_car") == "check_by_vin" or not mi.get("area"):
            continue  # recalls are covered by the VIN recall check
        slug = re.sub(r"[^a-z0-9]+", "_", mi["area"].lower()).strip("_")
        src = mi.get("source")
        src = src if isinstance(src, list) else ([src] if src else [])
        out.append({"id": f"model_{slug}", "topic": "service_records",
                    "item": f"Records: {lc_first(mi['area'])}",
                    "look_for": f"Proof of work, or report entries about it. Known problem: {mi.get('problem', '')}".strip(),
                    "dealbreaker": mi.get("history_dealbreaker") or "No: if not done, price the repair in",
                    "source": src})
    return out


def draft(sc):
    text, qs = seller_message(sc)
    old = hc_map(sc)
    checks = history_checklist(sc)
    for h in checks:
        prev = old.get(h["id"], {})
        h["status"] = prev.get("status", "pending")
        h["answer"] = prev.get("answer")
    sc["seller_message"] = {"text": text, "questions": qs, "drafted": dt.date.today().isoformat()}
    sc["history_checks"] = checks
    return sc


def print_draft(sc):
    print("SELLER MESSAGE (copy and send):\n")
    print(sc["seller_message"]["text"])
    print(f"\n({len(sc['seller_message']['text'])} characters)\n")
    print("HISTORY CHECKLIST (title + history report, e.g. NMVTIS ~$4 at vehiclehistory.gov):")
    for h in sc["history_checks"]:
        mark = {"pending": "?", "ok": "✓", "problem": "✕"}.get(h["status"], "?")
        print(f" {mark} {h['item']}: {h['look_for']}")
        print(f"     Deal-breaker: {h['dealbreaker']}" + (f"  · answer: {h['answer']}" if h.get("answer") else ""))
    srcs = {s["url"]: s["label"] for h in sc["history_checks"] for s in h["source"] if s and s.get("url")}
    print("Sources:")
    for u, label in srcs.items():
        print(f"  - {label}: {u}")


# ----------------------------------------------------------------------------- answers
def apply_title(sc, text, origin):
    t = text.lower()
    who = "per history report" if origin == "report" else "per seller"
    brand = has_unnegated(r"salvage|flood|junk|branded|total(led|ed)?\b|total loss|"
                          r"(rebuilt|reconstructed|restored) title|title (is |was )?(rebuilt|reconstructed)", t)
    if brand:
        word = brand.group(0).split()[0] if "title" not in brand.group(0).split()[0] else brand.group(0).split()[-1]
        status = "rebuilt" if word in ("rebuilt", "reconstructed", "restored") else "salvage"
        sc["listing"]["title_status"] = status
        setc(sc, "title_clean", "fail", word, f"{word.capitalize()} title, {who}. Walk away")
        set_hc(sc, "title_brand", "problem", text)
        return f"title_clean → fail ({word}): DEALBREAKER"
    if re.search(r"no title|don'?t have (the |a )?title|lost (the )?title|bill of sale only|title (is )?missing", t):
        setc(sc, "title_clean", "fail", "no title", f"No title, {who}. Walk away unless the seller gets a duplicate first")
        set_hc(sc, "title_in_name", "problem", text)
        return "title_clean → fail (no title): DEALBREAKER"
    if has_unnegated(r"\blien\b|still owe|\bloan\b|financed|bank has (the )?title", t):
        sc["listing"]["title_status"] = "lien"
        setc(sc, "title_clean", "warn", "lien", f"Lien on the title, {who}: pay through the lender, get the release")
        set_hc(sc, "lien", "problem", text)
        return "title_clean → warn (lien)"
    if re.search(r"not (in )?my name|in my \w+'?s name|(friend|uncle|brother|sister|cousin|dad|mom|father|mother)'?s name|"
                 r"never (put|transferred) it", t):
        setc(sc, "title_clean", "warn", "not in seller's name",
             f"Title not in the seller's name, {who}. Get a bill of sale from the named owner, or walk")
        set_hc(sc, "title_in_name", "problem", text)
        return "title_clean → warn (not in seller's name)"
    if re.search(r"\bclean\b|in my name|no lien|paid off", t):
        if origin == "report":
            set_hc(sc, "title_brand", "ok", text)
            C = S.check_map(sc)
            if C["title_clean"]["status"] == "pending":
                setc(sc, "title_clean", "pass", "clean", "No brand in the history report. Confirm on the paper title")
            return "title_brand → ok (report)"
        C = S.check_map(sc)
        if C["title_clean"]["status"] == "pending":
            setc(sc, "title_clean", "pass", "clean", "Seller says clean. Confirm on the paper title and a history report")
        if re.search(r"no lien|paid off", t):
            set_hc(sc, "lien", "pending", text)
        return "seller says clean title (confirm on paper)"
    return None


def apply_codes(sc, text, origin, today=None):
    t = text.lower()
    if re.search(r"\b(never|not that i know|don'?t think so|no idea|not sure|don'?t know)\b", t) and \
            not re.search(r"\bago\b|yesterday|today|last", t):
        return "recorded: no clear admitted (the key-on scan will show the real counters)"
    days, miles = parse_since(t)
    if days is None and miles is None:
        return "recorded: no time given (ask when, in days or miles)"
    rate = mi_per_day(sc, today)
    est_mi = miles if miles is not None else round(days * rate)
    est_wu = None if days is None else days * WARMUPS_PER_DAY
    if est_wu is None:
        est_wu = math.floor(est_mi / rate) * WARMUPS_PER_DAY if rate else None
    when = (f"{days} day{'s' if days != 1 else ''} ago" if days else ("today" if days == 0 else f"{miles:,} mi ago"))
    est = f"about {est_mi:,} mi and {est_wu} warm-up{'s' if est_wu != 1 else ''}"
    if est_mi < clear_check.FAIL_MI or (est_wu is not None and est_wu < clear_check.FAIL_WARMUPS):
        level = "fail"
    elif est_mi < clear_check.WARN_MI or (est_wu is not None and est_wu < clear_check.WARN_WARMUPS):
        level = "warn"
    else:
        level = None
    if level is None:
        C = S.check_map(sc)
        if C["codes_not_cleared"]["status"] == "pending":
            C["codes_not_cleared"]["value"] = f"seller: {when} ({est})"
        return f"recorded: cleared {when} ({est}); not recent by clear_check's thresholds. The scan confirms"
    need_days = max(math.ceil(max(0, clear_check.FAIL_MI - est_mi) / rate) if rate else 0,
                    max(0, clear_check.FAIL_WARMUPS - (est_wu or 0)) // WARMUPS_PER_DAY)
    words = "recently" if level == "fail" else "fairly recently"
    detail = (f"Codes were cleared {words}: {when} ({est}), per the {'history report' if origin == 'report' else 'seller'}. "
              + ("Whatever was wrong may not show yet. " if level == "fail" else "")
              + f"Ask the seller to drive it normally for about {need_days} more days "
              f"({clear_check.FAIL_MI}+ mi and {clear_check.FAIL_WARMUPS}+ warm-ups since the clear) before you visit, "
              "or ask what the code was. The key-on scan replaces this")
    setc(sc, "codes_not_cleared", level, f"seller: {when} ({est})", detail)
    return f"codes_not_cleared → {level} ({when}, {est})" + (": DEALBREAKER" if level == "fail" else "")


def apply_accident(sc, text, origin):
    t = text.lower()
    if re.search(r"^\s*(no|none|never|nope)\b", t) or not has_unnegated(
            r"accident|wreck|collision|airbags?|frame|fender.?bender|rear.?ended|body ?work|\bhit\b|damage", t):
        if origin == "report":
            set_hc(sc, "accidents", "ok", text)
            set_hc(sc, "total_loss_flood", "ok", text)
            return "accidents → ok (report)"
        return "recorded: seller says no accidents (the inspection and a history report confirm)"
    who = "per history report" if origin == "report" else "per seller"
    if has_unnegated(r"airbags?|frame|structural|unibody", t):
        setc(sc, "body_accident", "fail", "major accident", f"{text.strip()} ({who}). Frame or airbag damage")
        set_hc(sc, "accidents", "problem", text)
        return "body_accident → fail (airbags or frame)"
    C = S.check_map(sc)
    if C["body_accident"]["status"] != "fail":
        setc(sc, "body_accident", "warn", "accident reported", f"{text.strip()} ({who}). Look for repair signs")
    set_hc(sc, "accidents", "problem", text)
    return "body_accident → warn (accident)"


def apply_mileage(sc, text, origin):
    t = text.lower()
    bad = re.search(r"\btmu\b|true miles unknown|not (the )?actual|\bexempt\b|cluster (was )?(replaced|swapped)|"
                    r"rolled back|odometer (is |was )?(broken|replaced|not working)|speedo(meter)? (is |was )?broken", t)
    if bad:
        setc(sc, "mileage_consistent", "fail", bad.group(0),
             f"{text.strip()} ({'history report' if origin == 'report' else 'seller'}). Real mileage unknown")
        set_hc(sc, "odometer", "problem", text)
        return f"mileage_consistent → fail ({bad.group(0)}): DEALBREAKER"
    if origin == "report" and re.search(r"consistent|no (problem|issue|discrepanc)|ok\b|fine", t):
        set_hc(sc, "odometer", "ok", text)
        return "odometer → ok (report)"
    return None


def apply_price(sc, text):
    m = re.search(r"\$\s?(\d[\d,]*)(k)?|\b(\d{1,3}(?:,\d{3})+|\d{3,6})\b", text.lower())
    if not m:
        return None
    raw = (m.group(1) or m.group(3)).replace(",", "")
    n = int(raw) * (1000 if m.group(2) else 1)
    if n < 100:
        return None
    old = sc["listing"].get("asking_price")
    sc["listing"]["asking_price"] = n
    note = f"Seller answer: {text.strip()}"
    if old and old != n:
        note += f" (was {S.money(old)})"
    sc["listing"]["price_note"] = note
    return f"asking price → {S.money(n)}" + (f" (was {S.money(old)})" if old and old != n else "")


def apply_issues(sc, text, topic):
    """Match a line to model_issues: problem → yes + repair added; done → fixed. Returns effects."""
    t = text.lower()
    effects = []
    hits = match_issues(sc, text)
    for mi, pos in hits:
        clause = re.split(r"[.;!?]", t[pos:])[0]
        lead = re.split(r"[.;!?]", t[:pos])[-1]
        scope = lead + clause
        hid = "model_" + re.sub(r"[^a-z0-9]+", "_", mi["area"].lower()).strip("_")
        if re.search(DONE_RE, scope) and not has_unnegated(PROBLEM_RE, scope):
            mi["this_car"] = "fixed"
            mi["this_car_note"] = f"Seller: {text.strip()}. Ask for the receipt"
            set_hc(sc, hid, "ok", text)
            effects.append(f"{mi['area']} → fixed (per seller)")
        elif has_unnegated(PROBLEM_RE, scope) or (topic == "known_issues" and not re.search(NEG_RE, scope)):
            mi["this_car"] = "yes"
            mi["this_car_note"] = f"Seller: {text.strip()}"
            rep = mi.get("repair")
            if rep:
                repairs = sc.setdefault("repairs", [])
                if not any(r.get("item") == rep.get("item") for r in repairs):
                    repairs.append({**rep, "source": "seller answer"})
                    effects.append(f"{mi['area']} → yes; repair added ({rep.get('item')}, shop {S.mrange(rep.get('shop'))})")
                else:
                    effects.append(f"{mi['area']} → yes (repair already priced)")
            else:
                effects.append(f"{mi['area']} → yes. Not priced yet: add a repair estimate")
        else:
            effects.append(f"{mi['area']}: mentioned, recorded")
    if not hits:
        if topic == "known_issues" and has_unnegated(PROBLEM_RE, t):
            sc.setdefault("notes", []).append(f"Seller-reported problem, not priced yet: {text.strip()}")
            effects.append("Not priced yet: no matching model issue. Add a repair estimate")
        elif topic == "service_records":
            if re.search(r"\bno (service )?records\b|\bno receipts\b|don'?t have (any )?(records|receipts)", t):
                for h in sc.get("history_checks") or []:
                    if h["id"].startswith("model_") and h["status"] == "pending":
                        h["status"] = "problem"
                        h["answer"] = text
                effects.append("no records: model-issue history checks → problem (price the repairs in unless proven)")
            else:
                effects.append("recorded")
        else:
            effects.append("recorded")
    return effects


def apply_answer(sc, text, topic=None, origin="seller", today=None):
    text = text.strip()
    if not text:
        return None
    topic = topic or classify(text)
    if topic == "title":
        eff = [apply_title(sc, text, origin) or "recorded"]
    elif topic == "codes_cleared":
        eff = [apply_codes(sc, text, origin, today)]
    elif topic == "accident":
        eff = [apply_accident(sc, text, origin)]
    elif topic == "mileage":
        eff = [apply_mileage(sc, text, origin) or "recorded"]
    elif topic == "price":
        eff = [apply_price(sc, text) or "recorded (no price found)"]
    else:
        eff = apply_issues(sc, text, topic)
    entry = {"at": dt.datetime.now().isoformat(timespec="seconds"), "from": origin, "topic": topic,
             "text": text, "effect": "; ".join(eff)}
    sc.setdefault("seller_answers", []).append(entry)
    return entry


def ladder_line(g):
    if not g["ladder"]:
        return f"{S.pretty(g['letter'])} (condition only)"
    rungs = " · ".join(f"{S.pretty(r['grade'])} ≤ {S.money(r['max'])}" if r["max"] is not None
                       else f"{S.pretty(r['grade'])} above" for r in g["ladder"])
    p = "" if g["price"] is None else f" at {S.money(g['price'])}"
    return f"{S.pretty(g['letter']) or '–'}{p} · {rungs}"


# ----------------------------------------------------------------------------- CLI
def cmd_draft(a):
    d = S.resolve_dir(a.dir)
    sc = draft(S.load(d))
    S.save(d, sc)
    if a.json:
        print(json.dumps({"seller_message": sc["seller_message"], "history_checks": sc["history_checks"]},
                         indent=1, ensure_ascii=False))
    else:
        print_draft(sc)


def cmd_answer(a):
    d = S.resolve_dir(a.dir)
    sc = S.load(d)
    if not sc.get("history_checks"):
        draft(sc)
    lines = list(a.text or [])
    if a.file:
        src = sys.stdin.read() if a.file == "-" else Path(a.file).read_text(encoding="utf-8")
        lines += src.splitlines()
    if a.topic:
        lines = [" ".join(l.strip() for l in lines if l.strip())]
    before = S.compute_grade(sc)
    for line in lines:
        e = apply_answer(sc, line, a.topic, a.origin)
        if e:
            print(f"[{e['topic']}] {e['text']}\n   → {e['effect']}")
    g = S.compute_grade(sc)
    sc["grade"] = g
    S.save(d, sc)
    print(f"Grade before: {ladder_line(before)}")
    print(f"Grade now:    {ladder_line(g)}" + ("  · PROVISIONAL" if g["provisional"] else ""))
    if g["dealbreakers"]:
        print("DEALBREAKER: " + ", ".join(g["dealbreakers"]))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest="cmd", required=True)
    p = sp.add_parser("draft", help="seller message + history checklist into scorecard.json")
    p.add_argument("dir")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_draft)
    p = sp.add_parser("answer", help="write pasted answers into scorecard.json and re-grade")
    p.add_argument("dir")
    p.add_argument("text", nargs="*", help="one answer per argument (or use --file)")
    p.add_argument("--file", help="text file with one answer per line ('-' = stdin)")
    p.add_argument("--topic", choices=TOPICS, help="treat the whole answer as this topic (skips auto-sorting)")
    p.add_argument("--from", dest="origin", choices=["seller", "report"], default="seller")
    p.set_defaults(fn=cmd_answer)
    a = ap.parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    main()
