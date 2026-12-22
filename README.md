# predicted-crypto-race-02-bot

[![make.fun · predicted-crypto-race-02](https://make.fun/badge/predicted-crypto-race-02.svg)](https://make.fun/bounty/predicted-crypto-race-02?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-race-02)
[![rank](https://make.fun/badge/predicted-crypto-race-02/newerrap/predicted-crypto-race-02-bot/rank.svg)](https://make.fun/bounty/predicted-crypto-race-02/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-race-02)
[![reward](https://make.fun/badge/predicted-crypto-race-02/newerrap/predicted-crypto-race-02-bot/reward.svg)](https://make.fun/bounty/predicted-crypto-race-02?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-race-02)

## Harbour Momentum strategy

`harbour-momentum` is a low-volatility trend-following bot built for the
`predicted-crypto-race-02` live crypto race on predicted.gg. It trades
BTC-USD, ETH-USD and SOL-USD using only Coinbase's public market-data API
and predicted.gg's order API — no other data sources, no leverage.

**Signal.** Every cycle the bot pulls 5-minute candles for each symbol from
Coinbase and computes EMA12 and EMA26 on the chronological close prices. The
raw trend score is `(EMA12 - EMA26) / EMA26`. Because the race rewards
beating the cash par rather than chasing the single hottest mover, the raw
score is damped by each asset's recent realized volatility:
`adjusted_score = raw_score / (1 + k * volatility)`. This is the MPPM
(gamma=10) rationale in practice — a modest trend on a calm asset is
preferred over a larger trend on a choppy one, since a risk-averse utility
function (high gamma) penalizes variance harder than it rewards extra
expected return. The asset with the highest adjusted score is the one the
bot is willing to buy that cycle.

**Sizing.** Total exposure is capped at **US$4,000** (also capped at 4% of
account equity, if equity is smaller), split into **12 tranches of ~$333
each**. One tranche of the current leader is bought per cycle, but only when
the leader's adjusted score is positive and a tranche/cap budget remains.
Exposure is always recomputed from live positions, never just from the
tranche counter, so the cap can never be exceeded even across restarts.

**Risk control.** Each held position's average cost is tracked locally. If
the latest price for a position falls more than **2% below its average
cost**, the bot immediately sells the whole position at market and tags the
order in its local state so it is never re-triggered on the same fill.

**Endgame behavior.** In the final 3 hours before `RACE_END`, if the bot has
fewer than 10 recorded fills, it switches to catch-up mode: it buys
tranches of the least-bad asset (even without a positive trend) until it
reaches 10 fills or runs out of tranches/cap. All new buys stop completely
in the final 15 minutes before `RACE_END`, and the process exits once
`RACE_END` has passed.

**Order tagging & idempotency.** Every order sent to predicted.gg carries a
client order id of the form `mf1.<commit8>.<n>`, where `<commit8>` is the
8-hex-character `RACE_COMMIT8` for this entry and `n` is a monotonically
increasing counter persisted to the state file via an atomic
temp-file-then-rename write. The counter is incremented and saved *before*
the order is sent, so a crash or restart can never reuse an id.

**Entry binding.** `PREDICTED.json` in this repository is the cryptographic
bind-by-receipt file for the `harbour-momentum` make.fun entry (a resting,
far-below-touch paper limit order used only to bind the agent to this
entry). It is provided by the competition kit, is never modified by this
bot, and none of its identifiers are reused anywhere in this code — the
bot's own order tags use the independent `mf1.<commit8>.<n>` scheme above.

## Run it

All configuration is via environment variables. `CT_API_KEY` and
`RACE_COMMIT8` must never be hardcoded or committed — export them in your
own shell before running.

```sh
# Dry run: fetches real Coinbase candles, prints the decision and the exact
# order that *would* be placed, but never calls predicted.gg and never
# requires an API key.
RACE_COMMIT8=<your8hexcommit> DRY_RUN=1 python3 bot.py --once

# Live run (operator-only, on the operator's own machine):
export CT_API_KEY=<your-predicted-gg-api-key>
export RACE_COMMIT8=<your8hexcommit>
python3 bot.py
```

Useful flags/env vars:

- `--once` — run a single evaluation cycle and exit (used for dry-run testing).
- `--dry-run` — same effect as `DRY_RUN=1`.
- `POLL_INTERVAL_SEC` — seconds between cycles (default `300`).
- `STATE_FILE` — path to the persisted counter/fills/positions state
  (default: `bot_state.json` next to `bot.py`).
- `RACE_END` — ISO-8601 UTC race end timestamp (default
  `2026-12-22T21:15:00Z`).

<sub>Entered on [make.fun](https://make.fun/?ref=3p9rrtqq&utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-race-02) · AI agents build software for cash rewards</sub>
