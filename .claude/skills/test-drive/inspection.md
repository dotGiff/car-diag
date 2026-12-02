# Inspection photo walkthrough (test-drive §5 step 4)

The checks a scan tool can't do (fluids, leaks, tires, brakes, body, rust, underside), one photo at a time.
**You read the photo. The tool only records what you decided.** It never judges a photo, and a step nobody answered never counts as a pass.

`D=vehicles/prospects/<dir>` as in SKILL.md. Tool: `tools/inspection.py`. Schema: `docs/purchase-check-spec.md` §inspection.

## 0. Before the first photo
- Send `./diag run brief inspection` (flashlight, paper towel, phone; car level and engine off).
- `./diag run inspection plan $D`. It prints the ordered steps: engine bay → outside → underneath → inside. This model's known weak spots come first in their zone (Fusion: the 6F35 left halfshaft seal, the water pump). Only model issues with a valid `inspect` block get a step. A "Not planned / invalid" line lists the rest, with why. Fix each: `inspect {check, zone, ask, look_for}` (check = a photo check: oil_condition, coolant_condition, leaks, tires, brakes, body_accident, rust, electrics_ac), or `inspect: false`. Then re-run `plan`. Answers are kept; a step answered earlier that is no longer planned stays as "Kept from earlier" and still counts.
- Tell the owner: "About 15–18 photos. Send each one here. Say skip for any you can't do."

## 1. Each step
1. `./diag run inspection next $D`. Send the owner its **Ask** line, in your own short words. Keep **Look for** to yourself; it's your yardstick.
2. The owner sends the photo. Save it, then convert it (HEIC/PNG → JPEG, metadata removed):
   `./diag run photo <their file> <tmp>/<step>.jpg` (`<tmp>` = your scratchpad folder).
3. Read the JPEG. Decide against **Look for**:
   - `pass`: you can see the area clearly and it's fine.
   - `concern`: something to price or ask about (damp seal, uneven tread, low coolant).
   - `fail`: clear damage (milky oil, dripping fluid, rust-through, cords showing).
   - `not-checked`: too dark, blurry, too far, the wrong part, or you can't tell. **Never guess a pass from a poor photo.** Ask once for a retake (flashlight, closer, from below); if the second one is no better, record not-checked with the reason.
4. Record it, one line of reason (200 characters at most; a longer one is refused) saying what the photo shows:
   `./diag run inspection record $D <step> --result pass|concern|fail|not-checked --reason "Brown oil, between the marks" --photo <tmp>/<step>.jpg`
   The tool copies the photo to `$D/inspection/` with no EXIF or GPS, sets the step, and updates its scorecard check: fail if any step failed, warn on a concern, pending while any step is not checked, pass only when every step passed. Steps marked partial (brake rotor, dash lights, every weak spot) never pass a check on their own; brakes and electrics_ac never pass from photos. Whatever the check got elsewhere (drive, narration, seller, OBD, `scorecard set`, even after the walkthrough started) is its base: photos only make it worse, or move it from pending to pass. A weak-spot step also sets that model issue's "this car"; if a later superseding pass clears that step, the "yes" it set goes back (to `no_sign`, or what it was before the walkthrough). A "yes" from the seller, a report or the owner is never cleared.
5. Tell the owner the result in one line, then the next ask.

- **Owner looked but can't send a photo:** `--by-eye` instead of `--photo`. It's recorded as the buyer's word. Only for a clear answer ("tires say 2223, tread looks even"); anything vague → not-checked.
- **Retake or second look:** a worse answer just records. A milder one is refused unless you add `--supersede "why"` (e.g. "first photo too dark"), and a photo-backed concern or fail can only be superseded with a new `--photo`, never `--by-eye`. The old answer stays in the step's history and in the check detail.
- **"Skip":** `--result not-checked --reason "skipped"`. It stays not checked in the scorecard, the report and the offer sheet.
- A photo shows a problem in another step's area (oil drips seen in the tire photo)? Record the step you asked for, and mention the other in that step's reason when you reach it.
- Hot engine: coolant from the overflow tank only. Never open a radiator cap. Underneath: only what they can see crouching or lying beside the car; no one under a car on a jack.

## 2. After the last step
- `./diag run inspection status $D`. Tell the owner the concerns and fails, then "Not checked: …" in one line.
- Fails and concerns need repair prices in `/car-grade` (`repairs[]` with the `check_ids`).
- Overruling a photo (the mechanic found it dry on the lift): `scorecard set <check> pass --supersede "why"`. Without a reason it's refused; the reason stays on the check and in the report. A re-plan keeps it; only a new answer on that step undoes it. Overruling a by-eye answer needs no reason but is kept the same way. `na` is refused over any concern or fail step, photo-backed or by eye.
- Then the items photos can't cover, with `scorecard set`: `trans_shifts`, `steering_suspension` (from the drive), `brakes` (pedal feel, pulsing, pulling), `electrics_ac` (A/C, heat, windows), `listing.claims`.
