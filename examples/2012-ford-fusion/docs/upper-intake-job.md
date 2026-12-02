# Upper intake job: two leaks, broken bolt, gasket (planned 2026-11-28)

## Why
Two separate vacuum leaks, both on the upper intake (see `reports/2026-11-28_report.md`):
1. **Brake booster port** (the bigger leak): λ1 1.16 → 0.77 when sprayed. It still leaked after reseating the hose and with the joint taped.
2. **Corner bolt at the throttle body**: captive bolt, **snapped** (confirmed by the owner). The threaded piece is still in the lower intake.

## Parts
| Item | Part | Notes |
|---|---|---|
| Upper plenum gasket set | **Fel-Pro MS 97194** | Listed for 2010–2012 Fusion 3.0L upper plenum. **Verify fitment by VIN at the counter.** |
| (alternative) Upper and lower set | Fel-Pro MS 97193 | Only if the lower intake comes off. Not planned. |
| Bolt extraction | Penetrant, locking pliers (if a stub sticks up), center punch, **left-hand drill bits** (small set), small screw extractor | Upper intake fasteners on the 3.0L are **M6**. |
| Backup if the extractor fails | **M6×1.0 thread repair kit** (Helicoil type) | Drill out and insert. Or have a shop remove it with the intake off. |
| Replacement bolt | Ford "Engine Intake Manifold Bolt M6×41 mm" (catalog lists Escape 2001–12 / Fusion 2006–12 3.0) | Likely dealer or online only. A generic **M6×1.0 flange bolt of the same length** works. **Measure an intact neighbor bolt** first. |
| Booster port | Decide after removal | If the plastic nipple or its seal is loose or cracked, decide on a repair or replacement then. |

## Tools
- Inch-pound torque wrench. Parts-store loaner programs usually have one.
- 6-point sockets, especially for the rounded front bolt.
- Phone camera for labeling hoses and connectors.

## Torque
- Upper intake bolts: **10 N·m (89 lb-in)**. Source: 3.0L Duratec (2006 Fusion) spec. The 2012 3.5L also uses 10 N·m. Confirm in a manual if possible.
- Tighten in stages, center out, criss-cross. **It's plastic, so don't overtighten.**

## Steps (the owner has done this twice before)
1. Engine cold. Disconnect the negative battery terminal.
2. Photograph everything. Label each hose and connector with tape.
3. Remove the air intake tube from the throttle body.
4. Disconnect the throttle body connector and any harness clips on the intake.
5. Disconnect the vacuum lines: **brake booster hose**, purge line quick-connect, PCV, and anything else attached to the plenum. The MAP sensor stays on its bolt; unplug it.
6. Loosen all the captive bolts. Do the rounded front one with a 6-point socket.
7. Lift the upper intake straight up. **Stuff clean rags into the open ports.**

## Inspect while it's off
- **Booster port:** wiggle the nipple. Is it molded in or pressed in? Look for cracks at the base, and check whether its gasket or grommet seals.
- **Corner bolt hole:** is the snapped piece still in the hole, or are the threads stripped? Measure the thread size.
- **PCV hose and grommet** (rear bank): look for cracks or hardening.
- **Gasket grooves:** clean them with no scratches. Check the plastic flange for warping.
- **Throttle body gasket** while you're there.

## Reassembly and verify
1. New gaskets, dry. Bolts to 10 N·m in stages. Reconnect everything from the photos.
2. Reconnect the battery. Idle and check for leaks with carb cleaner at both former spots.
3. With Claude: test B (warm idle → 2,500 → idle) and `leak_hunt`.
4. Clear codes **once**, with the owner's approval.
5. Drive a week, then re-scan. Check Mode 06 for the bank 2 catalyst before considering a converter.
