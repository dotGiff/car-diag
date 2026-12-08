# Used-car purchase check: shared spec (contract between tools and skills)

Flow: listing → `/car-intake` → `scorecard.json` (partly filled) → `/test-drive` → `scorecard.json` (filled) → `/car-grade` → HTML report.
Reference case: `examples/2012-ford-fusion/` (drive and grade done 2026-12-01). The grader must reproduce that grade (see "Acceptance").

## Directory layout for a prospect car
```
vehicles/prospects/<YYYY-MM-DD>-<year>-<make>-<model>/     e.g. vehicles/prospects/2026-12-05-2014-honda-civic/
  scorecard.json      single source of truth (schema below)
  listing/            listing.md (pasted text + URL), screenshots
  scans/ logs/ reports/
```
`./diag prospects/<dir> obd_tool scan` works because `diag` resolves `vehicles/<arg>` (it also takes a path, e.g. `examples/2012-ford-fusion`).
An owned car (e.g. `examples/2012-ford-fusion/`) can also have a `scorecard.json`.

## scorecard.json (schema 1)
```jsonc
{
  "schema": 1,
  "vehicle": { "year": 2012, "make": "Ford", "model": "Fusion", "trim": "SE",
               "engine": "3.0L V6 Duratec (flex fuel)", "transmission": "6-speed automatic (6F35)",
               "drivetrain": "FWD", "vin": "<17-char VIN>", "mileage": 162205, "location": "<state>" },
  "listing": { "source": "facebook marketplace | craigslist | dealer | owner | none", "url": null,
               "asking_price": null,          // number or null
               "assumed_price": 2860,         // used when asking_price is null; say why in price_note
               "price_note": "No listing; assumed KBB good-condition price",
               "title_status": "clean | salvage | rebuilt | lien | unknown",
               "seller_type": "private | dealer | unknown",
               "claims": ["new tires 2025", "no check engine light"],   // seller statements to verify
               "captured": "2026-12-01" },
  "market": { "as_of": "2026-12-01",
              "tiers": { "rough": [800, 1200], "fair": [2335, 2335], "good": [2860, 3260], "retail": [3995, 7495] },
              "tier_notes": { "rough": "Dealer/CarMax offers at 157–168k mi", "fair": "KBB private party, fair",
                              "good": "KBB private party, good–excellent", "retail": "Local dealer asking, 75–135k mi" },
              "approximate": true,
              "sources": [ { "label": "Kelley Blue Book: 2012 Fusion SE", "url": "https://..." } ] },
  "model_issues": [ { "area": "Electronic throttle body", "problem": "...", "signs": "...",
                      "this_car": "no_sign | yes | not_checked | check_by_vin",
                      "watch_on_drive": "what to look for in the data or by feel", "source": { "label": "...", "url": "..." } } ],
  "recalls": [ { "campaign": "15N01", "component": "Steering", "summary": "...", "status": "open | closed | check_by_vin" } ],
  "checks": [ /* see Standard checks */ ],
  "repairs": [ { "item": "Upper intake gasket + snapped bolt", "fixes": "Idle vacuum leak (fuel trims)",
                 "diy": [50, 150], "shop": [300, 500], "check_ids": ["idle_trims"],
                 "model_issue": "Upper intake and PCV" } ],   // optional: the model_issues[] area or id this repair fixes
  "drive": { "log": "logs/2026-12-01_test_drive.csv", "scan": "scans/scan_2026-12-01_1714.md",
             "minutes": 40.5, "samples": 4264, "cruise_minutes": 15.3, "max_mph": 76, "max_rpm": 3620,
             "trims": { "idle": { "b1": 40.7, "b2": 26.2 }, "cruise": { "b1": 4.9, "b2": -1.3 } },
             "lambda_cruise": [1.010, 1.007], "coolant_max_C": 103, "volts": [14.3, 14.7],
             "s2_crossings": { "b1": 181, "b2": 456, "samples": 2388 } },
  "mode06_history": { "catalyst_limit": 0.449,
                      "catalyst": [ { "date": "2026-10-24", "b1": null, "b2": 0.379 }, { "date": "2026-12-01", "b1": 0.121, "b2": 0.547 } ] },
  "seller_questions": ["..."],
  "seller_message": { "text": "...", "questions": ["..."], "drafted": "2026-12-02" },   // previsit draft (see Pre-visit)
  "history_checks": [ { "id": "title_brand", "item": "...", "look_for": "...", "dealbreaker": "...", "where": "your state's DMV ...",
                        "status": "pending | ok | problem", "answer": null, "source": [ { "label": "...", "url": "..." } ] } ],
  "seller_answers": [ { "at": "2026-12-02T10:15:00", "from": "seller | report", "fact": "cleared_days", "value": 1,
                        "quote": "cleared them yesterday", "effect": "codes_not_cleared → fail (...)" } ],
  "watchlist": ["model-specific things to watch during the drive"],
  "before_you_pay": ["..."],
  "grade": { /* written by `scorecard.py grade`; see Grading */ },
  "notes": ["free text"]
}
```
Bank count: single-bank engines (inline 4/6) have no bank 2; leave `b2` null and skip bank-2 checks (status `na`).

## Standard checks (`scorecard.py init` creates all, status `pending`)
Each check: `{ "id", "group", "label", "source", "severity", "dealbreaker", "status", "value", "detail" }`
- `source`: `listing | research | obd | inspection | owner` (the check's category, fixed)
- `set_by`, `set_at`: who last wrote it and when. Writers stamp it: `obd` (fill-obd), `manual` (`scorecard set`), `listing` (init), `previsit`, `drive_notes`, `walkthrough`. Missing = never written.
- `status`: `pending | pass | warn | fail | na`
- `severity`: `high | medium | low`. A `fail` with `dealbreaker: true` forces grade F.

| id | group | label | source | severity | dealbreaker | auto-filled by |
|---|---|---|---|---|---|---|
| title_clean | paperwork | Clean title | listing | high | true | intake |
| vin_match | paperwork | VIN matches listing/title | obd | high | true | fill-obd |
| mileage_consistent | paperwork | Mileage consistent with history | research | high | true | intake / manual |
| open_recalls | paperwork | No open safety recalls | research | low | false | intake (nhtsa.py) |
| codes_not_cleared | obd | Codes not recently cleared | obd | high | true | fill-obd |
| readiness | obd | Readiness monitors complete | obd | medium | false | fill-obd |
| mil_off | obd | Check engine light off | obd | high | false | fill-obd |
| stored_codes | obd | No stored/pending codes | obd | high | false | fill-obd |
| permanent_codes | obd | No permanent codes | obd | high | false | fill-obd |
| calibration_stock | obd | Stock engine calibration | obd | low | false | fill-obd (CALID/CVN shown; judge manually) |
| misfires | engine | No misfires (Mode 06) | obd | high | false | fill-obd |
| idle_trims | engine | Fuel trims at warm idle | obd | medium | false | fill-obd |
| cruise_trims | engine | Fuel trims at cruise | obd | high | false | fill-obd |
| lambda_cruise | engine | Air-fuel ratio at cruise | obd | medium | false | fill-obd |
| cam_timing | engine | Cam timing (VVT) on target | obd | medium | false | fill-obd |
| under_load | engine | Pulls cleanly under load | obd | medium | false | fill-obd |
| cold_start | engine | Cold start (no rattle, smoke) | inspection | medium | false | manual |
| cooling | cooling | Warms up and holds temperature | obd | high | true | fill-obd |
| charging | charging | Charging voltage | obd | medium | false | fill-obd |
| catalyst_b1 | emissions | Catalytic converter, bank 1 | obd | high | false | fill-obd |
| catalyst_b2 | emissions | Catalytic converter, bank 2 | obd | high | false | fill-obd |
| evap | emissions | Evap system | obd | medium | false | fill-obd |
| trans_shifts | drivetrain | Transmission shifts | inspection | high | true | manual |
| brakes | drivetrain | Brakes | inspection | medium | false | manual |
| steering_suspension | drivetrain | Steering and suspension | inspection | medium | false | manual |
| oil_condition | inspection | Oil (no milky residue) | inspection | high | true | manual |
| coolant_condition | inspection | Coolant level and condition | inspection | medium | false | manual |
| leaks | inspection | No fluid leaks | inspection | medium | false | manual |
| tires | inspection | Tires | inspection | low | false | manual |
| rust | inspection | Frame/subframe rust | inspection | high | true | manual |
| body_accident | inspection | No accident repair signs | inspection | medium | false | manual |
| electrics_ac | inspection | A/C, heat, windows, lights | inspection | low | false | manual |

### fill-obd rules (thresholds)
- **codes_not_cleared:** the `clear_check` verdict (thresholds live only in `tools/clear_check.py`). Distance since clear < 200 mi or warm-ups < 20 → `fail`; < 500 mi or < 40 → `warn`; else `pass`, except 2+ non-evap monitors incomplete on old counters → `warn` (can't tell). No counters → `pending`, or `warn` when 2+ monitors are incomplete. Value e.g. "1,212 mi · 68 warm-ups". Scan reports km; convert ×0.621371.
- **readiness:** count INCOMPLETE monitors excluding EVAPORATIVE: 0 → pass, 1 → warn, ≥2 → fail. Evap incomplete alone is normal.
- **mil_off:** MIL ON → fail.
- **stored_codes:** any stored → fail; only pending → warn; none → pass. Value lists codes. Also writes `codes` (stored) and `pending_codes` lists from the scan.
- **permanent_codes:** any → fail. Value is the count; `codes` lists them (from the scan).
- **misfires:** max Mode 06 "Misfire counts for last/current drive cycle" per cylinder: all 0 → pass; max ≤ 10 → warn; > 10 → fail.
- **idle_trims / cruise_trims:** worst bank |total trim| (STFT+LTFT, mean over the window): ≤ 10 → pass, ≤ 15 → warn, > 15 → fail. Idle window: speed < 1 mph, rpm < 1000, coolant ≥ 80 °C. Cruise window: 45–75 mph. Needs ≥ 30 samples, else `pending`.
- **lambda_cruise:** median wideband λ (0.5–1.9 only) per bank in cruise window, both within 0.97–1.03 → pass; within 0.95–1.05 → warn; else fail. No wideband PIDs → `na`.
- **cam_timing:** Mode 06 VVT values all < 3° → pass; < 6 → warn; else fail. Not present → `na`.
- **under_load:** max rpm ≥ 3000 in the log and no misfire fail → pass; else `pending`.
- **cooling:** max coolant ≤ 108 °C and reached ≥ 80 °C → pass; > 112 → fail; never reached 80 after ≥ 10 min → fail (thermostat stuck open); 108–112 → warn.
- **charging:** module_V (engine running rows, rpm > 500): min ≥ 13.0 and max ≤ 15.0 → pass; else fail. 13.0–13.2 min → warn (some cars use smart charging).
- **catalyst_b1/b2:** Mode 06 "Catalyst Monitor Bank N" FAIL flag → fail else pass; add downstream O2 0.45 V crossings in cruise window to `detail`. Bank missing → `na`.
- **evap:** any EVAP Mode 06 line flagged FAIL → fail; evap monitor incomplete and no FAIL → `pending` with detail "monitor not complete"; else pass.
- **vin_match:** compare scan VIN to `vehicle.vin`. If `vehicle.vin` is empty, write the scan VIN there and leave `pending` ("compare to title and dash").
- **calibration_stock:** write CALID/CVN into value; leave `pending` unless listing claims a tune.

## Grading (`scorecard.py grade`)
Inputs: `market.tiers.good` = [good_lo, good_hi], good_mid = mean. Repairs summed: diy [lo, hi], shop [lo, hi], mids = means.
- as_is_lo = good_lo − shop_hi; as_is_hi = good_hi − shop_lo; as_is_mid = good_mid − shop_mid (floor at 0). Here a repair priced DIY only (no real shop range) counts at its DIY range, never $0 (`repairs.counted`, items in `repairs.shop_unknown`), and makes the grade provisional ("Shop price unknown for …: counted at the DIY price").
- Price ladder (each threshold rounded to nearest $50):
  - **top** ≤ as_is_mid − 0.10 × good_mid, floored at $0 (no negative prices) → grade **A** if no `fail` with severity high, else **B+**. Label "Good deal".
  - **B−** ≤ as_is_hi. Label "Fair price for its condition".
  - **C−** ≤ good_hi − diy_lo (rounded UP to the next $50). Label "Only if you do the repairs yourself".
  - **D** above that. Label "Walk away or negotiate hard".
- price = `listing.asking_price` else `listing.assumed_price`; if neither, grade at price is null (report the ladder only).
- Any dealbreaker check with status `fail` → **F** "Walk away" regardless of price.
- **Admitted recent clear, not yet scanned** (`codes_not_cleared` fail with `set_by: previsit`, i.e. `previsit answer --cleared-days` under clear_check's FAIL thresholds): not a dealbreaker F but "can't judge yet" (owner decision, #13). It is listed first in `red_flags`, `provisional: true`, label "Can't judge yet: codes were cleared recently", and it weighs heavily: `risk_reserve` = 0.25 × good_mid (nearest $50, `CLEARED_RESERVE_SHARE`) is taken off every ladder threshold (as_is is unchanged); with no market tiers the high fail already gives D. A key-on scan settles it: fill-obd's clear_check verdict re-stamps the check `obd` (a scan-proven recent clear is a dealbreaker again); a scan that can't tell leaves it open. A seller answer never lifts it. Sheet: a "RED FLAG: codes cleared recently" line and the flag first, costed "can't judge yet"; report: a "Can't judge yet" pill, listed first; handoff: first red flag; compare: provisional ("codes cleared recently …: can't judge until the key-on scan") and the reserve added to the top of its true cost.
- `provisional: true` if any severity-high check is still `pending`, any repair is priced DIY only, or any repair has neither a shop nor a DIY range (counted $0, listed in `repairs.unpriced`, "No price yet for …"; the sheet says "Provisional: N repair(s) not priced yet").
- No market tiers → condition-only grade: no fails → B, only medium/low fails → C, any high fail → D, dealbreaker → F.
- Also: repair_share = [shop_lo / good_hi, shop_hi / good_lo] as percents.
Writes `grade = { letter, label, price, price_is_assumed, ladder: [{grade,max,label}], as_is: [lo,hi], as_is_mid, repairs: {diy:[..], shop:[..], counted:[..], shop_unknown:[items], unpriced:[items]}, repair_share_pct: [..], provisional, red_flags: [ids], pending_high: [ids], cant_judge: [{id, value, settled_by}], risk_reserve, computed_at }`.

## Pre-visit: seller message, history checklist, answers (`tools/previsit.py`)
Schema additions are optional and additive (older scorecards stay valid): `seller_message`, `history_checks[]`, `seller_answers[]`, and on each `model_issues[]` item:
- `id`: the issue id `--issue` takes (default: `area` in lowercase with underscores, e.g. `6f35_transmission`; a repeated id gets `_2`, `_3`… so two issues in one area stay separate). `draft` prints them.
- `seller_question`: one model-specific question for the seller message (the first one found is used).
- `keywords`: words that name this issue (used only by `suggest`).
- `repair`: `{ item, fixes, diy:[lo,hi], shop:[lo,hi], check_ids }`, the cost if the seller admits the exact fault. `draft` prints each issue's `item` and `fixes` so Claude can compare the seller's words with them. Copied into `repairs[]` (with `"source": "seller answer"` and `"model_issue": <id>`) only by `--issue <id> yes --price-repair`, so the ladder moves.
- `history_dealbreaker`: overrides the default "No: if not done, price the repair in" in the checklist.

`draft` rules: the message always asks when codes were last cleared (or the battery disconnected), service records (naming the top two `model_issues` areas), known problems, and title (clean, in the seller's name, no lien, accidents). Then, while there's room (6 questions max, 700 characters max): the VIN if `vehicle.vin` is empty, the first `seller_question`, and a receipt for the first listing claim about work done. It ends with "please don't start it before I get there". It never includes the buyer's name, phone, email or address. `history_checks`: 7 generic checks (title brands, title in the seller's name, lien, odometer, total loss / flood / theft, accidents, recalls) with sources (NMVTIS, FTC). Title and lien checks also say where to check: "your state's DMV (title brands and lien checks vary by state)". Plus one "Records: <area>" per model issue (not `check_by_vin` ones). Re-drafting keeps recorded statuses.

`answer` takes structured facts, never free text: Claude reads the seller's reply or the history report and maps each fact to a flag. Every call needs `--from seller|report` and should carry `--quote "their words"`. One `seller_answers[]` entry per fact; then it re-grades.
| flag | effect |
|---|---|
| `--title clean` | seller: `title_clean` pass only if still pending (as `init` does for a listing). report: also `title_brand` ok |
| `--title salvage\|rebuilt\|flood\|lemon` | `title_clean` fail (dealbreaker → F), `title_brand` problem; flood also `total_loss_flood` problem |
| `--title missing` | `title_clean` fail, `title_in_name` problem |
| `--title lien` / `not-in-name` | `title_clean` warn; `lien` / `title_in_name` problem |
| `--accidents none\|minor\|major\|unknown` | minor → `body_accident` warn, major → fail; none from a report → `accidents` ok. Never touches `total_loss_flood` |
| `--loss-record none\|total-loss\|flood\|theft` | the only way (besides `--title flood`) to change `total_loss_flood`; total-loss / flood also fail `title_clean` |
| `--cleared-days N` | miles = N × the car's own average (mileage ÷ age; 30 mi/day if unknown), warm-ups = N. Through `clear_check` FAIL_*/WARN_* (the only thresholds): under FAIL → `codes_not_cleared` fail, graded "can't judge yet" (see Grading), under WARN → warn, else value only. The detail gives the days until both WARN thresholds are reached (always ≥ 1) |
| `--cleared never\|unknown` | recorded only (the key-on scan decides) |
| `--mil on\|off` | on → `mil_off` fail. A light that "came on" is not a clear |
| `--price N` | `listing.asking_price`: only the seller's asking or will-accept price, never a repair cost. Only with `--from seller`; must be above 0 |
| `--issue <id> yes\|no\|unknown [--symptom TEXT] [--price-repair]` | yes → `this_car: yes`, "admitted, not priced yet". `--price-repair` adds the issue's `repair`: only when the seller's words name the fault that repair fixes. `--symptom` is the seller's description, recorded, never matched. no / unknown → recorded |
| `--records yes\|no\|partial` | no → pending model-issue history checks become problem |
| `--odometer-ok yes\|no\|tmu` | no / tmu → `mileage_consistent` fail (dealbreaker). yes from a report → `odometer` ok and `mileage_consistent` pass if pending |
Rules: `--from seller` only makes a check worse or records "seller says" (the one exception is `--title clean` above). Only `--from report` turns a history check `ok`, and only from pending: a report never moves a history check from problem to ok (an admitted problem stays). A check never moves from fail to warn through `answer`. When a fact would not make a check worse, the effect line says `<check> already <status>, unchanged`. The OBD scan and the inspection later replace seller-based statuses (`fill-obd`, `set`).
`suggest <dir> "reply"` prints suggested `answer` command lines per clause (split on `, ; .` and "but") and writes nothing.

## Acceptance (Fusion reference)
`examples/2012-ford-fusion/scorecard.json` with today's data must grade: price 2,860 (assumed) → **C−**; ladder top ≤ 1,200 (B+, since high-severity fails exist), B− ≤ 2,200, C− ≤ 2,900, D above; as_is 810–2,210; shop 1,050–2,050; diy 400–900; repair share 32–72%.
Rounding: top and B− thresholds to the nearest $50; the C− threshold UP to the next $50 (2,860 → 2,900), so a car priced exactly at good_lo still lands in C−.

## CLI contracts
### tools/scorecard.py (run: `./diag run scorecard <cmd> <vehicle_dir> ...`)
- `init <dir> --year Y --make M --model M [--trim --engine --transmission --drivetrain --vin --mileage N --price N --url U --source S --title-status S --location L]` → creates dir + subdirs + scorecard.json with all standard checks pending. Refuses to overwrite an existing scorecard.
- `fill-obd <dir> [--scan PATH] [--log PATH]` → defaults to newest `scans/scan_*.md` and newest `logs/*.csv` in dir. Fills `drive` and OBD checks per rules. Prints what changed.
- `set <dir> <check_id> <status> [--value V] [--detail D] [--supersede WHY]` → manual inspection results. Setting a check below a walkthrough step's result (concern = warn, fail = fail) is refused without `--supersede "why"` when that step's answer is backed by a photo (owner decision, #15); a standing override on the step lowers that floor only to its own `to` (fail → warn with a reason doesn't license warn → pass: that needs a new reason and records a new override). Decided from the steps, never from `set_by`, so re-stamping the check (by hand or another writer) opens no back door. With it the change applies and the check gets `overrides[]` += `{id, reason, by: manual, at, to, was: {status, value, set_by, set_at}, steps: [step ids], seen: {step: history length}, undone: null, wrote: {value, detail}, line}`. One rule for "active": an override is active while no newer photo answer undid it; an active override silences its steps (they don't vote, detail "Overruled by hand: …", so `inspection plan` never undoes it) and is always shown. One invariant: an override's own `--value`/`--detail` live only on the override (`wrote`), never in the check's value/detail or the walkthrough base; the check keeps only the base's own text. Every view renders, from `overrides[]` at display time (`scorecard.display_detail`; the report's `shownDetail` and its "Photo overruled (<reason>)" pill), each active override latest first: "Override: photo walkthrough fail (<steps>) → pass by hand: <why>", plus " (check now <status>)" when the check has moved off its `to`, then its own value and detail, ahead of the check's detail. An override write (or a later `set` at that override's status) is the hand decision, never the walkthrough's base (`inspection.hand[check]` names the override; the base keeps the text it had). Only a new `inspection record` answer on an overruled step undoes it: `undone = {at, by, steps}` and a stdout line; the check then goes back to the pre-override base plus the photos, and the override is no longer shown. Rebuilding a base cuts only the walkthrough's own last segment, so text another writer appended after it (a drive_notes quote) is kept. `na` is refused, even with `--supersede`, on a check with a photo-backed concern/fail step: a photo shows something, so use pending, warn or pass with a reason. The pill shows on pending rows too. Making a check worse, or overruling a by-eye answer, needs no reason. Overruling a by-eye concern/fail is still recorded as an override (`by_eye: true`, `reason` may be null, line "Override: by-eye walkthrough concern (<steps>) → pass by hand", pill "By-eye answer overruled"), so that step stops voting and only a newer answer on it undoes the overrule (#65). `na` is refused over a by-eye concern/fail too (it would hide it from every list): answer that step again instead.
- `status <dir>` → phone-readable list: filled / pending (high first), red flags.
- `grade <dir>` → computes and writes `grade`, prints a short summary (letter, price, ladder, as-is, red flags, provisional).
- `render <dir> [--out PATH]` → grades, then writes `reports/<YYYY-MM-DD>_purchase-report.html` from `templates/purchase-report.html` (injects scorecard JSON). Prints the path. The injected JSON is a VIN-safe copy: `vehicle.vin` becomes "…<last 6>" (dropped when the last 6 aren't known) and the car's VIN (also glued to other text) or any standalone 17-character VIN-like run with a letter and a digit (not part of a longer letter/digit run, so 17-digit listing ids and hashes survive) in any string (vin_match value/detail, listing URL, notes) becomes "…<last 6>"; scorecard.json keeps the full VIN.
- `sheet <dir> [--out PATH]` → phone offer sheet `reports/<YYYY-MM-DD>_offer-sheet.html` (self-contained, fits 390 px, light/dark) and a text copy on stdout. Numbers come from the same `compute_grade` as the report: opening = top rung max, target = B− max, walk away above C− max (dealbreaker → walk away at any price; as-is mid or as-is hi $0 → "Repairs cost more than the car is worth: walk away, or parts-car price only", no numbers; top rung $0 alone → "Open $0 (no good-deal price)" with target and walk-away still shown; no market tiers → no offer numbers). One line per repair, in red-flag order (a repair covering several flags is listed once; several repairs on one flag each get a line; codes/MIL fold into those repairs), then repairs tied to no red flag as "Other repair"; first 5 shown, the rest as "+N more" with their summed ranges, so the lines add up to the total. DIY-only repairs show "DIY $x, shop ?". VIN: last 6 only, also inside flag values and repair items (a mismatched VIN read from the car prints as "…<last 6>").
- `handoff <dir> [--out PATH]` (logic in `tools/handoff.py`) → mechanic handoff `reports/<YYYY-MM-DD>_mechanic-handoff.html` plus the same text in `.txt` and on stdout. Self-contained, fits 390 px, light/dark, print CSS for one page. Header names only the data that exists ("No OBD scan yet" without a scan) and a `Codes:` line (stored/pending and permanent codes, "Stored/pending codes present (not read)" when none can be read, "Check engine light on" even without codes, "Check engine light: needs a look" for a `mil_off` warn; never clipped on paper, it wraps; past 160 characters whole stored codes go first, then permanent ones, with "+N more codes", and the permanent-codes flag stays when any permanent code is left out). **Cleared by OBD**: `status: pass`, `source: obd`, set by OBD (`set_by` obd, or missing on older scorecards; a pass set any other way goes on "Not checked by OBD (set by hand)"), not an assumed "Not inspected" pass, not `vin_match`/`calibration_stock`; the file that decided it (`drive.scan` for scan/Mode 06 checks, `drive.log` for drive checks) is recorded, exists and sits inside the vehicle dir as `scans/scan_*.md|json` or `logs/*.csv`; and a present scan's own VIN (`scan_data.load_scan`, masked comparison) matches `vehicle.vin`, also for drive-log passes (a log names no car). Each line names its file (`Mode 06, MM-DD scan`, `MM-DD scan`, `MM-DD drive log`). The section is one re-check line when `vin_match` fails, when OBD passes exist but the scan's VIN doesn't match or wasn't read, or when passes are backed but `vin_match` isn't pass. **Red flags to confirm**: by severity (high > medium > low), then fail before warn; the grade's fail/warn checks with a problem title (never the passing label) and fixed "look at" / "likely fix" text (a code/MIL check folds into the `Codes:` line only when other flags exist and that line covers it); `model_issues` with `this_car: yes` rank high: "<area> (seller says yes)" / "(report says yes)" with the fixed lift text of its check, the rest on one "Known weak spots the data showed" line. **Checks only a lift can do**: `model_issues` whose `this_car` isn't `no_sign`/`yes`/`check_by_vin` as "<area> · check: <check label>: <fixed lift text>" (check = `inspect.check`, else `repair.check_ids`, else "general"), and `source: inspection` checks pending or assumed (not `cold_start`/`electrics_ac`), sorted by severity: high and dealbreaker checks first, then "general" weak spots, then medium, then low; a weak spot takes its check's severity, and when that check is itself listed the area joins its line ("<lift text> · weak spots: <areas>") so no lift text prints twice. Then one line each: "Not checked by OBD: …", "Not checked by OBD (set by hand): …", "Recall/TSB check by VIN: …", "Buyer checks, not for the lift: …". Joined lines hold at most 6 whole items (one over-long item cut to 40 characters) and "+N more"; never a character cut that drops items. Caps 8 / 5 / 8 on screen and 6 / 4 / 6 in print with "+N more"; every line ≤ 160 characters (110 in print). No price, grade or offer numbers. Prints only what matches a known shape and drops everything else: year (4 digits, 1980 to next year), make (1–3 words), model (1–6) and trim (1–2 words of ≤ 12 characters) and model-issue areas (1–6 words) in name shape: letters, digits, hyphens, slashes and periods (a word may end in one colon, "Evap:"), no run of 4+ digits except in TSB ids (`16-0043`), no run of 3 digits except model codes that mix letters and digits (6F35, 4T65E, F-150, 4R100), no price word (`2k`, `2.8k`), no domain or handle (`a.bc`, `@name`), no letter-digit mix over 10 characters, and no VIN once everything but letters and digits is taken out (7+ characters in a row of the car's VIN, a 6+ character visible part of a masked one, or a VIN-shaped run) (an area that fails reads "Known weak spot (see intake notes)"); engine reduced to displacement, cylinder layout, turbo / hybrid / flex fuel; transmission → automatic/manual/CVT/DCT and drivetrain → FWD/RWD/AWD/4WD; each OBD check value only in the exact shape fill-obd writes for that check (`CHECK_SHAPES`); custom check labels in name shape. Never printed: model-issue `problem`/`signs` prose, a check's `detail`, notes, listing claims, seller answers, `this_car_note`, repair items, the photo walkthrough (`inspection`: step reasons, photos, history) or `set_by`/`set_at`. The car's VIN (even with separators between its characters) and any 17-character VIN-like run are replaced on every line; VIN shown as the last 6 only. The page `<title>` is built from the filtered name.
- `compare <dir> <dir> [...] [--offer DIR=PRICE] [--json] [--out PATH]` (tools/compare.py; read-only) → side-by-side table: status, grade, price (asking / assumed / offered), shop and DIY repair range, true cost = price + shop repairs as a range, top 3 red flags (sheet_flags order). All from `compute_grade` per car (an offer re-grades a copy at that price). Ranking: true-cost midpoint, lowest first; no-price cars next; failed dealbreaker → "walk away", last, never the pick. Null or missing repair ranges count as unpriced. Provisional = anything uncertain: a high-severity check pending, a failed or warned check with no priced repair (none, or repairs with neither a shop nor a DIY range: the sheet's "not priced yet"), a model issue with `this_car: "yes"` and no priced repair linked to it (same non-empty `repair.item`, or the repair's `model_issue` naming the issue's area or id; shared check ids and text never link; a tag or item matching more than one issue links none of them: "<area>: ambiguous model_issue tag: matches 2 issues; use the issue id"), worded by `this_car_note`: "<area>: admitted by seller / per report / confirmed on the drive, not priced"; codes or the light with no priced repair: a code check is covered only when every stored, pending and permanent code it carries (its `codes`/`pending_codes` lists plus code tokens in value + detail) is a token in a priced repair's item or fixes (a `check_ids` link alone never prices a code); a code check carrying no code at all (MIL on) is covered by a `check_ids` link, or by codes on the other code checks; with no codes anywhere it needs the link ("codes with no repair priced: P0700", also shown in the flag rows), a repair with no shop price ("shop price unknown"), any repair with neither a shop nor a DIY range, linked to a check or not ("no price for <item>"), or an assumed price ("no asking price"). A provisional car wins only if its top true cost is below the lowest low end of all fully checked cars (none fully checked → never), else "Can't call it yet". Top two within $100 → "Too close to call". DIY-only repairs are added at DIY cost and shown as "+ DIY-only $a–b, shop ?", so every all-in figure adds up. Same year/make/model twice → names get mileage, else trim, else the folder. Ends with one verdict line. `--out` writes a phone page with the sheet's CSS tokens.

### tools/inspection.py: photo walkthrough (`./diag run inspection <cmd> <dir>`)
Claude reads each photo; the tool records typed results and never judges a photo.
- `plan <dir>` → writes `inspection` into scorecard.json (re-running keeps answers):
  `{ "created": "YYYY-MM-DD", "steps": [ { "id", "zone": "engine bay|outside|underneath|inside", "check": "<check id>", "title", "ask", "look_for",
     "source": "standard|model_issue", "issue": "<model_issues.area>|null", "status": "not_checked|pass|concern|fail", "reason": null,
     "covers": "full|partial", "photos": ["inspection/<id>.jpg"], "evidence": "photo|owner|null", "recorded_at": null,
     "history": [ { "result", "reason", "evidence", "photos": [..], "at", "supersede": null } ] } ],
     "orphaned": true, "orphan_why": "..." } ],             // only on steps kept from an earlier plan
     "base": { "<check id>": {status, value, detail, set_by, set_at} },  // the check as other writers left it
     "applied": { "<check id>": {status, value, detail} } }`             // what the walkthrough last wrote
  Order: by zone; in each zone the model weak spots first, then the standard steps (+ rear diff/transfer case for AWD/4WD).
  A model issue becomes a step only when it has a valid `"inspect": { "check", "zone", "ask", "look_for" }` (written by `/car-intake`; no keyword guessing, no defaults). `check` must be a photo check: `oil_condition, coolant_condition, leaks, tires, brakes, body_accident, rust, electrics_ac`. `"inspect": false` marks a non-visual issue. Anything else (no `inspect`, `true`, `null`, `{}`, unknown check, bad zone, empty ask/look_for) is printed by `plan` as "Not planned / invalid: <area> (<why>)". Step ids are unique (`_2`, `_3` on a collision).
  Weak-spot steps are always `covers: partial` (any `covers` in `inspect` is ignored); so are the standard `brake_rotor` and `dash_lights` steps. The rest are full.
  **Re-plan never drops an answered step.** A step with history that is no longer planned (`inspect: false`, area renamed) or now planned for another check stays as `orphaned: true` and still counts toward the check it was answered for; `plan` prints "Kept from earlier: …". A new step that would take its id gets a suffix. Each planned step takes over the old step with the same (issue, check), keeping that step's id and answers, so a suffixed step (`issue_x_2`) keeps its id on later plans, and switching a weak spot's check back re-plans the original step instead of adding a blank one (#66).
- `next <dir> [--json]` → the first unanswered step (ask, look for, record command).
- `record <dir> <step> --result pass|concern|fail|not-checked --reason "one line" [--photo X.jpg | --by-eye] [--supersede "why"]` → the reason is one line, 200 characters max (longer is refused). A pass needs a photo or `--by-eye` (buyer's word). The photo must be a JPEG (`photo` converts); it is copied to `<dir>/inspection/<step>[_N].jpg` with EXIF/GPS, XMP, comments and trailing data removed (orientation kept).
  Each answer is appended to the step's `history`; the step's result is the worst entry since the last `supersede`. A milder answer is refused unless `--supersede "why"` is given, and a photo-backed concern/fail can't be superseded without a new photo. Superseded concern/fail entries stay listed in the check detail.
  Each superseded concern/fail is labeled with the reason of the first supersede after it. `--supersede` on a `not-checked` answer (or an empty one) is ignored: it can't open a window for a later by-eye pass.
  **Walkthrough verdict** per check (orphans included): any fail → `fail`; any concern → `warn`; all steps pass, some step full, and the check isn't `brakes` or `electrics_ac` → `pass`; else `pending`.
  **Base:** at every `plan` and `record`, if the check's `set_by` isn't `walkthrough`, the check as it is now becomes `inspection.base[check]`. A check the walkthrough wrote that no longer matches `applied` was changed by an unstamped writer (a hand edit): also a new base. The walkthrough's own value and its "Walkthrough:" detail segment are dropped from a base. An assumed pass ("Not inspected; …") counts as pending.
  **Effective** = combine(base, walkthrough), order fail > warn > pass > pending: base pending → the walkthrough's; walkthrough pending → the base's (a hand pass on brakes stays); otherwise the worse. So the walkthrough only makes a check worse, or moves it from pending to pass, and a later hand `set` always counts. Detail = base detail + " · Walkthrough: …", rewritten each time. A weak-spot step sets its model issue's `this_car` (concern/fail → `yes`, pass → `no_sign`, never over a `yes`).
- `status <dir> [--json]` → every step and the not-checked list. `scorecard status`, `sheet` and `render` show the not-checked steps too; not checked never reads as a pass.

### tools/nhtsa.py (no vehicle dir; `./diag run nhtsa <cmd>`; stdlib urllib only; prints JSON)
- `decode <VIN>` → vPIC DecodeVinValues: year, make, model, trim, engine (displacement, cylinders), transmission, drive, plant.
- `recalls <make> <model> <year>` → api.nhtsa.gov/recalls/recallsByVehicle: campaign, component, summary, date.
- `complaints <make> <model> <year> [--top N]` → api.nhtsa.gov/complaints/complaintsByVehicle, counted by component, top N with 1–2 example summaries each (shortened). Use as evidence for model_issues.

### tools/drive_watch.py (`./diag run drive_watch <csv> [--every 300] [--watch k=v...]`)
Run under the Monitor tool. Starts at the current end of the file. Prints one line per event:
- `ALERT ...` immediately: coolant > 108 °C, module_V < 12.8 or > 15.0 while running, wideband λ > 1.10 sustained 10 s at > 30 mph, no new rows for 60 s (then exits after 180 s with `ENDED ...`).
- `SUMMARY ...` every `--every` seconds (default 300): time, drive time since the first sustained movement (speed > 0 for 20 s; to the latest movement, traffic stops included, stops and logging gaps over 3 min left out; whole minutes, floored) and moving time (speed > 0; a logging gap over 5 s never counts), e.g. "drive 16min (12min moving)" ("not moving yet" before it; a `MOVING` line marks that row once, not repeated when the watcher is re-armed), speed min/avg/max, rpm avg/max, total trim B1/B2 by idle vs moving, λ medians, coolant, volts, downstream O2 crossings B1/B2.
Forward-fills slow PIDs (speed, coolant, etc.) before analysis.

### tools/drive_notes.py (`./diag run drive_notes transcribe|analyze|run|pending|decide ...`)
- `transcribe <audio> --out <csv> [--start HH:MM:SS] [--model small.en]`: wall-clock start from `--start`, else audio metadata, else the file's creation time on disk (st_birthtime; st_ctime on Windows; st_mtime on Linux) (warns). Columns: wall, audio_s, end_s, text, label (idle/hard_accel/hard_brake/reverse/cruise/turn/start/mark), checks (trans_shifts/brakes/steering_suspension/leaks/electrics_ac), polarity (issue/ok/neutral), kind.
- `analyze <dir> --notes <csv> [--log] [--align auto|none] [--apply]`: newest `*test_drive*.csv` (not `_annotated`), offset search ±120 s on idle/accel/brake events, per-event data checks, writes `reports/<date>_drive-notes.md` + `<log>_annotated.csv` (`note` column).
- The tool suggests, Claude decides: meaning comes from context ("Brakes. They're grinding." vs "Hard brake. It stopped."). Each remark gets a per-check **suggestion** (issue/ok/neutral): a complaint counts for a check only in a clause that names its part, or that carries it over with a pronoun (it/they/that/those/these) from the clause right before; a clause naming nothing ("dead stop", "phone died") is neutral for every check. Complaint words are per part ("stopped/quit/died/went out" for AC, heater, lights, not brakes; "grinding/pulsing/soft/pulls" for brakes; "slipping/harsh/flare/late" for shifts; "heavy/loose/wander/clunk" for steering); narration words (stuck, heavy, late, pull, stopped) count only tied to a part. ok only for plain, unhedged praise.
- `--apply`: `drive.notes` (list: wall, text, label, checks, `suggested` {check: issue|ok|neutral}, flags, data, `decisions` {}), `drive.notes_file`, `drive.notes_report`. **Sets no check from words.** A flare in the data → `trans_shifts` warn (never over `fail`). A re-run keeps each recorded decision on the same remark (same wall + text, else the same unique text); a decided remark no longer in the notes is kept.
- `pending <dir> [--json]`: every remark in order and each undecided remark × check with its suggestion and a ready `decide` command. Writes nothing.
- `decide <dir> --at HH:MM:SS --check <id> --as warn|ok|neutral --quote "…" [--reason] [--supersede WHY]`: the remark must be in `drive.notes`, the check in the scorecard (any check, named or not), `--quote` a substring of the remark (case/space-insensitive). Records `decisions[check] = {as, quote, reason, by, at, changed[, replaced, supersede]}`. The check is settled from its base (before any decision; `drive.notes_checks[check] = {base, wrote}`) plus every decision on it: any warn on a pending/pass/na base → `warn`, value "driver noticed", detail = base detail + time + words of each; else any ok on a pending base → `pass`, "driver: OK"; neutral changes nothing. Stamped `set_by: drive_notes`. A re-decide replaces the earlier decision and undoes its effect (back to the base when nothing else holds it). Once another writer changes the check, that write is the new base; making an earlier warn milder then needs `--supersede` and leaves the check. ok is refused over a walkthrough concern/fail (use `scorecard set --supersede`). The report's reading section is rewritten after each decide.
- Undecided readings change nothing: the report shows them as "not yet read (suggested: …)". `fill-obd` keeps every `drive.notes*` key.
- Acceptance: synthetic memo on the Fusion log with `--start` 20 s early → shift +19/+20 s, 7/7 remarks, "clunk over that bump" suggested `steering_suspension` issue (warn once decided).

### tools/obd_tool.py changes
- `scan` adds TIME_SINCE_DTC_CLEARED to the python-obd list (prints `Time since trouble codes cleared <N> minute`), and a raw Mode 09 block printed after the VIN line:
  `Calibration ID: PCM: <ascii>[, <ascii>]` and `CVN: PCM: <8 hex>[, ...]` (or `n/a`).
- `raw` is an allow-list: read-only modes (`01`, `02`, `03`, `05`, `06`, `07`, `09`, `0A`) and informational AT/ST commands; everything else (write/actuator modes, Mode 22/UDS, `ATCAF0`, `STPX`) is refused with a message pointing to `clear`.
- new `clear --yes`: requires `--yes`; checks RPM = 0 and voltage < 13.0 V (key on, engine off) else refuses; sends `04` with ATH1, accepts `7F 04 78` pending then `44`; re-reads 03/07/0A/0101 and prints MIL and codes. Never called by a skill without the owner's explicit approval in that session.

### tools/obd_log.py change
Forward-fill secondary PIDs (read every 4th row) into the rows between reads, so every row has speed/coolant/volts. Note it in the docstring.
