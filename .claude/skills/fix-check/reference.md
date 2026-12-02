# fix-check reference

## How `fix_check status` decides (in order, per code)
1. **Back** → didn't hold. The code is stored or pending in a scan after the baseline. Without a clear, a code that was already set at the baseline only counts as back if a scan in between was clean (otherwise it's just still set: "waiting, not cleared").
2. **Mode 06 failed fresh** → didn't hold. A FAIL row for the code's monitor (its own test only: catalyst P0430 → MID 0x22; evap P0455/P0457 → 0x3A 0.090", P0442 → 0x3B 0.040", P0456 → 0x3C 0.020", purge P0441/P0496/P0497 → 0x3D; other evap codes need every evap MID; misfire P0301–P0312 → 0xA2–0xAD) in a scan after a clear, or a row that changed from the baseline. An unchanged row without a clear is "stale": maybe the old result. Rows are read as tests (`scan_data.mode06_tests`): the Fusion reports the 0.090" test as two rows with the same value and limits that only touch at −1,992.5 Pa, so one row always reads FAIL. That pair counts as one test that passes at or below the shared limit (vacuum reached: −2,400 passes, −519 fails).
3. **Monitor ran** → held. Readiness "complete" after a clear; or a fresh Mode 06 pass of the code's own test, counted only when every row of it ran and passed (some rows still NOT RUN = "partial", not a pass); or, with no clear, the code went away by itself and the monitor reads complete.
4. **Continuous monitors** (misfire, fuel system, components, thermostat, maker codes, and any monitor the car doesn't support) read "complete" all the time, so they're judged by drives: 3+ warm-ups since the repair (since-clear counter after a clear, else the counter's rise since the baseline, else `--drives N` from the owner) with no code → held.
5. Otherwise → waiting, with what's missing and the recipe.

Overall: any code didn't hold → didn't hold; all held → held; else waiting. A fix stays open in `fixes.json` until every code is decided.

## Monitors (generic; makers vary)
- **Non-continuous** monitors (catalyst, evap, O2, O2 heater, EGR/VVT, secondary air, heated catalyst) run at most once per drive cycle and only when their enable conditions are met. A clear resets them to incomplete.
- **Order matters:** most PCMs run the O2 sensor monitor before the catalyst monitor. Any pending code in the fuel, misfire or O2 family usually blocks the catalyst and evap monitors.
- **Evap** is the slowest: cold soak (coolant ≈ outside air), fuel ¼–¾, mild weather. Some makers (Toyota, some GM) run it with the key off after parking. `evap_check monitor` estimates the soak from file times.
- **Two-trip logic:** most emission faults set a pending code on the first failed trip and a stored code (MIL on) on the second. So a pending code is the first sign a fix didn't hold. Don't wait for the light.

## Permanent codes (Mode 0A, 2010+ US cars)
- A clear (Mode 04, a battery disconnect, a scan tool) **never** erases them.
- They erase only when the monitor that set them runs and passes. Many cars need that pass on a full drive cycle and a key-off after it; some need 3 consecutive passing trips. So "monitor passed, permanent code still there" for a day or two is normal: re-scan after the next drive.
- They matter for inspection: many states fail a car with a permanent code even when the MIL is off.
- `fix_check` lists every permanent code in the latest scan with its reason, including ones the repair didn't target, and when one erased.

## Worked case: 2012 Ford Fusion (examples/2012-ford-fusion), cleared without a repair
- **Baseline** `scan_2026-12-01_1714` (hot, before the clear): stored/pending P0430, P0457; permanent P0455, P0430, P0457; every monitor complete except evap; catalyst bank 2 Mode 06 0.547 vs limit 0.449 (FAIL); evap 0.090" test −519 Pa vs −1,992.5 Pa (FAIL).
- **Clear** 2026-12-01 at the owner's request, no repair (repair-log row 4). Recorded in `examples/2012-ford-fusion/fixes.json` with:
  `./diag examples/2012-ford-fusion fix_check start --codes P0430 P0455 P0457 --odometer 162205 --date 2026-12-01 --work "Codes cleared, no repair" --baseline scan_2026-12-01_1714 --cleared --no-log`
- **Status now** (no scan since): all three codes waiting; P0430 on the catalyst recipe, P0455/P0457 on the evap recipe; all three permanent codes stay ("a clear never erases a permanent code").
- **What to expect:** the catalyst and the evap leak weren't fixed, so P0430 should come back as pending within a few warm drives (Mode 06 0x22 FAIL first), and P0457/P0455 once the evap monitor gets a cold soak with the tank ¼–¾. That's the honest result of a clear without a repair: `fix_check` will say "didn't hold" with the scan date.
- The tests (`tests/test_fix_check.py`) run this case, plus synthetic after-repair scans in `tests/fixtures/fix_check/` (held / not held / waiting) built from this baseline.

## Files
- `$D/fixes.json`: repairs and every check (schema in `tools/fix_check.py`).
- Profile **Current status**: one line between `<!-- fix_check:start -->` and `<!-- fix_check:end -->`, replaced on each `--apply`. Don't edit inside the markers by hand.
- `repair-log.csv`: the repair row from `start`, then one row per newly decided code.
