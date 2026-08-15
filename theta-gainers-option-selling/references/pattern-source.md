# Sourcing & Confidence Notes

This skill was built from public web/YouTube search results about the "Theta Gainers"
channel (Reyaansh Upadhyay, ~457K subscribers as of Aug 2026), **not** from watching full
videos or reading his Telegram channel — YouTube video pages, Telegram (t.me), and a
couple of third-party writeups (elearnmarkets, tradetron.tech) were unreachable from the
research environment (network egress blocked those domains). Everything below is
inferred from video titles/descriptions, search-result summaries, and general option-selling
theory for the parts search couldn't confirm. Treat the confidence levels literally.

## What's reasonably well established (multiple independent sources)

- **Identity & focus**: Reyaansh Upadhyay, ~5 years trading experience, runs Theta Gainers
  (YouTube + Telegram + X/@ThetaGainers). Content centers on **option selling** ("theta
  decay income"), primarily on **Nifty and Bank Nifty**, with a secondary line of content
  on **BTC/crypto intraday and 0DTE option selling**.
- **Core structures he teaches**: short strangle, short straddle, ITM option selling,
  broken-wing butterfly. Video titles explicitly name all four.
- **A named "3 rules + 3 adjustments" system** exists for short strangles (video: "3 Rules
  + 3 Adjustments = Profitable Short Strangle | मेरा 3-Step System"). The *existence* and
  *title* of this system is confirmed; the exact 3 rules and 3 adjustments were not
  independently readable from a transcript — the skill's adjustment logic (§4 of
  SKILL.md) is a reasonable reconstruction from strangle-adjustment best practice plus
  fragments of search-result summaries mentioning "adjust on ~30% premium move" and
  rolling the untested leg. **Confidence: medium.**
- **A delta-neutral intraday algo variant exists**, referenced by a third-party
  (tradetron.tech) blog post title: "Theta Gainers Delta Neutral Intraday Algo Strategy."
  Search snippets around this associated it with: a fixed daily entry time (~9:20–9:30),
  adjusting when one side moves ~30%, no fixed SL/target, and a "universal exit" rule for
  the whole position. The blog itself was not reachable to confirm the numbers precisely.
  **Confidence: medium-low on the exact 30% and entry-time figures.**

## What's a general best-practice fill-in, not specifically his

- The 0.20–0.30 delta band for positional strangle strikes is standard option-selling
  practice (matches general "short strangle" guides found alongside his content), not a
  number pulled from a Theta Gainers source specifically. Flagged as such in SKILL.md.
- Position-sizing-as-percent-of-capital and avoiding naked exposure into known events are
  generic risk-management framing consistent with everything found about his content, but
  not a quoted rule.

## What would improve this skill's accuracy

If you (the user) have access to his paid Telegram content, a specific video transcript,
or can watch these videos directly, the highest-value follow-ups are:
1. The exact wording of the "3 rules + 3 adjustments" strangle system.
2. The exact entry time, adjustment %, and universal-exit definition from the delta-neutral
   intraday algo (tradetron.tech blog, and the strategy as built on the Tradetron platform
   if he has a public listing there).
3. His actual position-sizing rule, if any (e.g., max % of capital per trade, max
   concurrent positions).

Feed corrections back into `SKILL.md` §3–5 and update the confidence notes above rather
than treating this file as final.
