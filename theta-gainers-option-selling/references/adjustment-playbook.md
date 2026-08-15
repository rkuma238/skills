# Adjustment & Variant Playbook

Read this when the trade in front of you isn't a plain positional strangle, or when you
need more detail on the adjustment mechanics than SKILL.md §4 spells out.

## Straddle vs. strangle

| | Short Straddle | Short Strangle |
|---|---|---|
| Strikes | Both legs at/near ATM | Both legs OTM, separated |
| Premium collected | Higher | Lower |
| Gamma risk | Higher — small underlying moves hurt more | Lower — more room before either leg is threatened |
| Best for | Higher-confidence range-bound view, more active management | Passive-friendly, wider comfortable range |

Default to strangle unless the user states a range-bound conviction and wants the extra
premium, since it needs less hands-on-keyboard time to manage — closer to how this
pattern is taught for positional trades.

## Delta-neutral intraday variant

Distinct from the positional strangle — built for same-day entry/exit with continuous
rebalancing rather than a hold-and-monitor approach:

1. **Entry**: both legs opened together near a fixed time in the session (commonly cited
   around 9:20–9:30 for Indian index options), at strikes close enough to ATM that the
   combined position starts close to delta-neutral.
2. **Monitoring**: as the underlying moves, one leg's premium rises relative to the other
   — that's the "tested" side.
3. **Adjustment trigger**: when the tested leg's premium has moved roughly 30% against
   entry, don't touch that leg yet — **roll the untested (opposite) leg closer to the
   money**. This pulls in fresh premium and pulls the combined delta back toward neutral.
4. **Repeat**: this can happen more than once in a session if the underlying keeps
   trending one direction — each adjustment re-centers the position.
5. **No fixed per-leg SL or target** — the position is managed entirely through this
   rebalancing loop.
6. **Universal exit**: a single hard rule that closes the *entire* position regardless of
   which legs are winning/losing — typically a time cutoff (e.g., flatten by a set time
   before close) and/or a max-loss cutoff on the combined position. This exists precisely
   because "no fixed SL" on individual legs would otherwise leave no risk backstop.

When walking a user through this variant, always make them state their own universal-exit
numbers (max loss %, cutoff time) before finishing the plan — don't default these silently.

## 0DTE selling (Nifty/Bank Nifty weekly expiry day, BTC)

Same-day expiry sharply increases gamma risk near strikes as the session progresses:
- Strikes trade closer to ATM at entry than a multi-day positional trade would use, since
  there's no time for a wide OTM strike to still decay meaningfully before expiry.
  approach expiry.
- Adjustments need to happen faster / with less price movement, because theta accelerates
  and gamma dominates in the final hours.
- Emphasize the event-risk check from SKILL.md §2 more heavily here — same-day
  volatility spikes (data releases, crypto catalysts) hurt this variant more than a
  positional trade with days of buffer.
- BTC/crypto option selling follows the same logic as index 0DTE, adjusted for
  crypto's generally higher realized volatility — treat suggested delta bands as a
  starting point to widen, not narrow, relative to the index case.

## Defined-risk variants: ITM selling and broken-wing butterfly

Use these when the user wants to cap max loss instead of running an adjustment loop
indefinitely (e.g., smaller account, lower risk tolerance, or the tested side has already
been breached and a naked strangle now needs to become defined-risk):

- **ITM option selling**: selling an in-the-money option instead of OTM. Collects more
  premium (mostly intrinsic + some time value) with a different risk/reward shape than
  OTM selling — walk the user through why they're choosing this over OTM before
  recommending strikes, since it changes the payoff profile meaningfully.
- **Broken-wing butterfly**: converts an untested/breached strangle leg into a
  defined-risk spread by buying a further-out option on the losing side, capping the max
  loss on that wing while keeping the other side's short exposure. Use this as the "if
  breached further" escalation from SKILL.md §4 when the user wants a hard risk cap rather
  than continuing to roll.

In both cases, state clearly that converting structures mid-trade changes the margin and
max-loss profile — tell the user to re-check margin requirements with their broker before
executing the conversion.
