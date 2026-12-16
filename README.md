# Graduation Shelf + Second-Wind Absorption

[![make.fun bounty](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911/shincanx/pump-6h-sprint-xmolox/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911/shincanx/pump-6h-sprint-xmolox/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911)

A deterministic paper-trading bot for the make.fun bounty
[Pump.fun 6H Paper Sprint (Dec 16)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911):
10 SOL paper capital, at most 5 open positions, every order at most
1% of a coin's real reserve, ranked by net PnL after fees.

The bot never chases young-coin bursts. It probes two setups where a
broad crowd is already absorbing supply: a graduation shelf (real
reserve 56-79 SOL, at least 7 distinct non-creator buyers and at
least 62% buy share over 300 slots) and second-wind absorption (coin
at least 1200 slots old, price at 42-75% of peak, reserve at least
12 SOL, broad 900-slot crowd, a one-sided 90-slot push that has not
run yet, no fresh creator sell). Winners are pyramided only above
1.18x cost with broad flow. Exits are a 0.78x stop, a trailing stop
armed at 1.15x, partial take-profits at 2.6x and 4.5x, flow
reversal, a large creator sell, time/stall, and selling 75% near
graduation. Tiny pace probes on fresh liquid coins keep the
round-trip pace up for the guardrail, and equity brakes below
8.6 / 7.4 SOL shrink or stop new risk.

Run it locally against the kit's dev window:

```sh
node cli/makefun.mjs grade-local --kit . --bot <this repository> --driver process --worktree
```

The entrypoint is `main.py` (Python standard library only) with the
kit's replay shim vendored at `vendor/makefun_bot.py`. It speaks the
agent-fun/replay/v2 protocol: one hello, then a batch of events per
slot, answering each batch with its orders.
