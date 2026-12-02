# charging reference

Supports `SKILL.md`. `tools/charging.py` applies the numbers marked * (its `THRESHOLDS`); if this file and the tool disagree, fix one of them. Values are for a 12 V lead-acid/AGM battery at about 20 °C (68 °F). Cold weather lowers resting and cranking volts a little and raises charging volts (up to ~14.8 V is normal on a cold morning).

## Thresholds
| Step | Healthy | Check | Bad |
|---|---|---|---|
| Resting*, key off, parked 1+ h | 12.4–12.9 V (12.6+ = full) | 12.2–12.4 V: about half charged, charge and retest | under 12.2 V: discharged or weak |
| Resting over 12.9 V* | surface charge (driven or charged in the last hour): retest later | | |
| Cranking dip* (lowest volts held for 2 reads in a row while the starter turns; one low read is the starter's inrush spike and isn't judged) | 10.0 V or more | 9.6–10.0 V | under 9.6 V: battery sags under load, or cables/starter |
| Idle*, no loads | 13.5–14.8 V | 13.2–13.5 V (some "smart charging" cars idle here) | under 13.2 V |
| Smart charging* | low idle (even ~12.8–13.0 V, close to resting) **but** loaded idle or 2,000 RPM healthy: CHECK, not BAD. The computer lowers the target when the battery is full (many Fords, GMs and newer cars) | | |
| Loaded idle* (headlights high, blower full, rear defrost) | 13.0 V or more | 12.6–13.0 V: barely keeping up | under 12.6 V: the battery is draining |
| 2,000 RPM*, loads still on | 13.5 V or more | 13.0–13.5 V | under 13.0 V: weak alternator |
| Not charging* | | | running volts within 0.3 V of resting |
| Overcharging* | under 14.8 V | 14.8–15.0 V (fine for a few minutes after a start) | a running step over 15.0 V, or 3+ reads in a row over 15.5 V |
| Wiring* | port and computer volts within 0.5 V | more than 0.5 V apart: ground or connection | |
Rough state of charge from resting volts: 12.6+ ≈ 100%, 12.4 ≈ 75%, 12.2 ≈ 50%, 12.0 ≈ 25%, 11.8 or less ≈ flat.

## Codes
| Code | Meaning | First check |
|---|---|---|
| P0560 / P0562 / P0563 | System voltage / low / high | this test |
| P0620–P0622, P0625, P0626 | Generator (alternator) control, lamp or field circuit | alternator plug and wiring, then this test |
| P2503 / P2504 | Charging system voltage low / high | this test |
| U0xxx with any of the above | Modules dropping off on low voltage | battery and charging first, then OEM software |
| B-codes for battery voltage (e.g. Ford BCM) | Body module saw high/low volts | OEM software (FORScan) to read; this test for the cause |

## Safety
- Battery light on and lights dimming = running on the battery alone: short trip home or to a shop only.
- Hot, swollen or leaking battery, or a rotten-egg (sulfur) smell: engine off, don't charge it, ventilate, replace it.
- Over 15.5 V: the regulator has failed. It boils the battery and can damage electronics. Don't drive far.
- Jump-starting: red to red, black to bare metal on the dead car (not the dead battery's negative post), never with a frozen or cracked battery.

## No crank / slow crank
- Probe volts under 12.0 V: charge or jump, then run the test.
- Clicks with good volts (12.4+): terminals and ground strap first (clean, tight), then the starter (shop or parts-store starter test).
- Lights dim hard while cranking with a good resting reading: high resistance in a cable or terminal (§Wiring).

## Wiring: voltage-drop test (needs a multimeter)
Measure on the metal posts, not the clamps. Each reading is the loss in that part of the wire.
| Condition | Meter between | Good |
|---|---|---|
| Engine running, loads on | battery + post and the alternator output stud (B+) | under 0.5 V (best under 0.2) |
| Engine running, loads on | battery − post and the alternator case | under 0.3 V |
| Cranking (helper turns the key) | battery + post and the starter's big terminal | under 0.5 V |
| Cranking | battery − post and the engine block | under 0.5 V |
Over the limit: clean or replace that cable or ground strap.

## Drain: parasitic-draw test (needs a digital multimeter with a 10 A range)
For a battery that dies after sitting with a healthy charging test.
1. Charge the battery fully. Everything off, key out (keyless fob 5+ m away), windows up. Latch the door latches closed with a screwdriver so the car thinks the doors are shut; note the hood light if there is one.
2. Meter: red lead in the **10 A** jack, dial on 10 A DC.
3. Loosen the negative clamp. Hold the meter leads between the negative post and the clamp (in series), then lift the clamp off the post. All current now goes through the meter.
4. **Don't open a door, turn the key or crank** while the meter is in series: it can blow the meter's fuse.
5. Wait for the modules to sleep: 20–60 min (watch the reading step down). The first seconds can read amps; that's normal.
6. Read it: **under 50 mA normal, 50–100 mA borderline, over 100 mA a drain.** (50 mA ≈ 1.2 Ah a day: a 60 Ah battery takes weeks to go flat; 300 mA flattens it in a few days.)
7. Find it: pull fuses one at a time (interior box, then under-hood), watch for the drop, put each back before the next. No-pull option: measure mV across each fuse's test points; any reading means current flows there.
8. Common causes: glovebox/trunk/hood light staying on, aftermarket radio or alarm, a stuck relay, a module that never sleeps, a leaking alternator diode (drain disappears with the alternator's B+ wire off).

## Why these tools (data)
- `obd_log` reads module volts (PID 0x42) only every ~4th row (~every 2 s): fine for running volts, too slow for the ~1 s cranking dip, and it needs the key on.
- `charging log` reads `ATRV` (adapter volts at OBD pin 16, straight from the battery, key off too) every loop (~5–10 Hz), plus `010C42` (RPM and module volts) whenever the computer answers. With the key off it retries the computer every 5 s. If the multi-PID request gets nothing it switches to `010C` and `0142` one at a time. Replies are read in CAN 11-bit (`7E8 …`), CAN 29-bit (`18 DA F1 10 …`), non-CAN with header and checksum (`48 6B 10 41 0C …`) and header-less formats (tested with recorded-format strings, not on a non-CAN car yet). A car that answers `0100` but not `0C`/`42` (some pre-2008 cars lack PID 0x42) logs battery volts only: mark the steps by hand. `check` trusts hand marks as written when there's no RPM (the idle mark = started). Without marks it labels each read from the volts: running (13.2 V+ for 5 reads in a row), crank (a dip of 1 V+ below the rest just before it, 6 s or less; a key-off step down from running is not a crank) or rest. It judges the rest just before the last crank that led to running, and every running stretch for the alternator and overcharging, so a log that starts running, or has a key-off and restart, still reads right. If the volts never rise after the crank it says CHECK (didn't start, or running without charging) and asks for marks.
- **Crank dip needs fast reads.** It's the lowest volts held for 2 reads no more than 0.6 s apart. `obd_log`'s module volts (~every 2 s) never qualify, so `check` says "cranking dip not measured" on those logs instead of guessing.
- CSV `logs/YYYY-MM-DD_charging.csv` (adds `_HHMM` if it exists): `t_s, wall, batt_V, module_V, rpm`. Blank `rpm`/`module_V` = the computer didn't answer (key off).
- Marks `logs/<log name>_marks.txt`, one line per step start: `label HH:MM:SS`. Labels: `rest key_on crank idle loads rpm2000 end`. `check` also reads guide output lines (`CUE HH:MM:SS <cue text>`) and is case-blind, so hand-written marks work too.
- `check --json`: `steps` (per step `n, median, min, max`, `rpm`), `verdicts` (`battery`, `alternator`, `overcharging`, `wiring`: `status` ok / warn / bad / na and `text`), `verdict` (the printed lines), `notes`.
- Test fixtures (`tests/fixtures/charging/`) are **synthetic**: no weak-battery, weak-alternator or overcharging car has been logged yet. Replace them with real logs when one turns up.

## Reference values: 2012 Ford Fusion 3.0 V6 (`examples/2012-ford-fusion/`)
| Log | Volts | Reading |
|---|---|---|
| `2026-12-01_test_drive.csv` (module_V, engine already running) | 14.3–14.7 V, idle median 14.5 V | healthy charging, no overcharging |
| `2026-11-28_warm_idle_2500.csv` | idle 14.35 V, ~2,500 RPM 14.3 V | healthy |
| `scan_2026-11-28_1127.md`, `scan_2026-12-01_1714.md` (engine running) | ATRV 14.2 / 14.4 V, module 14.35 / 14.48 V | port and computer agree: no wiring loss |
Resting and cranking volts haven't been measured on this car yet (both scans ran with the engine on).
