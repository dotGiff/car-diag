---
name: fix-check
description: Prove a repair worked over OBD-II. Record the repair (date, odometer, the codes it should fix, a baseline scan), name the monitor each code needs and a plain drive recipe that runs it, then on every later scan say per code whether the fix held, is still waiting on its monitor (and what's missing), or didn't hold (code back as pending or stored, or its Mode 06 test failed). Tracks permanent codes until they erase, with the reason each is still there. Use after any repair or code clear, and for "did my fix work", "is it fixed", "the light came back", "monitors not ready", "when will the permanent code go away", "can I pass inspection yet", or when another skill reaches its "Confirm the fix" step.
---

# fix-check: repair → baseline → monitor runs → verdict per code

Run from the repo root. `V=<slug>`, `D=vehicles/$V`, `F="./diag $V fix_check"`. Read `$D/profile.md` first. Monitor rules, permanent-code rules and the worked Fusion case are in `reference.md` beside this file.

## Rules for this whole skill
- **Read-only.** `fix_check` never opens the port; it reads saved scans. Only `obd_tool scan` (key on) touches the car.
- **Odometer from the owner** every time (`--odometer`); never guess it.
- **Clear codes only with the owner's explicit OK this session,** and only after the repair and the baseline scan. A clear without a repair just restarts the wait.
- **A fix isn't proven by a missing light.** It's proven when the code's own monitor ran and passed and the code stayed away, even as pending.
- **Phone-readable:** `Found:` (one line per code), `Next:` (one action: usually the drive recipe), `After that:` (scan, then `status`).

## 1. Record the repair (right after it, before any clear)
Ask in one message: what was done, which codes it was meant to fix, odometer, parts cost, and whether codes were already cleared.
Show the brief for the test you'll rerun: `./diag run brief <test>` (e.g. `idle-2500` after a vacuum-leak repair, `evap`, `cooling`, `misfire-swap`; `./diag run brief list` shows them all).
1. `./diag $V obd_tool probe`, then key ON, engine off: `./diag $V obd_tool scan`. Verify the VIN against the profile. This is the **baseline**: codes, readiness, permanent codes and Mode 06 as they were after the repair.
2. `$F start --codes P0455 P0457 --odometer <mi> --work "Replaced filler neck" [--parts-cost 85] [--cleared]` → `$D/fixes.json` plus a `repair-log.csv` row (`--no-log` if that row already exists). It prints each code's monitor and drive recipe.
3. Clear only with the owner's OK: `./diag $V obd_tool clear --yes`, then `$F cleared` (the clear saves no scan, so note it). Clears are also spotted later from the since-clear counters.
4. Tell the owner the recipe in plain words: **one** recipe per monitor, shortest first. `./diag run fix_check recipe <codes>` reprints it.

## 2. Drive recipes (summary; the tool prints the full text)
| Monitor (codes) | Runs when |
|---|---|
| Catalyst (P0420/P0430) | Fully warm, then 5+ min steady 40–60 mph, light throttle. 2–4 drives; O2 monitor first |
| Evap (P0440–P0457) | Fuel ¼–¾, 4–35 °C outside, cold start after 6+ h, 20+ min drive with cruise. Days, not hours |
| O2 sensor (P0130–P0167, P2195–P2198) | Warm, steady 40–55 mph 3+ min, then coast down 55 → 30 with no brake |
| O2 heater (P0030–P0064, P0135…) | Cold start, idle 2 min |
| EGR / VVT (P0400s, P0010–P0025) | Warm cruise, then long coast-downs from 50+ mph |
| Misfire, fuel system, components (P030x, P0171/P0174, most circuit codes) | Continuous: 3+ warm-up drives with no code, including the conditions in the freeze frame |
| Thermostat (P0128/P0125) | Cold start after 6+ h, 15+ min with some 40+ mph, on 3 days |
| Maker codes (P1xxx, B/C/U) | No standard monitor: drives plus the maker's software (FORScan for Ford) |

## 3. Each later scan
1. Key-on scan (`obd_tool scan`), ideally the morning after a recipe drive.
2. `$F status` (`--json` for numbers). Per code:
   - **Fix held**: the monitor completed since the clear (or every row of the code's own Mode 06 test ran and passed fresh, or 3+ warm-up drives on a continuous monitor) and the code never came back.
   - **Waiting**: the monitor hasn't run. It says what's still missing (warm-ups and miles since the clear, Mode 06 rows still NOT RUN, O2 monitor before catalyst, soak and fuel level for evap) and repeats the recipe.
   - **Didn't hold**: back as pending or stored, or its Mode 06 test failed after the repair. Go back to the skill that found it (`/evap-leak`, `/cooling`, `/lean-vacuum`, `/misfire`, `/catalyst`, `/charging`, `/check-engine`).
   - **Permanent codes**: each one with why it's still there (monitor not run / passed, needs one more passing drive / fault back / not part of this repair) and when one erased.
3. Not sure codes were cleared, or someone else cleared them? `./diag $V clear_check` gives that verdict. `fix_check` uses the same counter rule (`clear_check.counters_dropped`) to spot a clear between scans.
4. Fuel-trim repairs (vacuum leak, MAF): the code is only half of it. Re-run the same test B / cruise log and compare trims with `lean_check` (see `/lean-vacuum`) and `trend`.
5. Save it: `$F status --apply --odometer <mi>` writes the check to `fixes.json`, a marked line at the top of the profile's **Current status**, and one `repair-log.csv` row each time a code is newly decided. Run it every session you scan.

## 4. Stop and say so
- **Didn't hold:** say it plainly, with the scan date. No new parts until the original skill's data points to one.
- **Waiting more than 2 weeks of normal driving:** something blocks the monitor. Evap: `./diag run evap_check monitor $D`. Catalyst: is the O2 monitor complete? Any other code pending? A pending code in the same family stops most monitors.
- **Inspection soon:** most US states allow one incomplete monitor on 2001+ cars (evap is the usual one). Check the state's rule before the owner goes.

## 5. Write-up
- `$D/reports/YYYY-MM-DD_report.md`: the repair, per-code verdict, permanent codes and why, one next action.
- `status --apply` already updated `fixes.json`, the profile line and `repair-log.csv`. Update **Open items** by hand.
- `devlog/YYYY-MM-DD.md`: which recipe you gave and whether the monitor ran when you said it would. Log wrong calls.
