---
name: car-intake
description: Before a used-car test drive, turn a marketplace listing (URL, pasted text or screenshots) into a prospect folder and a partly filled scorecard.json with model problems, recalls, market value, seller questions and a pre-drive price ladder. Use when the owner says "here's a listing", "check this car before I go see it", "is this a good deal", or "I'm looking at a <year make model>".
---

# car-intake: listing → prospect scorecard (before the test drive)

Contract: `docs/purchase-check-spec.md` (layout, scorecard schema, standard checks, grading, CLIs). Read it first.
Next steps after this skill: `/test-drive` at the car, then `/car-grade`.

Paths used below (run everything from the repo root):
- `D=vehicles/prospects/<YYYY-MM-DD>-<year>-<make>-<model>` (lowercase, hyphens; date = planned viewing day, or today if unknown).
- `SC="./diag run scorecard"`, `NH="./diag run nhtsa"` (Windows cmd/PowerShell: `.\diag.cmd run ...`).
- If a tool is missing or its CLI differs from the spec, say so in one line and fill `scorecard.json` by hand per the schema. Don't stall.

## 1. Get the listing
- **URL:** open it (WebFetch). Facebook Marketplace usually blocks fetches: ask for a screenshot or pasted text instead of retrying.
- **Screenshots:** the owner copies them from the phone (AirDrop, USB or a cloud drive; they usually land in the Downloads folder). Convert iPhone HEIC files before reading:
  `./diag run photo <in.HEIC> <scratchpad>/x.jpg --max 1400`
- **Pasted text:** use it as given.
- Ask only for what's missing and matters: asking price, mileage, VIN (ask the seller for it if it isn't shown; it's normal to ask), title status.

## 2. Create the prospect
```sh
$SC init $D --year Y --make M --model M [--trim T --engine E --transmission X --drivetrain FWD \
  --vin VIN --mileage N --price N --url U --source "facebook marketplace" --title-status clean --location L]
```
`init` refuses to overwrite. If the dir exists, this is a repeat visit: read its scorecard and update it instead.
Save the listing to `$D/listing/listing.md`: URL, capture date, the full pasted text verbatim, and links to the screenshots (copy them into `$D/listing/`).

## 3. Extract from the listing into `listing` / `vehicle`
Price, mileage, trim, engine, transmission, drivetrain, title status, seller type (private/dealer), VIN, location.
`listing.claims`: every checkable seller statement ("new tires", "no CEL", "timing belt done at 90k", "one owner"). Each claim becomes something to verify at the car.
Red-flag phrasing to note in `notes`: "needs a sensor", "just needs a recharge", "runs great, check light on", "rebuilt", "no title", "mechanic special", price far below market.

## 4. Research (VIN and model)
- If VIN: `$NH decode <VIN>`. Confirm year, engine and trim match the listing. A mismatch is a seller question (and possibly a red flag). Write the decoded engine and transmission to `vehicle`.
- `$NH recalls <make> <model> <year>` → `recalls[]` with `status: check_by_vin` (open/closed status needs the VIN on nhtsa.gov/recalls or the maker's site; do that lookup if you have the VIN, else make it a seller question). Set `open_recalls` (pass if none or all closed; warn if any open safety recall: these are free fixes, not dealbreakers).
- `$NH complaints <make> <model> <year> --top 8` → evidence for the top problem areas.
- Web search for this model/year/engine's known problems (owner forums, TSBs, consumer sites). **Open every page you cite**; never cite a search snippet. Check the problem applies to *this* engine and transmission (e.g. a 3.5L problem isn't a 3.0L problem).
- Write 3–8 `model_issues[]`, most expensive first, each with `area`, `problem`, `signs`, `this_car: not_checked` (or `check_by_vin`), `watch_on_drive` (what to look for in the data or by feel: e.g. "λ bank 1 > 1.05 at cruise", "flare between 2–3 shift", "coolant above 105 °C at idle"), and `source {label, url}`.
- No names, phone numbers or prices in `model_issues` text (prices go in `repairs`). Keep `area` a short plain name such as "6F35 transmission": the mechanic handoff prints only the area, and any other shape reads "Known weak spot (see intake notes)".
- Optional per issue (used by `previsit`): `seller_question` (one model-specific question), `keywords` (words that name it), and `repair {item, fixes, diy, shop, check_ids}` (rough cost if the seller admits that exact fault; write `fixes` as the fault in plain words, e.g. "Transmission fluid leak at the axle seal"). Spec: "Pre-visit".
- Photo walkthrough (`inspection plan`): for each weak spot you can see (leak, seal, rust, crack, worn part), write `inspect {check, zone, ask, look_for}`, all four required (check = oil_condition|coolant_condition|leaks|tires|brakes|body_accident|rust|electrics_ac, zone = engine bay|outside|underneath|inside). Write `inspect: false` for non-visual ones (codes, evap, electronics, TPMS). Issues without `inspect` get no photo step. Spec §inspection; Fusion example: 6F35 seal.
- Engine facts the drive needs: number of banks (inline engines: no bank 2, those checks become `na`), whether the car reports wideband λ, timing belt or chain and its interval.

## 5. Market value (`market`)
KBB and Edmunds have no API. Search, open the pages, and read the numbers off them. Fill `market.tiers` as [low, high] ranges:
- `rough`: dealer trade-in / instant-offer (CarMax, Carvana) at similar mileage.
- `fair`, `good`: private-party values for this trim and mileage.
- `retail`: comparable dealer asking prices nearby.
Write `tier_notes`, `sources[]` (pages actually opened), `as_of`, and `approximate: true`. Snippet-quality numbers are approximate; say so. For exact values, ask the owner to run KBB themselves (trim, mileage, ZIP, condition) and type the numbers in; then set `approximate: false`.
If the seller is a dealer, note that the ladder is graded against private-party `good`, so dealer prices will look high.

## 6. Listing-derived checks
`$SC set $D <check_id> <status> --value V --detail D` for what the listing already settles:
- `title_clean`: clean → pass; salvage/rebuilt → fail (dealbreaker; tell the owner plainly); lien/unknown → leave pending, add a seller question.
- `mileage_consistent`: pass only with evidence (history report, inspection records); unusually low miles for the age or a "TMU"/"exempt" note → warn and ask. Otherwise leave pending.
- `open_recalls` from step 4. Any claim that settles a check (e.g. "check engine light on") → `mil_off` fail with `--detail "per listing"`.
Leave OBD and inspection checks pending; `/test-drive` fills them.

## 7. Questions, watchlist, before-you-pay
- `seller_questions`: 5–8, highest value first. Always include: "Has the check engine light been on, or any codes cleared recently?", "Any accidents? Title in your name?", "Service records (oil, timing belt, transmission fluid)?", plus model-specific ones ("Has the water pump been replaced?").
- **Seller message + history checklist:** `./diag run previsit draft $D`. It writes `seller_message` and `history_checks` and prints both. Send the owner the message as printed (it already asks when codes were last cleared, records, known issues, title, and not to start the car). Never add the owner's name, number or address to it.
- `watchlist`: the `watch_on_drive` items as short lines for use at the car.
- `before_you_pay`: title in seller's name and matches the VIN, no lien, open recalls, a history report (Carfax/AutoCheck) if the owner wants one, and a shop pre-purchase inspection if the grade lands B− or worse (`/car-grade` writes the mechanic's one-pager: `scorecard handoff`).

## 8. Pre-drive grade
`$SC grade $D` → read the ladder. Report it as a price ladder, not a verdict: "At the asking $X it's a B−. Under $Y is a good deal; above $Z walk away or negotiate hard." Always say **provisional**: no OBD data yet, and the grade will move after the drive.
Optional: `$SC render $D` and publish the HTML with the Artifact tool (icon `car`) as a preview the owner can open at the car. Re-renders to the same file path keep the URL.

## 9. Reply to the owner (phone-readable)
1. One line: what the car is, price vs market, provisional grade at the asking price.
2. **The 3–5 things that matter most** for this car (top model problems, title, claims to verify).
3. **Ask the seller now:** the drafted seller message (from `previsit draft`, ready to copy), or the top 3 questions, plus: **"Please don't start or warm up the car before I arrive."** A cold start is the best test, and a warmed engine hides rattles, smoke and hard starts.
4. **Bring:** laptop (charged, lid stays open), OBDLink EX + USB cable, flashlight, paper towels (oil and transmission dipsticks), a phone for photos. Optional: a helper to drive while you watch the data.
5. After that: "When you're at the car, say 'at the car' and I'll start `/test-drive`."
Don't recommend buying parts or paying for anything yet.

## Seller answers (when the owner pastes them back)
**You read the reply; the tool only takes facts.** Never paste the reply into a tool to be applied.
1. Read it and map each fact to one flag (spec "Pre-visit" has the table): `--title`, `--accidents`, `--cleared-days N` / `--cleared never|unknown`, `--mil on|off`, `--price N`, `--issue <id> yes|no|unknown --symptom "…" [--price-repair]`, `--records`, `--odometer-ok`, `--loss-record`. `previsit draft` prints each issue id with its repair `item` and `fixes`.
   - A light that "came on" is `--mil on`, not a clear. Ask when codes were cleared if they don't say.
   - `--price` is only what the seller asks or will accept (`--from seller` only), never what a repair cost.
   - `--issue <id> yes` records "admitted, not priced yet". Add `--price-repair` only when the seller's words name the fault the repair fixes (compare with its `fixes`). A past repair ("water pump was replaced") is `--records`, not `--issue yes`. A different or vaguer symptom ("it slips" vs a seal leak) stays not priced: research a repair estimate, add it to `repairs[]` (label it approximate), then `$SC grade $D`.
   - Hedged or mixed ("no accidents but bumper replaced") → `--accidents minor`, or `unknown` with a note. Never `none`.
   - Unsure what a phrase means? Ask the owner or the seller; don't pick the kinder reading.
   - Optional help: `./diag run previsit suggest $D "reply"` prints suggested lines per clause and writes nothing (a negated clause such as "never been in a flood" gets no title flag; "the light came on" suggests `--mil on`). Check every one.
2. Show the owner what you'll record (one line per fact, with their words), then run it:
   `./diag run previsit answer $D --from seller --quote "their words" --cleared-days 1 --title clean`
3. Read the grade before → after.
   - Salvage / rebuilt / flood / lemon / missing title or TMU mileage → F. Say so plainly.
   - Codes cleared recently → "can't judge yet": a red flag that weighs heavily (provisional, every ladder rung holds back 25% of the good-condition value), not an F. The key-on scan settles it. The detail says how many more days of driving make the scan meaningful: offer that, or walk away.
4. History report (NMVTIS, Carfax, AutoCheck): same flags with `--from report`. Only a report turns a history check ok, and only from pending: a clean report never clears a problem the seller admitted. A seller's word never ticks a history check.

## 10. Decision log
Append entries to `devlog/YYYY-MM-DD.md` (format in `devlog/README.md`): the listing source and what could or couldn't be fetched, values that were approximate, which model problems were dropped as not applicable, and anything the tools got wrong. Log your own mistakes.
