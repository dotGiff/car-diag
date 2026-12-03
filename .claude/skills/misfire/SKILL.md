---
name: misfire
description: Misfire diagnosis over OBD-II: per-cylinder misfire counts from Mode 06, the worst cylinder named, then a guided coil/plug swap with spoken steps, one drive and a re-scan that says whether the misfire followed the coil, the plug, or stayed put (then injector, then a compression test). Misfires spread across cylinders go to the lean mixture path instead. Use for P0300–P0312, P0316, "misfire", "flashing check engine light", "engine shakes", "rough idle", "stumbles", "bucks under load", "lost power on one cylinder", or when /check-engine row 5 or a scan shows misfire counts.
---

# misfire: counts → one cylinder → swap → re-scan → verdict

Run from the repo root. `V=<slug>`, `D=vehicles/$V`. Read `$D/profile.md` first (bank layout, past swaps).
Verdict rules, the data format and a worked case are in `reference.md` beside this file. The tool is `tools/misfire.py`.

## Rules for this whole skill
- **Read-only.** Mode 06 and codes from `obd_tool scan`. No clears (Mode 06 TID 0x0C already holds the last drive's count, so the swap needs no clear), no actuator tests, no writes. Mode 22/UDS only through the make-profile `module` tools: read-only, declared in the profile (CLAUDE.md ground rule 1).
- **Flashing check engine light = active misfire that's cooking the catalytic converter.** No driving except gently to a safe spot. Idle-only checks until it stops flashing.
- **Spread across 3+ cylinders is not a parts problem.** Go to `/lean-vacuum` (lean mixture, vacuum leak, fuel pressure, MAF).
- **Hands-on steps are spoken AND written.** `./diag $V misfire say <step>` speaks a step of the saved plan (prints `CUE HH:MM:SS text` either way). It follows `./diag voice on|off`; never turn voice back on yourself.
- **Safety:** engine off and cooled (30 min) before pulling plugs: a hot aluminum head strips threads. Nobody touches the laptop while driving. Injector swaps mean opening the fuel system: relieve pressure, new O-rings, no fuel smell afterwards, or leave it to a shop.
- **No parts until the misfire follows one.** Then check fitment and stock near the owner; say plainly if it's dealer-only.
- Messages: phone-readable `Found:` (≤ 2 lines) / `Next:` (one action) / `After that:` (one line).

## 1. Intake (one message)
- **What changed since last session?** Plugs, coils, injectors, intake work, a code clear, fuel. Odometer from the owner.
- **Light steady or flashing? When does it misfire:** cold only, warm idle, under load, at cruise? (Cold only → `/cold-start`.)
- **Past swaps?** Check the profile history: don't repeat a swap that already ruled a part out.
- Plug age and type, and whether the coils are coil-on-plug, a coil pack (waste spark) or a distributor.

## 2. Read the counts (key on, engine off, after a drive)
1. `./diag $V obd_tool probe`, then `./diag $V obd_tool scan`. VIN must match the profile.
2. `./diag run misfire check $D` (newest scan; `--json` for the machine verdict). It prints a per-cylinder table (last drive, 10-drive average), the misfire codes and one verdict:
   - **single**: one cylinder carries the misfires → §3 swap on it.
   - **few**: two cylinders. Waste-spark pack: do they share a coil? Side by side: think head gasket (compression test, §5). Else swap the worst first.
   - **spread**: 3+ cylinders → `/lean-vacuum`. Stop here.
   - **code_only**: a code but zero counts (cleared, or this drive didn't misfire): drive the drive that sets it, re-scan. A P0301–P0312 code names the cylinder, so the swap can start from it.
   - **clearing**: only a permanent code with clean counts: it erases itself after more drives.
   - **recently_cleared**: no codes or counts, but the codes were cleared recently (few miles or warm-ups since, per `clear_check`): the counts and monitor haven't had time. Drive a few days (several warm-ups, 200+ mi), re-scan.
   - **monitor_incomplete**: no codes or counts, but the misfire monitor hasn't finished: drive 10–15 min, re-scan.
   - **unknown**: no codes, but Mode 06 didn't answer or the misfire monitor is missing/not supported: re-scan after a drive.
   - **none / no_data**: misfires ruled out (`misfires_ruled_out: true`). Both need Mode 06 rows and the misfire monitor `complete`; `no_data` (no per-cylinder counts on this car) rests on codes only.
3. Tell the owner the worst cylinder, where it sits (bank, front/rear from the profile), and the plan.

## 3. Guided swap
Send what to bring: `./diag run brief misfire-swap`.
1. `./diag run misfire swap $D` (worst cylinder of the newest scan; `--cyl N` to choose). It picks the nearest cylinders on the same bank that aren't misfiring and have no misfire code of their own, swaps the **coil with one and the plug with another**, so one drive tells them apart. It writes `$D/misfire_swap.json` and prints numbered steps with their spoken cue.
   - Layout comes from the profile's `Bank N ... cylinders 1–3` line. No line → it assumes one bank and says so: look up the engine's numbering, add it to the profile, or pass `--banks "1-3/4-6"` (GM V6/V8: `"1,3,5/2,4,6"`).
   - **Coil type first.** Coil-on-plug (one coil per cylinder): coil + plug, the default. **Waste-spark pack, coil rail/cassette or a distributor: one coil fires several cylinders, so never swap coils**: `--coil-type waste` (or `distributor`) moves the plug and its plug wire instead, and the tool refuses a coil swap. Move a whole pack only between positions the manual shows aren't companions. The type comes from `--coil-type` or the profile ("coil-on-plug", "waste spark", "coil pack", "distributor"); unknown → the coil step says to stop if one pack feeds several cylinders. Write the type in the profile's engine facts.
   - Rear bank under the intake (transverse V6)? Move the parts to the front bank instead: `--coil-to 5 --plug-to 4`. Coil only (plugs hard to reach): `--parts coil`.
2. Post all the steps in chat. Then, one step at a time, speak it (`./diag $V misfire say 2`), wait for "done", next step.
3. Before the drive: start it and check the light isn't flashing. **Drive the drive that set the misfire**, 15–20 min (the plan's step). Optional: log it with `obd_log misfire_drive` + `drive_watch` to see trims and load at the time.
4. Park, key on, engine off: `./diag $V obd_tool scan`, then `./diag run misfire verdict $D`.

## 4. Verdict ladder
| verdict | Means | Next |
|---|---|---|
| `coil` | the misfire moved to where the coil went | that coil. Match the part number; plugs too if they're old. With `confirm: true` (small count next to the old one): drive the same route once more and re-scan before buying |
| `plug` | moved with the plug | plugs (all of them if old), gapped and torqued to spec |
| `wire` | moved with the plug wire | plug wires, as a set if old |
| `partly` | moved with one part, but the old cylinder still misfires some | likely that part: drive the same route again and re-scan before buying |
| `both_moved` | on both destinations (coil and plug) | both parts bad, or a shared cause (connector, wiring, that bank's trims): swap one back, drive, re-scan |
| `stayed` | still on the same cylinder | **injector** next (swap with `--parts injector` if reachable, else stethoscope/noid light), then **compression** |
| `injector` | moved with the injector | that injector (connector first, then clean/flow-test or replace) |
| `gone` | no misfires on the drive | reseating fixed a connection, or the drive didn't trigger it: drive the same route again and re-scan |
| `mixed` / `other` | on the old cylinder and a destination, or only on a cylinder no part went to | recheck every connector and boot touched, drive again |
| `spread` | 3+ cylinders now | `/lean-vacuum` |

Any part verdict with `confirm: true` (a small count after the swap): drive the same route once more and re-scan before buying.
A cylinder that misfired before the swap and wasn't part of it (the other one of a `few`) is listed as `still_misfiring`, unchanged: give it its own swap test (`--cyl N`).
Each verdict is appended to `misfire_swap.json` (`results`) for the write-up.

## 5. Compression (when it stayed after coil, plug and injector)
Needs a **screw-in compression gauge**: a free loaner from most parts stores, or about $30–40. Simplest is a shop (about $100–150). Steps and readings in reference §Compression. One cylinder low → add a teaspoon of oil and retest: rises = rings, stays = valve or head gasket → leak-down test at a shop.

## 6. Confirm the fix
After the repair: drive the same drive, re-scan, `misfire check`: the cylinder's last-drive count under 5 and no pending code. Clear codes only with the owner's OK this session (`obd_tool clear --yes`). A permanent code erases itself once the misfire monitor passes. **`/fix-check`** tracks it across scans.

## 7. Write-up
`$D/reports/YYYY-MM-DD_report.md`: counts before/after, the swap (what moved where), the verdict, the part. Profile **History** gets the swap line (like the Fusion's Oct 20 row) so it's never repeated. `repair-log.csv` when a part changed (odometer from the owner). Devlog: did the swap verdict hold up after the repair?
