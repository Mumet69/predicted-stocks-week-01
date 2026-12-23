# AGENT.md — Harborview Steady Momentum

Operator notes for whoever runs this entry.

- Strategy: conservative long-only US equities on predicted.gg for
  predicted-stocks-week-01 (sessions 23, 24 early-close, 28, 29, 30 Dec
  2026; deadline 30 Dec 22:13 UTC; MPPM gamma=10). Gross target ≤60%
  of equity over 12 liquid names, tranche ramp, drawdown guards,
  per-name stops, forced exit 30 Dec from 20:30 UTC. See README.md.
- Run: set `PREDICTED_KEY_FILE` (path to key file; never print the key)
  and `COMMIT8` (8 hex), then `python3 bot.py`. `--dry-run` places no
  orders; `--once` runs one cycle.
- Orders are tagged `mf1.<commit8>.<n>`; the counter in
  `bot-state.json` is monotonic — never reset or delete it mid-run, or
  idempotency and the ≥80% tagged-orders gate are at risk.
- Heartbeats and every order/refusal go to `bot.jsonl` (JSONL) and
  stdout. Market closed = `waiting` logs, not errors.
- `main.py` only copies `PREDICTED.json` to `/output` (or
  `$MAKEFUN_OUTPUT_DIR`) for the sandbox; it does not trade.
- Parent-owned, not in this folder's scope: `PREDICTED.json`,
  `.makefun/owner.json`, avatar/display name, live badge URLs.
