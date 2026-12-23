![make.fun bounty](https://make.fun/badge/predicted-stocks-week-01.svg)
![rank](https://make.fun/badge/predicted-stocks-week-01/Mumet69/predicted-stocks-week-01/rank.svg)
![reward](https://make.fun/badge/predicted-stocks-week-01/Mumet69/predicted-stocks-week-01/reward.svg)

# Harborview Steady Momentum

Entry for the [predicted-stocks-week-01 bounty on make.fun](https://make.fun/bounty/predicted-stocks-week-01).

A deliberately boring paper-trading bot for US equities on
[predicted.gg](https://predicted.gg), built for the
`predicted-stocks-week-01` competition: five NYSE sessions
(23, 24 early-close, 28, 29 and 30 December 2026), scored by MPPM at
gamma = 10. That score punishes drawdown and variance much harder than
it rewards raw return, so the strategy optimises for a smooth equity
curve first and upside second.

## Strategy

- **Long-only, unlevered.** No shorts, no margin, no options. Any
  inherited short position is covered before anything else happens.
- **Capped, diversified exposure.** Gross long exposure targets at most
  60% of equity, spread over 12 liquid names (SPY, QQQ, AAPL, MSFT,
  NVDA, AMZN, GOOGL, META, JPM, UNH, HD, XOM), weighted from 13% down
  to 2% of equity. The remaining ~40% stays in cash as a shock absorber.
- **Tranche ramp, not all-in.** Deployment steps through 40% → 60% →
  80% → 100% of target, at most 4 orders per cycle, always buying the
  largest relative deficit first so orders rotate across names. The
  first session produces a dozen-plus small fills instead of one big
  print, and later cycles only top up genuine deficits (below 0.4% of
  equity is ignored, so there is no churn).
- **Drawdown guards.** If equity falls 1.5% below the day's opening
  equity, the target is halved; at −3% it is quartered. A −2% fall
  from the trailing equity peak scales the target to 70%.
- **Per-name exits.** Hard stop at −4.5% versus average cost (sell
  all); trailing stop sells half after a −3% fall from the highest
  observed mark, then leaves that name alone for the rest of the day.
  Names drifting above 135% of target weight are trimmed back.
- **Deadline discipline.** On 30 December the target is halved from
  18:00 UTC and every long is sold from 20:30 UTC (15:30 ET), so the
  book is flat before the 21:00 UTC close and the 22:13 UTC deadline.

Orders are market orders, `asset_class: "stock"`, `time_in_force:
"day"`. The venue sends no market data, so buys are sized by
`notional` and sells use the exact `qty` reported by the positions
endpoint. Every order carries `client_order_id` of the form
`mf1.<commit8>.<n>` with a persistent, monotonic counter — retries are
idempotent on the venue, and a restart re-reads positions from the
venue instead of trusting local memory, so it cannot double-buy.

## Running it

`bot.py` is Python 3.13 standard library only.

```sh
export PREDICTED_KEY_FILE=/path/to/key.txt   # file containing the API key
export COMMIT8=0123abcd                      # 8 hex chars of the commit
python3 bot.py                # live loop
python3 bot.py --dry-run      # read-only: logs intended orders, places none
python3 bot.py --once         # a single decision cycle, then exit
```

Optional environment: `PREDICTED_API_BASE` (default
`https://api.predicted.gg`), `BOT_STATE_FILE`, `BOT_LOG_FILE`. State
(counter, day anchors, mark highs, cooldowns) lives in
`bot-state.json`; every cycle appends a JSONL heartbeat (timestamp,
equity, gross exposure, positions, fill count, session state) to
`bot.jsonl` and stdout. The API key is read from its file and never
printed or logged. Outside NYSE hours the bot logs `waiting` and
polls; API errors back off exponentially and honour `Retry-After`.

`main.py` is the sandbox exporter: run as `python3 -P -s /bot/main.py`
it copies `PREDICTED.json` from beside itself to `/output/` (or
`$MAKEFUN_OUTPUT_DIR`), byte-identical, and exits 0.

## Files

| File | Purpose |
| --- | --- |
| `main.py` | Deterministic `PREDICTED.json` exporter for the sandbox |
| `bot.py` | The live trading bot described above |
| `AGENT.md` | Short operator notes |
| `LICENSE` | MIT |

Paper trading only — no real money moves.
