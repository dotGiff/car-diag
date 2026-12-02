---
name: cooling
description: Cooling-system diagnosis over OBD-II: thermostat, radiator fan, temperature under load, and whether the coolant sensor itself can be believed. One logged warm-up, short drive and parked idle, read by cooling_check (warm-up rate and plateau, fan cycling at warm idle, peak at speed, overheating thresholds, coolant vs intake air after a soak). Use for P0128, P0125, P0116, P0117, P0118, P0217, P0480/P0481, P2181, "running hot", "temperature gauge high", "overheating", "temp gauge drops on the highway", "no heat" or "weak cabin heat", "fan never comes on", "fan runs all the time", or when /check-engine or /cold-start sends a slow warm-up here.
---

# cooling: sensor → thermostat → fan → load

Run from the repo root. `V=<slug>`, `D=vehicles/$V`. Read `$D/profile.md` first. Thresholds, patterns and the worked case are in `reference.md` beside this file.

## Rules for this whole skill
- **Safety first.** Never open a hot radiator or reservoir cap. Coolant over 110 °C (230 °F), steam, or the gauge in the red → engine off. Hands, hair and sleeves away from the fan: an electric fan can start with the key off.
- **Read-only.** Modes 01/02/03/05/06/07/09/0A only. Commanding the fan or a thermostat test is a FORScan/OEM-tool step, only if the owner asks this session.
- **One process owns the serial port.** Order: probe → key-on scan → logger. While the logger runs, read the CSV (`cooling_check`, `./diag $V tail`), never probe/scan/raw.
- **Trust the sensor before the verdict.** If `cooling_check` says the coolant reading isn't believable, fix that first. Don't sell a thermostat on a bad sensor's numbers.
- **No parts until the data and a physical check agree.** A stuck-open thermostat seen only at idle gets confirmed on a drive first.
- **Phone-readable:** `Found:` (≤ 2 lines, °C and °F), `Next:` (one action), `After that:` (one line). Speak hands-on cues with `./diag $V cue` and write them in chat (voice may be off: `./diag voice`).

## 1. What the codes mean
| Code | Meaning | Usual cause |
|---|---|---|
| P0128 | Coolant below thermostat temperature | Thermostat stuck open; sometimes the sensor |
| P0125 | Too cold for closed loop | Thermostat, sensor |
| P2181 | Cooling system performance | Thermostat, low coolant |
| P0116 | Coolant sensor range/performance | Sensor disagrees with intake air after a soak |
| P0117 / P0118 | Sensor circuit low (reads hot) / high (reads cold, often −40 °C) | Connector, wiring, sensor |
| P0217 | Engine overheat | Low coolant, fan, water pump, thermostat stuck shut, head gasket |
| P0480 / P0481 | Fan relay / control circuit | Fuse, relay, connector, fan motor |
| Maker codes (e.g. Ford P1299 head over-temperature) | Look up for this make yourself | Treat as overheating |

## 2. Ask first (one message, up to 5 questions)
- What changed since last session (parts, coolant added, codes cleared)? Odometer (never guess it).
- The symptom: gauge high (when: idle, traffic, highway, climbing?), gauge low or dropping on the highway, no or weak heat, fan never or always running, coolant smell or puddle, steam.
- Coolant level in the reservoir **with the engine cold** (between MIN and MAX?). Topped up recently, and how much?
- How long has it sat? A 6+ h soak lets `cooling_check` test the sensor (coolant vs intake air). Rough outside temperature?
- Is it safe to drive 15 min? If it's already overheating: no drive; idle test only (§5).
Then send what to bring: `./diag run brief cooling`.

## 3. Data: one log, read by `cooling_check`
1. `./diag $V obd_tool probe`, then key ON engine OFF: `./diag $V obd_tool scan`. Verify the VIN. Note coolant at key-on (live snapshot) and the codes. Freeze frame (check-engine reference §Freeze frame) tells you if a code set cold, at idle or at speed.
2. Background, key still on: `./diag $V obd_log cooling_drive 2400 --wait 300 --cue "Logging. Start the engine."` (the name has "drive", so speed is read every row). Crank only after the cue. After a soak this also gives `/cold-start`'s warm-up curve.
3. Monitor tool: `./diag run drive_watch <csv>` for the overheating alert (108 °C). Alerts only in chat.
4. The run (say each step, handshake "ready"):
   - **Idle 3–5 min** parked. Heater on full hot, fan low: you'll feel when the heat comes.
   - **Drive 10+ min** with **5+ min steady at 40–65 mph**. Nobody touches the laptop while driving.
   - **Park and idle 10 min**, A/C off. This is the fan test: coolant should rise to ~100–108 °C and fall back as the fan cycles. Then **A/C on 2 min** (runs the fan on most cars) and look and listen for it.
5. Stop the logger (TaskStop / `kill <PID>`; never `pkill -f`). Read it: `./diag run cooling_check $D [<log>] --soak-hours <H> --ambient <°C>` (`--json` for numbers). Order: overall, sensor, thermostat, fan, under load.
6. Re-scan: new pending codes (P0128 often shows as pending after one drive).

## 4. Pinpoint, cheapest first (say tools/helper/shop up front)
| `cooling_check` says | Next, cheapest first |
|---|---|
| Sensor suspect | Engine cold: look at the sensor connector (corrosion, latch, broken wire); compare OBD with the dash gauge; an IR thermometer on the upper hose near the thermostat housing when warm. Then the sensor (cheap, usually DIY; look up its location for this engine). |
| Thermostat stuck open (confirmed at cruise, or never warm) | Coolant level cold first. Then the thermostat: look up the part for this VIN, stock nearby, and whether it's a housing assembly (common on modern engines). Moderate DIY: drain some coolant, bleed air after. |
| Thermostat likely stuck open (idle only) | Drive 10 min at 40+ mph with the logger; confirm before buying. |
| Fan not cycling | At 100–108 °C, look and listen. Not running: fuse, then swap its relay with an identical one, then the connector at the fan, then the motor (12 V test at the plug: helper or shop). Running but still hot: radiator fins blocked, weak fan speed. |
| Hot at speed, fine at idle | Coolant level cold; look for leaks (white crust, sweet smell); radiator blocked (outside: debris; inside: shop flow test); water pump (weep hole, belt). |
| Hot everywhere, no plateau | Low coolant or air pocket first; thermostat stuck shut; head gasket signs (bubbles in the reservoir, sweet white exhaust, milky oil): shop combustion-leak (block) test. |
| All OK but no cabin heat | Coolant is hot, so not the thermostat: low coolant/air in the heater core, clogged heater core (both heater hoses hot?), blend door. |
| All OK but the dash gauge reads high or low | Gauge, its sender (some cars have two sensors) or the cluster: OEM software. |

## 5. Safety
- Already overheating: no drive. Idle test only, parked, with `drive_watch`; engine off at 110 °C (230 °F). Let it cool 30+ min before touching any cap.
- Coolant is toxic and sweet-tasting: wipe spills, keep pets and kids away. Carry used coolant to a recycler.
- A fan that won't run at the test: don't leave the car idling unattended.

Part named → **`/parts`**: `./diag $V parts gate` first, then part numbers, approximate prices and stock, each with its source.

## 6. Confirm the fix
- Re-run the **same** log (§3) and `cooling_check`. Thermostat: held 85–105 °C at cruise. Fan: cycles at parked idle. Sensor: plausible key-on reading after the next soak.
- Clear codes only after a repair and with the owner's OK this session (`./diag $V obd_tool clear --yes`). P0128 needs a cold start and a drive to re-check; confirm no pending code after 2–3 drives. **`/fix-check`** tracks it across scans.

## 7. Write-up
- `$D/reports/YYYY-MM-DD_report.md`: codes, the `cooling_check` lines, the likely cause with confidence, one next action.
- Profile **Baselines**: warm-up rate, where coolant held (idle and cruise), fan-on/off temperatures. **Current status / Open items** updated. `repair-log.csv` if work was done (odometer from the owner).
- `devlog/YYYY-MM-DD.md`: which test you chose and whether the data proved it right. Log wrong turns.
