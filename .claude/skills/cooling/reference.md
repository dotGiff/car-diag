# cooling reference

Supports `SKILL.md`. CLAUDE.md "Analysis rules" is the source of truth; if this file disagrees, CLAUDE.md wins: fix this file. `tools/cooling_check.py` applies the numbers marked *. The warm-up curve (rate, time to 85 °C, plateau) comes from `tools/cold_check.py` (`coolant_curve`), so `/cold-start` and this skill judge it the same way.

## Columns used (`obd_log`)
`coolant_C` (PID 0x05) and `rpm`, `maf_gps` every row; `iat_C`, `load_pct`, `module_V` about 1 row in 4, forward-filled; `speed_kph` every row when the test name has "drive" in it. OBD can't see the fan, the thermostat position or the coolant level: they're inferred from the coolant curve and airflow.

## Thresholds
| Item | Normal | Flag |
|---|---|---|
| Sensor at key-on after 6+ h* | coolant within 8 °C of intake air | coolant more than 8 °C **colder** than intake air: a **check** only, unless `--soak-hours` (6+) or `--ambient` is given, because sun on the car or a hot afternoon can make intake air read high; with either it's a sensor verdict (reads cold). More than 8 °C warmer after a known 6+ h soak = reads hot. `--ambient` names which sensor is off; when outside air sides with the coolant reading, the intake-air sensor is the suspect and the cooling verdicts stand |
| Sensor values* | moves smoothly | −40 °C = open circuit; 130 °C+ = shorted; a 10 °C+ jump within 3 s = connector/wiring; no change over 5+ min of running below 80 °C = stuck |
| Warm-up rate* at idle | about 3–8 °C/min early | under 1.5 °C/min with no plateau yet = cold day or thermostat opening early |
| Thermostat plateau* | reaches 85 °C, then holds 85–105 °C (185–221 °F) | levels off under 80 °C after 8+ min parked = likely stuck open (not when the same log later reaches 85 °C and holds 80 °C+: that's a slow parked warm-up); falls 3 °C+ to under 80 °C at 40+ mph for 2+ min, or never reaches 80 °C in 10 min including 2 min at 40+ mph = stuck open (confirmed) |
| Fan at parked warm idle* (2+ min at 85 °C+) | rises to 100 °C+ (most fans switch at ~100–108 °C), falls back 2 °C+ (fan on), repeats | over 105 °C for 60 s+, or 108 °C+, with no fall = fan not cycling (a brief 105–108 °C peak as the log ends = not judged, keep idling); held under 100 °C = fan not needed yet (can't judge). Small swings below 100 °C (e.g. 93 ↔ 91) are the thermostat hunting, not the fan. Each parked stop is judged on its own, after its last fan cycle: one dead stop = not cycling (intermittent if another stop cycled). In a stop that already cycled, the tail counts as dead only if it peaks 1 °C+ above the earlier cycles or stays over 105 °C twice as long as the longest earlier rise; a log ending partway up a normal rise = not judged at the end. Idle runs split by a rev blip or a short gap (≤ 30 s, no driving) are one stop |
| Gaps* | — | a step of 10 s+ between rows is missing data: it never counts as time over 105 °C (fan, per-stop and load sums) |
| Idle-ups* | MAF up 25%+ for a few seconds (fan or A/C load), as in `leak_hunt`'s `fan-cycle` | supporting evidence only: none at all while hot fits a dead fan |
| Under load* (30+ mph; 40%+ load) and parked | under 105 °C; parked peaks of 105–110 °C while the fan cycles are normal on engines whose fan switches at 105–108 °C | running hot = 30+ s over 105 °C at speed, or 60+ s over 105 °C parked outside a stop where the fan cycled (only the falling stretch right after a stop is exempt at speed; any rise or a 30 s plateau ends it); over 110 °C (230 °F) = overheating, stop (always) |
| Where it's hot* | — | hot parked only = airflow at a stop (fan, blocked radiator fins); hot at speed only = coolant level, radiator flow, water pump |
| `drive_watch` alert | — | 108 °C live during the drive |

## Patterns
| Data | Points to |
|---|---|
| Slow warm-up, levels in the 60s–70s °C, drops at cruise, P0128, weak heat on the highway | Thermostat stuck open |
| Warms fine, holds 90s °C at speed, climbs past 105 °C parked with no fall | Fan (fuse, relay, connector, motor) |
| Fine parked, hot climbing a hill or at highway speed | Low coolant, radiator clogged inside, water pump, (rarely) head gasket |
| Hot everywhere, fast, no plateau | Low coolant / air pocket, thermostat stuck shut, head gasket |
| Coolant reads colder than the air after a soak, or −40 °C, or jumps | Coolant sensor or its wiring (P0116/P0117/P0118), not the cooling system |
| Normal coolant curve, no cabin heat | Heater core flow (air, clog), blend door: not the thermostat |
| OBD normal, dash gauge high/low | Gauge, its own sender, or the cluster. Many dash gauges sit mid-scale across a wide range on purpose; OBD is the truer number |

## Reference case: 2012 Ford Fusion 3.0 V6, 2026-12-01 test drive (healthy)
`examples/2012-ford-fusion/logs/2026-12-01_test_drive.csv` (trimmed copy: `tests/fixtures/cooling/healthy_drive_fusion.csv`). `./diag run cooling_check examples/2012-ford-fusion/logs/2026-12-01_test_drive.csv`:
- Sensor plausible (no key-on rows, so no soak check; the reading moved smoothly 71–103 °C).
- Thermostat OK: 71 → 85 °C in 2.0 min (the engine was already running at the first row), then held 96–102 °C.
- Fan not judged: only ~80 s parked warm. The full test ends with 10 min parked at idle.
- Under load: 95–102 °C at speed, peak 103 °C (217 °F). Normal.

## Synthetic fixtures (no real faulty car yet)
`tests/fixtures/cooling/make_fixtures.py` builds them; each file name ends in `_synthetic`:
- `healthy_cold_fan`: soaked key-on (coolant = intake air), ~7 °C/min warm-up, holds ~92 °C, fan cycles 101 ↔ 96 °C three times.
- `stuck_open`: levels at 71 °C parked, falls to 61 °C at 60 mph.
- `dead_fan`: holds 93 °C at 50 mph, parked climbs to 112 °C with no fall and no idle-ups.
- `bad_sensor`: after a soak the coolant reads −8 °C with intake air at 14 °C.
Replace them with real logs when a car with one of these faults comes through (keep the file names' meaning).
