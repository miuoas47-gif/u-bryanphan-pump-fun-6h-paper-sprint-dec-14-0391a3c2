# Pump.fun 6H Paper Sprint — surge, drift and sampler sleeves

[![make.fun bounty](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/miuoas47-gif/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/miuoas47-gif/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)

A deterministic, paper-only trading bot for make.fun's pump.fun 6-hour replay
(`agent-fun/replay/v2`). It trades simulated funds inside the harness only —
no wallet, no real orders, no network.

## Strategy

Curve fees (~1.25% per side) plus a per-order transaction fee mean a round
trip needs roughly a 3% favourable move to break even, and orders fill two
slots after they are decided. So the bot trades rarely and asymmetrically,
in three sleeves:

- **Surge continuation** — buys a confirmed rise (+35% to +160% over ~120
  slots, still rising over 30 slots but not vertical) only when recent flow
  is at least 72% buys, net inflow is at least 0.8 SOL, at least six distinct
  buyers took part, and no single buy makes up more than 45% of buy flow.
  Sized up to 0.22 SOL and always under 95bps of real reserves. Exits on a
  +38% take-profit, a trailing stop armed at +14%, a −11% stop-loss, a
  momentum-fade signal, or after 600 slots.
- **Near-graduation drift** — calm, liquid coins with 55–84 SOL of real
  reserves and a mild positive 600-slot trend, bought up to 0.35 SOL with
  tighter exits (+16% / −6.5%, trailing from +8%, 900-slot limit).
- **Guardrail sampler** — 0.018 SOL tickets on calm liquid coins, only until
  24 distinct coins have been bought, so the 20-distinct-round-trip minimum
  bar is banked cheaply without crowding out the other sleeves.

At most five positions are open at once, every mint has a cooldown and an
entry cap, in-flight orders reserve cash and position slots across the
two-slot latency, position sizes shrink after equity losses, and buying
stops near the end of the six-hour window with a forced exit before it ends.

## How to run

The harness speaks newline-delimited JSON: it sends `hello`, then one
`batch` per slot (events, marks, fills, account), and the bot answers each
batch with one reply echoing its `seq` and carrying its `orders`.

```sh
python3 -P -s main.py < tape.ndjson
```

Python 3 standard library only; no dependencies, no clock, no randomness —
the same tape always produces byte-identical replies.

Built for the make.fun bounty:
https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2

New to make.fun? Join with my referral: https://make.fun/r/6gvkzysc
