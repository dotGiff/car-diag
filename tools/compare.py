#!/usr/bin/env python3
"""Compare prospect cars side by side, ranked by true cost (price + expected shop repairs).

    ./diag run scorecard compare <dir> <dir> [<dir> ...] [--offer DIR=PRICE] [--json] [--out PATH.html]
    ./diag run compare <dir> <dir> [...]                   (same thing)

Every number comes from scorecard.compute_grade (grade, repair ranges, ladder) and scorecard.sheet_flags (red
flags with their repair costs). Nothing is re-derived here, and no scorecard is written.

Rules (dangerous direction first: never recommend a car on missing data; anything uncertain → provisional):
- true cost = price + shop repairs, a range [price + shop_lo, price + shop_hi]. Price = --offer, else asking,
  else assumed. A repair priced DIY-only (no shop range) is added at its DIY range and shown as
  "+ DIY-only $a–b, shop ?", so every all-in figure adds up.
- Rank by the midpoint of true cost, lowest first (ties: lower top of range, then better grade).
- A failed dealbreaker → "walk away", always listed last, never the pick.
- No price at all → "no price", listed after the priced cars, never the pick.
- Provisional = anything uncertain: a high-severity check still pending (scorecard's own definition: no scan,
  no drive, title not seen ...), a failed or warned check with no priced repair (no repair, or its repairs have
  neither a shop nor a DIY range, or the range is null: the sheet's "not priced yet"), codes or the check engine
  light no priced repair explains (see uncovered_codes), a model issue confirmed on this car (this_car == "yes")
  with no priced repair structurally linked to it (see admitted_unpriced), a repair with no shop price ("shop
  price unknown"), an assumed price ("no asking price"), or a recent code clear a seller or report admitted that no
  key-on scan has settled (scorecard.admitted_clear: "can't judge yet"; its risk_reserve is added to the top of the
  true-cost range). A provisional car wins only when the top of its true cost is below the low end of every fully checked
  car (so with no fully checked car it never wins). Otherwise: "can't call it yet".
- Top two within TIE_USD by midpoint → "too close to call".
- Two cars with the same year/make/model get a distinguishing label: mileage, else trim, else the folder.
"""
import argparse
import copy
import json
import re
import sys
import textwrap
from html import escape as html_escape
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import scorecard as S  # noqa: E402

TIE_USD = 100  # midpoints this close are a tie
TOP_FLAGS = 3
GRADE_ORDER = ["A", "B+", "B", "B-", "C", "C-", "D", "F"]
RULE = ("Ranked by true cost = price + shop repairs, lowest midpoint first. Walk-aways last. A provisional car "
        "(anything unchecked, unpriced or assumed) wins only if the top of its range is below the low end of "
        "every fully checked car.")


def short_name(sc):
    v = sc.get("vehicle", {})
    return " ".join(str(x) for x in (v.get("year"), v.get("make"), v.get("model")) if x) or "car"


def has_cost(r, key):
    rng = S.range_of(r, key)
    return bool(rng and any(rng))


def priced(r):
    """A repair (or a sheet_flags entry) with a real shop or DIY range: not missing, not null, not all zero."""
    return S.repair_priced(r)


# OBD-II trouble code: P/C/B/U, 0–3, three hex digits, not followed by another hex digit ("P0171P0420" → both,
# "P01710" → none). Matched on upper-cased text.
CODE_RE = re.compile(r"[PCBU][0-3][0-9A-F]{3}(?![0-9A-F])")


def codes_in(text):
    return CODE_RE.findall(str(text or "").upper())


def check_codes(c):
    """Every code a code check carries: the union of the `codes` / `pending_codes` lists fill-obd writes from the
    scan and the code tokens in its value and detail (older scorecards, and `scorecard set` edits after fill-obd,
    keep codes only there; fill-obd puts permanent and pending codes in the text too)."""
    # Each field on its own: a hand edit can leave one a list and the other a string (never split it into letters).
    raw = [x for f in ("codes", "pending_codes")
           for x in (c.get(f) if isinstance(c.get(f), list) else codes_in(c.get(f)))]
    out = [x for t in raw for x in (codes_in(t) or [str(t).upper()])]
    out += codes_in(c.get("value")) + codes_in(c.get("detail"))
    return list(dict.fromkeys(out))


def uncovered_codes(sc):
    """Codes and the check engine light (scorecard.SYMPTOMS), read strictly. Every stored, pending and permanent
    code on a failed or warned code check must be named as a token in a priced repair's item or fixes; a check_ids
    link alone never prices a code. A check that carries no code at all (MIL "ON") is covered by a priced repair's
    check_ids link, or by codes found on the car's other code checks (each of those is checked itself); with no
    codes anywhere it needs the link. Returns (missing codes, unexplained check dicts)."""
    repairs = [r for r in sc.get("repairs") or [] if priced(r)]
    linked = {cid for r in repairs for cid in r.get("check_ids") or []}
    named = {c for r in repairs for c in codes_in(f"{r.get('item') or ''} {r.get('fixes') or ''}")}
    bad = [c for c in sc.get("checks", []) if c["id"] in S.SYMPTOMS and c["status"] in ("fail", "warn")]
    per = {c["id"]: check_codes(c) for c in bad}
    any_codes = any(per.values())
    missing, unexplained = [], []
    for c in bad:
        if per[c["id"]]:
            missing += [x for x in per[c["id"]] if x not in named and x not in missing]
        elif c["id"] not in linked and not any_codes:
            unexplained.append(c)
    return missing, unexplained


def unpriced_flags(sc, g):
    """Red flags (fail or warn) with no priced repair: none covers them, or one that does has neither a shop nor
    a DIY range (what the sheet shows as "not priced yet"). Codes and the light are left to uncovered_codes.
    Returns check dicts, in red-flag order, each once."""
    repairs = sc.get("repairs") or []
    C = S.check_map(sc)
    shown, _ = S.sheet_flags(sc, g, limit=10 ** 6)
    ids = [f["id"] for f in shown if not f["other"] and not priced(f)]
    covered = {cid for r in repairs if priced(r) for cid in r.get("check_ids") or []}
    ids += [c["id"] for c in sc.get("checks", []) if c["status"] in ("fail", "warn") and c["id"] not in covered]
    out, later = [], {x["id"] for x in g.get("cant_judge") or []}  # listed on their own ("can't judge yet")
    for cid in ids:
        if cid in C and cid not in S.SYMPTOMS and cid not in later and C[cid] not in out:
            out.append(C[cid])
    return out


def issue_source(mi):
    note = str(mi.get("this_car_note") or "")
    if note.startswith("Seller:"):
        return "admitted by seller"
    if note.startswith("Report:"):
        return "per report"
    return "confirmed on the drive"


def issue_keys(mi, iid):
    """Names a repair's `model_issue` field may use for this issue: its unique id (scorecard.issue_ids, as previsit
    takes it) or its area."""
    area = str(mi.get("area") or "").strip()
    return {k for k in (area.lower(), str(iid or "").lower()) if k}


def admitted_unpriced(sc):
    """Model issues confirmed on this car (this_car == "yes") with no priced repair linked to them, as
    (issue, n): n > 1 when the only link was ambiguous (it matched n issues). Links are explicit only: a priced
    repair with the same non-empty item as the issue's `repair.item`, or a priced repair whose `model_issue` names
    the issue (its id or area). A tag or item that matches more than one issue covers none of them. Shared check
    ids don't count: a valve-cover gasket on `leaks` doesn't price a transmission leak."""
    issues = sc.get("model_issues") or []
    keys = [issue_keys(mi, iid) for mi, iid in zip(issues, S.issue_ids(issues))]
    fix_items = [(mi.get("repair") or {}).get("item") if isinstance(mi.get("repair"), dict) else None
                 for mi in issues]
    covered, ambiguous = set(), {}
    for r in sc.get("repairs") or []:
        if not priced(r):
            continue
        tag = str(r.get("model_issue") or "").strip().lower()
        for hits in ([i for i, k in enumerate(keys) if tag and tag in k],
                     [i for i, it in enumerate(fix_items) if it and it == r.get("item")]):
            if len(hits) == 1:
                covered.add(hits[0])
            for i in hits if len(hits) > 1 else []:
                ambiguous[i] = max(ambiguous.get(i, 0), len(hits))
    return [(mi, ambiguous.get(i, 0)) for i, mi in enumerate(issues)
            if mi.get("this_car") == "yes" and i not in covered]


def admitted_reason(mi, n):
    name = mi.get("area") or mi.get("id") or "model issue"
    if n > 1:
        return f"{name}: ambiguous model_issue tag: matches {n} issues; use the issue id"
    return f"{name}: {issue_source(mi)}, not priced"


def diy_only(sc):
    return [r for r in sc.get("repairs") or [] if not has_cost(r, "shop") and has_cost(r, "diy")]


def car(d, sc, offer=None, label=None):
    """One car's comparison row. `offer` replaces the price (asking_price) before grading."""
    sc = copy.deepcopy(sc)
    lst = sc.setdefault("listing", {})
    if offer is not None:
        lst["asking_price"], basis = offer, "offered"
    elif lst.get("asking_price") is not None:
        basis = "asking"
    elif lst.get("assumed_price") is not None:
        basis = "assumed"
    else:
        basis = None
    g = S.compute_grade(sc)
    C = S.check_map(sc)
    lab = lambda cid: C[cid]["label"] if cid in C else cid
    shop = g["repairs"]["shop"]
    dly = diy_only(sc)
    extra = S.sum_ranges(dly, "diy")
    price = g["price"]
    reserve = g.get("risk_reserve") or 0  # an admitted recent clear: what it may hide, on the top of the range
    true = None if price is None else [price + shop[0] + extra[0], price + shop[1] + extra[1] + reserve]
    missing, unexplained = uncovered_codes(sc)
    mask = S.vin_tail_masker(sc)
    code_why = ((["codes with no repair priced: " + ", ".join(missing)] if missing else [])
                + [S.FLAG_TITLES.get(c["id"], c["label"]) + ": no repair priced" for c in unexplained])
    why = ([lab(i) + " not checked" for i in g["pending_high"]]
           + ["codes cleared recently" + (f" ({x['value']})" if x.get("value") else "") + ": can't judge until the "
              "key-on scan" + (f" (up to {S.money(reserve)} held back)" if reserve else "") for x in g.get("cant_judge") or []]
           + code_why
           + [c["label"] + ": code list incomplete (couldn't decode the rest of the scan's reply)"
              for c in sc.get("checks", []) if c.get("incomplete") and c["status"] in ("fail", "warn")]
           + [c["label"] + ": no repair priced" for c in unpriced_flags(sc, g)]
           + list(dict.fromkeys(admitted_reason(mi, n) for mi, n in admitted_unpriced(sc)))
           + ["shop price unknown for " + mask(str(r.get("item") or "a repair")).lower() for r in dly]
           # every repair with no shop or DIY range, linked to a red flag or not ("Other repair"): unpriced
           + list(dict.fromkeys("no price for " + mask(str(r.get("item") or "a repair")).lower()
                                for r in sc.get("repairs") or [] if not priced(r)))
           + ([f"no asking price (assumed {S.money(price)})"] if basis == "assumed" else []))
    if g["dealbreakers"]:
        status = "walk_away"
    elif true is None:
        status = "no_price"
    elif why:
        status = "provisional"
    else:
        status = "checked"
    shown, _ = S.sheet_flags(sc, g, limit=TOP_FLAGS + len(g["dealbreakers"]))
    flags = ["Dealbreaker: " + lab(i).lower() + " failed" for i in g["dealbreakers"]]
    flags += [w[:1].upper() + w[1:] for w in code_why]  # the sheet folds codes into repairs; these have none
    for f in shown:
        if f["id"] in g["dealbreakers"] or (f["id"] in S.SYMPTOMS and code_why):
            continue
        what = f" ({f['value']})" if f["value"] else ""
        if f["other"] and f["repair"]:
            what += f" ({f['repair']})"
        flags.append(f"{f['title']}{what}: {S.cost_text(f)}")
    v = sc.get("vehicle", {})
    return {"dir": str(d), "label": label or str(d), "name": short_name(sc), "base_name": short_name(sc),
            "mileage": v.get("mileage"), "trim": v.get("trim"), "letter": g["letter"], "grade_label": g["label"],
            "price": price, "basis": basis, "price_note": mask(lst.get("price_note")) if basis == "assumed" else None,
            "repairs": {k: ([mask(x) for x in v] if k in ("shop_unknown", "unpriced") else v) for k, v in g["repairs"].items()},
            "diy_only": [mask(r.get("item")) for r in dly], "diy_only_cost": extra,
            "true_cost": true, "true_mid": None if true is None else (true[0] + true[1]) / 2,
            "status": status, "pending": why, "flags": flags[:TOP_FLAGS],
            "dealbreakers": [lab(i) for i in g["dealbreakers"]], "rank": None}


def disambiguate(cars):
    """Same year/make/model twice → add mileage, else trim, else the folder name, so every line names one car."""
    groups = {}
    for c in cars:
        groups.setdefault(c["base_name"], []).append(c)
    keys = (("mileage", lambda x: f"{x:,} mi"), ("trim", str),
            ("label", lambda x: Path(str(x).rstrip("/")).name or str(x)))
    for same in groups.values():
        if len(same) < 2:
            continue
        for key, fmt in keys:
            vals = [fmt(c[key]) if c.get(key) else None for c in same]
            if all(vals) and len(set(vals)) == len(vals):
                for c, val in zip(same, vals):
                    c["name"] = f"{c['base_name']} ({val})"
                break
        else:
            for i, c in enumerate(same, 1):
                c["name"] = f"{c['base_name']} (#{i})"
    return cars


def grade_rank(letter):
    return GRADE_ORDER.index(letter) if letter in GRADE_ORDER else len(GRADE_ORDER)


def rank(cars):
    """Priced cars by true-cost midpoint, then no-price cars, then walk-aways. Sets each car's rank."""
    priced_cars = sorted((c for c in cars if c["status"] in ("checked", "provisional")),
                         key=lambda c: (c["true_mid"], c["true_cost"][1], grade_rank(c["letter"])))
    rest = [c for c in cars if c["status"] == "no_price"] + [c for c in cars if c["status"] == "walk_away"]
    out = priced_cars + rest
    for i, c in enumerate(out, 1):
        c["rank"] = i
    return out


def tc(c):
    return S.mrange(c["true_cost"])


def price_text(c):
    if c["price"] is None:
        return "no price"
    return f"{c['basis']} {S.money(c['price'])}"


def repairs_text(c):
    """Shop range, plus the DIY-only part when there is one, so price + this = true cost."""
    t = "shop repairs " + S.mrange(c["repairs"]["shop"])
    if c["diy_only"]:
        t += " + DIY-only " + S.mrange(c["diy_only_cost"]) + ", shop ?"
    return t


def verdict(ranked):
    """One line: who wins and why, or why nobody can be called yet. Returns (kind, pick rank or None, line)."""
    elig = [c for c in ranked if c["status"] in ("checked", "provisional")]
    if not elig:
        return "none", None, "No pick: every car is a walk-away or has no price yet."
    top = elig[0]
    nxt = elig[1] if len(elig) > 1 else None
    checked = [c for c in elig if c["status"] == "checked"]
    if nxt and nxt["true_mid"] - top["true_mid"] <= TIE_USD:
        pend = [c["name"] for c in (top, nxt) if c["status"] == "provisional"]
        line = (f"Too close to call: {top['name']} and {nxt['name']} are within {S.money(TIE_USD)} all-in "
                f"({tc(top)} vs {tc(nxt)}). Decide on condition: {top['name']} grades {S.pretty(top['letter'])}, "
                f"{nxt['name']} {S.pretty(nxt['letter'])}.")
        if pend:
            line += " Provisional: " + " and ".join(pend) + "."
        return "tie", None, line
    if top["status"] == "provisional":
        floor = min(checked, key=lambda c: c["true_cost"][0]) if checked else None
        if not floor or top["true_cost"][1] >= floor["true_cost"][0]:
            line = (f"Can't call it yet: {top['name']} is cheapest at {tc(top)} all-in, but it's provisional ("
                    + "; ".join(top["pending"][:3]) + ")")
            line += (f". To win, its top must be under {S.money(floor['true_cost'][0])}, the lowest low end of the "
                     f"fully checked cars ({floor['name']}, {tc(floor)})." if floor else ", and no car is fully checked.")
            return "cant_call", None, line
    line = f"{top['name']} wins: {tc(top)} all-in ({price_text(top)} + {repairs_text(top)})"
    if nxt:
        line += f", {S.money(nxt['true_mid'] - top['true_mid'])} less than the {nxt['name']} by midpoint"
    else:
        line += ", the only car with a price and no dealbreaker"
    if top["status"] == "provisional":
        floor = min(c["true_cost"][0] for c in checked)
        line += (f" (provisional: {'; '.join(top['pending'][:3])}; it still wins because its top, "
                 f"{S.money(top['true_cost'][1])}, is under {S.money(floor)}, the lowest low end of the fully checked cars)")
    return "win", top["rank"], line + "."


STATUS_TEXT = {"checked": "fully checked", "provisional": "PROVISIONAL", "no_price": "NO PRICE", "walk_away": "WALK AWAY"}


def compare(entries):
    """entries: list of (dir, scorecard, offer or None, label). Returns the full comparison dict."""
    ranked = rank(disambiguate([car(d, sc, offer, label) for d, sc, offer, label in entries]))
    kind, pick, line = verdict(ranked)
    bases = {c["basis"] for c in ranked if c["basis"]}
    notes = []
    if len(bases) > 1 or "assumed" in bases:
        notes.append("Prices: " + "; ".join(f"{c['name']} {c['basis'] or 'none'}"
                                             + (f" ({c['price_note']})" if c["price_note"] else "") for c in ranked) + ".")
    for c in ranked:
        if c["diy_only"]:
            notes.append(f"{c['name']}: DIY-only pricing for " + ", ".join(x.lower() for x in c["diy_only"])
                         + " (shop price unknown; counted at DIY cost, so its true cost reads low).")
        if c["status"] == "provisional":
            notes.append(f"{c['name']} is provisional: " + "; ".join(c["pending"]) + ".")
    pick_name = next((c["name"] for c in ranked if c["rank"] == pick), None)
    return {"rule": RULE, "tie_usd": TIE_USD, "cars": ranked,
            "verdict": {"kind": kind, "pick": pick_name, "pick_rank": pick, "line": line}, "notes": notes}


# ----------------------------------------------------------------------------- text
def rows(cmp):
    cars = cmp["cars"]
    out = [("", [f"#{c['rank']} {c['name']}" for c in cars]),
           ("Status", [STATUS_TEXT[c["status"]] for c in cars]),
           ("Grade", [(S.pretty(c["letter"]) or "–") + (f" ({c['grade_label'].lower()})" if c["grade_label"] else "") for c in cars]),
           ("Price", [price_text(c) for c in cars]),
           ("Repairs", [repairs_text(c) + " (all DIY " + S.mrange(c["repairs"]["diy"]) + ")" for c in cars]),
           ("True cost", [(tc(c) + f" (mid {S.money(c['true_mid'])})") if c["true_cost"] else "–" for c in cars])]
    for i in range(TOP_FLAGS):
        out.append((f"Flag {i + 1}", [c["flags"][i] if i < len(c["flags"]) else "" for c in cars]))
    return out


def text(cmp, width=26):
    lw = 10
    lines = []
    for label, cells in rows(cmp):
        wrapped = [textwrap.wrap(x, width) or [""] for x in cells]
        for k in range(max(len(w) for w in wrapped)):
            head = label if k == 0 else ""
            lines.append((f"{head:<{lw}}" + "  ".join(f"{(w[k] if k < len(w) else ''):<{width}}" for w in wrapped)).rstrip())
    lines.append("")
    lines += cmp["notes"]
    lines.append("Rule: " + cmp["rule"])
    lines.append(cmp["verdict"]["line"])
    return "\n".join(lines)


# ----------------------------------------------------------------------------- html (phone; the sheet's tokens)
COMPARE_CSS = """
.pick { border-color: var(--good); border-width: 2px; }
.tag { font-size: 13px; font-weight: 700; letter-spacing: .06em; text-transform: uppercase; color: var(--muted); }
.tag.walk_away { color: var(--bad); } .tag.provisional, .tag.no_price { color: var(--warn); }
dl { margin: 6px 0 0; display: grid; grid-template-columns: auto minmax(0, 1fr); gap: 2px 12px; font-variant-numeric: tabular-nums; }
dt { color: var(--muted); } dd { margin: 0; overflow-wrap: anywhere; }
.true { font-size: 22px; font-weight: 700; }
.verdict { font-size: 18px; font-weight: 600; }
"""


def html(cmp, title="Compare cars"):
    e = lambda x: html_escape(str(x))
    out = ["<!doctype html>", '<html lang="en">', "<head>", '<meta charset="utf-8">',
           '<meta name="viewport" content="width=device-width, initial-scale=1">', f"<title>{e(title)}</title>",
           f"<style>{S.SHEET_CSS}{COMPARE_CSS}</style>", "</head>", "<body>", "<main>",
           f"<header><h1>{e(title)}</h1></header>", f'<p class="card verdict">{e(cmp["verdict"]["line"])}</p>']
    for c in cmp["cars"]:
        pick = " pick" if cmp["verdict"]["pick_rank"] == c["rank"] else ""
        grade = (S.pretty(c["letter"]) or "–") + (f" · {c['grade_label'].lower()}" if c["grade_label"] else "")
        flags = "".join(f"<li>{e(f)}</li>" for f in c["flags"])
        out.append(f'<section class="card{pick}"><p class="tag {c["status"]}">#{c["rank"]} · {e(STATUS_TEXT[c["status"]])}</p>'
                   f'<h2 class="grade">{e(c["name"])}</h2>'
                   + (f'<p class="true">{e(tc(c))} all-in</p>' if c["true_cost"] else "")
                   + f'<dl><dt>Grade</dt><dd>{e(grade)}</dd><dt>Price</dt><dd>{e(price_text(c))}</dd>'
                   f'<dt>Repairs</dt><dd>{e(repairs_text(c))} · all DIY {e(S.mrange(c["repairs"]["diy"]))}</dd></dl>'
                   + (f'<ol>{flags}</ol>' if flags else "") + "</section>")
    for t in cmp["notes"] + ["Rule: " + cmp["rule"]]:
        out.append(f'<p class="muted">{e(t)}</p>')
    out += ["</main>", "</body>", "</html>"]
    return "\n".join(out) + "\n"


# ----------------------------------------------------------------------------- CLI
def parse_offers(items):
    offers = {}
    for it in items or []:
        k, sep, v = it.rpartition("=")
        if not sep or not k:
            sys.exit(f"--offer wants DIR=PRICE, got {it!r}")
        try:
            offers[k] = int(float(v.replace(",", "").lstrip("$")))
        except (ValueError, OverflowError):  # "inf" / "1e999" → int() overflows
            sys.exit(f"--offer price isn't a number: {it!r}")
    return offers


def cmd_compare(a):
    if len(a.dirs) < 2:
        sys.exit("compare needs two or more prospect folders")
    offers = parse_offers(a.offer)
    entries, used = [], set()
    for arg in a.dirs:
        d = S.resolve_dir(arg)
        offer = None
        for k in (arg, arg.rstrip("/"), d.name, str(d)):
            if k in offers:
                offer, _ = offers[k], used.add(k)
                break
        entries.append((d, S.load(d), offer, arg))
    left = set(offers) - used
    if left:
        sys.exit("--offer names a folder that isn't being compared: " + ", ".join(sorted(left)))
    cmp = compare(entries)
    if a.json:
        print(json.dumps(cmp, indent=2))
    else:
        print(text(cmp))
    if a.out:
        out = Path(a.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(html(cmp), encoding="utf-8")
        if not a.json:
            print(out)


def add_args(p):
    p.add_argument("dirs", nargs="+", help="two or more prospect folders (scorecard.json in each)")
    p.add_argument("--offer", action="append", metavar="DIR=PRICE",
                   help="grade this car at your offer instead of its asking price (repeatable)")
    p.add_argument("--json", action="store_true")
    p.add_argument("--out", help="also write a phone-friendly HTML page here")
    p.set_defaults(fn=cmd_compare)


def main():
    ap = argparse.ArgumentParser(description="Compare prospect cars by true cost (price + shop repairs)")
    add_args(ap)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
