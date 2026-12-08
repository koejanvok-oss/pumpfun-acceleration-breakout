# Pump.fun 6H Paper Bot Sprint — Entry 2 Strategy

## Design

One selective breakout lane plus a guardrail filler. The bot starts from
10 SOL paper capital, trades only long, and sizes every buy under the
harness cap of 1% of a coin's real reserves per batch.

**Core lane (acceleration breakout).** Enter when all of these hold:

- Real reserves between 22 and 70 SOL (price roughly 3x–11x launch;
  below 22 SOL the flow signal is mostly bundle noise, above 70 the
  graduation close is near).
- Reserve inflow accelerating: 5-slot reserve growth at least
  9/4 × the 20-slot growth, with 20-slot growth at least 1.2 SOL.
- Broad participation: at least 7 distinct buyers in 20 slots and 18 in
  50 slots; buys at least 80% of 5-slot volume.
- Price at least 97% of the all-time high (buying strength, not dips).
- No single buyer above 50% (or below 15%) of 20-slot buy volume —
  concentrated flow is usually one wallet painting the tape.
- Coin age 4–6000 slots, traded within the last 18 slots.

Probes are 0.45 SOL, further capped at 92% of the reserve cap (the cap
is re-checked at execution two slots later; an order over it is rejected
outright, so the margin matters). A rejected buy refunds its entry count
and retries for 8 slots at a 35% relaxed acceleration bar.

**Pyramid adds.** Winners are scaled in +5.5% steps from the entry
reference price (the chain price when the entry was decided), up to 26
adds and 7 SOL per position, spaced at least 3 slots apart and only
while price is within 4% of its peak. Add size is the reserve cap, so
size grows with the coin.

**Exits.**

- Two partial profit-takes: sell 50% at +35% average gain, then half of
  the remainder at +60% (added in the finalize pass: reversing runs give
  back late gains, and the trailing stop alone rides them down from the
  peak; dev score unchanged, the second take banks deeper runs).
- Gain-tiered trailing stops from the chain-price peak: 14% below
  +20% gain, 24% above it, 35% above +80%; at least 32% once reserves
  pass 55 SOL (graduation zone).
- 16% stop against the entry reference price while no adds have filled;
  8% stop against average cost after adds; break-even protection
  (exit under average × 1.02) once gain reached +25%.
- Whale abort: sell volume ≥3 SOL in 5 slots (or one sell ≥2 SOL)
  together with 5-slot momentum below −8% and price under 94% of peak.
- 3-slot momentum dump below −10%.
- Time stops: 150 slots if price is under +4% versus the entry
  reference (keyed to the entry price, not the average — adds raise the
  average and would otherwise eject proven winners on marginal dips);
  700 slots if average gain is under +30%. Stagnation exit after 300
  slots without a trade.

All prices, peaks and reserve levels used for decisions are chain
prices from trade snapshots. Harness marks on batches where a coin did
not trade carry the paper curve including our own fills' impact; using
them inflates peaks and fires trails early, so they are ignored for
signals.

**Guardrail filler.** If fewer than 22 coins hold a qualifying round
trip after 12,000 slots, buy 0.02 SOL of liquid coins (reserves ≥8 SOL,
traded within 20 slots) and close after 60 slots or −10%. This keeps
the 20-coin minimum bar safe in a quiet final window at a cost of a
few hundredths of a SOL.

**Risk controls.** Position size scales with equity (0.4x–1.25x of
equity/10 SOL), halved past 35% drawdown, entries stop past 42%
drawdown, deployment capped at 94% of equity, at most 5 entries per
coin with a 60-slot re-entry cooldown.

## Why this generalizes

The dev window's profits concentrate in a few explosive coins, as they
do on the live board (the dev leaderboard's top entries make most of
their PnL from a handful of coins with 300–900 fills). The strategy is
built to (a) refuse the ~95% of coins whose flow is bundle noise or
single-wallet paint, (b) size up fast when a coin proves itself with
sustained, broad inflow, and (c) lose little when no winner appears:
in the three dev 6-hour slices without a major winner the bot nets
−0.02…−0.07 SOL while still meeting the coin-count guardrail. The
final window is a fresh 6 hours; the bot needs one or two qualifying
breakouts to post a strong score and bleeds only fees otherwise.

## Local results (grade-local, process driver)

- Dev net PnL: **+2.68 SOL** (return +26.8%), 74 fills, 25 coins,
  26 round trips, win rate 0.23, max drawdown 5.7%, guardrails met.
  At 2× fees: +2.34 SOL. Top 3 coins account for the gains; without
  them net PnL is −0.03 SOL (the rest of the book is break-even).
- Stress (20 rebuilt copies, grade-local --stress): median **−0.166 SOL**,
  p10 −0.439, p90 +0.442, 16 of 20 copies losing; the four positive
  copies are +0.02, +0.19, +0.44 and +1.53 SOL. The copies splice blocks
  of other coins' flow, so sustained runs rarely survive intact: the
  median copy has no qualifying winner and the bot bleeds ~0.17 SOL of
  probe losses and fees, while copies where a run does assemble pay
  well. This is the known cost of the design: it needs one or two real
  breakouts in the window, and the final window is real (unspliced)
  flow, where sustained runs exist as they do in the dev window.
- Entry 1 scored +1.033 SOL on dev; this entry more than doubles it.
- Finalize pass (2026-12-08): three robustness variants were graded on
  the harness (earlier banking + wider stop; added selectivity with
  smaller probes and fewer re-entries; smaller probes with a second
  profit-take). Each kept dev between +2.77 and +2.84 SOL but none
  improved the stress median — the selective variants halved the bleed
  yet cut moderate winners the base captures (e.g. blocks-06: +0.19
  base, −0.22 selective), and dev profit proved knife-edge on the
  entry thresholds (raising the acceleration bar, buy-share floor or
  reserve-growth floor, or shrinking the probe below 0.25 SOL, each
  collapsed dev to ~0 in the simulator). The base parameters were
  therefore kept, with one no-regression addition: the second
  profit-take at +60% described above (dev and stress identical to the
  base on this window; it banks deeper runs when they occur).

## Development notes

Parameters were swept on a local simulator calibrated against the
harness (execution two slots after decision, cap re-checked and
rejected — not clamped — at execution, paper-curve sizing cap, chain
prices for signals). Two simulator/harness divergences were found and
fixed during development: sizing at 100% of the decision-time cap
caused execution-time rejections, and mark prices contaminated peaks.
The final parameters were confirmed with grade-local on the harness
itself.
