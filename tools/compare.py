#!/usr/bin/env python3
"""Compare prospect cars side by side, ranked by true cost (price + expected shop repairs).

    ./diag run scorecard compare <dir> <dir> [<dir> ...] [--offer DIR=PRICE] [--json] [--out PATH.html]
    ./diag run compare <dir> <dir> [...]                   (same thing)

Every number comes from scorecard.compute_grade (grade, repair ranges, ladder) and scorecard.sheet_flags (red
flags with their repair costs). Nothing is re-derived here, and no scorecard is written.

Rules (dangerous direction first: never recommend a car on missing data):
- true cost = price + shop repairs, a range [price + shop_lo, price + shop_hi]. Price = --offer, else asking,
  else assumed. A repair priced DIY-only (no shop range) is counted at its DIY range and the car is marked
  "DIY-only pricing" (its real shop cost is higher).
- Rank by the midpoint of true cost, lowest first (ties: lower top of range, then better grade).
- A failed dealbreaker → "walk away", always listed last, never the pick.
- No price at all → "no price", listed after the priced cars, never the pick.
- Provisional = a high-severity check still pending (scorecard's own definition: no scan, no drive, title not
  seen ...) or a failed check with no repair priced. A provisional car wins outright only when it's cheaper even
  at the top of its range than the best fully checked car's midpoint. Otherwise: "can't call it yet".
- Top two within TIE_USD by midpoint → "too close to call".
"""
import argparse
import copy
import json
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
        "can't win over a fully checked car unless it's cheaper even at the top of its repair range.")


def short_name(sc):
    v = sc.get("vehicle", {})
    return " ".join(str(x) for x in (v.get("year"), v.get("make"), v.get("model")) if x) or "car"


def unpriced_fails(sc):
    """Failed checks no repair covers (codes/MIL fold into the repairs that fix them), as in scorecard.explain."""
    covered = {cid for r in sc.get("repairs") or [] for cid in r.get("check_ids") or []}
    repairs = sc.get("repairs") or []
    return [c for c in sc.get("checks", []) if c["status"] == "fail" and c["id"] not in covered
            and not (c["id"] in S.SYMPTOMS and repairs)]


def diy_only(sc):
    return [r for r in sc.get("repairs") or [] if not any(r.get("shop") or []) and any(r.get("diy") or [])]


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
    true = None if price is None else [price + shop[0] + extra[0], price + shop[1] + extra[1]]
    unpriced = unpriced_fails(sc)
    why = [lab(i) for i in g["pending_high"]] + [c["label"] + " (no repair priced)" for c in unpriced]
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
    for f in shown:
        if f["id"] in g["dealbreakers"]:
            continue
        what = f" ({f['value']})" if f["value"] else ""
        if f["other"] and f["repair"]:
            what += f" ({f['repair']})"
        flags.append(f"{f['title']}{what}: {S.cost_text(f)}")
    return {"dir": str(d), "label": label or str(d), "name": short_name(sc), "letter": g["letter"], "grade_label": g["label"],
            "price": price, "basis": basis, "price_note": lst.get("price_note") if basis == "assumed" else None,
            "repairs": g["repairs"], "diy_only": [r.get("item") for r in dly], "true_cost": true,
            "true_mid": None if true is None else (true[0] + true[1]) / 2,
            "status": status, "pending": why, "flags": flags[:TOP_FLAGS],
            "dealbreakers": [lab(i) for i in g["dealbreakers"]], "rank": None}


def grade_rank(letter):
    return GRADE_ORDER.index(letter) if letter in GRADE_ORDER else len(GRADE_ORDER)


def rank(cars):
    """Priced cars by true-cost midpoint, then no-price cars, then walk-aways. Sets each car's rank."""
    priced = sorted((c for c in cars if c["status"] in ("checked", "provisional")),
                    key=lambda c: (c["true_mid"], c["true_cost"][1], grade_rank(c["letter"])))
    rest = [c for c in cars if c["status"] == "no_price"] + [c for c in cars if c["status"] == "walk_away"]
    out = priced + rest
    for i, c in enumerate(out, 1):
        c["rank"] = i
    return out


def tc(c):
    return S.mrange(c["true_cost"])


def price_text(c):
    if c["price"] is None:
        return "no price"
    return f"{c['basis']} {S.money(c['price'])}"


def verdict(ranked):
    """One line: who wins and why, or why nobody can be called yet. Returns (kind, pick_name or None, line)."""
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
            line += " Still unchecked on " + " and ".join(pend) + "."
        return "tie", None, line
    if top["status"] == "provisional":
        best = checked[0] if checked else None
        if not best or top["true_cost"][1] >= best["true_mid"]:
            line = (f"Can't call it yet: {top['name']} is cheapest at {tc(top)} all-in, but "
                    + ", ".join(x.lower() for x in top["pending"][:3]) + " not checked")
            line += (f"; {best['name']} is the cheapest fully checked car at {tc(best)}." if best else ".")
            return "cant_call", None, line
    line = f"{top['name']} wins: {tc(top)} all-in ({price_text(top)} + shop repairs {S.mrange(top['repairs']['shop'])})"
    if nxt:
        line += f", {S.money(nxt['true_mid'] - top['true_mid'])} less than the {nxt['name']} by midpoint"
    else:
        line += ", the only car with a price and no dealbreaker"
    caveats = []
    if top["status"] == "provisional":
        caveats.append("provisional, but cheaper even at the top of its range than any fully checked car")
    if top["basis"] == "assumed":
        caveats.append("price assumed")
    if top["diy_only"]:
        caveats.append("DIY-only pricing for " + ", ".join(x.lower() for x in top["diy_only"]))
    line += (" (" + "; ".join(caveats) + ")" if caveats else "") + "."
    return "win", top["name"], line


STATUS_TEXT = {"checked": "fully checked", "provisional": "PROVISIONAL", "no_price": "NO PRICE", "walk_away": "WALK AWAY"}


def compare(entries):
    """entries: list of (dir, scorecard, offer or None, label). Returns the full comparison dict."""
    ranked = rank([car(d, sc, offer, label) for d, sc, offer, label in entries])
    kind, pick, line = verdict(ranked)
    bases = {c["basis"] for c in ranked if c["basis"]}
    notes = []
    if len(bases) > 1 or "assumed" in bases:
        notes.append("Prices: " + "; ".join(f"{c['name']} {c['basis'] or 'none'}"
                                             + (f" ({c['price_note']})" if c["price_note"] else "") for c in ranked) + ".")
    for c in ranked:
        if c["diy_only"]:
            notes.append(f"{c['name']}: DIY-only pricing for " + ", ".join(x.lower() for x in c["diy_only"])
                         + " (no shop price yet; counted at DIY cost, so its true cost is low).")
        if c["status"] == "provisional":
            notes.append(f"{c['name']} is provisional: " + ", ".join(x.lower() for x in c["pending"]) + " not checked.")
    return {"rule": RULE, "tie_usd": TIE_USD, "cars": ranked, "verdict": {"kind": kind, "pick": pick, "line": line},
            "notes": notes}


# ----------------------------------------------------------------------------- text
def rows(cmp):
    cars = cmp["cars"]
    out = [("", [f"#{c['rank']} {c['name']}" for c in cars]),
           ("Status", [STATUS_TEXT[c["status"]] for c in cars]),
           ("Grade", [(S.pretty(c["letter"]) or "–") + (f" ({c['grade_label'].lower()})" if c["grade_label"] else "") for c in cars]),
           ("Price", [price_text(c) for c in cars]),
           ("Repairs", [("shop " + S.mrange(c["repairs"]["shop"]) + ", DIY " + S.mrange(c["repairs"]["diy"]))
                        + (" + DIY-only" if c["diy_only"] else "") for c in cars]),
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
        pick = " pick" if cmp["verdict"]["pick"] == c["name"] and c["rank"] == 1 else ""
        grade = (S.pretty(c["letter"]) or "–") + (f" · {c['grade_label'].lower()}" if c["grade_label"] else "")
        flags = "".join(f"<li>{e(f)}</li>" for f in c["flags"])
        out.append(f'<section class="card{pick}"><p class="tag {c["status"]}">#{c["rank"]} · {e(STATUS_TEXT[c["status"]])}</p>'
                   f'<h2 class="grade">{e(c["name"])}</h2>'
                   + (f'<p class="true">{e(tc(c))} all-in</p>' if c["true_cost"] else "")
                   + f'<dl><dt>Grade</dt><dd>{e(grade)}</dd><dt>Price</dt><dd>{e(price_text(c))}</dd>'
                   f'<dt>Repairs</dt><dd>shop {e(S.mrange(c["repairs"]["shop"]))} · DIY {e(S.mrange(c["repairs"]["diy"]))}</dd></dl>'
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
        except ValueError:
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
