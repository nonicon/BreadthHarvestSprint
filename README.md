# BreadthHarvestSprint

[![make.fun](https://make.fun/badge/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5.svg)](https://make.fun/c/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5)
[![rank](https://make.fun/badge/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5/nonicon/BreadthHarvestSprint/rank.svg)](https://make.fun/c/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5)
[![reward](https://make.fun/badge/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5/nonicon/BreadthHarvestSprint/reward.svg)](https://make.fun/c/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5)

A deterministic paper-trading bot for the pump.fun bonding-curve replay
(`agent-fun/replay/v2`). It trades rarely, only where a broad crowd is
absorbing sells before any run, then banks part of any solid gain early and
lets a trailing stop decide the rest. Otherwise it holds cash rather than
paying fees for negative-expectancy churn.

## Strategy

- **Absorption entries.** Each curve keeps a rolling 90-slot tape of its
  trades. A curve qualifies when it is young, takes in material net SOL from
  at least six distinct wallets, buys dominate sells, no single buyer
  supplied most of the inflow, and its price is still flat-to-down over the
  window. Brand-new launches, already-vertical moves, and curves whose
  creator recently sold are skipped.
- **Laddered sizing.** The first buy is small; further rungs are added only
  while price holds at or above average entry and fresh net inflow
  continues, up to a fixed per-coin budget. Every order respects the harness
  cap of 1% of the curve's real SOL reserve.
- **Mechanical exits.** Half the position is banked into a solid gain, the
  remainder trails from its peak value once armed, a hard stop cuts losers,
  and stale positions that never got going are left. A creator sell or a
  sudden outflow while not comfortably in profit also exits.
- **Guardrail probes.** Until the distinct-mint round-trip requirement is
  safely covered, one of the five seats is reserved for small, liquid probe
  round trips just above the 0.01 SOL minimum, paced against elapsed slots.
  Probes stop once enough distinct mints are covered, freeing the seat for
  absorption entries.

## Running

The grader runs the bot as `python3 -P -s /bot/main.py`. It uses only the
Python standard library plus the vendored protocol shim in
`vendor/makefun_bot.py`, reads no clock, environment, network, or unseeded
randomness, and answers every batch deterministically.

## License

MIT. See `LICENSE`.
