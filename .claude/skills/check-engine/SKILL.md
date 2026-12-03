---
name: check-engine
description: Entry-point triage when the check engine light is on or a car runs badly. Covers intake (what changed, odometer, steady or flashing light, symptoms), connecting, a key-on scan, and sorting the codes into families by safety and root cause. Then it narrows with the easiest test that separates the suspects (warm idle → 2,500, cruise, cold start, leak_hunt, Mode 06, read-only raw PIDs) until the data names a likely cause, a specialized skill, or a shop. Use for "check engine light", "CEL", "MIL on", "engine light came on", "diagnose my car", "what's wrong with my car", "plugged in" when no purchase is involved, rough idle, stalling or hesitation with no codes, or any P-code that no more specific skill covers. Evap codes go to /evap-leak; lean codes (P0171/P0174) or high idle trims go to /lean-vacuum; misfire codes (P0300–P0316) go to /misfire; catalyst codes (P0420/P0430) go to /catalyst; charging codes, battery light or slow crank go to /charging; cooling codes or overheating go to /cooling; cold-only problems go to /cold-start; after a repair or clear, /fix-check; a named part, /parts; a car being bought goes to /test-drive.
---

# check-engine: start broad, then one test at a time

Run from the repo root. `V=<slug>`, `D=vehicles/$V`. The code tables, test recipes (exact commands and cue timing), symptom paths and escalation list are in `reference.md` beside this file.
Worked example: `examples/2012-ford-fusion/reports/2026-11-28_report.md`. Trims pointed to a leak, `leak_hunt` found two intake leaks, and the catalyst and evap work waited.

## Rules for this whole skill
- **Read-only.** Modes 01/02/03/05/06/07/09/0A and informational AT/ST commands only. No clears, actuator tests or programming unless the owner asks for one this session, and no writes. Mode 22/UDS only through the make-profile `module` tools: read-only, declared in the profile (CLAUDE.md ground rule 1). `raw` already refuses anything else (allow-list).
- **One process owns the serial port.** While `obd_log` or `leak_hunt` runs, no probe, scan or raw: answer from the CSV tail. Run loggers in the background through `./diag` (it keeps the computer awake), with the lid open.
- **Safety.** Nobody touches the laptop while driving: start the logs while parked, and a passenger or nobody handles the laptop. Run the engine outdoors or with ventilation. Carb cleaner goes in short bursts, away from exhaust manifolds and belts.
- **Handshake every physical step** ("say ready") and confirm it from the data (RPM, volts). For timed steps, speak each cue (PRESS / LET GO / SPRAY) with a background `./diag $V cue`, e.g. `./diag $V cue "Raise to 2,500" --when <csv> --until 't_s>=120'` or `cue "Hold 2,500" --for 60 --then "Let go"`, and repeat it in chat (voice may be off: `./diag voice`) (reference §Tests), as in `.claude/handoffs/2026-12-01_connect-to-car.md`.
- **No parts until the data points to one part.** Then check fitment and local stock, and say plainly when a part is likely dealer-only.
- **Messages are phone-readable:** `Found:` (2 lines or less, real units, plain words), `Next:` (one action), `After that:` (one line). Give trims as "% extra fuel the computer adds", temperatures in °C and °F, speeds in mph.
- **Log as you go:** add a `devlog/YYYY-MM-DD.md` entry for each test you chose, and say whether the data proved the choice right. Log wrong turns too.

## 1. Intake (one message, up to 5 questions)
- **Which car?** `./diag list`. For an existing slug, read `$D/profile.md` (Current status, Open items, Baselines). For a new car, follow "Adding a new vehicle" in CLAUDE.md first.
- **What changed since last session?** Parts, repairs, codes cleared (by whom, how many miles ago), recent fueling. Get the current odometer from the owner; never guess it.
- **Is the light steady or flashing?** Flashing means an active misfire that is damaging the catalytic converter. **Don't drive it, except gently to a safe spot.** Go straight to the misfire family.
- **Symptoms:** rough idle, stalling, hesitation, hard start, a smell (raw fuel, sweet coolant, rotten egg, burning oil), noise, temperature gauge high, battery light, poor mpg. When did it start? Was it right after fueling or a repair?
- **Stop now if:** the temperature gauge is high or there's steam, the oil-pressure light is on, the battery light is on and the lights are dimming, or there's a strong raw-fuel smell. Engine off, and deal with that first (reference §Safety stops).

## 2. Connect and snapshot (key on, engine off)
1. `./diag $V obd_tool probe`. A healthy battery reads 12.4–12.7 V at rest. Below 12.2 V, charge it before trusting anything, because low voltage sets random codes.
2. `./diag $V obd_tool scan` writes `$D/scans/scan_*.md`. `--modules` (ABS, airbag, cluster... codes when the car has a make profile; `module info` says) is an opt-in extra: add it only on the owner's own car once it has run on the Fusion, because a failed adapter restore after the module read can lose readiness and the since-clear counters from this key-on scan. A module marked "couldn't read" has unknown codes, not none. **The VIN must match the profile.** If it doesn't, stop and ask.
3. **Freeze frame:** the scan's own section usually says `None`. Read it raw (reference §Freeze frame) for RPM, speed, load, coolant temperature, trims and loop status when the code set. That tells you *when* the fault happens (cold idle, hot cruise), and so which test to run.
4. **Diff** against the last scan or report (`./diag $V latest "scans/scan_*.md" -n 2`): which codes are new, which are gone, which changed type (pending → confirmed, or only permanent left). Note readiness and distance/warm-ups since the last clear: small numbers with incomplete monitors mean a recent clear. Note MIL on or off, and every Mode 06 row that fails or sits near its limit.
   `./diag $V clear_check --for owner` gives the cleared-codes verdict in owner words ("monitors not ready yet, the light may come back"). Show its first line, and lead with it when it says recently cleared.
5. Tell the owner in 5 lines or fewer: the codes in plain words, the light's state, anything urgent, and the first test.

## 3. Triage: which family to work first
Work from the top and take the **first row that applies**. Fix root causes before symptoms. The code-by-code detail is in reference §Families.
| # | Family (typical codes) | First move |
|---|---|---|
| 1 | **Safety and damage:** flashing MIL or P030x; overheating (P0217, coolant > 110 °C / 230 °F); charging (P0562/P0563, P0620–P0625, battery light) | Misfire path (row 5) at idle only; cooling: no driving, test A when cold, then `/cooling`; charging: **`/charging`** |
| 2 | **Network** (U0xxx): lost communication with a module | Check battery and charging voltage first, then the OEM software (§5) |
| 3 | **Sensor circuit** ("circuit low/high/open", heater circuit P0135/P0141, crank/cam sensor P0335/P0340) | It's electrical, not mechanical. Raw-read that sensor's PID for an impossible value, then check the connector and wiring. A bad sensor spoils every test after it |
| 4 | **Fuel trim, lean/rich** (P0171/P0174, P0172/P0175, P2195–P2198, P0101) | Test B; lean codes or high idle trims → `/lean-vacuum` |
| 5 | **Misfire** (P0300–P0312, P0316) | Hand off to **`/misfire`** (Mode 06 per-cylinder counts, guided swap). Spread across cylinders: go to row 4 |
| 6 | **VVT/timing, EGR** (P0010–P0025, P0016–P0019, P0400–P0409) | Oil level and condition, then the Mode 06 VVT/EGR rows. Cam/crank correlation on a high-mileage chain engine goes to a shop |
| 7 | **Cooling** (P0128, P0125, P0116) | Test A (warm-up curve), then `/cooling` |
| 8 | **O2 sensor performance** (P0130–P0167, excluding circuit codes) | Test C, but only after rows 4–5 are clean |
| 9 | **Catalyst** (P0420/P0430) | Last. Hand off to **`/catalyst`**: Mode 06 0x21/0x22 trend, test C crossings, and its gate (no converter until misfires and lean running are fixed) |
| 10 | **Evap** (P0440–P0457) | Hand off to `/evap-leak`. It's independent of the rest and can run alongside |
| 11 | **Transmission** (P07xx) | Check the engine side first (voltage, P0500 speed sensor, throttle position), then OEM software for transmission data, then a shop |
| 12 | **No codes, symptom only** | Check pending codes (Mode 07) and near-limit Mode 06 rows, then reference §Symptoms |

## 4. Narrow it down, easiest test first, and branch on the result
Tests (exact commands in reference §Tests): **B** = warm idle → 2,500 → idle, **C** = cruise with `drive_watch`, **A** = cold start (run it with **`/cold-start`**), **LH** = `leak_hunt` with carb cleaner, **M6** = re-scan after a drive, **RAW** = extra read-only PIDs.
**Before a hands-on test, send what to bring** (one message, before the first step): `./diag run brief idle-2500` (B), `./diag run brief cruise` (C), `./diag run brief leak-hunt` (LH), `./diag run brief misfire-swap` (swap test). A: `/cold-start` shows its own.
- **B: trims above +15% at warm idle, near normal (±10%) at 2,500** → vacuum leak → **LH** (run it with **`/lean-vacuum`**; `./diag run lean_check trims <log>` classifies test B). Both banks equal → a shared cause (plenum gasket, PCV, brake booster, MAP seal). One bank leaner → that bank (runner, injector, exhaust leak ahead of the upstream sensor).
- **B/C: lean at idle and at 2,500, or worse under load** → fuel delivery or MAF under-reading. Run the MAF sanity check (reference §MAF). Fuel pressure needs a gauge on most cars (loaner tool or shop).
- **Short-term trim pinned near +50%** → it can't move any further, so judge by λ instead. λ above 1.05 means the engine really is lean.
- **Rich (total below −10%, λ below 0.97)** → purge stuck open (purge 0% with tank vacuum → `/evap-leak`), a leaking injector, the coolant sensor reading cold, or the MAF over-reading.
- **LH hit with MAF steady and no fan cycle** → spray again to confirm, then rule out spray drift (tape the joint, press/wiggle) before naming the part. **No hit at any reachable joint** → shop smoke test (intake and evap in one visit).
- **M6 misfire: one cylinder** → **`/misfire`** (`misfire check`, `swap`, `verdict`): swap its coil (and plug) to another cylinder, drive, re-scan. If the misfire moves, it's that part. If it stays, suspect the injector, then compression (gauge or shop). **Spread across cylinders** → lean path. **Only when cold** → test A.
- **C: catalyst** (**`/catalyst`**, `cat_check`). Downstream O2 crossing 0.45 V about as often as upstream, with Mode 06 over the limit, λ ≈ 1.00 and 0 misfires → the converter is failing on its own. Confirm over several drives after the root causes are fixed.
- **A: coolant** should reach about 85–95 °C (185–203 °F) and hold there. If it stalls in the 70s °C or drops at cruise, the thermostat is stuck open. If it's still rising past 105 °C (221 °F), stop.
- **Cooling codes (P0128, P0125, P0116, P0117/P0118, P0217, P0480) or symptoms** (gauge high, overheating, gauge drops on the highway, no cabin heat, fan never or always on) → **`/cooling`** (sensor, thermostat, fan and load from one warm-up + drive + parked-idle log).
- **Charging:** 13.5–14.5 V running is good. Below 13.0 V at idle with loads on (12.6 V or less: battery draining) → alternator, belt or cables. Above 15 V → regulator. Below 12.4 V after sitting overnight → battery or a parasitic drain. Charging codes, battery light, slow crank or a battery that keeps dying → **`/charging`**.
After every test, post `Found / Next / After that`, then run the next test this result points to. Never run two tests "just to see".

## 5. Stop and escalate
- **A likely cause is named** when two independent pieces of evidence agree (a trim pattern plus a confirmed spray hit; a misfire that follows the swap) or a physical check shows it. State your confidence (high, medium, low).
- **Needs a shop or a scope:** compression or leak-down tests, fuel pressure with no gauge, smoke tests, crank/cam waveforms, intermittent wiring faults, internal transmission faults, airbags (never probe SRS wiring).
- **Needs OEM software** (FORScan for Ford, others in reference §Escalation): B, C and U codes in modules `scan --modules` couldn't read or doesn't list, Mode 22 data the car's make profile doesn't declare (`./diag <v> module info`; VCT actual vs desired, transmission temperature, live per-cylinder misfire), relearns after a part swap. Ask the owner to export the report and read it. Actuator tests run only at the owner's explicit request.

## 6. Before any part
Get the exact part for this VIN and engine, check fitment and stock near the owner, and say plainly if it's likely dealer-only or discontinued. State the price, the difficulty, and whether it needs special tools or a helper. Give the cheapest check that would prove the part wrong first.
Use **`/parts`** for this: `./diag $V parts gate` refuses a part the data doesn't support yet.

## 7. After a repair
Re-run **the same test** that found the fault and compare it with that baseline. Clear codes only with the owner's explicit OK this session: save a scan, then `./diag $V obd_tool clear --yes` (key on, engine off). Then verify that the relevant monitor completes on later drives (`scan`: readiness and Mode 06) and that no code returns, even as pending. Permanent codes erase themselves once their monitor passes. **`/fix-check`** runs this loop: record the repair, drive recipe per monitor, per-code verdict on each later scan.

## 8. Write-up
`$D/reports/YYYY-MM-DD_report.md` (what changed, codes, key findings, likely causes with confidence, one next action, after that, shop-only items). Add a row to `$D/repair-log.csv` with the odometer from the owner. Update the profile's **Current status**, **Open items** and **Baselines**. Finish the devlog entries and add any lessons to `devlog/product-insights.md`.

## 9. Specialized skills this one routes to (and the template for them)
| Skill | Status | Takes over at |
|---|---|---|
| `/evap-leak` | **exists** | row 10, P0440–P0457 |
| `/cold-start` | **exists** | test A: rows 1 and 7 (P0128/P0125, cold misfire P0316), cold-only symptoms (hard start, rough or stalling when cold, startup rattle or smoke) |
| `/test-drive`, `/car-intake`, `/car-grade` | **exist** | the car is being bought, not owned |
| `/lean-vacuum` (lean running, vacuum leak, spray test) | **exists** | row 4: P0171/P0174, lean P2195/P2197, high or positive idle trims, lean misfire spread across cylinders |
| `/misfire` | **exists** | row 1 (flashing MIL) and row 5: P0300–P0316, rough idle with misfire counts |
| `/catalyst` (catalyst and O2 performance) | **exists** | rows 8–9: P0420/P0430, Mode 06 0x21/0x22 near or over the limit |
| `/cooling` (thermostat, fan, overheating, coolant sensor) | **exists** | rows 1 and 7: P0128/P0125/P0116/P0117/P0118/P0217, gauge high or dropping, no cabin heat |
| `/charging` | **exists** | rows 1–2: P0560–P0563, P0620–P0626, P2503/P2504, battery light, slow crank, dead battery, volts under 13.2 or over 15 running |
| `/fix-check` | **exists** | §7, after any repair or code clear: did the fix hold? |
| `/sensor-circuit` (wiring and connectors) | planned | row 3 |
| `/parts` (part numbers, fitment, stock) | **exists** | §6, once a skill's data names a part |
Until a planned skill exists, stay in this one and use reference.md.
**Template for a new diag skill** (follow `evap-leak`): frontmatter that names its codes and phrases; Rules; 1. what the codes mean; 2. ask first; 3. data from the existing tools; 4. pinpoint, cheapest first; 5. safety; 6. confirm the fix through the monitor; 7. write-up. Put the worked case in a `reference.md` beside it, and add the skill to this table.
Each hands-on test gets a bring-this brief: define it in `tools/briefs.json` and send it with `./diag run brief` plus its id before the first hands-on step (`./diag run brief check` enforces it).
