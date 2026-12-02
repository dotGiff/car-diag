# Fusion OBD Diagnostic Runbook (for Claude Code)

You are helping the owner diagnose their **2012 Ford Fusion SE, 3.0L V6 Duratec (flex fuel), automatic, VIN `3FAHP0HG5CR******`**, using an **OBDLink EX** USB adapter connected to his computer. Follow this document in order. It contains the vehicle history, known baselines, safety rules, the data collection procedure, and the analysis rules.

---

## 0. Ground rules (read first)

1. **Read-only by default.** Read codes, freeze frame, Mode 06, and live data. **Do not clear codes, run actuator tests, or send any programming, configuration, or module-reset commands** unless the owner explicitly asks in this session.
   - Clearing codes resets all readiness monitors (this sets Ford P1000) and erases the history we rely on. Only clear once, after a repair, with the owner's approval.
2. **Never send commands you don't understand.** Stick to standard OBD-II modes 01, 02, 03, 06, 07, 09, 0A, plus ELM/STN `AT`/`ST` informational commands. Don't experiment with Mode 22/UDS writes.
3. **Safety while driving:** The driver must not operate the laptop while driving. For driving captures, start the logger before they drive and stop it after he parks, or have a passenger run it.
4. **Running engine:** only outdoors or in a well-ventilated space.
5. **Communication style (the owner's stated preferences from past sessions):**
   - Ask **what has changed since the last session** (parts replaced, codes cleared, miles driven) before diagnosing.
   - Give **one clear next action**, then a short "after that" line. Avoid long option trees.
   - **Don't recommend buying parts until the data supports it.**
   - Convert hex and raw values into real units and explain them in plain language.
   - Look up specifics yourself (bank layout, specs) instead of telling the owner to "find a diagram."
   - If a step needs special tools, a helper, or a shop, say so up front and offer the simplest alternative.

---

## 1. Hardware and connection

- **Adapter:** OBDLink EX (USB, STN-based, ELM327-command compatible; also works with FORScan for Ford-enhanced data).
- **Port:** macOS `/dev/tty.usbserial-*` or `/dev/cu.usbserial-*`; Linux `/dev/ttyUSB0`; Windows `COMx`. Detect it. Don't hardcode.
- **Library:** use `python-OBD` (`pip install obd`) where it supports the command. Fall back to raw serial (`pyserial`) for anything it lacks, such as Mode 0A permanent DTCs or full Mode 06 decoding.
- **Protocol:** this car uses **ISO 15765-4 CAN, 11-bit, 500 kbps**. Auto-detect (`ATSP0`) is fine.

**Connection check (do this every session):**
1. `ATZ`, `ATE0`, `ATL0`, `ATS0`, `ATH1` (headers on, so responses from multiple ECUs can be told apart)
2. `ATI` / `STI` for adapter ID, and `ATRV` for battery voltage at the port. Expect about 12.4–12.7V with the engine off and 13.5–14.5V running.
3. Mode 09 PID 02 (VIN) must equal `3FAHP0HG5CR******`. Stop if it doesn't.
4. Record the **odometer reading from the owner**. It isn't available over standard OBD, so ask them.

---

## 2. Vehicle history (context you need)

| Date (2026) | What happened |
|---|---|
| Early Oct | Bought with rough running, an evap leak, stalling at low RPM, and codes cleared by the seller. P2196, permanent P0430. |
| Oct | **Replaced the purge valve** (it was stuck open). Stalling stopped. New air filter. |
| Oct | **New spark plugs**, upper intake removed and reinstalled, oil change. |
| Oct | Repaired the purge line quick-connect and the purge valve electrical connector, which were missing their locking clips. |
| Oct 20 | Swap test: **cylinder 2's plug moved to cylinder 4, its coil to cylinder 5.** Later Mode 06 showed 0 misfires on 4 and 5, so **the plug and coil are ruled out for cylinder 2.** |
| Oct 24 | Live data showed a **large vacuum leak**: about +44% total fuel trim at idle and about 0% at 2,500 RPM, with idle MAF around 1.3 g/s. |
| Oct 24–28 | Found the **MAP sensor (6E5A-9F479-BB) missing its retaining bolt**. Installed a bolt. The car drove better. |
| Before Nov | **Battery replaced.** |
| Nov 6 | Codes after weeks of commuting: confirmed **P0430, P0457, P2195, P0300, P0316, P1000**; pending **P0430, P0457**; permanent **P0455, P0430, P0457**; ABS **B1676** (stored, battery voltage; likely from the old battery or the swap). |

**Open questions this runbook should answer:**
1. Is there **still a vacuum leak** (P2195 bank 1 lean, P0300, P0316 startup misfire)?
2. Is **cylinder 2** still the only misfiring cylinder? If so, is it the injector or compression?
3. Is the **bank 2 catalytic converter** really failing, or is it being pushed over the line by misfires or lean running?
4. Where is the **evap leak** (P0457 "cap loose," on a capless filler)?

---

## 3. Known baselines

**Mode 06: bank 2 catalyst (MID 0x22, TID 0x80); lower is better**

| Date | Value | Limit | Result |
|---|---|---|---|
| Oct 24 | 0.379 | 0.449 | Pass |
| Oct 28 | 0.453 | 0.449 | **Fail (about 1% over)** |

**Bank 1 catalyst (MID 0x21)** scored about 0.10–0.13 when converted: healthy.

**Mode 06 misfire, cylinder 2 (MID 0xA3):** Oct 24 had a 10-cycle average of 15 counts. Oct 28 had 22 counts on the current cycle. All other cylinders showed 0.

**Freeze frame for P2195 (Oct 24, before the MAP fix):** warm idle at 700 RPM; STFT +38% on both banks; LTFT +6%; MAF 2.29 g/s; MAP 32 kPa against a barometric 86 kPa (high altitude, so roughly 86 kPa is atmospheric); bank 1 wideband λ 1.196; bank 2 λ 1.043; both downstream O2 sensors around 0.02–0.04V.

**Live log (Oct 24, before the MAP fix):**

| Condition | LTFT | STFT | MAF |
|---|---|---|---|
| Warm idle | +27% | +15–19% | 1.3 g/s |
| ~2,500 RPM | +4–6% | −5 to +1% | 10–14 g/s |

The bank 1 downstream O2 sensor stayed at 0.01–0.04V the whole time, even when bank 2's downstream read 0.7–0.9V. That's unexplained. It could be an exhaust leak near the bank 1 sensors, or wiring.

**Engine facts:**
- Ford convention on this V6 is **cylinders 1–3 = bank 1, cylinders 4–6 = bank 2**, so **cylinder 2 is on bank 1**. Confirm against a factory diagram if you have one, and tell the owner which physical side of the engine bank 1 is on.
- The upstream O2 sensors are **wideband** (report λ and current, PIDs 0x34/0x38). The downstream sensors are **narrowband** (voltage, PIDs 0x15/0x19).
- The front catalytic converters are built into the exhaust manifolds.
- The fuel is flex fuel. Alcohol content was about 12% (normal E10).

---

## 4. Procedure, in order

### Step 1: Code snapshot (engine off, key on)
Read and save to `scans/YYYY-MM-DD_codes.json`:
- **Mode 03**: confirmed/stored DTCs
- **Mode 07**: pending DTCs
- **Mode 0A**: permanent DTCs (raw command `0A` if python-OBD lacks it)
- **Mode 01 PID 01**: MIL status, DTC count, readiness monitors (catalyst, evap, O2, O2 heater, EGR/VVT, misfire, fuel, components). List the incomplete ones.

Compare with the Nov 6 baseline in section 2. Report **what's new, what's gone, and what changed type** (for example, pending → confirmed).

### Step 2: Freeze frame (Mode 02)
Read freeze frame frame 0. Report the DTC that stored it, RPM, load, coolant temperature (**cold vs warm** matters: P0316 is a startup misfire), STFT/LTFT for both banks, MAF, MAP, wideband λ for both banks, and run time since start.

### Step 3: Mode 06 test results
Read every supported MID (query `0600`, `0620`, `0640`, and so on, to get the supported-MID bitmaps). For each CAN response, parse each 9-byte record as:
`[MID][TID][Unit/Scaling ID][Value hi lo][Min hi lo][Max hi lo]`
and apply the **SAE J1979 Unit and Scaling ID table** to convert values to real units. Don't report raw hex.

Report at least:
- **Catalyst:** MID 0x21 (bank 1) and 0x22 (bank 2). Give the value, limit, pass/fail, and the trend against section 3.
- **Misfire:** MIDs 0xA2–0xA7 (cylinders 1–6). Give per-cylinder counts for the current cycle and the 10-cycle average (TIDs 0x0B and 0x0C), plus the general misfire MID 0xA1.
- **Evap:** MIDs 0x3A (0.090" test), 0x3C (0.020" test), 0x3D (purge flow). Say whether each is complete, passed, or failed.
- **O2 sensors:** MIDs 0x01, 0x02, 0x05, 0x06. Flag any failures.

### Step 4: Live data captures
Write a logger that polls these Mode 01 PIDs at the fastest stable rate (target 2–5 Hz total) and writes CSV with a timestamp column to `logs/YYYY-MM-DD_<test>.csv`:

`04` load, `05` coolant temp, `06` STFT1, `07` LTFT1, `08` STFT2, `09` LTFT2, `0B` MAP, `0C` RPM, `0D` speed, `0E` timing, `0F` IAT, `10` MAF, `11` throttle, `15` O2 B1S2 V, `19` O2 B2S2 V, `2E` commanded purge, `2F` fuel level, `32` evap vapor pressure, `33` baro, `34` WR O2 B1S1 (λ, current), `38` WR O2 B2S1 (λ, current), `3C` cat temp B1, `3D` cat temp B2, `42` module voltage, `44` commanded λ.

Prioritize RPM, MAF, the four trims, λ B1S1, λ B2S1, and the two downstream O2 sensors if bandwidth is tight.

Run these tests, prompting the owner at each stage:

| Test | How | Purpose |
|---|---|---|
| **A. Cold start** | Engine sat for 6+ hours. Start the logger, then start the engine. Log 3 minutes at idle. | P0316 startup misfire, cold-start leaks, open- vs closed-loop behavior |
| **B. Warm idle → 2,500 → idle** | Fully warm (coolant ≥ 85°C). 2 min idle, 60 s held at ~2,500 RPM, 2 min idle. | Vacuum leak vs MAF vs fuel delivery |
| **C. Cruise** | Logger running, the owner drives 10+ min including a steady 45–65 mph stretch. Stop the logger after parking. | Catalytic converter health, lean under load |

### Step 5: Analyze (rules below), then report

---

## 5. Analysis rules

### Fuel trims
- **Total trim per bank = STFT + LTFT.** Normal is within about ±10%. Above +15% is a significant lean correction.
- **High at idle, near normal at 2,500 / cruise → vacuum leak** (unmetered air matters most at low airflow). Check first: the MAP sensor seal and bolt (previous leak), the upper intake gasket (removed twice), PCV hose, brake booster hose, and the purge line connection at the intake.
- **High everywhere, worse under load → fuel delivery** (weak pump, filter, regulator) or a **MAF that under-reads**.
- **Both banks equal** → shared cause (intake plenum, MAF, fuel pressure). **One bank leaner** → bank-specific cause (injector(s), runner/port leak, exhaust leak ahead of that bank's upstream sensor).
- If freeze frame shows "fault with at least one O2 sensor, may be using single sensor," the PCM may be applying the same trim to both banks. Use λ readings, not trims, to compare the banks.

### MAF sanity check
- Warm idle on this 3.0L at about 700 RPM: roughly **2.5–4 g/s** is plausible (rule of thumb, not a factory spec). Noticeably lower with high positive trims means air is bypassing the MAF (a leak). If it's low **with** normal trims, the MAF may be under-reading. Suggest cleaning it with MAF cleaner.

### Wideband upstream sensors (λ)
- In closed loop they should hover around **1.00** (about 0.97–1.03).
- λ consistently above 1.05 while trims are maxed means the engine **really is lean**. Find the cause rather than replacing the sensor.
- λ above 1.05 on **only one bank** with normal trims on the other: suspect an exhaust leak ahead of that sensor, or a bank-specific fuel problem.

### Downstream O2 and catalytic converter
- In steady cruise with a healthy converter, the downstream sensor holds fairly **steady around 0.6–0.8V**. If it **switches rapidly** and tracks the upstream behavior, the converter isn't storing oxygen.
- **Bank 1 downstream pinned at 0.01–0.04V while bank 2's reads normally:** report it. Possible causes are an exhaust leak near the bank 1 sensors, a sensor or wiring fault, or bank 1 really running lean.
- **Don't recommend a converter until misfires and lean running are fixed.** Misfires send unburned fuel into the exhaust and quickly damage a new converter. Once those are fixed, if MID 0x22 stays above 0.449 over several drive cycles, recommend a quality EPA-compliant bank 2 manifold converter (the owner's state doesn't require CARB-certified).

### Misfire / cylinder 2
- If cylinder 2 is still the only cylinder with counts: the plug and coil are already ruled out (section 2). Remaining causes, cheapest test first:
  1. **Vacuum leak at the cylinder 2 runner/port.** Check whether test B shows a leak pattern.
  2. **Cylinder 2 injector** (partly clogged or weak spray). Suggest a PEA injector cleaner tank first (about $10). Then an injector swap with another cylinder: if the misfire moves, replace that injector.
  3. **Compression** on cylinder 2 (free AutoZone loaner gauge). Within about 10–15% of the other cylinders is OK.
- If misfires are **spread across cylinders**, think lean mixture (leak or fuel delivery), not a single cylinder fault.
- P0316 alone (startup) with a clean warm run points to cold-start leaks or an injector problem. Use test A.

### Evap (P0457 / P0455)
- Standard OBD can't actively test the evap system. Report the Mode 06 evap results and vapor pressure behavior (PID 0x32) during purge.
- Physical next steps, in order: clean the **Easy Fuel capless filler** (push the Ford funnel in and out about 10 times, wipe the flap, no lubricants); if P0457 returns, a **smoke test** (shop, about $100–150) or a capless filler neck replacement (about $70–200).
- The evap monitor usually runs after an **overnight cold soak** with the fuel tank between ¼ and ¾ full.

### Ford-enhanced data
- Standard OBD covers most of this. For Ford-specific module codes (ABS, BCM), Ford Mode 22 PIDs, or self-tests, recommend the owner run **FORScan** (Windows, works with the OBDLink EX) and export its report for you to read. Don't send Mode 22 / UDS requests yourself unless the owner asks and you're sure the command is read-only.

---

## 6. Report format (every session)

Write `reports/YYYY-MM-DD_report.md` and summarize it in chat:

1. **What changed since last time:** from the owner, plus the code diff.
2. **Codes:** confirmed, pending, permanent, readiness status.
3. **Key findings:** 3–6 bullets, each with the number that supports it (for example, "Bank 1 total trim +31% at idle, +3% at 2,500 → vacuum leak pattern").
4. **Most likely cause(s)**, with a confidence level.
5. **One next action:** what to do, what tools it needs, estimated cost, and difficulty.
6. **After that:** one line.
7. **Shop-only or hard items:** called out plainly.

Also append a row to `repair-log.csv`: `date, odometer, work_done, codes_before, codes_after, parts_cost, notes`. Create the file if it doesn't exist. Ask the owner for any field you don't know. Never guess the odometer.
