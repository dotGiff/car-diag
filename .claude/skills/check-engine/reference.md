# check-engine reference

Supports `SKILL.md`. CLAUDE.md "Analysis rules" is the source of truth. If anything here disagrees with it, CLAUDE.md wins: fix this file.
`V=<slug>`, `D=vehicles/$V`. Run everything from the repo root.

## Safety stops (before any test)
| Sign | Action |
|---|---|
| Flashing MIL | Active misfire. Unburned fuel overheats the catalytic converter. No driving except gently to a safe spot. Idle-only tests |
| Temperature gauge high, steam, sweet smell, coolant on the ground | Engine off. Never open a hot radiator or reservoir cap. Test A only once it's cold, with coolant topped up |
| Oil-pressure light, or a knock that rises with RPM | Engine off. Check the oil level. Don't restart until it's understood (OBD can't see oil pressure on most cars) |
| Battery light, dimming lights, under 12.8 V running | Short trips only. The car will die when the battery runs flat. Go to `/charging` |
| Strong raw-fuel smell or dripping fuel | Don't run it. Tow it or fix the leak first |
| Rotten-egg smell plus power loss | The converter may be glowing or clogged. Avoid long idling and hard driving |

## Families
Manufacturer codes (P1xxx, P3xxx) and codes not listed here: look up their meaning for this make yourself (a service-info source, not a forum guess) and map them to the nearest family.
| Codes | Meaning | Usual causes, most common first | First test |
|---|---|---|---|
| P0171 / P0174 | System lean, bank 1 / 2 | vacuum leak, MAF dirty or under-reading, weak fuel pump or filter, exhaust leak before the O2 sensor | B, then `/lean-vacuum` |
| P0172 / P0175 | System rich, bank 1 / 2 | purge stuck open, leaking injector, high fuel pressure, coolant sensor reading cold, MAF over-reading | B with purge columns |
| P2195–P2198 | Upstream O2 stuck lean / rich | the same as lean/rich, so believe it only once trims make sense; then the sensor | B, then λ vs trims |
| P0100–P0104 | MAF circuit / range | dirty element, air leak after the MAF, connector | RAW maf_gps + MAF check |
| P0105–P0109 | MAP circuit / range | loose or cracked sensor, vacuum port, connector | RAW 0x0B vs 0x33 key on (they should match) |
| P0110–P0119, P0125, P0128 | IAT / coolant sensor, slow warm-up | thermostat stuck open (P0128), sensor, connector | A, then `/cooling` |
| P0120–P0124, P2135 | Throttle position | sensor, connector; often an electronic throttle body | RAW 0x11 key on, pedal slowly 0 → 100 |
| P0130–P0167 | O2 sensor circuit, heater, slow response | heater circuit = fuse, wiring or sensor; slow response = an aged sensor or exhaust leak | A (heater), C (response) |
| P0300 | Random or multiple misfire | lean, low fuel pressure, vacuum leak, worn plugs | M6, then B |
| P0301–P0312 | Misfire on cylinder N | coil, plug, injector, compression (in that order) | M6 + swap test (`/misfire`) |
| P0316 | Misfire on startup | cold-start fueling, leaking injector, plugs | A |
| P0201–P0212, P0351–P0362 | Injector / coil circuit | connector, wiring, driver; electrical, not mixture | row 3 |
| P0335 / P0340 / P0016–P0019 | Crank/cam sensor, correlation | sensor or connector; correlation codes = stretched chain or jumped timing | oil check, M6 VVT rows, then a shop |
| P0010–P0025 | VVT actuator / solenoid | low or dirty oil, solenoid, screen | oil check, OEM data |
| P0400–P0409 | EGR flow / circuit | carbon-clogged passages, valve, sensor | RAW 0x2C/0x2D, M6 EGR rows |
| P0420 / P0430 | Catalyst efficiency, bank 1 / 2 | only after lean and misfire are clean: the converter, or an exhaust leak at the downstream sensor | C + M6 0x21/0x22 (`/catalyst`) |
| P0440–P0457 | Evap | `/evap-leak` | (skill) |
| P0500–P0503 | Vehicle speed sensor | sensor, tone ring, ABS module (on newer cars) | C (speed column) |
| P0505–P0507 | Idle control | dirty throttle body, vacuum leak, idle relearn needed | B |
| P0560–P0563, P0620–P0625 | System voltage, generator | battery, alternator, belt, grounds | `/charging` |
| P0600–P0606 | PCM internal | voltage and grounds first; reflash or replace = dealer or shop | escalate |
| P0700–P0799 | Transmission | voltage, speed sensor, fluid level and condition; then OEM data | escalate |
| U0100–U0199 | Lost comms with a module | low voltage, a module asleep or dead, a CAN wiring fault | voltage, then OEM software |

## Freeze frame
python-OBD's freeze-frame helper returns nothing, so read Mode 02 frame 0 raw (key on):
`./diag $V obd_tool raw ATH1 020200 020300 020400 020500 020600 020700 020800 020900 020C00 020D00 021000 021100`
Each reply is `42 <PID> 00 <data>` and decodes like Mode 01 (formulas in `tools/obd_log.py` PIDS). 0x02 = the DTC that stored the frame. 0x03 = loop status: 1 open loop cold, 2 closed, 4 open on load/decel, 8 open with a fault, 16 closed with a fault.
Reading it: coolant below 70 °C means a cold-only fault (test A). Speed above 40 mph at moderate load means it happens under load (test C). Idle at 0 mph is test B. Note the trims in the frame: lean only at idle in the frame points to a leak.

## Tests
**Find the CSV:** every tool prints `Logging ... to <path>` at start. Read that path from the background task's output; don't glob for the newest file (an older one may match first).
**Analysis:** forward-fill the slow PIDs, split into phases by RPM/speed, and report the medians per phase. Total trim = STFT + LTFT, per bank.

**B. Warm idle → 2,500 → idle** (about 5½ min, engine warm, coolant ≥ 85 °C, accessories off):
`./diag $V obd_log warm_idle_2500 330` (`run_in_background: true`). If the first rows show coolant below 85 °C, keep idling and start over.
Cues: handshake "foot ready on the pedal?" Then a background `./diag $V wait <csv> --until 't_s>=120'` (it returns once the CSV's last `t_s` ≥ 120) → **PRESS** "hold about 2,500 RPM". Then `--until 't_s>=180'` → **LET GO**. Check RPM in the log during the hold.
Read: idle vs 2,500 trims and λ per bank, MAF at idle, MAP at idle vs baro (0x33), and the idle-up/fan cycles (MAF doubling for about 5 s: not a leak). `./diag run lean_check trims <log>` does this and names the pattern.

**C. Cruise** (10+ min, 5+ min steady at 45–65 mph; a passenger notes the start and end of the steady part, or use the speed column):
`./diag $V obd_log cruise_drive 1500` (a name containing "drive" reads speed and throttle every row), plus the Monitor tool running `./diag run drive_watch <csv>`. Alerts only in chat. Re-arm Monitor at 30 min.
Read: cruise trims and λ, downstream O2 0.45 V crossings vs upstream activity per bank, coolant holding steady, volts. Optional, driver's choice and only where it's safe and legal: one firm full-throttle pull from about 20 to 50 mph for the MAF check.

**A. Cold start** (after a 6+ h soak): use the **`/cold-start`** skill. It fixes the order (probe → key-on scan → `obd_log cold_start 900 --wait 300 --cue "Logging. Start the engine."` in the background → crank only after the first row) and reads the log with `./diag run cold_check <log> [--warm <warm idle log>]`: start captured?, soak, crank, flare, coolant curve and thermostat, time to closed loop, cold vs warm trims and λ per bank, volts.

**LH. leak_hunt** (warm idle, one spot per spray): `./diag $V leak_hunt 20`.
Cue SPRAY only when the latest row has no `fan-cycle` event (`./diag $V wait <csv> --until 'event!=fan-cycle'`), about 3 s after the cycle ends. A real hit = λ or STFT drops while MAF stays steady. Confirm with a second spray, then rule out drift (tape the joint, press/wiggle, aim away, proximity photo).
**Limitation:** it needs STFT and wideband λ on **both banks** (PIDs 06/08/34/38) and skips every row otherwise. On an inline-4 or a narrowband car it logs nothing. Fallback: `obd_log spray_hunt 1200` in the background and read STFT1 from the CSV tail before and after each spray (a drop of 8 points or more within 2–5 s, MAF steady). Mark each spray with `./diag $V lean_check mark "<spot>"` and read them with `./diag run lean_check spray $D` (`/lean-vacuum` §4).

**M6. Mode 06 after a drive:** `./diag $V obd_tool scan` once the drive is done. Misfire MIDs 0xA2+ give per-cylinder "last/current drive" counts and the 10-cycle average (`./diag run misfire check $D` reads them). Catalyst 0x21/0x22 (lower is better). The VVT and EGR rows show value vs limit. Zeros on a test since a clear = not run yet, not a pass.

**RAW. Extra read-only PIDs** (`./diag $V obd_tool raw ATH1 01xx ...`; most aren't in `obd_log`):
| PID | What | Decode |
|---|---|---|
| 0x03 | Loop status | bits as in Freeze frame |
| 0x0A | Fuel pressure (gauge) | 3·A kPa (rarely supported) |
| 0x22 / 0x23 | Fuel rail pressure | 0.079·(256A+B) kPa / 10·(256A+B) kPa |
| 0x13 or 0x1D | Which O2 sensors exist | bitmap: this tells you which of 0x14–0x1B is bank 2 sensor 1 |
| 0x14–0x1B | Narrowband O2 voltage | A/200 V (upstream on cars without wideband) |
| 0x1F | Run time since start | 256A+B s |
| 0x2C / 0x2D | EGR commanded / error | 100A/255 % / 100A/128 − 100 % |
| 0x46 | Ambient air temperature | A − 40 °C |

## MAF sanity check (rule of thumb, label it approximate)
Expected airflow (g/s) ≈ VE × displacement(L) × RPM / 120 × MAP(kPa) / (0.287 × IAT(K)).
Use it on the full-throttle pull from test C, where a healthy naturally aspirated engine shows VE ≈ 0.75–0.95. Measured MAF well under that (VE below about 0.65) with normal MAP → the MAF is under-reading, or air is getting in after it. Not valid for turbo engines.
At idle, the same ratio coming out low supports "air entering after the MAF" (a vacuum leak) more than a bad MAF.

## Symptoms (no codes)
Check Mode 07 pending codes and near-limit Mode 06 rows first. They often show the fault before the light comes on.
| Symptom | Path |
|---|---|
| Rough idle, idle hunting | B + M6 misfire counts; then `/lean-vacuum` if trims are lean at idle |
| Stalls at low RPM or coming to a stop | B with purge columns (purge stuck open = rich at idle); idle control; a vacuum leak |
| Hesitation or stumble under load | C with a firm acceleration; lean at load = fuel or MAF; M6 misfire after the drive |
| Hard start, cold only | A; leaking injector or coolant sensor |
| Hard start, hot only | A after a hot soak (same logger); fuel pressure bleed-down = gauge or shop |
| Poor mpg | C trims (rich?); A coolant (thermostat stuck open?) |
| Temperature gauge climbing | Safety stops; C with drive_watch (coolant_max alert); `/cooling` |
| No or weak cabin heat, gauge drops on the highway | `/cooling` (thermostat stuck open vs heater core) |
| No start / no crank | Not OBD-first: battery volts via probe, then `/charging` (resting volts, crank dip), then a shop or a starter/battery test at a parts store |

## Escalation (what standard OBD can't reach)
- **OEM-level software** (read the exported report): FORScan (Ford/Mazda/Lincoln, Windows), Techstream (Toyota/Lexus), VCDS or OBDeleven (VW/Audi), or a bidirectional scan tool for others. Use it for ABS, BCM, SRS and TCM codes, Mode 22 live data, relearns and actuator tests. Actuator tests run only when the owner explicitly asks.
- **Loaner tools** from parts stores: fuel pressure gauge, compression tester, vacuum gauge. Say that they need a helper or a deposit.
- **Shop:** smoke test (about $100–150; intake and evap in one visit), leak-down test, scope work, internal transmission, timing chain, anything with airbags.

## Tool gaps (as of 2026-12-01)
1. `leak_hunt` needs wideband λ and STFT on both banks; on single-bank or narrowband cars it logs nothing. Fallback since 2026-12-01: `obd_log spray_hunt` + `lean_check mark` + `lean_check spray` (`/lean-vacuum`).
2. `obd_log` doesn't log narrowband upstream O2 (0x14/0x18), fuel pressure (0x0A/0x22/0x23), EGR (0x2C/0x2D) or ambient (0x46). Loop status (0x03 `fuel_sys`) and run time (0x1F `run_s`) are logged every 4th row since 2026-12-01. Volts come every 4th row, so there's no cranking-voltage test in `obd_log`; `charging log` (the `/charging` skill) reads volts fast enough for one.
3. `obd_tool scan`'s freeze-frame section uses python-OBD and prints `None`. Mode 02 has to be read and decoded by hand.
4. Test B has `lean_check trims` (since 2026-12-01); test A has `cold_check`; `drive_watch` covers drives.
5. No tool diffs codes against the last scan.
6. No live per-cylinder misfire or relative compression: those need Mode 22 data no make profile here declares (OEM software) or a scope. Mode 06 updates once per drive.
7. `obd_log --watch` loops until it's killed and holds the port.
