# cold-start reference

Supports `SKILL.md`. CLAUDE.md "Analysis rules" is the source of truth; if this file disagrees, CLAUDE.md wins: fix this file. `tools/cold_check.py` applies the numbers marked *.

## Why the order is fixed (port and timing)
| Step | Owns the port | Why here |
|---|---|---|
| `obd_tool ports` | nobody (never opens it) | Is the adapter there? |
| `obd_tool probe` | briefly, then exits | Resting battery volts, before the key-on load |
| `obd_tool scan` (key ON, engine OFF) | ~30–60 s, then exits | VIN, codes, readiness, coolant at key-on. **Must finish before the logger starts**: only one process can open the serial port, and a scan with the engine running loses the "before" picture |
| `obd_log cold_start ... --wait --cue` (background) | until it ends or is stopped | Key is already on, so `--wait` connects in seconds and logs a few rpm-0 rows first: those give the soak check and resting volts. The cue fires on the first saved row |
| `wait ... --until 'rpm>=400'` / `cold_check` / `tail` | nobody (read the CSV) | Safe while the logger runs |
| re-scan | after the logger stops | Mode 06 misfire counts, new pending codes |

Rejected order: logger first (`--wait`), scan after the start. It saves a minute but loses the pre-start codes and readiness (the "before" picture and, on a purchase, the cleared-code check), and the owner is tempted to crank during the scan. If the owner refuses to wait for the scan, start the logger anyway and scan after it stops; say what was lost.

## Columns used (`obd_log`)
Every row (~2 Hz): `rpm`, `maf_gps`, `stft1/2_pct`, `ltft1/2_pct`, wideband `b1s1/b2s1_lambda` (when the car has them), downstream O2, `coolant_C`, `map_kPa`.
Every ~4th row, forward-filled: `iat_C`, `module_V`, `speed_kph`, `load_pct`, `fuel_sys` (PID 0x03 loop status: 1 open loop cold, 2 closed loop, 4 open on load/decel, 8 open with a fault, 16 closed with a fault), `run_s` (PID 0x1F seconds since start; 0 key-on). `fuel_sys` and `run_s` were added on 2026-12-01; older logs lack them, so `cold_check` infers closed loop from short-term trim starting to move.
Not measurable: the cranking-voltage dip (volts come ~every 2 s) and individual misfires (use Mode 06 after).

## Thresholds
| Item | Normal | Flag |
|---|---|---|
| Soak* | coolant within ~8 °C of intake air at key-on, and ≤ 40 °C | more than 8 °C apart = partly warm; ≥ 60 °C (140 °F) = not a cold start |
| Resting volts* (key-on, before the crank) | 12.4–12.7 V | under 12.2 V: charge or test the battery first |
| Crank* | under ~2 s (rows are 0.5 s apart, so ±0.5 s) | over 3 s = long crank |
| Idle flare* | 1,000–1,500 RPM for 10–60 s, settling to warm idle (typically 650–850) | over 2,000 RPM, hunting, or a stall* |
| Closed loop* | 15–60 s after the start (longer on a freezing day) | 60–120 s a little slow; over 120 s or never = O2 heater, coolant sensor, or a fault code |
| Open-loop λ (wideband) | below 1.00 (cold enrichment, often 0.85–0.95) | above 1.00 while open loop = lean cold start |
| Warm-up rate* at idle | roughly 3–8 °C/min early (depends on ambient and engine) | under 1.5 °C/min = cold day or thermostat opening early |
| Coolant plateau* | climbs to 85–95 °C (185–203 °F) and holds | levels off in the 70s °C after 10+ min, or drops at cruise = thermostat stuck open (P0128); over 105 °C (221 °F) = stop |
| Total trim* (STFT + LTFT), closed-loop idle | within ±10% | over +15% lean, under −10% rich; STFT near +45–50% = pinned, judge by λ |
| λ closed loop* | 0.97–1.03 | over 1.05 with trims maxed = really lean |
| Bank difference* | under 10 points | 10+ points = a bank-specific cause |
| Charging* running | 13.5–14.5 V (up to ~14.8 V for a few minutes on a cold battery) | under 13.2 V or over 15.0 V |

## Observations (first seconds, by handshake)
| Owner reports | Reading | Action / scorecard (`cold_start`) |
|---|---|---|
| Brief rattle that stops in 1–2 s | Timing-chain tensioner or VVT phaser bleeding down overnight. Common on many engines; worth noting | Owned: note it, check oil level and change interval. Purchase: warn |
| Rattle or knock that doesn't fade, or grows with RPM | Mechanical (chain, rod, lifter) | Engine off. Shop. Purchase: fail |
| Thin white vapour that clears within a minute or two, cold or damp day | Condensation, normal | none |
| Thick white smoke that smells sweet and doesn't clear | Coolant burning (head gasket) | Engine off. Check oil for milkiness (cold only, never open a hot cap). Purchase: fail |
| Blue/grey smoke at startup that clears | Oil past valve stem seals | Note; recheck after a drive. Purchase: fail |
| Black smoke | Rich: leaking injector, fuel pressure | `cold_check` λ/trims, then `/check-engine` |
| Long crank (over ~3 s) then catches | Fuel pressure bleed-down (check valve, leaking injector), weak battery or starter | Check resting volts; repeat on next soak; pressure gauge or shop |
| Shaking / rough idle, flashing light | Cold misfire | Engine off if flashing. Re-scan Mode 06 → `/misfire` |
| Squeal for a few seconds | Belt slipping (cold, wet or worn) | Note; look at the belt later (engine off) |
| Oil-pressure light stays on past 2–3 s | Low oil or pressure | Engine off now. Check the level |

## Reading (after `cold_check` and the re-scan)
| Data | Points to | Next |
|---|---|---|
| Lean cold AND at warm idle, normal at 2,500 | Vacuum leak | `/lean-vacuum` (test B, then the spray test) |
| Lean cold AND warm, also at 2,500 / cruise | Fuel delivery or MAF under-reading | `/lean-vacuum` (`fuel_or_maf`), `/check-engine` §MAF; fuel pressure = gauge or shop |
| Lean only cold, normal warm | A leak that seals when warm (intake gasket, PCV grommet, cracked hose), or cold fueling | Repeat on the next soak; then `leak_hunt` on a cold engine (short bursts, away from the exhaust) |
| One bank leaner | That bank: intake runner/gasket, injector, exhaust leak ahead of its upstream sensor | `/lean-vacuum`: test B, then the spray test on that side |
| Rich cold (λ < 0.97 closed loop or trims under −10%) | Leaking injector, coolant sensor reading cold, purge stuck open | Coolant vs intake air at key-on (sensor sane?); purge column; `/evap-leak` if purge is wrong |
| Coolant level-off in the 70s °C, or drop at cruise | Thermostat stuck open | `/cooling`: confirm on a 10+ min drive; then the part |
| Coolant still rising at the end | Too short to judge | Longer idle, or a short drive |
| Closed loop late or never | O2 heater (P0135/P0155), coolant sensor | Re-scan codes; Mode 06 O2 heater rows |
| P0316 / P030x after the start | Cold misfire | `/misfire` |
| Engine already running at row 1 | Start missed | Redo after the next soak |

## Thermostat check by driving (optional, owner's choice)
Idle warm-up can take 15–20 min on a cold day. After the 3-min idle read, the owner may drive instead: TaskStop the cold-start logger, then the drive logger from `/check-engine` test C (`obd_log cruise_drive 1500` + `drive_watch`). A healthy thermostat holds 85–95 °C at cruise; a stuck-open one falls back into the 70s °C at steady 45–65 mph.

## Worked case: 2026-12-01, first Pi test (start missed)
`vehicles/2012-ford-fusion/logs/2026-12-01_2155_cold-start_pi.csv` (git-ignored; owner's car). The logger was started by hand after a broken wait loop, so row 1 already had the engine running: 866 RPM, coolant 47 °C vs intake air 20 °C, short-term trim already moving (closed loop). `cold_check` says:
- START NOT CAPTURED (engine running at the first row).
- Coolant 47 → 59 °C in 2.3 min (5.3 °C/min), still warming: thermostat not judged.
- Cold idle (closed loop): B1 +36%, B2 +24% total trim; λ 1.02 / 1.00. Lean on both, B1 12 points leaner; B1 short-term trim reached +48% (near its ceiling), but λ 1.02 says the correction still holds.
- With `--warm logs/2026-11-28_warm_idle_2500.csv`: warm idle B1 +24%, B2 +30% → lean cold and warm: fits the known intake vacuum leaks (profile).
- Charging 14.5 V: normal.
Lessons built into the skill: the tool waits for the car (`--wait`), the cue comes from the first saved row (`--cue`), the scan comes first, and nobody uses `pkill -f`.
