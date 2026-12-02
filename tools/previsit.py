#!/usr/bin/env python3
"""Before the trip: a seller message, a title / history-report checklist, and the seller's answers in the scorecard.

    ./diag run previsit draft   <dir> [--json]          message + checklist → scorecard.json, printed
    ./diag run previsit answer  <dir> --from seller|report --quote "their words" <one or more fact flags>
    ./diag run previsit suggest <dir> "pasted reply"     suggested `answer` lines only: changes nothing

`draft` writes `seller_message` and `history_checks` (statuses already recorded are kept) and prints a short,
phone-sendable message drafted from the listing and `model_issues[]`. It never includes the buyer's name, phone,
email or address. It also prints the model issue ids that `--issue` takes.

`answer` takes structured facts. Claude reads the seller's reply (or the history report), maps each fact to a
flag, shows the owner what will be recorded, then runs it. Each flag changes one fact:
  --title clean|salvage|rebuilt|flood|lemon|missing|lien|not-in-name
  --accidents none|minor|major|unknown
  --loss-record none|total-loss|flood|theft       (insurance / NICB records; usually --from report)
  --cleared-days N  |  --cleared never|unknown     (days since codes were cleared or the battery disconnected)
  --mil on|off                                     (check engine light now)
  --price N                                        (the seller's asking or will-accept price only)
  --issue <model_issue_id> yes|no|unknown [--symptom TEXT] [--price-repair]
  --records yes|no|partial
  --odometer-ok yes|no|tmu
Rules:
  - `--from seller` only makes things worse or records "seller says". The one exception: --title clean turns a
    still-pending title_clean into pass ("confirm on the paper title"), as `scorecard init` does for a listing.
  - Only `--from report` can turn a history check `ok`.
  - total_loss_flood changes only from a flood, total-loss or theft fact (--loss-record, --title flood).
  - --cleared-days goes through clear_check's FAIL_*/WARN_* thresholds (the only copy): recent → codes_not_cleared
    fail, graded "can't judge yet" (a red flag that weighs heavily: provisional, and the ladder holds back
    scorecard.CLEARED_RESERVE_SHARE of the value) until a key-on scan's clear_check verdict settles it; not a
    dealbreaker F. Fairly recent → warn, older → value only (the key-on scan decides).
  - A report moves a history check pending → ok only, never problem → ok. No answer moves a check fail → warn.
  - --issue yes records "admitted, not priced yet". --price-repair adds that issue's `repair` (its `item` and
    `fixes` are printed by `draft`): use it only when the seller's words name the fault that repair fixes.
    --symptom is the seller's description, recorded only. A slipping transmission isn't a halfshaft seal.
  - --price only with --from seller, above 0.
Every call appends one `seller_answers[]` entry per fact and re-grades (ladder before → after).

Schema additions (additive, docs/purchase-check-spec.md "Pre-visit"): seller_message, history_checks[],
seller_answers[], and optional model_issues[].id / seller_question / repair. Stdlib only.
"""
import argparse
import datetime as dt
import json
import math
import re
import shlex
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
    "ftc": {"label": "FTC: Buying a Used Car (history report vs inspection, recalls)",
            "url": "https://www.bulkorder.ftc.gov/sites/bulkorder.ftc.gov/files/publications/539a_buying_a_used_car_en_aug2023_508.pdf"},
}
DMV_NOTE = "your state's DMV (title brands and lien checks vary by state)"

# id, item, look_for, dealbreaker, sources (title checks also point to the state DMV)
GENERIC_CHECKS = [
    ("title_brand", "Title brands",
     "Salvage, rebuilt, flood, junk, lemon or total-loss brand on the paper title or in the NMVTIS report, from any state",
     "Any brand: walk away (severe past damage; hard to insure and resell)", ["nmvtis"]),
    ("title_in_name", "Title in the seller's name, VIN matches",
     "Seller's name on the title; title VIN = dash and door-jamb VIN",
     "No title, or a name the seller can't explain", []),
    ("lien", "Lienholder on the title",
     "A lender listed on the title, and whether it has signed a release",
     "Not by itself: pay through the lender and get the release. Walk if the seller won't", []),
    ("odometer", "Odometer history",
     "Each reading higher than the last and close to the listing's {miles}; 'not actual' or 'exempt' brands",
     "A past reading higher than today's, or a not-actual-mileage brand", ["nmvtis"]),
    ("total_loss_flood", "Total loss, flood or theft records",
     "Insurance total-loss and junk/salvage records (NMVTIS); the free NICB check for flood and theft",
     "Any total-loss, flood or theft record", ["nmvtis", "nmvtis_tips"]),
    ("accidents", "Accidents and damage",
     "Airbag deployment, frame or structural damage, repeat damage reports",
     "Airbags deployed or frame damage, unless a known shop's repair papers come with it", ["ftc"]),
    ("recalls", "Open safety recalls by VIN",
     "Open campaigns for this VIN (history reports don't list recalls: check the maker or NHTSA by VIN)",
     "No: recall repairs are free at a dealer", ["nmvtis", "ftc"]),
]
DMV_CHECKS = {"title_brand", "title_in_name", "lien"}
DONE_RE = r"\b(replaced|new|done|fixed|rebuilt|serviced|changed|flushed|installed|repaired)\b"
RANK = {"na": 0, "pending": 0, "pass": 0, "warn": 1, "fail": 2}
STOP = {"and", "the", "with", "from", "into", "only", "some", "mode", "light", "system", "valve", "body"}


# ----------------------------------------------------------------------------- helpers
def lc_first(s):
    """'Water pump' → 'water pump', but '6F35 transmission' and 'PCV' stay as they are."""
    return s[:1].lower() + s[1:] if s[:1].isupper() and s[1:2].islower() else s


def slug(s):
    return re.sub(r"[^a-z0-9]+", "_", (s or "").lower()).strip("_")



def issue_map(sc):
    issues = sc.get("model_issues") or []
    return {iid: mi for iid, mi in zip(S.issue_ids(issues), issues) if mi.get("area") or mi.get("id")}


def hc_map(sc):
    return {h["id"]: h for h in sc.get("history_checks") or []}


def set_hc(sc, hid, status, answer):
    h = hc_map(sc).get(hid)
    if h:
        h["status"] = status
        h["answer"] = answer


def worsen(sc, cid, status, value, detail):
    """Set a check only if `status` is worse than what it has (seller or report can't improve a check this way)."""
    c = S.check_map(sc)[cid]
    if RANK[status] > RANK.get(c["status"], 0):
        S.setc(c, status, value, detail, by="previsit")
        return True
    return False


def mi_per_day(sc, today=None):
    v = sc.get("vehicle", {})
    today = today or dt.date.today()
    try:
        years = max(1.0, today.year - int(v["year"]) + 0.5)
        return max(5.0, float(v["mileage"]) / (years * 365))
    except (KeyError, TypeError, ValueError):
        return float(DEFAULT_MI_PER_DAY)


def words(text):
    return [w for w in re.findall(r"[a-z0-9]{4,}", (text or "").lower()) if w not in STOP]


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
    head = f"Hi! I'm interested in your {name}. A few quick questions before I come see it:"
    tail = "Also, please don't start it before I get there: I'd like to see a cold start. Thanks!"

    def build(q):
        return "\n".join([head] + [f"{i}. {x}" for i, x in enumerate(q, 1)] + [tail])
    text = build(qs)
    while len(text) > MAX_MESSAGE_CHARS and len(qs) > 4:  # drop optional questions, never the four required
        qs = qs[:-1]
        text = build(qs)
    return text, qs


def history_checklist(sc):
    v = sc.get("vehicle", {})
    miles = f"{v['mileage']:,} mi" if v.get("mileage") else "listed mileage"
    out = []
    for hid, item, look, db, srcs in GENERIC_CHECKS:
        h = {"id": hid, "item": item, "look_for": look.format(miles=miles), "dealbreaker": db,
             "source": [SRC[s] for s in srcs]}
        if hid in DMV_CHECKS:
            h["where"] = DMV_NOTE
        out.append(h)
    issues = sc.get("model_issues") or []
    for iid, mi in zip(S.issue_ids(issues), issues):
        if mi.get("this_car") == "check_by_vin" or not mi.get("area"):
            continue  # recalls are covered by the VIN recall check
        src = mi.get("source")
        src = src if isinstance(src, list) else ([src] if src else [])
        out.append({"id": f"model_{iid}", "item": f"Records: {lc_first(mi['area'])}",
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
        print(f" {mark} {h['item']}: {h['look_for']}" + (f" (check with {h['where']})" if h.get("where") else ""))
        print(f"     Deal-breaker: {h['dealbreaker']}" + (f"  · answer: {h['answer']}" if h.get("answer") else ""))
    srcs = {s["url"]: s["label"] for h in sc["history_checks"] for s in h["source"] if s and s.get("url")}
    print("Sources:")
    print(f"  - Title and lien rules: {DMV_NOTE}")
    for u, label in srcs.items():
        print(f"  - {label}: {u}")
    if issue_map(sc):
        print("Model issues (`previsit answer --issue <id> yes|no|unknown`; --price-repair only when the seller names"
              " the fault the repair fixes):")
        for iid, mi in issue_map(sc).items():
            rep = mi.get("repair")
            print(f"  - {iid}: " + (f"repair \"{rep.get('item')}\" fixes \"{rep.get('fixes')}\" "
                                   f"(shop {S.mrange(rep.get('shop'))})" if rep else "no repair estimate"))


# ----------------------------------------------------------------------------- facts → scorecard
def _who(origin):
    return "per history report" if origin == "report" else "per seller"


def bad(sc, cid, status, value, detail, msg):
    """Worsen a check; the effect line says what changed, or that the check already was at least that bad."""
    if worsen(sc, cid, status, value, detail):
        return msg
    return f"{cid} already {S.check_map(sc)[cid]['status']}, unchanged"


def report_ok(sc, hid, answer):
    """A report moves a history check pending → ok only; never problem → ok (an admitted problem stays)."""
    h = hc_map(sc).get(hid)
    if h is None:
        return f"{hid}: no such history check"
    if h["status"] == "pending":
        h["status"], h["answer"] = "ok", answer
        return f"{hid} → ok (report)"
    return f"{hid} already {h['status']}, unchanged"


def problem_hc(sc, hid, answer):
    set_hc(sc, hid, "problem", answer)


def fact_title(sc, val, origin, quote):
    who = _who(origin)
    if val == "clean":
        C = S.check_map(sc)
        if C["title_clean"]["status"] == "pending":
            S.setc(C["title_clean"], "pass", "clean", ("No brand in the history report" if origin == "report"
                                                        else "Seller says clean") + ". Confirm on the paper title", by="previsit")
        if origin == "report":
            return report_ok(sc, "title_brand", quote or "report: no title brand")
        return "seller says clean title (title_clean pass only if it was pending; confirm on paper)"
    if val in ("salvage", "rebuilt", "flood", "lemon"):
        if val in ("salvage", "rebuilt"):
            sc.setdefault("listing", {})["title_status"] = val
        problem_hc(sc, "title_brand", quote or val)
        if val == "flood":
            problem_hc(sc, "total_loss_flood", quote or val)
        return bad(sc, "title_clean", "fail", val, f"{val.capitalize()} title, {who}. Walk away",
                   f"title_clean → fail ({val}): DEALBREAKER")
    if val == "missing":
        problem_hc(sc, "title_in_name", quote or val)
        return bad(sc, "title_clean", "fail", "no title",
                   f"No title, {who}. Walk away unless the seller gets a duplicate first",
                   "title_clean → fail (no title): DEALBREAKER")
    if val == "lien":
        if S.check_map(sc)["title_clean"]["status"] != "fail":
            sc.setdefault("listing", {})["title_status"] = "lien"
        problem_hc(sc, "lien", quote or val)
        return bad(sc, "title_clean", "warn", "lien", f"Lien on the title, {who}: pay through the lender, get the release",
                   "title_clean → warn (lien)")
    if val == "not-in-name":
        problem_hc(sc, "title_in_name", quote or val)
        return bad(sc, "title_clean", "warn", "not in seller's name",
                   f"Title not in the seller's name, {who}. Get a bill of sale from the named owner, or walk",
                   "title_clean → warn (not in seller's name)")
    raise ValueError(val)


def fact_accidents(sc, val, origin, quote):
    who = _who(origin)
    if val == "none":
        if origin == "report":
            return report_ok(sc, "accidents", quote or "report: no accidents")
        return "recorded: seller says no accidents (a report and the inspection confirm)"
    if val == "unknown":
        return "recorded: accidents unknown"
    status = "fail" if val == "major" else "warn"
    problem_hc(sc, "accidents", quote or val)
    return bad(sc, "body_accident", status, f"{val} accident",
               (quote or f"{val.capitalize()} accident") + f" ({who})" +
               (". Frame or airbag damage" if val == "major" else ". Look for repair signs"),
               f"body_accident → {status} ({val} accident)")


def fact_loss(sc, val, origin, quote):
    if val == "none":
        if origin == "report":
            return report_ok(sc, "total_loss_flood", quote or "report: no total-loss, flood or theft record")
        return "recorded: seller says no total-loss, flood or theft record (needs a report)"
    problem_hc(sc, "total_loss_flood", quote or val)
    if val in ("total-loss", "flood"):
        return "total_loss_flood → problem; " + bad(
            sc, "title_clean", "fail", val, f"{val.replace('-', ' ').capitalize()} record, {_who(origin)}. Walk away",
            f"title_clean → fail ({val}): DEALBREAKER")
    return f"total_loss_flood → problem ({val} record)"


def days_to(mi, wu, rate, t_mi, t_wu):
    """Days of normal driving until both the miles and warm-ups since the clear reach these thresholds."""
    return max(math.ceil(max(0, t_mi - mi) / rate) if rate else 0, math.ceil(max(0, t_wu - wu) / WARMUPS_PER_DAY))


def fact_cleared_days(sc, days, origin, quote, today=None):
    rate = mi_per_day(sc, today)
    est_mi, est_wu = round(days * rate), days * WARMUPS_PER_DAY
    when = "today" if days == 0 else f"{days} day{'s' if days != 1 else ''} ago"
    est = f"about {est_mi:,} mi and {est_wu} warm-up{'s' if est_wu != 1 else ''}"
    cc = clear_check
    if est_mi < cc.FAIL_MI or est_wu < cc.FAIL_WARMUPS:
        level = "fail"
    elif est_mi < cc.WARN_MI or est_wu < cc.WARN_WARMUPS:
        level = "warn"
    else:
        c = S.check_map(sc)["codes_not_cleared"]
        if c["status"] == "pending":
            c["value"] = f"seller: {when} ({est})"
        return f"recorded: cleared {when} ({est}); not recent by clear_check's thresholds. The scan decides"
    need = days_to(est_mi, est_wu, rate, cc.WARN_MI, cc.WARN_WARMUPS)  # ≥ 1 at either level
    words_ = "recently" if level == "fail" else "fairly recently"
    detail = (f"Codes were cleared {words_}: {when} ({est}), {_who(origin)}. "
              + ("Whatever was wrong may not show yet. " if level == "fail" else "")
              + f"For a meaningful scan the car needs {cc.WARN_MI}+ mi and {cc.WARN_WARMUPS}+ warm-ups since the "
              f"clear: about {need} more day{'s' if need != 1 else ''} of normal driving. Or ask what the code was. "
              "The key-on scan replaces this")
    return bad(sc, "codes_not_cleared", level, f"seller: {when} ({est})", detail,
               f"codes_not_cleared → {level} ({when}, {est})"
               + (": CAN'T JUDGE YET, red flag; the key-on scan settles it" if level == "fail" else ""))


def fact_cleared(sc, val, origin, quote):
    c = S.check_map(sc)["codes_not_cleared"]
    if val == "never" and c["status"] == "pending":
        c["value"] = "seller: never cleared"
    return f"recorded: cleared {val} ({_who(origin)}); the key-on scan shows the real counters"


def fact_mil(sc, val, origin, quote):
    if val == "on":
        return bad(sc, "mil_off", "fail", "on", f"Check engine light on, {_who(origin)}", "mil_off → fail (light on)")
    return "recorded: light off (the key-on scan confirms)"


def fact_price(sc, n, origin, quote):
    if origin != "seller":
        raise SystemExit("--price is the seller's asking or will-accept price: use it only with --from seller")
    if not isinstance(n, int) or n <= 0:
        raise SystemExit("--price must be a whole number above 0")
    old = sc.setdefault("listing", {}).get("asking_price")
    sc["listing"]["asking_price"] = n
    sc["listing"]["price_note"] = f"Seller: {quote}" if quote else f"Seller price {S.money(n)}"
    return f"asking price → {S.money(n)}" + (f" (was {S.money(old)})" if old and old != n else "")


def fact_issue(sc, iid, val, origin, quote, symptom=None, price_repair=False):
    issues = issue_map(sc)
    if iid not in issues:
        raise SystemExit(f"unknown model issue '{iid}'. Known: {', '.join(issues) or 'none'}")
    if price_repair and val != "yes":
        raise SystemExit("--price-repair goes with --issue <id> yes")
    mi = issues[iid]
    who = "Report" if origin == "report" else "Seller"
    if val == "yes":
        mi["this_car"] = "yes"
        mi["this_car_note"] = f"{who}: {symptom or quote or 'admitted'}"
        mi.pop("this_car_by", None)  # the seller/report owns this yes now: a walkthrough pass can't clear it
        mi.pop("this_car_prior", None)
        rep = mi.get("repair")
        if not price_repair:
            hint = (f" If their words name the fault this repair fixes ({rep.get('fixes')}), re-run with --price-repair;"
                    " else add a repair estimate, then `scorecard grade`") if rep else \
                " No repair estimate on this issue: add one, then `scorecard grade`"
            return f"{iid} → yes: admitted, not priced yet.{hint}"
        if not rep:
            raise SystemExit(f"--price-repair: model issue '{iid}' has no repair estimate. Add one to repairs[] instead")
        repairs = sc.setdefault("repairs", [])
        if any(r.get("item") == rep.get("item") for r in repairs):
            return f"{iid} → yes (repair already priced)"
        repairs.append({**rep, "source": "seller answer", "model_issue": iid})
        return f"{iid} → yes; repair added ({rep.get('item')}, shop {S.mrange(rep.get('shop'))})"
    if mi.get("this_car") in (None, "not_checked"):
        mi["this_car_note"] = f"{who} says {val}" + (f": {quote}" if quote else "")
    return f"recorded: {iid} {val} ({_who(origin)}); the drive and inspection check it"


def fact_records(sc, val, origin, quote):
    if val == "no":
        n = 0
        for h in sc.get("history_checks") or []:
            if h["id"].startswith("model_") and h["status"] == "pending":
                h["status"], h["answer"] = "problem", quote or "no records"
                n += 1
        return f"no records: {n} model-issue history checks → problem (price those repairs in unless proven)"
    return f"recorded: records {val} ({_who(origin)})"


def fact_odometer(sc, val, origin, quote):
    if val in ("no", "tmu"):
        problem_hc(sc, "odometer", quote or val)
        return bad(sc, "mileage_consistent", "fail", "TMU" if val == "tmu" else "inconsistent",
                   (quote or "Mileage not actual") + f" ({_who(origin)}). Real mileage unknown",
                   "mileage_consistent → fail: DEALBREAKER")
    if origin == "report":
        eff = report_ok(sc, "odometer", quote or "report: readings consistent")
        c = S.check_map(sc)["mileage_consistent"]
        if c["status"] == "pending" and eff.endswith("→ ok (report)"):
            S.setc(c, "pass", "consistent", "History report readings consistent", by="previsit")
        return eff
    return "recorded: seller says the mileage is right (needs a history report)"


def apply_facts(sc, facts, origin="seller", quote=None, today=None):
    """facts: list of (name, value) or ("issue", (id, yes|no|unknown), symptom, price_repair).
    Returns the seller_answers entries appended."""
    if not sc.get("history_checks"):
        draft(sc)
    out = []
    for f in facts:
        name, val = f[0], f[1]
        if name == "title":
            eff = fact_title(sc, val, origin, quote)
        elif name == "accidents":
            eff = fact_accidents(sc, val, origin, quote)
        elif name == "loss_record":
            eff = fact_loss(sc, val, origin, quote)
        elif name == "cleared_days":
            eff = fact_cleared_days(sc, int(val), origin, quote, today)
        elif name == "cleared":
            eff = fact_cleared(sc, val, origin, quote)
        elif name == "mil":
            eff = fact_mil(sc, val, origin, quote)
        elif name == "price":
            eff = fact_price(sc, val, origin, quote)
        elif name == "issue":
            eff = fact_issue(sc, val[0], val[1], origin, quote, f[2] if len(f) > 2 else None,
                             bool(f[3]) if len(f) > 3 else False)
        elif name == "records":
            eff = fact_records(sc, val, origin, quote)
        elif name == "odometer_ok":
            eff = fact_odometer(sc, val, origin, quote)
        else:
            raise ValueError(name)
        e = {"at": dt.datetime.now().isoformat(timespec="seconds"), "from": origin, "fact": name,
             "value": val if not isinstance(val, (list, tuple)) else list(val), "quote": quote, "effect": eff}
        if name == "issue":
            if len(f) > 2 and f[2]:
                e["symptom"] = f[2]
            if len(f) > 3 and f[3]:
                e["price_repair"] = True
        sc.setdefault("seller_answers", []).append(e)
        out.append(e)
    return out


# ----------------------------------------------------------------------------- suggest (read-only)
NUM_WORDS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
             "eight": 8, "nine": 9, "ten": 10, "couple": 2, "few": 3}
UNIT_DAYS = {"day": 1, "week": 7, "month": 30, "year": 365}


def parse_days(text):
    t = text.lower()
    if re.search(r"\b(today|this morning|just now)\b", t):
        return 0
    if re.search(r"\b(yesterday|last night)\b", t):
        return 1
    m = re.search(r"\b(\d+|a|an|one|two|three|four|five|six|seven|eight|nine|ten|couple|few)\s+(?:of\s+)?"
                  r"(day|week|month|year)s?\b", t)
    if m:
        n = int(m.group(1)) if m.group(1).isdigit() else NUM_WORDS[m.group(1)]
        return n * UNIT_DAYS[m.group(2)]
    m = re.search(r"\b(last|this past)\s+(week|month|year)\b", t)
    return UNIT_DAYS[m.group(2)] if m else None


def clauses(text):
    return [c.strip() for c in re.split(r",(?!\d{3})|\.(?!\d)|[;!?\n]|\bbut\b", text) if c.strip()]


def suggest(sc, text):
    """Suggested `previsit answer` flags for a pasted reply. Read-only: never changes `sc`."""
    whole = text.lower()
    mixed = bool(re.search(r"\b(but|except|only|although|though)\b", whole))
    damage = bool(re.search(r"bumper|fender|body ?work|paint|dent|repaired|replaced (the )?(door|hood|panel)", whole))
    out = []
    for c in clauses(text):
        t = c.lower()
        neg = bool(re.search(r"\b(no|never|none|not|nothing)\b|n't\b", t))
        flags = []
        if re.search(r"\b(salvage|rebuilt|flood|lemon)\b", t) and "title" in whole and not neg:
            flags.append("--title " + re.search(r"salvage|rebuilt|flood|lemon", t).group(0) + "   # check: title brand?")
        elif re.search(r"\blien|still owe|financed", t) and not neg:
            flags.append("--title lien")
        elif re.search(r"\btitle\b", t) and re.search(r"clean", t):
            flags.append("--title clean")
        if re.search(r"accident|wreck|collision", t):
            if neg and not (mixed and damage):
                flags.append("--accidents none")
            else:
                flags.append("--accidents minor   # or unknown + a note; mixed or hedged replies are never none")
        if re.search(r"\b(clear|cleared|reset|disconnect\w*)\b", t) and re.search(r"code|light|battery|cel", t):
            d = parse_days(t)
            flags.append(f"--cleared-days {d}" if d is not None and not neg else
                         ("--cleared never" if neg else "--cleared unknown   # ask how many days ago"))
        elif re.search(r"check engine|\bcel\b|engine light|\blights?\b(?:\W+\w+){0,2}?\W+on\b", t):
            flags.append("--mil off" if neg else "--mil on   # the light, not a clear: ask whether codes were cleared")
        if re.search(r"\$\s?\d|\b\d{3,6}\b", t) and re.search(r"\b(take|accept|asking|lowest|firm|obo)\b", t) \
                and not re.search(r"\b(cost|paid|spent|bill|quote|charged)\b", t):
            n = re.search(r"\$?\s?(\d[\d,]*)", t).group(1).replace(",", "")
            flags.append(f"--price {n}")
        if re.search(r"\brecords?|receipts?\b", t):
            flags.append("--records no" if neg else "--records yes   # or partial")
        if re.search(r"\btmu\b|not actual|odometer", t):
            flags.append("--odometer-ok tmu   # check" if not neg else "--odometer-ok yes")
        for iid, mi in issue_map(sc).items():
            kws = [k.lower() for k in mi.get("keywords") or []] or words(mi.get("area"))
            if any(re.search(r"\b" + re.escape(k), t) for k in kws):
                if re.search(DONE_RE + r"|\b(cost|paid|spent)\b", t):  # work done, not a problem admitted
                    flags.append(f"--records partial   # work done on {iid}: ask for the receipt")
                else:
                    flags.append(f"--issue {iid} {'no' if neg else 'yes'} --symptom {shlex.quote(c)}   # check")
        out.append((c, flags))
    return out


def print_suggest(sc, d, text):
    print("SUGGESTIONS ONLY (nothing written). Read the reply yourself, fix each line, show the owner, then run it.")
    for c, flags in suggest(sc, text):
        print(f'\n"{c}"')
        if not flags:
            print("   (no fact found)")
        for f in flags:
            print(f"   ./diag run previsit answer {d} --from seller --quote {shlex.quote(c)} {f}")


# ----------------------------------------------------------------------------- CLI
def ladder_line(g):
    if not g["ladder"]:
        return f"{S.pretty(g['letter'])} (condition only)"
    rungs = " · ".join(f"{S.pretty(r['grade'])} ≤ {S.money(r['max'])}" if r["max"] is not None
                       else f"{S.pretty(r['grade'])} above" for r in g["ladder"])
    p = "" if g["price"] is None else f" at {S.money(g['price'])}"
    return f"{S.pretty(g['letter']) or '–'}{p} · {rungs}"


def cmd_draft(a):
    d = S.resolve_dir(a.dir)
    sc = draft(S.load(d))
    S.save(d, sc)
    if a.json:
        issues = {iid: {k: (mi.get("repair") or {}).get(k) for k in ("item", "fixes", "shop")} if mi.get("repair")
                  else None for iid, mi in issue_map(sc).items()}
        print(json.dumps({"seller_message": sc["seller_message"], "history_checks": sc["history_checks"],
                          "model_issues": issues}, indent=1, ensure_ascii=False))
    else:
        print_draft(sc)


def facts_from_args(a):
    facts = []
    for name in ("title", "accidents", "loss_record", "cleared_days", "cleared", "mil", "price", "records",
                 "odometer_ok"):
        v = getattr(a, name)
        if v is not None:
            facts.append((name, v))
    if a.issue:
        facts.append(("issue", tuple(a.issue), a.symptom, a.price_repair))
    elif a.symptom or a.price_repair:
        sys.exit("--symptom and --price-repair go with --issue")
    return facts


def cmd_answer(a):
    d = S.resolve_dir(a.dir)
    sc = S.load(d)
    facts = facts_from_args(a)
    if not facts:
        sys.exit("no fact given: use --title / --accidents / --cleared-days / --mil / --price / --issue / ... "
                 "(`previsit suggest` proposes them from a pasted reply)")
    if a.issue and a.issue[1] not in ("yes", "no", "unknown"):
        sys.exit("--issue takes <model_issue_id> yes|no|unknown")
    before = S.compute_grade(sc)
    for e in apply_facts(sc, facts, a.origin, a.quote):
        print(f"[{e['from']}] {e['fact']} = {e['value']}" + (f'  "{e["quote"]}"' if e["quote"] else ""))
        print(f"   → {e['effect']}")
    g = S.compute_grade(sc)
    sc["grade"] = g
    S.save(d, sc)
    print(f"Grade before: {ladder_line(before)}")
    print(f"Grade now:    {ladder_line(g)}" + ("  · PROVISIONAL" if g["provisional"] else ""))
    if g.get("cant_judge"):
        print(f"              {S.CANT_JUDGE_LABEL}: a red flag that weighs heavily"
              + (f" (prices hold back {S.money(g['risk_reserve'])})" if g.get("risk_reserve") else "")
              + ". The key-on scan settles it.")
    if g["dealbreakers"]:
        print("DEALBREAKER: " + ", ".join(g["dealbreakers"]))


def cmd_suggest(a):
    d = S.resolve_dir(a.dir)
    sc = S.load(d)  # read only: never saved
    text = " ".join(a.text) if a.text else sys.stdin.read()
    print_suggest(sc, a.dir, text)


def pos_int(s):
    n = int(s)
    if n <= 0:
        raise argparse.ArgumentTypeError("must be above 0")
    return n


def nonneg_int(s):
    n = int(s)
    if n < 0:
        raise argparse.ArgumentTypeError("must be 0 or more")
    return n


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest="cmd", required=True)
    p = sp.add_parser("draft", help="seller message + history checklist into scorecard.json")
    p.add_argument("dir")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_draft)
    p = sp.add_parser("answer", help="record structured facts from the seller or a history report, re-grade")
    p.add_argument("dir")
    p.add_argument("--from", dest="origin", choices=["seller", "report"], required=True)
    p.add_argument("--quote", help="the seller's (or report's) own words for these facts")
    p.add_argument("--title", choices=["clean", "salvage", "rebuilt", "flood", "lemon", "missing", "lien", "not-in-name"])
    p.add_argument("--accidents", choices=["none", "minor", "major", "unknown"])
    p.add_argument("--loss-record", dest="loss_record", choices=["none", "total-loss", "flood", "theft"])
    g = p.add_mutually_exclusive_group()
    g.add_argument("--cleared-days", dest="cleared_days", type=nonneg_int)
    g.add_argument("--cleared", choices=["never", "unknown"])
    p.add_argument("--mil", choices=["on", "off"])
    p.add_argument("--price", type=pos_int, help="the seller's asking or will-accept price only (--from seller)")
    p.add_argument("--issue", nargs=2, metavar=("MODEL_ISSUE_ID", "yes|no|unknown"))
    p.add_argument("--symptom", help="the seller's description (recorded only, never matched)")
    p.add_argument("--price-repair", dest="price_repair", action="store_true",
                   help="with --issue <id> yes: add that issue's repair (only when the seller names the fault it fixes)")
    p.add_argument("--records", choices=["yes", "no", "partial"])
    p.add_argument("--odometer-ok", dest="odometer_ok", choices=["yes", "no", "tmu"])
    p.set_defaults(fn=cmd_answer)
    p = sp.add_parser("suggest", help="suggest answer flags for a pasted reply (writes nothing)")
    p.add_argument("dir")
    p.add_argument("text", nargs="*", help="the pasted reply (or stdin)")
    p.set_defaults(fn=cmd_suggest)
    a = ap.parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    main()
