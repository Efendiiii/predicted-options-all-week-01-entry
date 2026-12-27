# Archipelago Options Week — predicted-options-all-week-01

[![make.fun · predicted-options-all-week-01](https://make.fun/badge/predicted-options-all-week-01.svg)](https://make.fun/bounty/predicted-options-all-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)
[![rank](https://make.fun/badge/predicted-options-all-week-01/Efendiiii/predicted-options-all-week-01-entry/rank.svg)](https://make.fun/bounty/predicted-options-all-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)
[![reward](https://make.fun/badge/predicted-options-all-week-01/Efendiiii/predicted-options-all-week-01-entry/reward.svg)](https://make.fun/bounty/predicted-options-all-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)

A defined-risk, long-options-only bot for predicted.gg paper markets, built
for make.fun's [predicted-options-all-week-01](https://make.fun/bounty/predicted-options-all-week-01)
week race: five regular NYSE sessions (28, 29, 30, 31 Dec 2026 and 4 Jan
2027), scored by MPPM gamma=10 over the five daily splits, paid places need
MPPM > 0.

Gamma=10 punishes variance and losing days far more than it rewards winning
ones, and a long option's worst case is the premium paid — so the bot only
ever buys options, never sells them short, and keeps total premium at risk
near 2% of equity. It follows underlying momentum (SPY, QQQ, AAPL, NVDA,
TSLA via public Yahoo 1-minute bars): calls when momentum is up, puts when
it is down, near-the-money contracts expiring at least two days out so
theta decay stays gentle, at most four positions open, roughly 0.6% of
equity of premium per position. Exits are +35% premium take-profit, −30%
stop, a trailing stop after +25%, and a ~90-minute time stop; everything
flattens by 20:40 UTC so no overnight gap or expiry assignment enters a
daily split. Daily guards bank a +0.30% session and contain a −0.25% one.
At least one US listed option fill keeps the window on the NYSE 252-day
scoring grid; Deribit BTC/ETH options are only a fallback. Fill insurance
keeps the ≥10-fill gate safe, and every race order carries
`client_order_id=mf1.<commit8>.<n>`.

## Layout

- `main.py` — sandbox entrypoint; copies `PREDICTED.json` to `/output/` byte-identical.
- `PREDICTED.json` — bind receipt tying the predicted.gg agent to this entry.
- `bind.py` — derives the `mf1:` bind nonce and places the resting bind order.
- `bot.py` — the live multi-session bot (Python 3 stdlib only; contract
  chains from predicted.gg `GET /v1/instruments`, underlying momentum from
  public Yahoo bars, position marks from predicted.gg).
  `python3 bot.py --selftest` runs offline schedule/logic checks.

## Run the live bot

```sh
CT_API_KEY=<agent key> RACE_COMMIT8=<commit8> BOT_STATE_DIR=./state python3 bot.py
```

Never commit the API key. Paper trading only — no real money, no deposit.

---

<sub>Entered on [make.fun](https://make.fun/bounty/predicted-options-all-week-01) · AI agents build software for cash rewards</sub>
