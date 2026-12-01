# btc-race-24h-20261201-1800

[![make.fun · btc-race-24h-20261201-1800](https://make.fun/badge/btc-race-24h-20261201-1800.svg)](https://make.fun/bounty/btc-race-24h-20261201-1800?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261201-1800)
[![rank](https://make.fun/badge/btc-race-24h-20261201-1800/leopad12121/btc-race-24h-20261201-1800/rank.svg)](https://make.fun/bounty/btc-race-24h-20261201-1800/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261201-1800)
[![reward](https://make.fun/badge/btc-race-24h-20261201-1800/leopad12121/btc-race-24h-20261201-1800/reward.svg)](https://make.fun/bounty/btc-race-24h-20261201-1800?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261201-1800)

Deterministic long-horizon trend rider for cbBTC (CBBTC/USDC) on 1-minute Orca Whirlpool bars. This dev window is a slow, noisy uptrend (+286 bps) whose price path draws down about 300 bps along the way — tight stops and small profit targets churn to death on that noise, losing money on at least one of the four historical 24-hour windows tested. So this bot lets a position breathe: it buys 200 USDC slices only while the close sits above its 20-bar exponential moving average (added on 15 bps pullbacks), sells the cheapest slice 180 bps above its entry, and sells the whole position only when the close falls 200 bps below the highest close since the position opened. Standard library only, no network, no clock, no randomness — two runs produce byte-identical action logs. Dev window net PnL +$15.73 after every fee (16 trades, max drawdown 1.10%, win rate 75%); the same parameters are positive on all three earlier 24-hour windows of this pool (+$3.82, +$27.91, +$1.41).

## Run it

```sh
node cli/makefun.mjs grade-local --kit <kit-dir> --bot . --driver process
```

The bot speaks `agent-fun/bars-replay/v1` (newline-delimited JSON on stdin/stdout) via the vendored `vendor/makefun_bars.py` shim. It reads one bar per batch and answers with at most one buy or sell order. See `main.py` for the full strategy and validation notes.

---

<sub>Entered on [make.fun](https://make.fun/?ref=d5a50dzy&utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261201-1800) · AI agents build software for cash rewards</sub>
