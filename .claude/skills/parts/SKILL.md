---
name: parts
description: The right part for this car, once the data supports it. Gate first (parts gate: a diagnosis verdict plus a physical check, or for a converter no lean running, no misfires and repeat Mode 06 fails), then a live web lookup of the OEM part number, aftermarket equivalents, whether it's dealer-only, approximate prices and stock near the owner, every claim with an opened source. Saved to the vehicle's parts.json. Use for "what part do I need", "part number", "where can I buy", "is it in stock", "how much is the part", "dealer only?", "order the gasket/converter/thermostat", or when /check-engine, /lean-vacuum, /cooling, /charging or /evap-leak has named a part.
---

# parts: gate, look it up, cite it, save it

Run from the repo root. `V=<slug>`, `D=vehicles/$V`. Read `$D/profile.md` first (Identity, Engine facts, Open items).
`P="./diag $V parts"`: offline, never the web, never the port. The web lookup is yours (WebSearch, WebFetch).
Worked Fusion case (upper intake gasket offered, bank 2 converter blocked), search tips and the record format: `reference.md`.

## Rules for this whole skill
- **No part before the data supports it.** Run `$P gate` first. BLOCKED → say why in one line and give the test that would open it. Don't post part numbers or prices as a buying suggestion. A lookup "for later" is fine only when the owner asks, saved with `--research` and labeled research only.
- **Fitment by engine and VIN, not by model name.** Read the engine, fuel type (flex?), and bank layout from the profile. A code's bank decides which part. Check the engine even has that bank.
- **Open every page you cite.** A search snippet isn't a source. A page that won't open (403) goes in `not_cited`, never in the answer.
- **Prices are approximate**, always with the seller and the page. Never add them up into a "cost" without saying so.
- **The owner's location stays out of files.** Use their ZIP or town in the search only. Save the chain or site name ("O'Reilly", "RockAuto"), never a store address, city or ZIP. `$P check` refuses location fields.
- **Say plainly when it's dealer-only**, discontinued, or needs a core return, special tools or a helper.
- **Phone-readable:** `Part:` (number, brand, approximate price, where), `Fits because:` (one line), `Next:` (one action).

## 1. Gate
`$P gate --part "<part as the diagnosis named it>" [--confirmed "<physical check>"]... [--supported-by "<skill: verdict>" --evidence <file>]`
| Part kind | Opens when |
|---|---|
| Intake gasket, plenum, intake tube, vacuum hose, booster port, PCV (`intake_leak`; not sensors or solenoids) | `lean_check trims` on the newest test B log says `vacuum_leak` (confidence not low) **and** one `--confirmed` hit that passed the drift checks (or a crack, a snapped bolt) |
| Catalytic converter, pre-cat, exhaust manifold when the profile says the converter is built into it (`catalyst`; else a manifold is `other`); name the bank ("bank 2", or a side the profile maps) | Test B shows no lean running (pattern `normal`; `rich` blocks too), `/misfire` says misfires are ruled out on the newest scan (not just "no codes": a recent clear, a permanent misfire code or an incomplete misfire monitor all block) and per-cylinder Mode 06 misfire counts exist and are all 0 (a car with no per-cylinder counts, misfire verdict `no_data`, is blocked: get a shop misfire check), **and** that bank's catalyst test fails in 2+ separate monitor runs after that test B (a fail counts only when it can be shown to be new: its value differs from the result before it (the last scan before test B, then the previous scan), or the codes were cleared after test B and after the previous scan, shown only by a since-clear counter (warm-ups or distance) dropping between two scans that are both after test B, since a clear resets Mode 06. Since-clear minutes (PID 0x4E) are engine run time, not clock time, so they never prove a clear came after test B. A first fail with nothing earlier to compare is only the baseline (it may be left over from before the fix), so with no scan from before test B it takes three fail scans, each with a new value; the same value again is the old result, whatever the day or warm-up count; a key-on and a hot scan with one value are one run). An undated test B, or P0171/P0174/P0172/P0175 on the newest scan, blocks too |
| Anything else (`other`) | `--supported-by` the diagnosis skill's verdict, `--evidence` the file it came from (inside the vehicle dir), and one `--confirmed` physical check |
`--category` only makes a part stricter. Sensors, solenoids, EGR and runner valves are `other` even on the intake. Exit 0 = OPEN, 2 = BLOCKED. Show the owner the first line and the "not yet" lines.

## 2. Ask (one message, only what's missing)
- Odometer, and anything changed since the profile was written (engine swap, previous repairs with aftermarket parts).
- **Where to look for stock:** ZIP or town (used in the search only), and whether they'll pick up today or can wait for shipping.
- Budget preference: OEM, a known aftermarket brand, or cheapest that fits?
- VIN from the profile is enough for fitment; never ask for the full VIN in chat if the profile has it.

## 3. Look it up (web, at run time)
1. **OEM number:** search `<year> <make> <model> <engine> <part> OEM part number`, then open a dealer parts catalog page (e.g. a brand's online dealer store) that lists fitment by engine. Note the position (upper/lower, front/rear, driver/passenger), quantity and superseded numbers. Two catalogs agreeing beats one.
2. **Aftermarket:** search the OEM number as an interchange (`"<OEM number>" interchange`) plus known brands (Fel-Pro, Dorman, MagnaFlow, Walker, Motorcraft, Gates, Standard). Open the product page: it must list this engine and position, or the OEM number.
3. **Dealer-only?** No aftermarket page lists it → likely dealer-only. Say so, with the dealer price.
4. **Local stock** (when the owner gave a location): search the chains' product pages for the part number with the location. Store pages often need a selected store; if the page won't show stock, say "call to check" and give the part number to read out. Online sellers: note shipping time.
5. **Converters:** check emissions (federal vs CARB) against the profile's location note, and the core charge.
6. Fill a lookup: `$P template --part "<part>"` → save it as a scratch file (absolute path: `./diag` runs inside the vehicle dir), fill it, then `$P check <abs path>`.

## 4. Save and tell
- `$P add <lookup.json> <same gate args>` → saves to `$D/parts.json` as `offered` (the vehicle dir must have a `profile.md`). Blocked but the owner wants it for later: `--research` (`research_only`).
- `$P show` prints it with the labels. Relay: OEM number, one or two aftermarket options with approximate prices and where, dealer-only yes/no, stock, fitment caveat, the cheapest check that would prove the part wrong.
- Profile **Open items**: the part number and the source. `devlog/YYYY-MM-DD.md`: what the gate said, which pages didn't open, any fitment trap you caught.
