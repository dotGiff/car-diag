# 2012 Ford Fusion SE: vehicle profile

## Identity
- **2012 Ford Fusion SE, 3.0L V6 Duratec (flex fuel), automatic**
- **VIN `3FAHP0HG5CR******`** (verified over OBD 2026-11-28)
- Protocol: ISO 15765-4 CAN, 11-bit, 500 kbps. Engine ECU replies at `7E8`.
- Owner location: high altitude (barometric pressure about 86 kPa); the owner's state doesn't require CARB-certified parts.

## Engine facts
- **Bank 1 = rear bank (cylinders 1–3, firewall side). Bank 2 = front bank (cylinders 4–6, radiator side).** Cylinder 2 is on bank 1.
- Upstream O2 sensors are **wideband** (λ + current, PIDs 0x34 B1S1 / 0x38 B2S1). Downstream sensors are **narrowband** (0x15 / 0x19).
- The front catalytic converters are **built into the exhaust manifolds.**
- **Composite upper intake** with **captive bolts**: they stay in the plastic manifold and lift about 1 cm but can't be pulled out with the intake installed.
- Capless "Easy Fuel" filler. Clean it with the Ford funnel (push it in and out about 10 times, no lubricants).
- Warm idle is about 680–700 RPM with MAF about 2.1 g/s. A rule-of-thumb plausible range for this engine is 2.5–4 g/s.
- Idle-up cycle every ~33–43 s when hot: MAF 2 → 4 g/s, RPM to about 790 for about 5 s (likely the radiator fan).
- Alcohol content measured about 12% (normal E10).

## History
| Date (2026) | Odometer | What happened |
|---|---|---|
| Early Oct | — | Bought with rough running, an evap leak, stalling at low RPM, and codes cleared by the seller. P2196, permanent P0430. |
| Oct | — | Purge valve replaced (stuck open), which stopped the stalling. New air filter. |
| Oct | — | New spark plugs. Upper intake removed and reinstalled (first time). Oil change. |
| Oct | — | Purge line quick-connect and purge valve connector repaired (locking clips were missing). |
| Oct 20 | — | Swap test: cylinder 2's plug moved to cylinder 4, its coil to cylinder 5. Plug and coil ruled out for cylinder 2. |
| Oct 24 | — | Live data showed a large vacuum leak (+44% total trim at idle, about 0% at 2,500). |
| Oct 24–28 | — | MAP sensor (6E5A-9F479-BB) found missing its retaining bolt. Bolt installed. |
| Before Nov | — | Battery replaced. |
| Nov 6 | (BlueDriver showed 160,850, entered manually and unreliable) | Confirmed P0430, P0457, P2195, P0300, P0316, P1000. Pending P0430, P0457. Permanent P0455, P0430, P0457. ABS B1676. |
| Nov 28 | 162,017 | First OBDLink EX session: scan, test B, cruise, leak hunt. Leak found at the upper intake corner bolt. See `reports/2026-11-28_report.md`. |
| Dec 1 | 162,205 | 40-min test drive logged and graded as a used-car purchase: idle +41/+26%, cruise +5/−1%, B2 cat 0.547 fail, no misfires. See `reports/2026-12-01_report.md`. |

## Baselines
**Mode 06 catalyst, bank 2 (MID 0x22; lower is better, limit 0.449):** Oct 24 0.379 pass → Oct 28 0.453 fail → Nov 28 0.578 fail → **Dec 1 0.547 fail**. Bank 1 (MID 0x21): about 0.10–0.13, healthy (0.117 on Nov 28).

**Fuel trims (total = STFT + LTFT):**
| Date | Warm idle B1 / B2 | 2,500 RPM B1 / B2 | Cruise B1 / B2 |
|---|---|---|---|
| Oct 24 (before the MAP bolt) | about +44% both | about 0% | — |
| Nov 28 | +24 to +32% / +28 to +30% (test B). Later at hot idle: **STFT1 pinned at +53%, λ1 1.11–1.14** / λ2 about 1.00 | +2% / +3% | +5% / −0.5% |

**Downstream O2 at steady cruise (Nov 28):** crossings of 0.45 V in 750 samples: B1 81, **B2 264** (bank 2 converter weak). The bank 1 downstream sensor reads normally now (0.55–0.83 V). The old 0.01–0.04 V stuck reading is gone.

## Current status (2026-12-01, 162,205 mi)
- **Codes (cleared 2026-12-01 at owner request, no repair):** stored and pending now none, MIL off, monitors reset. Permanent P0455, P0430, P0457 remain. Before the clear: confirmed/pending P0430, P0457. Permanent P0455, P0430, P0457. MIL on. Every monitor is complete except **evap**. 1,025 mi and 61 warm-ups since the last code clear (nothing cleared since before Nov 6).
- **Gone since Nov 6:** P2195, P0300, P0316, P1000. **Misfires: 0 on all cylinders.**
- **Vacuum leak CONFIRMED** at the upper intake corner by the throttle body, beside the metal fuel line. That **captive bolt is snapped** (confirmed by owner), with the threaded end left in the hole. The fasteners are M6. Two carb cleaner sprays each made both banks go rich.
- **Strongest leak: at or behind the brake booster hose port on the upper intake** (driver side, directly above the purge valve). Spraying it took λ1 from 1.16 to 0.77, far stronger than the corner. It still reacted after reseating the hose and clamp and with the joint taped, so the leak is probably in the port or manifold, not the hose. The hose looked fine.
- Pressing on the broken-bolt corner by hand made no difference.
- **Ruled out by spray or wiggle:** MAP sensor (×2), upper intake front seam, reachable back seam, purge quick-connect (wiggle). The purge-area hits were most likely spray reaching the booster joint.
- **Not tested:** PCV hose (under the upper intake on the rear bank).
- **Bank 2 catalytic converter is failing on its own** (the mixture was correct and there were no misfires when it set the code). **Don't buy one until the leak is fixed** and Mode 06 still fails over several drive cycles.
- **Evap:** gross leak test (0.090") failed. Purge works.
- The large front upper intake bolt has a **rounded head**. Use a 6-point socket on it.

## Open items / next actions
1. **Next:** remove the upper intake. Inspect the **brake booster port and its base** for cracks, and the **PCV hose and grommet**. Extract the snapped bolt or repair the threads (insert). Replace the captive bolt and the upper intake gasket (reused twice). Look up the torque spec and parts once you know which case it is. Don't buy a booster hose: it looked fine and reseating it changed nothing.
2. Proximity photo (`bolt-photos/IMG_6524.jpg`): the booster port is about a foot from the corner bolt, so these are **two separate leaks**, both on the upper intake.
3. After the fix: clear codes once (with approval), repeat test B and the leak hunt, and watch whether bank 1's extra leanness remains. If it does, suspect the bank 1 runner, injector seals, or an exhaust leak ahead of B1S1.
4. **Test A (cold start)** is still not done.
5. Evap: clean the capless filler. If P0457 returns, get a smoke test (shop, about $100–150, intake and evap in one visit).
6. ABS B1676: check with FORScan (Windows) if it matters.
7. Catalyst temps: `cat_b1_C` = `cat_b2_C` in every log (#83). The logger keeps them apart in tests; the car's own replies aren't captured yet. At the next warm-engine session run `./diag <vehicle> cat_temp_capture` (steps in `tests/fixtures/cat_temp/README.md`). On a "car" verdict, add an Engine facts line with the marker `[cat_temp:shared checked YYYY-MM-DD]`. Until then, no conclusion from them.

## Files
- `docs/fusion-obd-diagnostic-runbook.md`: original runbook (source for this profile)
- `docs/fusion-repair-process-retro.md`: retro of the earlier phone-based sessions
- `reports/`, `scans/`, `logs/`, `bolt-photos/`, `repair-log.csv`
- `maintenance.json`: Ford's maintenance schedule for this engine, with a source page per interval. `./diag <v> maintenance due --odometer N`
