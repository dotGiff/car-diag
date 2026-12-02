# devlog: decision log for the OBD AI product

This workspace is a prototype of an **AI diagnostic assistant for mechanics and DIYers**: a laptop, a cheap OBD-II adapter, and an AI that runs tests, cues the human, reads the data, and decides what to do next.

This log records **what the AI decided, why, and whether it helped**, so the product can be designed from real sessions rather than guesses. Repair facts about a specific car belong in `vehicles/<slug>/` (profile, reports, repair log). This log is about the *process*.

## Files
- `YYYY-MM-DD.md`: one file per session day.
- `product-insights.md`: running list of validated features, failure modes, and product requirements, distilled from the daily logs.

## Entry format
Each decision is one entry:

```
### HH:MM: <short title>
- **Situation:** what was known at the time
- **Decision:** what the AI did or recommended
- **Why:** the reasoning
- **Outcome:** what actually happened (data, user reaction)
- **Verdict:** ✅ useful · ⚠️ mixed · ❌ wasted or wrong
- **Product note:** what this means for the product (feature, guardrail, UX, or automation)
```

Times are local. Be honest about mistakes; they're the most valuable entries.
