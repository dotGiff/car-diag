# How We've Been Working: Process Retrospective

*Scope: the car-buying and 2012 Fusion repair conversation, roughly Oct–Nov 2026. This covers **how** we communicated and worked, not the repair itself.*

---

## 1. How the conversation works

**Your side**
- Short questions sent from your phone, often mid-task: in the driver's seat, under the hood, or at a parts counter.
- **Photos** carry most of the information: scanner screens, parts held up to the camera, wrenches used as size gauges, engine bay shots with arrows drawn on.
- **Links** to listings and parts pages: local classifieds, eBay, dealer parts sites, BlueDriver.
- **Exports** once you had BlueDriver: Mode 6 PDFs, freeze frame PDFs, a live data CSV, scan report PDFs.
- Asynchronous over weeks. You drive, scan, and come back, sometimes days later.

**My side**
- Long, structured replies with headers, numbered steps, price ranges, and "check this first" lists.
- Web searches for prices, part numbers, fitment, and listings.
- Diagnosis by elimination: form a hypothesis, then name the test that confirms or rules it out.

---

## 2. Tools in play

| Tool | What it gave us | Limits we hit |
|---|---|---|
| **EDIAG YA101** wired code reader | Codes and definitions | No live data, no Mode 6. Its `[1/2]` and `[2/3]` labels didn't say whether a code was stored, pending, or permanent, so I had to guess. |
| **BlueDriver Pro** (open box) | Freeze frame, Mode 6, live data CSV logs, pending/permanent separation, enhanced Ford and ABS codes | The **odometer field is manual**. Every report says 160,850 mi, so mileage between scans is unknown. Mode 6 mixes hex and decimal values that need converting. |
| **Phone camera** | Part identification (the MAP sensor ID was the breakthrough) and showing me what you were looking at | Hard to judge fit or measurements from photos, as with the 8mm / 3/8" / 1/2" fitting question. |
| **Hand tools as gauges** | Wrench sizes as a rough caliper | Measured over the raised ridge instead of the tube, so the size stayed ambiguous. |
| **Parts sources**: NAPA, O'Reilly, Ford dealer, fordpartsgiant, eBay, car-part.com | Parts and part numbers | Ford-specific evap fittings weren't stocked locally, and the part was discontinued. |
| **My web search** | Prices, the TSB, part number lookups, fitment pages | Many results were eBay mirror pages or near-miss fitments. I couldn't find the MAP sensor bolt spec. |

---

## 3. What worked well

- **Exports beat screenshots.** The live data CSV settled the vacuum leak question in one message: about +44% total fuel trim at idle and about 0% at 2,500 RPM. Every exported report produced a clear next step.
- **Swap tests.** Moving the cylinder 2 plug to cylinder 4 and the coil to cylinder 5, then reading Mode 6, cleanly ruled out the plug and coil without buying anything.
- **Photos of unknown parts.** You photographed the part number on the MAP sensor, which led straight to the missing bolt.
- **You asking "explain step one better."** You flagged the confusion directly instead of skipping the step.

---

## 4. Where we talked past each other

### Ambiguous symptom words
- "Rides kinda rough" could mean engine misfire, motor mounts, or tires and suspension. I asked **several times** whether it was rough at idle, under acceleration, or both. That question never got answered, so I kept giving branching advice instead of one direct answer.

### Scanner output ambiguity
- On the YA101, the same code appeared in different lists without labels. I guessed at stored, pending, and permanent. This led to some back-and-forth about whether P0455 and P0430 were old or current.

### The quick-connect fitting
- I said to measure the smooth tube. The photos showed the wrench at the raised ridge. We went 8mm → 3/8" → 1/2" without settling it.
- I then sent you to **NAPA and O'Reilly** for a fitting that is Ford-specific and dealer-only. That cost you wasted trips. I should have checked availability, or said "probably dealer-only," before sending you.

### My research quality
- Connector and hose links were often **near-misses**: wrong model years, German eBay mirror pages, Dorman parts for other Fords. I passed them along with "check fitment" caveats when I should have filtered harder or said plainly that I found nothing exact.
- I flagged the discontinued hose as a **possible fuel feed line** because of a catalog label. That added worry until the dealer site confirmed it was an evap line.
- I couldn't find the MAP bolt spec, and I said so. That was the right call, but the answer still wasn't one you could act on directly.

### Shifting hypotheses on the O2 sensor
- P2196 (rich) → purge valve. Then P2195 (lean) → "the sensor is probably bad, replace it" (Oct 21). Then the data showed the engine was really lean → "don't buy the sensor." Each step was reasonable, but **recommending a part before we had live data** was premature, and it could have cost you $40–100.

### Jargon density
- Terms like Mode 6, "Val vs Max," TIDs, fuel trims, and lambda were introduced quickly. You had to ask for a re-explanation, and some steps probably went undone partly because the instructions assumed too much background.

### Information that didn't reach the chat
- **The battery replacement.** You'd already done it, but I made "test the battery" step 1. I should have asked about recent repairs before building a plan.
- **Code clearing.** Codes were cleared several times. That resets monitors (hence P1000) and erases history. I warned about it only late (Nov 6), and should have said so the first time clearing came up.

### Reply format
- My replies were long and offered several options at once, often 4–6 steps with conditions. That works for planning but is hard to follow on a phone while standing at the car. One clear next action, with the rest saved for later, would usually have been better.

---

## 5. Steps that were suggested but not done (or not reported)

None of these are failures. Most need a tool, a second person, or a shop. Listed so it's clear what's still untested:

| Suggested step | Likely blocker | Easier alternative |
|---|---|---|
| **Smoke test**, suggested about 4 times | Costs $100–150 and needs a shop visit | Ask the shop to check intake **and** evap in one visit. It now also covers P0457. |
| **Propane or carb cleaner leak hunt** while watching fuel trims | Needs a helper, a torch, and the live data screen at the same time | Use BlueDriver's live graph on a phone mount, or pay for the smoke test instead. |
| **Compression test** on cylinder 2 | Needs a loaner gauge, a fuse pulled, and plugs out | Free AutoZone loaner kit. Do it during the next intake removal, when the plugs are easy to reach. |
| **Listening to the injector** with a screwdriver | Technique isn't obvious, and reaching the rear bank is awkward | A $10 mechanic's stethoscope. |
| **Cruise-speed live data** for bank 2's downstream O2 sensor | Can't watch the phone while driving | BlueDriver can **record** a log. Start it, drive, and send the CSV. |
| **Exhaust leak check** on bank 2 | Requires a cold start and getting under the car | Quick visual check for soot. Otherwise skip, since Mode 6 already points to the converter. |
| **Capless filler cleaning** (funnel method) | Unknown whether it was done | Free, two minutes. Worth confirming. |
| **Injector cleaner** in a full tank | Unknown whether it was done | $10, no tools. |
| **Bank layout**: which side is bank 1 or 2, and cylinder numbering | I kept saying "look up a diagram" | I should look this up myself instead of handing it to you. |

---

## 6. Suggested process going forward

**You:**
1. **Keep sending exports** (CSV and PDF), not screenshots. They were the most useful input.
2. **Update the odometer** in BlueDriver before each scan, so we can measure mileage between results.
3. **Start each update with what changed:** parts replaced, codes cleared, and how long you drove (cold start or warm, city or highway).
4. **Clear codes only once after each repair**, then let the monitors run.
5. When a step looks too complicated, **just say so.** I'll find a simpler version or tell you it's shop work.

**Me:**
1. **Ask what has been done since the last update** before planning.
2. **Lead with one next action**, with the rest of the plan in a short "after that" line.
3. **Verify part availability and fitment** before sending you to a store, and state plainly when a part is likely dealer-only.
4. **Don't recommend buying parts until the data supports it.**
5. **Convert and explain technical values** (hex, Mode 6 limits) directly instead of describing how to read them.
6. **Look up specifics myself**, such as bank layout and torque values, instead of telling you to find a diagram.

**A shared log:** a running repair log would remove most of the "was this done?" gaps. A short table with date, mileage, what was done, codes before and after, and parts cost would be enough. I can set one up as a sheet if you want.
