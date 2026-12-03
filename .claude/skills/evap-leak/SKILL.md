---
name: evap-leak
description: Find an EVAP (fuel vapor) leak on any car over OBD-II: read the evap codes, Mode 06 leak-test results, readiness and tank-pressure behavior during purge, decide between cap/filler, purge valve, vent valve, or a hose/canister/filler neck, then guide the cheapest physical check first and confirm the fix through the evap monitor. Use for P0455, P0456, P0442, P0457, P0440, P0446, "evap leak", "smell gas", "check engine after fueling", "gas cap code", or "evap monitor not ready".
---

# evap-leak: code → data → cheapest check → monitor pass

Run from the repo root. `V=<slug>`, `D=vehicles/$V`. Read `$D/profile.md` first.
Reference case (unresolved, still useful): `examples/2012-ford-fusion/`, details in `reference.md` beside this file.

## Rules for this whole skill
- **Read-only.** Standard OBD can't run the evap test or command the purge/vent solenoids. Mode 08 and actuator tests (e.g. "close the vent valve") are **FORScan/OEM-tool steps**, only if the owner asks in this session; no writes. Mode 22/UDS only through the make-profile `module` tools: read-only, declared in the profile (CLAUDE.md ground rule 1).
- **No parts until the data and a physical check point to one part.** Check stock and fitment first. Evap fittings are often **dealer-only or discontinued**: say so plainly before anyone drives to a store.
- `leak_hunt` and carb cleaner find **intake** vacuum leaks, not evap leaks. Don't use them to clear an evap suspect.
- Messages: phone-readable, one next action, then one "after that" line. Pressures in Pa and inH₂O (249 Pa ≈ 1 inH₂O).
- Hands-on steps (spray a joint, pinch a hose, cap on/off): speak the cue with `./diag $V cue "Spray the purge hose now"` as well as writing it. Wait on the log first when timing matters (`--when 'logs/*.csv' --until 'event!=fan-cycle' --delay 3`). Speech follows `./diag voice on|off`.

## 1. What the code means
| Code | Meaning | Mode 06 MID |
|---|---|---|
| P0455 | Gross leak (≈0.090"+) or no vacuum reached in the test | 0x3A (0.090") |
| P0442 | Small leak (≈0.040") | 0x3B (0.040") |
| P0456 | Very small leak (≈0.020"); often a cap seal or tiny crack | 0x3C (0.020") |
| P0457 | Leak found, **cap/filler loose or off** (often set right after fueling) | 0x3A (gross test) |
| P0440 / P0446 | System or **vent** circuit/performance | 0x3A, 0x3D |
Purge flow is MID 0x3D. Permanent codes survive a clear and are the best history.

## 2. Ask first (one message, up to 4 questions)
- Fueled recently? Did the code or a gas smell show up right after? Cap clicks / capless flap closes fully?
- Codes cleared since last session (by whom, how many miles ago)? Any evap parts replaced?
- Fuel level now (rough ¼ / ½ / ¾)? Odometer (never guess it).
- Smell where: at the filler, under the rear, or at the engine? A strong raw-fuel smell is a liquid leak: stop and go to §5.
Then send what to bring: `./diag run brief evap`.

## 3. Data
`E="./diag run evap_check"`: read-only (never opens the port, so it's safe while a logger runs); plain verdict first, details below, `--json` for raw values.
1. `./diag $V obd_tool probe`, then key ON engine off: `./diag $V obd_tool scan`. Verify the VIN against the profile. The scan now ends with an **EVAP tests** section (MID/TID, value in Pa/inH₂O, limits, PASS/FAIL/NOT RUN).
2. `$E scan $D` → evap codes with meanings, evap readiness, every Mode 06 evap row, and a one-line reading. Relay it in ≤ 5 lines, plus freeze frame (fuel, coolant, load) from the scan. How to read the rows:
   - A value far short of its limit (`reached 26% of the vacuum it needs`, −519 vs −1,992.5 Pa) means the system **never sealed or pulled down**: a big leak, an open cap/filler, or a vent that isn't closing.
   - Just short of the limit points to a small leak (seal, cracked hose end). NOT RUN (all zeros) = not run since the clear. Not a pass.
   - Some cars (the 2012 Fusion) send one test as two rows: same value, limits that meet at one number (−1,992.5). One row always "fails". `evap_check` shows the pair as one test that passes at or below that number: −2,400 passes, −519 fails.
3. Drive log: `./diag $V obd_log evap_drive 1800` (`run_in_background: true`), 15+ min including warm cruise. Columns: `purge_cmd_pct` (0x2E), `fuel_level_pct` (0x2F), `evap_Pa` (0x32), and when supported `evap_wide_Pa` (0x54) and `evap_abs_kPa` (0x53). Watch it with `./diag run drive_watch <csv> --evap` (one WATCH line if fuel leaves 25–75%). Then `$E log $D`: purge windows (duration, purge %, tank Pa/inH₂O min/max/mean, fuel range) and a pattern verdict from the table below. It forward-fills the slow columns and says so when a car lacks 0x32.
4. The pattern (`evap_check log` applies the rows marked *; read the rest yourself):
   | Data | Points to |
   |---|---|
   | Code after fueling, P0457, or cap/flap doesn't seal | **Cap / capless filler** |
   | \* Purge > 20% but `evap_Pa` stays ≈ 0 | **Purge valve not flowing**, or purge line off between valve and canister |
   | \* Big vacuum or rich trims (P2196, idle stall) with purge at 0% | **Purge valve stuck open** |
   | \* `evap_Pa` positive and climbing while purging, or P0446 | **Vent valve blocked/stuck** (or clogged canister/filter) |
   | \* Purge pulls some vacuum but 0.090" fails hard | **Big leak downstream**: filler neck, canister, vent stuck open, tank-side hose |
   | \* Fuel level outside ¼–¾ during the drive | Monitor won't run; numbers are stale, not proof |
5. Monitor stuck incomplete? `$E monitor $D`: readiness and 0.090" values across scans, clears (scans + repair-log), last fuel level, soak before each logged drive (**an estimate** from file times; a key-on scan of a still-cold engine (RPM 0, coolant ≈ intake air and ≈ the next log's first coolant, ≤ 20 min before it) doesn't end the soak), and what's blocking it. The repair log has dates only: a clear on the latest scan's day counts as after it unless that scan's since-clear counters dropped and it is the only logged clear since the previous scan. A row that mentions a clear without clearly saying it was done ("not cleared", "will clear", "recommended clearing") is shown as "Possible clear, check: '…'", never as not cleared; log a done clear with `[clear]` in work_done to be read exactly.

## 4. Pinpoint, cheapest first (say tools/helper/shop up front)
1. **Cap or capless filler** (free, 2 min, no tools). Cap: tighten to clicks, check the seal for cracks; a new cap only if the seal is visibly bad. Capless: insert the maker's funnel ~10 times, wipe the flap, **no lubricant**, confirm it snaps shut.
2. **Visual, engine side** (flashlight). Purge valve hose ends, quick-connects (locking clips present?), connector latched.
3. **Visual, tank side** (ramps or stands + a helper for safety; or a shop lift). Canister, vent valve and its filter, lines to the tank, filler neck (rust at the neck seam is common on older cars). Look up the layout for this car yourself first.
4. **Smoke test** (shop, ≈ $100–150). The definitive step. Combine with any intake smoke test in one visit. DIY alternative: an evap-rated smoke machine at low pressure only; never shop air.
5. **Vent/purge solenoid tests**: FORScan/OEM tool, owner's explicit request only.
Recommend a part only after one of steps 1–4 shows it.

## 5. Safety
- Fuel vapor ignites easily: outdoors, engine off and cool for tank-side work, no smoking, sparks or drop lights near the filler or canister.
- Never pressurize the tank with shop air; evap systems are rated for a few inH₂O. Don't open fuel lines.
- Liquid fuel dripping or a strong raw-fuel smell in the cabin: don't drive it; fix or tow first.

Part named → **`/parts`**: `./diag $V parts gate` first, then part numbers, approximate prices and stock, each with its source.

## 6. Confirm the fix
1. **Clear codes only after a repair** and only with the owner's explicit OK this session: save a scan, then `./diag $V obd_tool clear --yes` (key on, engine off). A clear without a repair just restarts the wait.
2. Monitor enable (typical; varies by maker): **6–8 h cold soak**, tank **¼–¾**, mild ambient (≈ 4–35 °C / 40–95 °F), then a normal drive with some steady cruise. Some makers run it with the key off after parking.
3. Re-scan next morning or after the drive, then `$E scan $D` and `$E monitor $D`: readiness complete? Mode 06 value now past its limit? Codes back as pending = not fixed. A permanent code erases itself once the monitor passes.
4. `/fix-check` tracks this across scans: record the repair with `fix_check start`, then `fix_check status` after each scan.

## 7. Write it down
- `$D/reports/YYYY-MM-DD_report.md`: codes, Mode 06 evap values vs limits, purge/pressure pattern, likely cause with confidence, one next action.
- `$D/repair-log.csv` row (date, odometer from owner, work_done, codes_before, codes_after, parts_cost, notes).
- Profile **Current status** and **Open items**: the evap line, the monitor state, and what's still untested.
- `devlog/YYYY-MM-DD.md` entry per decision (format in `devlog/README.md`): which check you sent first and why, and whether the data or owner proved it right. Log wrong turns.
