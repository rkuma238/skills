---
name: theta-gainers-option-selling
description: >
  Evaluates a candidate index-option or crypto-option *selling* trade (short strangle,
  short straddle, delta-neutral intraday, or 0DTE) using the recurring pattern publicly
  taught by the YouTube channel "Theta Gainers" (Reyaansh Upadhyay, Nifty/Bank Nifty +
  BTC option selling) — strike/delta selection, a premium-move adjustment trigger, and a
  universal exit rule. Turns spot price, expiry, and option-chain numbers the user supplies
  into a structured setup + adjustment + exit plan. This is decision-support only: no live
  market data feed, no broker connection, and not financial advice — the user always
  supplies the real numbers and pulls the trigger themselves. Use this whenever the user
  mentions "Theta Gainers" by name, asks to replicate a YouTube options-selling strategy or
  "his" trading pattern, wants to evaluate/build a Nifty, Bank Nifty, or BTC short
  strangle/straddle setup, asks about delta-neutral intraday option selling or 0DTE option
  selling, or wants help finding, adjusting, or exiting a theta-decay option-selling trade —
  even if they don't name the channel explicitly.
---

# Theta Gainers Option-Selling Checklist

## What this is (and isn't)

This skill encodes the *recurring pattern* across Theta Gainers' public YouTube content
(video titles, descriptions, and third-party summaries) — it is a synthesis, not a
verbatim transcript of his rules. Full video transcripts and his Telegram channel were not
accessible while building this skill, so some numeric thresholds (the ~30% adjustment
trigger, the ~9:20–9:30 entry window, the ~0.20–0.30 positional delta) are **directionally
right but not independently verified against his private/paid material**. Say this
plainly to the user the first time you use this skill in a conversation, and encourage
them to cross-check against his current videos before sizing real capital on it.

This skill is a **decision-support worksheet**, not a trading bot:
- It has no connection to any broker, exchange, or live option-chain feed.
- It never places, simulates placing, or recommends placing a specific order size the
  user hasn't sized themselves.
- Every number in its output is either supplied by the user or clearly labeled as a
  suggestion for them to verify against their own broker's live chain.
- It is educational/decision-support only, not financial advice — say so in every output.

If the user wants an actual live scanner (pulling real option chains and firing alerts),
that requires a market-data API they'd need to provide; flag that gap rather than
fabricating live data.

## When to reach for the reference files

- `references/pattern-source.md` — what was actually found researching the channel, with
  confidence levels and sources. Read this if the user asks "how do you know this is his
  strategy" or wants the sourcing.
- `references/adjustment-playbook.md` — the detailed adjustment/rolling logic, the
  straddle-vs-strangle and ITM/broken-wing-butterfly variants. Read this before step 3
  below if the user's setup isn't a plain strangle.

Keep this SKILL.md itself as the workflow driver; pull in the reference files only when
their specific content is needed, so routine strangle evaluations stay fast.

## Workflow

Walk through these steps as a conversation, not a form dump — ask for what's missing,
accept whatever the user already gives you, and skip steps that don't apply.

### 1. Establish the trade type

Ask (or infer from context) which of these the user is setting up:

| Type | Instrument | Style |
|---|---|---|
| Positional strangle/straddle | Nifty / Bank Nifty | Weekly or monthly expiry, held over days |
| Delta-neutral intraday | Nifty / Bank Nifty | Same-day entry and exit, continuous rebalancing |
| 0DTE selling | Nifty / Bank Nifty / BTC | Entered and expiring the same day |
| Defined-risk variant | Any of the above | ITM selling or broken-wing butterfly instead of a naked strangle |

If it's anything other than a plain strangle, read `references/adjustment-playbook.md`
for that variant's specifics before continuing.

### 2. Gather the trade inputs

You need, at minimum:
- **Spot/underlying price** right now.
- **Expiry** being traded (and days-to-expiry).
- **Candidate strikes** the user is looking at, or their deltas/premiums if known. If the
  user only gives spot price, suggest strikes using the delta bands below and say clearly
  these are *starting points to check against their live chain*, not verified quotes.
- **Capital allocated** to this trade (for position-sizing sanity, not a precise formula).
- **Any known event risk** in the window (RBI/Fed decisions, expiry-day volatility,
  earnings, major crypto catalysts) — ask explicitly; this pattern avoids naked exposure
  into known catalysts.

### 3. Strike / delta selection

Apply the pattern's default bands, adjusted for trade type:

- **Positional (weekly/monthly) strangle**: target strikes near **0.20–0.30 delta** on
  each side — far enough out for a comfortable range, close enough to collect meaningful
  premium.
- **Intraday delta-neutral / 0DTE**: trade closer to ATM (roughly 0.40–0.50 delta at
  entry), since the position will be actively rebalanced through the session rather than
  held passively.
- **Straddle vs. strangle**: a straddle (both legs ATM) collects more premium but carries
  materially more gamma risk near the underlying; a strangle trades some premium for a
  wider comfortable range. Ask which the user prefers, or default to strangle for anyone
  who hasn't stated a risk preference.

State the suggested strikes/deltas, then explicitly tell the user to confirm the actual
premium and delta on their live chain — you're not fetching it.

### 4. Adjustment plan

This is the core of the pattern: no fixed per-leg stop-loss. Instead:

- Define the **"tested" side**: whichever leg's premium has moved roughly **30% or more**
  against the entry price is "tested."
- **When one side is tested**: roll the *untested* (opposite) leg closer to the money to
  collect fresh credit and pull the position back toward delta-neutral, rather than
  touching the tested leg yet.
- **If the tested side is breached further** (price keeps moving through it): roll the
  tested leg further out, or convert the structure — e.g. into a broken-wing butterfly —
  to cap risk on that side. See `references/adjustment-playbook.md` for the specifics.
- State the adjustment plan as a concrete if/then the user can act on: "If [leg] premium
  reaches ~[1.3x entry], roll [other leg] to strike ~[X]."

### 5. Exit / risk plan

Rather than a fixed target or per-leg SL, this pattern uses a **universal exit** — a
single hard cutoff for the whole position:

- A **max-loss cutoff** for the day/trade (a percentage of the capital allocated in step
  2 — ask the user what loss they're willing to accept before you propose a number; don't
  invent one for them).
- A **time cutoff** for intraday/0DTE trades (e.g., flatten by a fixed time before close
  regardless of P&L, to avoid uncontrolled gamma risk into expiry).
- An **event check**: if a known catalyst from step 2 falls inside the trade window,
  flag it and ask whether the user wants to reduce size, exit before it, or hedge rather
  than run the standard adjustment plan through it.

### 6. Output

Summarize the evaluation in this structure:

```
## Trade Setup: [instrument] [trade type]
- Spot: [x] | Expiry: [date] ([n] DTE)
- Structure: [short strangle / straddle / ITM / broken-wing butterfly]

### Strikes
- Call: [strike] (~[delta]) — confirm live premium before entry
- Put: [strike] (~[delta]) — confirm live premium before entry

### Adjustment Plan
- Tested-side trigger: [leg] premium ≥ ~1.3x entry
- Action: [roll untested leg to ~X / roll tested leg to ~Y / convert to Z]

### Exit Plan
- Max loss cutoff: [user-specified]
- Time cutoff: [if intraday/0DTE]
- Event risk in window: [none found / flagged: describe]

### Disclaimer
Decision-support synthesis of Theta Gainers' publicly stated approach — not verified
against his private material, not connected to live market data, not financial advice.
Confirm all strikes/premiums on your own broker before acting.
```

Adapt the template to what's actually relevant — don't force sections that don't apply
(e.g. no time cutoff for a multi-day positional trade).

## Guardrails

- Never state a specific premium, delta, or price as if it were live/verified — everything
  quantitative either comes from the user or is explicitly marked as a suggested starting
  point.
- Never size a position for the user (contracts/lots) — ask their capital and risk
  tolerance, and let them size it, or give a sanity-check range at most.
- Always include the disclaimer block in the output, not just the first time it comes up
  in conversation — every setup this skill produces should carry it.
- If the user asks for something this skill can't respons­ibly do (e.g., "just tell me if
  I should enter now" with no numbers, or wants automated order placement), say what's
  missing rather than guessing.
