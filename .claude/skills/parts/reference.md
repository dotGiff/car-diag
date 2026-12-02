# parts: reference

## Worked case: 2012 Ford Fusion SE, 3.0L V6 Duratec flex fuel (lookup done 2026-12-02)
Data: `examples/2012-ford-fusion/` (profile, test B log, two scans). Saved result: `examples/2012-ford-fusion/parts.json`. Lookup files: `tests/fixtures/parts/`.
**Check the engine first.** This car is the **3.0L V6**, not the 2.5L I4 that most 2012 Fusions have. So bank 2 exists: the **front bank** (cylinders 4–6, radiator side). Its converter is **built into the exhaust manifold** (profile, Engine facts). The flex-fuel version matters too: one Ford catalog lists the upper gasket under "3.0 FLEX" only.

### 1. Upper intake manifold gasket: OPEN, offered
Gate: `./diag examples/2012-ford-fusion parts gate --part "upper intake manifold gasket" --confirmed "booster port: repeat spray hit, still hit with the joint taped (2026-11-28 leak_hunt)" --confirmed "corner captive bolt snapped (owner saw it)"`
```
OPEN: upper intake manifold gasket (intake_leak)
  + lean_check trims 2026-11-28_warm_idle_2500.csv: vacuum_leak (both_banks), confidence high
  + confirmed: booster port: repeat spray hit, still hit with the joint taped (2026-11-28 leak_hunt)
  + confirmed: corner captive bolt snapped (owner saw it)
```
Without a `--confirmed` check it's BLOCKED: the trim pattern alone says "a leak somewhere", not "this gasket".
| | Part | Approx. price (2026-12-02) | Source (opened) |
|---|---|---|---|
| OEM | **Ford 9L8Z-9H486-B**, intake manifold gasket, upper. Fits 2010–2012 Fusion SE/SEL **3.0 FLEX** (also Escape/Mariner/Milan 3.0) | ~$20.56 (MSRP $29.17), dealer site | [fordpartsdeal.com](https://www.fordpartsdeal.com/oem/ford~gasket~9l8z-9h486-b) |
| Aftermarket | **Fel-Pro MS 97194**, upper plenum gasket set, 2010–2012 Fusion 3.0L V6 | ~$15.36, in stock | [steeda.com](https://www.steeda.com/fel-pro-ms97194-fusion-escape-3l-plenum-gasket-kit) |
- **Dealer-only:** no. Fel-Pro is a parts-store brand.
- **Fitment traps:** the 2006–2009 Fusion 3.0L upper is a different number (3F1Z-9H486-AA, same page). The lower gasket (9L8Z-9439-A) isn't needed unless the lower intake comes off. Fel-Pro MS 97193 is the upper-and-lower set: not needed.
- Matches `examples/2012-ford-fusion/docs/upper-intake-job.md`, which picked MS 97194 before this tool existed.
- Pages that wouldn't open (403), so not cited: group1autoparts.com, napaonline.com, finditparts.com.

### 2. Bank 2 manifold catalytic converter: BLOCKED, research only
Gate: `./diag examples/2012-ford-fusion parts gate --part "bank 2 manifold catalytic converter"`
```
BLOCKED: bank 2 manifold catalytic converter (catalyst)
  - not yet: lean running not ruled out (test B: vacuum_leak, lean true): fix that first, a lean engine kills converters
  - not yet: MID 0x22 (bank 2 catalyst) fails in 1 separate run(s) since the test B log (2026-11-28T11:46); need 2 after the root causes are fixed (...)
  + scan_2026-12-01_1714: misfire verdict none (no misfire codes and per-cylinder counts under the floor), confidence high
  + MID 0x22 (bank 2 catalyst) FAIL: scan_2026-12-01_1714 0.547 (max 0.449)
```
The 11-28 11:27 key-on scan also failed MID 0x22, but it came before test B (11:46), so it doesn't count.
This is the profile's own rule ("don't buy one until the leak is fixed and Mode 06 still fails over several drive cycles"), now enforced. It opens after the intake repair once a new test B reads `normal` and two later scans still fail MID 0x22.
The owner asked for the numbers ahead of time, so the lookup is saved with `--research`:
| | Part | Approx. price (2026-12-02) | Source (opened) |
|---|---|---|---|
| OEM | **Ford AE5Z-5G232-B**, exhaust manifold and catalyst assembly, 2010–2012 Fusion 3.0L. Catalog says "Driver Side" | ~$773.09 + $250 core (MSRP $990) | [fordpartsgiant.com part page](https://www.fordpartsgiant.com/parts/ford-exhaust-manifold-and-catalyst-assy_ae5z-5g232-b.html) |
| OEM (other number) | **Ford 9E5Z-5G232-A**, same description and side | ~$841.79 | [fordpartsgiant.com 2012 Fusion converters](https://www.fordpartsgiant.com/oem-2012-ford-fusion-catalytic_converter.html) |
| Aftermarket | **Dorman 673-991**, converter with integrated exhaust manifold, 2012 Fusion 3.0L, position **Front**. Interchanges AE5Z5G232B and 9E5Z5G232A. CARB EO D-798-9 | ~$906.98, online only | [koskowskiautoparts.com](https://www.koskowskiautoparts.com/products/dorman-673-991-catalytic-converter-with-integrated-exhaust-manifold) |
- **Dealer-only:** no (Dorman direct-fit).
- **Fitment:** P0430 = bank 2 = the front manifold converter, so the part is a **manifold with catalyst (5G232)**, not the passenger-side underbody converter on the same catalog page (AE5Z-5E212-A, ~$477). Ford says "Driver Side" and Dorman says "Front" for the same interchange; confirm with the VIN at the dealer counter. Two Ford numbers (AE5Z vs 9E5Z) cover the same spot: the dealer's VIN lookup picks the current one.
- Emissions: the profile says the owner's state doesn't require CARB parts, so a federal (EPA) converter is fine; the Dorman happens to be CARB-legal too.
- Not cited (403): buyautoparts.com MagnaFlow listing. Search snippets named MagnaFlow 51889 for this car, but its OE interchange (AE5Z-5E212-A) is the underbody converter: the wrong one for bank 2. A good example of why the page and the interchange get checked.

### Local stock
Not shown in the example: the owner's location is never put in a repo file. At run time, search the chains' product pages for the number with the owner's ZIP or town, and save only the chain name and what the page said (`in_stock` true / false / null).

## Search tips
- Dealer parts sites (`<brand>partsgiant`, `<brand>partsdeal`, official brand stores) list fitment by engine and position, with superseded numbers. Good for the OEM number. Their price is a dealer's online price, often under MSRP.
- RockAuto, NAPA, buyautoparts and some retailers refuse automated fetches (403). Don't cite them from a snippet; try a brand's own page or another seller.
- Search the OEM number in quotes to find interchanges. Check that the interchange is the same position: same base number (Ford: the middle part, e.g. 5G232 = manifold with catalyst, 5E212 = converter).
- Gaskets: upper vs lower, and "set" vs single. Converters: position, federal vs CARB, core charge, gaskets and studs included or not.

## Record format (`<vehicle>/parts.json`)
`{"schema": 1, "lookups": [record...]}`. One record per part per day; re-adding the same part on the same day replaces it.
| Field | What |
|---|---|
| `part`, `category`, `date`, `status` | part as diagnosed; `intake_leak` / `catalyst` / `other`; YYYY-MM-DD; `offered` or `research_only` |
| `vehicle` | `description` (profile Identity line), `vin_last6` (from scans; never the full VIN) |
| `gate` | `open`, `category`, `reasons[]` (why blocked), `evidence[]` |
| `oem[]` | `number`, `description`, `fits`, `price_usd`, `price_label`, `note`, `source_url`, `checked` |
| `aftermarket[]` | same plus `brand` |
| `dealer_only`, `dealer_only_note` | true / false / null (unknown) |
| `availability[]` | `seller` (chain or site only), `in_stock` true/false/null, `price_usd`, `price_label`, `note`, `source_url`, `checked` |
| `fitment_notes[]`, `not_cited[]` | traps caught; pages that wouldn't open |
`check` and `add` refuse: an entry without an http(s) `source_url` or a `checked` date, an OEM/aftermarket entry without a number, a `price_label` other than `approximate` (`add` sets it on every price), any location key (`zip`, `city`, `address`, `location`, `lat`/`lon`...) anywhere, a `seller` that is more than a chain or site name (a known chain must stand alone; an unknown name is a bare name of up to 4 words with no digits; a parenthesis may only say how it sells: "online", "Ford dealer", a site domain); in any other string (notes, `fitment_notes`) a ZIP code in location context (after a state or "City,", or near zip/near/store/address; never right after a brand or part token like MS, Fel-Pro, Loctite, part, SKU, casting, or before a unit), a street address or name, a highway/route (I-55, US-41), "City, ST", "City, <state name>", "<Place> store", "near <Place>", a store number, a phone number or a distance from the owner, a full VIN in any field (notes included).

## For other skills
`./diag $V parts gate --part "<part>" [--category intake_leak|catalyst|other] ... --json` → `open`, `category`, `reasons`, `evidence`. Exit 0 open, 2 blocked. Call it before naming a part number. The kind comes from the part text; `tests/test_parts.py` `CATEGORY_TABLE` is the contract (about 60 names). In order: things that only sound gated (catalyst monitor sensor = downstream O2, heat shield, cat-back, torque converter, evap parts) → `other`; sensors, solenoids, actuators, EGR, runner/tuning/idle-air valves → `other`; converter, pre-cat → `catalyst`, and an exhaust manifold (not its gasket or studs) too when the profile says the converter is built into it (the same location rule `cat_check` reports; else `other`); intake gaskets, plenum, intake tube/boot, throttle body coupler, vacuum hose/check valve/reservoir, brake booster, PCV, breather/vent hose, oil separator, injector O-rings → `intake_leak`. A new part name: add it to the table first. `--category` can make a part stricter, never looser: a stated `intake_leak`/`catalyst` on `other` text must pass both that kind's checks and other's (verdict + evidence + confirmed). A converter needs its bank: "bank 2" in the text, or a side word (front, rear, firewall...) that the profile's "Bank N = ..." line names; a part naming both banks ("bank 1 and bank 2", "both", "front and rear") needs the repeat fails on each bank. Catalyst fails count once per monitor run, and a fail counts only when it can be shown to be new: its value differs from the result before it (the last scan before test B, then the previous scan), or the codes were cleared after test B and after the previous scan, shown only by a since-clear counter (warm-ups or distance) dropping between two scans that are both after test B, since a clear resets Mode 06. Since-clear minutes (PID 0x4E) are engine run time, not clock time, so they never prove a clear came after test B. A first fail with nothing earlier to compare is only the baseline (it may be left over from before the fix), so with no scan from before test B it takes three fail scans, each with a new value; the same value again is the old result, whatever the day or warm-up count: a key-on and a hot scan with one value are one result, and stale fails after test B count zero. The test B log must be dated (`YYYY-MM-DD_HHMM_…`, or a date plus a wall-clock first row; never the file time), and a lean/rich code on the newest scan blocks. The catalyst gate is `tools/converter_gate.py`, shared with `cat_check` (`/catalyst`), so the two never disagree; misfires are `misfire.analyse()`'s call (`misfires_ruled_out`), so the gate and `/misfire` never disagree; a fairly recent clear (clear_check `warn`) shows as a `cautions` line, not a block. `add` always gates the lookup's own `part`. `add` refuses a dir without `profile.md`; `check` and `add` take one lookup file (a third argument is refused); `--evidence` must resolve inside the vehicle dir.
