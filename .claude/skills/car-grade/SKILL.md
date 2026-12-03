---
name: car-grade
description: Grade a used car as a purchase from its scorecard.json: resolve pending checks, estimate repair costs for each red flag, compute the price-dependent grade and ladder, and publish an HTML purchase report. Use after a test drive, or when the owner says "grade it", "should I buy it", "what's it worth", "make the report", or "what if the price is $X".
---

# car-grade: scorecard → grade → report

Contract: `docs/purchase-check-spec.md` (Grading section). Usually follows `/test-drive`.
Run from the repo root. `D=vehicles/prospects/<dir>` (or `vehicles/<slug>` for an owned car), `SC="./diag run scorecard"` (Windows cmd/PowerShell: `.\diag.cmd run scorecard`).
Reference case: `examples/2012-ford-fusion/` grades C− at $2,860 (ladder: B+ ≤ $1,200, B− ≤ $2,200, C− ≤ $2,900, D above).

## 1. Status
If the driver narrated, first `./diag run drive_notes pending $D`: decide every remaining remark × check from the whole transcript (`drive_notes decide`, see `/test-drive` §5). Undecided remarks set nothing.
`$SC status $D`. For each **pending** item, high severity first:
- Can the data settle it? (e.g. re-run `fill-obd` with `--scan`/`--log` pointing at the right files.)
- Can the owner answer it in one line? Ask, batching up to 3 questions in one message.
- Otherwise leave it pending and tell the owner it stays unchecked. High-severity pending → the grade is **provisional**; say which items and what would settle them (e.g. "evap monitor needs an overnight cold soak", "shop pre-purchase inspection for rust").
Also fill any `model_issues[].this_car` the drive answered (`no_sign` / `yes`).
Market tiers empty (intake was skipped)? Do the market research from `/car-intake` step 5 before grading.

## 2. Repairs for every red flag
For each `fail` or `warn` that costs money, add a `repairs[]` entry in `scorecard.json`:
`{ "item", "fixes", "diy": [lo, hi], "shop": [lo, hi], "check_ids": [...] }`
- Diagnose before pricing. Use the analysis rules in `CLAUDE.md` (idle-only lean trims → vacuum leak, not a MAF; don't price a converter until misfires and lean running are fixed). If the cause isn't pinned down, price the likely fix and say so in `fixes`.
- Research part prices (RockAuto, local stores; open the pages) and labor (book hours × ~$120–180/h, or published repair-cost pages). DIY = parts + tools; shop = parts markup + labor. Ranges, labelled approximate. Say plainly when a part is likely dealer-only.
- One repair can cover several checks (map all of them in `check_ids`). Don't double count. List the codes the repair fixes in `fixes` (e.g. "P0420"): `check_ids` alone doesn't price a code.
- When a repair fixes a model issue, set `model_issue` (the issue's `area` or id; the id when two issues share an area).
- Free items (open recalls) aren't repairs; list them in `before_you_pay`.
- Dealbreaker fails (salvage title, VIN mismatch, codes just cleared per the scan, milky oil, slipping transmission, frame rust, overheating) → no repair math needed; the grade is F.
- A recent clear only the seller or a report admitted (no key-on scan yet) → "can't judge yet", not F: a red flag listed first, provisional, and every ladder rung holds back 25% of the good-condition value (`compare` adds that reserve to the top of the true cost). Say so, and get the key-on scan; a seller answer never lifts it.

## 3. Grade
`$SC grade $D` → letter at the price, ladder, as-is value, repair share, red flags, provisional. Sanity-check it: does the letter match what you'd tell a friend? If not, the inputs are wrong (tiers, repair ranges, a check status); fix those, never the formula.
Price: `asking_price`, else `assumed_price` with a `price_note` explaining why (say "assumed" to the owner).

## 4. Render and publish
1. `$SC render $D` → `$D/reports/<date>_purchase-report.html`.
2. Publish with the Artifact tool: that file path, `icon: "car"`, a one-sentence description ("2014 Civic LX at $8,900: B−, fair price for its condition"). Re-renders: publish the **same file path** so the URL stays the same.
3. Offer sheet for the seller talk: `$SC sheet $D` → `$D/reports/<date>_offer-sheet.html` (one phone screen: top red flags with repair costs, opening offer, target, walk-away; same numbers as the report). Publish it the same way (`icon: "tag"`, same file path on re-renders) and paste the printed text lines too, for no-signal use.
4. Only if the owner asks for an editable doc: also write a Claude Doc (verdict first, then passes, red flags, model problems vs this car, money, before-you-pay).
5. Mechanic handoff for a pre-purchase inspection (when the owner books one, or asks "what should the mechanic check?"): `$SC handoff $D` → `$D/reports/<date>_mechanic-handoff.html` (one printed page: what OBD already cleared with evidence, red flags to confirm on a lift, lift-only checks incl. the model's weak spots; no price, so it's safe to hand over in front of the seller). Publish it (`icon: "wrench"`, same file path on re-renders) and paste the printed text for a text message.

## 5. Reply (phone-readable)
```
<Year Make Model>, <mileage> mi: **<grade>** at $<price> (<label>)<, provisional>.
Ladder: ≤$A good deal · ≤$B fair · ≤$C only if you DIY the repairs · above that walk away.
Red flags:
1. <plain words + approximate shop cost>
2. ...
Report: <link>
Offer sheet: <link>
```
Weighing two or more cars? `$SC compare $D1 $D2 [...]` ranks them by true cost (price + shop repairs; `--offer DIR=PRICE` for an offer, `--out` for a phone page). Paste its table and last line; never call a provisional car the pick unless the tool does.
Then one line: "The grade depends on price: at $X it's a B−. Want me to redo it with a different asking price, or DIY instead of shop costs?"
Then one next action: what to do before paying (`before_you_pay`, first item), or "walk away" for an F, said plainly with the reason.
Don't tell the owner to buy parts for a car they don't own yet. For a negotiation, give the number and the evidence to show the seller (the scan, Mode 06 result, repair quotes).

## 6. Adjustments
Owner changes an assumption ("he'll take $7,500", "I'll do the gasket myself", "KBB says $X") → update `listing.asking_price`, `repairs`, or `market.tiers` (`approximate: false` for owner-typed KBB numbers), then grade, render (and `sheet`) and republish to the same paths. Reply with the new letter in one line.

## 7. Record keeping
- Prospect: add a line to `$D/scorecard.json` `notes` with the outcome when known (bought, passed, price paid).
- Bought it? Create `vehicles/<year-make-model>/` per `CLAUDE.md` "Adding a new vehicle", move or copy the prospect's scans/logs/scorecard there, and seed `profile.md` and `repair-log.csv` from the scorecard.
- Owned car: update `profile.md` **Current status** and `repair-log.csv` if anything changed.
- **Decision log:** append to `devlog/YYYY-MM-DD.md` (grade, what was approximate, assumptions the owner changed, anything the grader got wrong). If something new was learned about the purchase flow, append a line to `devlog/product-insights.md`.
