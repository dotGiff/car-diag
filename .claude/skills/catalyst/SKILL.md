---
name: catalyst
description: Catalytic converter diagnosis over OBD-II for P0420/P0430 (catalyst efficiency below threshold, bank 1 / bank 2). Per bank, it reads the Mode 06 catalyst test and its trend across sessions with the headroom to its limit, and counts downstream vs upstream O2 switching at steady cruise. Then it gates: no converter while misfires (/misfire) or lean running (/lean-vacuum) remain, and it names which to fix first. Once the gate is clear, it says where that engine's converter sits (e.g. built into the exhaust manifold) and whether the part is typically dealer-only. Use for P0420, P0421, P0430, P0431, "catalytic converter", "cat code", "do I need a new cat", "rotten egg smell" with a cat code, "failed emissions on the catalyst", Mode 06 0x21/0x22 near or over the limit, or when /check-engine rows 8–9 send a catalyst or O2 performance code here.
---

# catalyst: is the converter really failing, and is it safe to replace yet?

Run from the repo root. `V=<slug>`, `D=vehicles/$V`. Read `$D/profile.md` first (bank layout, converter location, Baselines, Open items).
Thresholds, the switching method and the worked Fusion case are in `reference.md` beside this file. The tool is `tools/cat_check.py`: it reads saved scans and logs only, never the port, so it's safe while a logger runs.

## Rules for this whole skill
- **Read-only.** Modes 01/02/03/05/06/07/09/0A only. No clears or actuator tests unless the owner asks this session, and no writes. Mode 22/UDS only through the make-profile `module` tools: read-only, declared in the profile (CLAUDE.md ground rule 1).
- **The converter is the last suspect, not the first.** Misfires dump raw fuel into it, and a leak or bad fuel mixture makes a good one fail its test. **No converter recommendation until `cat_check` says the gate is clear.** No exceptions for "it's obviously the cat".
- **No parts until the data supports it.** A failing bank plus a clear gate plus a fail on 2+ scans after the fixes. Then the part lookup goes through `/parts`, with fitment, stock near the owner and dealer-only said plainly.
- **One process owns the serial port.** While `obd_log` runs: no probe, scan or raw.
- **Safety:** nobody touches the laptop while driving: start the logger parked. Converters run at 400–800 °C (750–1,500 °F): no hands near them for an hour after driving. A red-glowing converter or a rotten-egg smell with a flashing light → stop driving, it's a misfire (`/misfire`).
- Messages: phone-readable `Found:` (≤ 2 lines) / `Next:` (one action) / `After that:` (one line). Mode 06 as "X vs limit Y (Z% of the limit)".

## 1. What the codes mean
| Code | Meaning | Note |
|---|---|---|
| P0420 / P0421 | Catalyst efficiency below threshold, bank 1 (warm-up cat: P0421) | the bank with cylinder 1 |
| P0430 / P0431 | Same, bank 2 | |
| P0300–P0316 | Misfire | fix first (`/misfire`): a misfire can melt a converter |
| P0171/P0174, high idle trims | Lean | fix first (`/lean-vacuum`) |
| P0136–P0167 (O2 sensor 2 circuit/slow) | Downstream sensor | the sensor that judges the converter: fix first (`/check-engine` row 3) |
Bank 1 is the side with cylinder 1. The profile's "Bank N = ..." line says which is front or rear.

## 2. Ask first (one message, up to 4 questions)
- What changed since last session: exhaust work, O2 sensors, intake or misfire repairs, codes cleared (how many miles ago)?
- Odometer (never guess it). Light steady or flashing? Flashing → `/misfire` now.
- Any rattle under the car (a broken converter core), rotten-egg smell, loss of power at speed (a clogged one), exhaust leak ticking near the manifold?
- Emissions test coming up? Which state (CARB or not, for the part later)?

## 3. Data
1. `./diag $V obd_tool probe`, then key on: `./diag $V obd_tool scan`. VIN must match the profile. The catalyst and O2 sensor monitors should read complete (a clear resets them; `/fix-check` has the drive).
2. No cruise log with downstream O2 yet? Run test C. Send what to bring first: `./diag run brief cruise`.
   Then, parked: `./diag $V obd_log cruise_drive 1500` in the background, plus the Monitor tool on `./diag run drive_watch <csv>` (alerts only). 10+ min with 5+ min steady at 45–65 mph. Stop the logger after parking.
3. `./diag run cat_check $D` (newest scan, newest cruise log; `--json` for the numbers). Relay:
   - **Mode 06 per bank:** one line per bank: latest value vs its limit, % of the limit, the newest scan's value with PASS/FAIL, and the trend (`worse` / `steady` ...) with the first and latest dates (from `trend --json`). A bank with no trend row gets a plain Mode 06 line.
   - **Catalyst temp line (if shown):** cat_b1_C / cat_b2_C are a PCM model, never evidence for or against a bank. If cat_check says they're identical and unchecked, run `./diag $V cat_temp_capture` at warm idle (steps in `tests/fixtures/cat_temp/README.md`); on a "car" verdict add `[cat_temp:shared checked YYYY-MM-DD]` to the profile line.
   - **O2 switching per bank:** upstream and downstream crossings at steady cruise and the ratio. `ok` (under 0.40) = storing oxygen; `weak` (0.40–0.75); `not_storing` (0.75+) = the downstream sensor copies the upstream one. `stuck_low` = sensor or an exhaust leak ahead of it, not the converter. Which bank switches more.
   - **Verdict per bank:** `failing` / `weak` / `ok` / `unknown`.

## 4. The gate: fix root causes first
`cat_check` runs both checks itself through `tools/converter_gate.py`, the same gate `/parts` uses, so the two never disagree. When it says `NOT clear`, hand over to the real skill and stop here:
- **Misfires** (`./diag run misfire check $D --json`, `misfires_ruled_out`): not ruled out → **`/misfire`**. No per-cylinder counts at all (verdict `no_data`) or any count above 0 blocks too: a converter needs the counts to exist and read 0. A clear_check warning (codes cleared fairly recently) leaves it clear with a caution: rescan after a few more drives.
- **Lean running** (`./diag run lean_check trims $D --json`): clear only on pattern `normal`, `lean` false, confidence not low. `vacuum_leak`, `fuel_or_maf`, `lambda_only_lean`, `borderline`, `inconclusive` (cold) or no test B → **`/lean-vacuum`**. `rich` blocks too (a rich mixture overheats a converter) → `/check-engine` rich branch. Also blocked: an undated test B ("can't tell when test B ran": re-run it with `obd_log`, which names it `YYYY-MM-DD_HHMM_…`), and a lean code (P0171/P0174 → `/lean-vacuum`) or rich code (P0172/P0175 → `/check-engine`) on the newest scan, even when test B reads normal.
- **Order:** misfires first (raw fuel cooks the converter fastest), then lean. A misfire spread across cylinders is the lean path itself: `/lean-vacuum` first.
- Tell the owner in one line why: "the leak can fail the catalyst test on a good converter, and it would ruin a new one."
After the fix: re-run test B (`/lean-vacuum`) or `misfire check`, drive 2–4 warm drives with 5+ min at 40–60 mph, rescan, re-run `cat_check`. A converter that passes now was never the problem.

## 5. Cheapest checks before a converter (gate clear, bank still failing)
1. **Exhaust leak ahead of the downstream sensor** (ticking at a cold start, soot at a flange, a cracked manifold): outside air makes the sensor read lean and switch. Look and listen cold; a shop smoke test finds it.
2. **Downstream sensor itself:** it has to swing to 0.8–0.9 V on a snap of the throttle and drop under 0.2 V on a lift. Lazy or stuck → the sensor, not the converter (cheaper).
3. **Rattle tap:** knock on the converter with a rubber mallet, cold. A rattle = a broken core; it has to go.
4. Then `cat_check` names the location and the part note (below).

## 6. Converter location and the part
**Repeat fail first:** the bank's Mode 06 catalyst test must fail in **2 separate monitor runs** at or after the test B log that proved the mixture right (a fail counts only when it can be shown to be new: its value differs from the result before it (the last scan before test B, then the previous scan), or the codes were cleared after test B and after the previous scan, shown only by a since-clear counter (warm-ups or distance) dropping between two scans that are both after test B, since a clear resets Mode 06. Since-clear minutes (PID 0x4E) are engine run time, not clock time, so they never prove a clear came after test B. A first fail with nothing earlier to compare is only the baseline (it may be left over from before the fix), so with no scan from before test B it takes three fail scans, each with a new value; the same value again is the old result, whatever the day or warm-up count; a key-on and a hot scan with one value are one run). Fewer → `NOT YET`: drive 2+ warm drives on separate days, rescan each time, re-run `cat_check`. This is `/parts`' rule, from the same function.

When the gate is clear and a bank has failed twice, `cat_check` says where that bank's converter sits (from the profile's engine facts) and whether the part is typically dealer-only. **Built into the exhaust manifold** (Fusion 3.0 V6, many transverse V6s) → the part is the whole manifold: OEM usually dealer-only, aftermarket direct-fit often exists; manifold studs often break, so it may be a shop job. Not in the profile → look it up and add it under Engine facts first. Legal part: EPA in most states, CARB-approved in CARB states (the profile says which). Part lookup: **`/parts`**, once the gate is clear.

## 7. Confirm the fix
After a converter (or the root-cause fix): `/fix-check` with the catalyst code. The catalyst monitor needs a warm engine and 5+ min steady at 40–60 mph, usually 2–4 drives, after the O2 monitor. Mode 06 0x21/0x22 should drop well under the limit; `./diag $V trend` shows it.

## 8. Write-up
`$D/reports/YYYY-MM-DD_report.md`: Mode 06 per bank with its trend, O2 ratios, the gate result and what blocks it, the next action. Profile **Baselines** gets the Mode 06 line and the O2 crossings; **Open items** gets the gate. `repair-log.csv` when a part changed (odometer from the owner). Devlog: did the gate hold the owner back from a converter that wasn't the problem?
