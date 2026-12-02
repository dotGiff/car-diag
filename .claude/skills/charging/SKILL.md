---
name: charging
description: Battery and alternator test over OBD-II with spoken steps: key-off resting volts, cranking dip, idle, idle with loads on, 2,000 RPM, each logged and labeled, then a battery / alternator / overcharging / wiring verdict with plain thresholds. Also an optional parasitic-drain check with a multimeter. Use for "battery light", "dead battery", "won't crank", "slow crank", "battery keeps dying", "dim or flickering lights", "alternator", "charging", "is my battery bad", P0560–P0563, P0620–P0625, P2503/P2504, U-codes with low voltage, or when /check-engine or a cold start shows volts under 13.2 or over 15.
---

# charging: battery, alternator, wiring, one guided run

Run from the repo root. `V=<slug>`, `D=vehicles/$V`. Thresholds, codes, the drain procedure and the data formats are in `reference.md` beside this file.
The whole test takes about 5 minutes. No tools needed. **The optional drain check (§6) needs a digital multimeter with a 10 A range**: say so up front.

## Rules for this whole skill
- **Read-only.** The logger sends only `ATRV` (adapter volts) and Mode 01 (`0C` RPM, `42` module volts). No clears, no actuator tests.
- **One process owns the serial port.** Order: probe → (scan) → `charging log` in the background. While it runs, no probe/scan/raw. `charging guide`, `charging check`, `wait` and `tail` only read files.
- **Safety:** outdoors or garage door wide open, parking brake on, in Park (manual: neutral). Hands, hair and sleeves away from the belt and fan. **Battery light on with dimming lights, a hot or swollen battery, a rotten-egg smell, or volts over 15.5 V** → engine off, don't drive far (reference §Safety).
- **Cues are spoken AND written.** `charging guide` speaks each step (it follows `./diag voice`). Post the whole step list in chat before it starts, so the owner can follow with voice off.
- **Phone-readable:** `Found:` (≤ 2 lines, volts in plain words), `Next:` (one action), `After that:` (one line).
- **No parts from one reading.** A battery verdict wants a charge and a free load test at a parts store first; an alternator verdict wants the belt and cables checked first.

## 1. Intake (one message)
- **Which car?** `./diag list`, read `$D/profile.md`. **Odometer** from the owner. **What changed since last session?**
- **Symptom:** battery light, slow or no crank, dies overnight, dim/flickering lights, a whine or squeal, a jump start lately?
- **When was it last driven or charged?** Under ~1 hour = surface charge: resting volts read high. Best: parked 1+ hour. Otherwise switch the headlights on for 1 minute, then off, before the test.
- **Battery age** (date sticker on the case) and **any jump-starts or new battery** lately.
- Doors and hood: hood open is fine; doors shut, everything off.
- **Bring this:** send `./diag run brief charging` before §2 (and `./diag run brief charging-drain` if the battery dies overnight).

## 2. Connect (key off)
1. Adapter in, USB in. `./diag $V obd_tool probe`: the `Battery voltage` line is a first resting reading.
2. Codes: if there's a light or a charging code, key ON engine OFF and `./diag $V obd_tool scan` (it exits and frees the port). VIN must match the profile. Then **key OFF** again.
3. Won't crank at all? Read probe volts. Under 12.0 V: charge or jump it first (reference §No crank), then come back.

## 3. Run the guided test
1. Key OFF. Background (`run_in_background: true`): `./diag $V charging log 600`
   It reads adapter volts several times a second even with the key off, and RPM + module volts once the computer answers.
   **Older cars (K-line / J1850, roughly pre-2008):** it falls back to one PID per request, which is slower. If it prints "engine computer answers but not with RPM or volts on this car's protocol", the guide can't see key-on or the start: skip `charging guide`, cue each step in chat yourself and write the marks file by hand (`rest HH:MM:SS`, one line per step, reference §Data). Battery volts (ATRV) still log on every car.
2. Background: `./diag $V wait "logs/*charging*.csv" --active --until 't_s>=1' --timeout 120`. When it returns, post the steps in chat:
   **Charging test (about 5 min). Follow the voice:**
   1. Key off, everything off, hands off 30 s.
   2. Key on, engine off.
   3. Start the engine.
   4. Idle 60 s, lights, fan and A/C off.
   5. Headlights on high beam, blower on full, rear defrost on (60 s).
   6. Keep them on, hold 2,000 RPM 30 s.
   7. Let go, everything off.
3. Background: `./diag $V charging guide`. It speaks each step, waits for the car where it must (key on, engine started, 2,000 RPM reached) and writes `logs/<log>_marks.txt` (`label HH:MM:SS`). If it prints `STOPPED at ...`, ask what happened (no start = the finding: go to §5; `STOPPED at rpm2000` = couldn't hold 1,800+ RPM for 90 s, or the logger stopped writing).
4. When the guide finishes ("Test done"), stop the logger task (TaskStop or kill its PID; never `pkill -f`).

## 4. Read it
`./diag run charging check $D` (newest `logs/*charging*.csv` and its marks; `--json` for numbers). It prints one line each:
- **Battery:** resting volts (key off) and the cranking dip. BAD on the dip with fine resting volts adds "clean and tighten both battery terminals" (on this line, since Wiring isn't printed when only port volts were logged).
- **Alternator:** idle, loaded idle, 2,000 RPM with loads; "NOT CHARGING" when running volts are no higher than resting.
- **Overcharging:** any running step over 15.0 V.
- **Wiring:** OBD-port volts vs computer volts, when both were read.
Send `Found / Next / After that`. Any other `obd_log` CSV works too (no marks: it infers rest, crank, idle and ~2,000 RPM; running volts only when the volts are `module_V`, which `obd_log` reads every ~2 s, too slow for the crank dip).

## 5. What it points to (cheapest first)
| Verdict | Next |
|---|---|
| Battery CHECK/BAD, resting low | Charge it fully (charger or a 30+ min drive), rest 1 h, rerun. Still low or crank dip under 9.6 V → free load test at a parts store; then a battery (check size/group and terminal layout for this car) |
| Battery BAD on crank only, resting fine | Clean and tighten both terminals and the ground strap, rerun. Then the load test. Slow crank with good volts → starter or cables (shop or a voltage-drop test, reference §Wiring) |
| Battery keeps dying, test all OK | Parasitic drain (§6), or short trips that never recharge it |
| Alternator BAD / NOT CHARGING | Belt: present, tight, not glazed, no squeal with loads on. Alternator fuse/fusible link and the plug on the alternator. Then a free on-car alternator test at a parts store |
| Loaded idle CHECK only (12.6–13.0 V), 2,000 RPM fine | Often normal for a small alternator at idle with every load on. Note it; worry only if the battery runs down |
| Overcharging BAD | Regulator (inside the alternator on most cars). Short drives only until fixed; the battery may already be damaged (load test it) |
| Wiring CHECK | Voltage-drop test with a multimeter (reference §Wiring), or a shop |
Charging codes with a clean test → intermittent: recheck after a long drive (`obd_log` with `drive_watch`, which alerts on volts), and look at the alternator plug and grounds.

Part named → **`/parts`**: `./diag $V parts gate` first, then part numbers, approximate prices and stock, each with its source.

## 6. Optional: parasitic drain (needs a multimeter with a 10 A range)
Send `./diag run brief charging-drain` first if you haven't.
For "battery dies after a day or two" with a healthy test. Follow reference §Drain step by step: modules must fall asleep first (20–60 min), and opening a door or turning the key with the meter on 10 A can blow the meter's fuse. Under 50 mA is normal; over 100 mA is a drain: pull fuses one at a time to find the circuit.

## 7. After a repair
Rerun the same test (§3–§4) and compare with the first one. Clear codes only with the owner's OK this session (`obd_tool clear --yes`). A new battery may need a battery-monitor reset on some cars (Ford BMS, BMW registration): that's OEM software (FORScan) or a shop.

## 8. Write-up
Owned car: `$D/reports/YYYY-MM-DD_report.md` (symptom, battery age, the four verdict lines, next action). Profile **Baselines**: resting V, crank dip, idle / loaded / 2,000 RPM volts. `repair-log.csv` only if work was done (odometer from the owner). `devlog/YYYY-MM-DD.md`: did the guide's waits match what the owner did, and did the verdict hold up.
