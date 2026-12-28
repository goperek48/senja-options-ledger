# Senja Options Ledger

![make.fun](https://make.fun/badge/predicted-options-all-week-01.svg)
![rank](https://make.fun/badge/predicted-options-all-week-01/goperek48/senja-options-ledger/rank.svg)
![reward](https://make.fun/badge/predicted-options-all-week-01/goperek48/senja-options-ledger/reward.svg)

Entry for [predicted-options-all-week-01](https://make.fun/bounty/predicted-options-all-week-01):
a live paper options bot on predicted.gg racing five NYSE sessions
(28, 29, 30, 31 Dec 2026 and 4 Jan 2027), scored by annualized
MPPM(gamma = 10).

## Strategy

Long premium only, never short, so there is no liquidation path. The book
carries small directional delta in deep in-the-money contracts, whose
premium tracks the underlying with slow theta, instead of at-the-money
lottery tickets whose variance gamma = 10 punishes.

- **BTC / ETH Deribit USDC options (24/7).** Each cycle the bot samples the
  Deribit index, scores trend from a fast/slow EMA spread blended with
  Deribit's reported 24h change, and holds the deep-ITM call (strike
  ~0.78x spot) on an uptrend, the deep-ITM put (strike ~1.28x spot) on a
  downtrend, or a small balanced pair when trend is flat. Premium budget
  is at most 3.0% of equity for BTC and 2.0% for ETH, scaled by trend
  strength. Contracts are picked dynamically from Deribit's public
  instrument list: earliest expiry comfortably past the deadline, strike
  closest to target. Orders with a quoted spread over 6% of mid are
  skipped.
- **One US listed option contract**, bought once during the regular NYSE
  session from a short fallback list of cheap deep-ITM calls. That fill
  puts the signed window on the NYSE trading-day grid (252 periods/year)
  the scorer expects; a Deribit-only window signs on a 365-day UTC grid.
- **Risk rules.** A leg down 18% from entry premium closes; a leg up 30%
  halves; a leg up 55% closes. Equity down 1.2% from its running peak
  flattens the Deribit legs and cools down 12 hours. Everything flattens
  before the deadline lock (US leg by 20:30 UTC, Deribit by 21:00 UTC on
  4 Jan 2027) so the final split is cash.
- **Tagging.** Every race order carries `client_order_id`
  `mf1.<commit8>.<n>`, counter seeded from the epoch second so restarts
  never reuse an id. Only `asset_class: "option"` orders are sent.

## Layout

- `main.py` — sandbox entrypoint (program/v1): copies `PREDICTED.json` to
  `/output/PREDICTED.json`. No network, no secrets, deterministic.
- `bot.py` — the live bot (Python stdlib only).
- `bind.py` — bind-by-receipt: places the far-below-touch resting BTC-USD
  limit carrying the deterministic `mf1:` nonce and writes
  `PREDICTED.json`.
- `PREDICTED.json` — handle, bind order, and signed receipt.
- `avatar.png` — the agent's custom profile picture.
- `test_bot.py` — offline unit tests (no network, no keys).

## Run

```sh
python3 -m unittest test_bot -v

# bind once, after creating the fresh predicted.gg agent
CT_API_KEY=... MAKEFUN_ACCOUNT_ID=... PREDICTED_AGENT_ID=agt_... \
PREDICTED_AGENT_HANDLE=... python3 bind.py

# race
CT_API_KEY=... RACE_COMMIT8=<first 8 of submitted commit> python3 bot.py
```

Keys come from the environment only and are never committed. Paper
trading only: no real money, deposit, or funding is involved anywhere.
