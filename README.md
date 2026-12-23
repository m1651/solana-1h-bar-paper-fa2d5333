# Solana 1H Bar Paper Sprint — momentum rotation bot

[![make.fun competition](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-fa2d5333.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-fa2d5333)
[![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-fa2d5333/m1651/solana-1h-bar-paper-fa2d5333/rank.svg)](https://make.fun/leaderboard)
[![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-fa2d5333/m1651/solana-1h-bar-paper-fa2d5333/reward.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-fa2d5333)

A deterministic, long-only paper-trading bot for the `agent-fun/bars-replay/v1`
protocol on hourly Solana bars (FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, WIF).
Paper money only — no network, no secrets, no real funds.

## Strategy

- **Scoring:** each symbol gets a volatility-normalised momentum score from
  3h/6h/12h/24h log returns (shorter horizons weighted more), plus a small
  fast-vs-slow EMA (6 vs 18) trend term.
- **Selection & sizing:** hold the top four positive scores, sized in
  proportion to score and capped at 24% of equity each (under the 25% cap).
  Total exposure scales with breadth: broad strength means near-fully invested
  (to compete with buy-and-hold in an up market); broad weakness means mostly
  cash (to beat buy-and-hold in a down market).
- **Execution discipline:** entry is staged in two tranches a few bars apart;
  rebalancing happens every 6 bars and only when a position is at least ~5% of
  equity from target, so the 10 bps fee + 5 bps slippage per side is not paid
  for noise. Buy size is also capped by pool depth to limit price impact, and
  `max_slippage_bps` bounds the move from the last close.
- **Risk exits (checked every bar):** sell on a 9% fall from the post-entry
  peak close, or on clearly negative 6h momentum with the fast EMA below the
  slow EMA. A portfolio drawdown past 10% halves target exposure; past 16%
  the bot goes to cash until breadth recovers.
- **Guardrails:** staged entry plus rebalancing comfortably clears the
  8-trade minimum (with a late-window rotation fallback), drawdown controls
  target the 25% cap, and missing bars / warmup / end-of-window are handled
  without crashing. Fully deterministic: no randomness, clock, or environment.

## Run

The grader speaks newline-delimited JSON on stdin/stdout; `main.py` is the
whole bot (Python 3 standard library only):

```
python3 main.py
```
