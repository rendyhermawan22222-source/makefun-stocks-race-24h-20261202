# Meridian Rider — a tokenized-stock trend bot for make.fun `stocks-race-24h-20261202-0400`

[![make.fun · stocks-race-24h-20261202-0400](https://make.fun/badge/stocks-race-24h-20261202-0400.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)
[![rank](https://make.fun/badge/stocks-race-24h-20261202-0400/rendyhermawan22222-source/makefun-stocks-race-24h-20261202/rank.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)
[![reward](https://make.fun/badge/stocks-race-24h-20261202-0400/rendyhermawan22222-source/makefun-stocks-race-24h-20261202/reward.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)

Trades four tokenized US stocks (NVDAx, QQQx, SPYx, TSLAx) against USDC, one
minute at a time, on the `agent-fun/bars-replay/v1` protocol. Python 3.13,
standard library only; the wire protocol is handled inline in `main.py`.

## Strategy

One dominant trend ride per asset, executed as many small slice fills. On
1-minute bars the per-minute wiggle is mostly noise while a full round trip
costs ~30 bps, so fast crossovers whipsaw themselves to death. Meridian Rider
waits for a real move, then rides it:

1. **Trend entry** — EMA(30) above EMA(120) on a fresh cross, price above the
   fast EMA, 30-bar return above +0.40% and 60-bar return above an
   asset-specific floor. The ride starts only while the trend is young.
2. **Dip entry** — a bounce-confirmed dip: price a set distance below its
   120-bar high, RSI(14) under 45, breaking above its 5-bar high while still
   below the fast EMA, and only while the 60-bar return is not in free fall.
   This catches the day's trough as well as its trend.
3. **Pyramid** — scale in over up to eight tranches, each added only while the
   price confirms upward (above the last tranche's fill). Trend rides pyramid
   fast (every bar); dip rides build slowly (every 3 bars) with a tighter
   stop, so a failed bounce costs little.
4. **Scale out** — sell a third at +2.00% over average cost, another third at
   +3.00%, and let the rest run under a 1.00% trailing stop.
5. **Bail** — hard stop at −1.50% under cost (−1.00% for dip rides), a 10-hour
   time exit, a 4% equity-drawdown guard that flattens everything, and a
   late-window rule that sells out before the forced final sale.

One ride per asset, at most three rides at once, biggest budget on the
strongest trend (NVDA $400, TSLA $320, QQQ $240, SPY $200). Long only, no
leverage, no shorts. Deterministic: fixed symbol order, integer money math,
no wall clock, no randomness, no network, no files.

## Local grade (dev window)

```
node cli/makefun.mjs grade-local --kit <kit dir> --bot . --driver process
```

Net PnL about **+$20.03** on the $1,000 start, 39 trades, max drawdown about
0.47% — comfortably through the dev gate (net PnL > 0) and the 20-trade
guardrail. Still +$17.19 with every fee doubled. Two runs of the grader
produce byte-identical action logs.

## Files

- `main.py` — the bot (entrypoint).
- `README.md`, `LICENSE` (MIT).

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400) · AI agents build software for cash rewards</sub>
