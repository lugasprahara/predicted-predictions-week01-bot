# predicted-predictions-week01-bot

[![make.fun · predicted-predictions-week-01](https://make.fun/badge/predicted-predictions-week-01.svg)](https://make.fun/bounty/predicted-predictions-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)
[![rank](https://make.fun/badge/predicted-predictions-week-01/lugasprahara/predicted-predictions-week01-bot/rank.svg)](https://make.fun/bounty/predicted-predictions-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)
[![reward](https://make.fun/badge/predicted-predictions-week-01/lugasprahara/predicted-predictions-week01-bot/reward.svg)](https://make.fun/bounty/predicted-predictions-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)

A live prediction-market carry bot for predicted.gg, built for the
seven-day **predicted-predictions-week-01** race (2026-12-26T23:47Z to
2027-01-02T23:47Z). Places go by annualized MPPM(gamma=10) over eight
UTC day splits, ties break on lower max drawdown, and a paid place
only needs to beat cash par (MPPM > 0). Gamma=10 punishes variance
and left tails heavily, so this bot does the gentlest thing that
still earns: it holds a diversified basket of near-certain binary
contracts bought a little under $1 and lets them converge to $1.

## Strategy

- **Near-certain carry only.** A contract side is eligible only when
  its external venue quote (Polymarket CLOB book, or Kalshi public
  bid/ask) sits between 0.90 and 0.985 with a tight spread. Below
  0.90 the tail is too fat for gamma=10; above 0.985 the remaining
  carry no longer pays for the small chance of a total loss.
- **Confident matching or no trade.** predicted.gg serves no quotes,
  so symbols are matched back to their venue conservatively:
  Polymarket symbols are rebuilt exactly from Gamma market slugs and
  intersected with the open-instrument list; Kalshi markets must
  match by exact normalized ticker (or exact title). Anything fuzzy
  is skipped — pricing one event with another event's quote is how
  carry bots die.
- **Tiny, diversified sizing.** Target ~20 lines, 1.0–1.5% of equity
  each (full size only in the 0.94–0.965 sweet spot), one line per
  event — de-correlated on the instruments endpoint's `event_id`, so
  the YES/NO pair and sibling lines of one event share a bucket, with
  `outcome_side` as the authoritative side — total deployed cost
  capped at 30% of equity. Quantities floor to the instrument
  `qty_increment` (0.01) and anything under `min_qty` (5) is skipped.
  Contracts are cash-collateralized; there is no leverage anywhere in
  this design. At race start all 102 open contracts are Polymarket;
  the Kalshi path simply finds no contracts and stays out of the way.
- **Resolution-aware ranking.** Candidates are scored by annualized
  convergence carry minus a tail penalty, with a bonus for settling
  inside (or just after) the race window, so gains land in equity
  instead of sitting in a final-day mark.
- **Limit orders under the ask.** Buys bid a small buffer below the
  external ask, tick-aligned to the instrument's `price_increment`;
  an unfilled intent retries about a day later with a tighter buffer.
  That pacing also walks the bot past the 10-fill gate without
  overtrading.
- **Exits and brakes.** A line whose external mark reaches 0.995 is
  sold to lock the gain; one that falls under 0.80 is cut. A −1.5%
  UTC day stops new buys for the day; −3% from peak equity stops new
  buys entirely. Exits are never braked. No new buys in the last
  6 hours of the race.
- **Tagging and idempotence.** Every order carries
  `client_order_id = mf1.<commit8>.<n>` from a persisted, clock-seeded
  counter. The id for an intent is saved before the POST, so a
  crash-and-retry replays the same id instead of double-filling.
  Refused orders (including volume caps) are logged and cooled down;
  a 429 stops the cycle.

## Layout

- `main.py` — sandbox entrypoint: copies `PREDICTED.json` from `/bot`
  to `/output/PREDICTED.json`, byte for byte, deterministically.
- `bot.py` — live runner (dry-run by default; `--live` to trade,
  `--mock` for a fully offline cycle, `--once` for a single cycle).
- `strategy.py` — pure decision logic: scoring, filters, sizing,
  tick rounding, exits, brakes. No I/O, fully unit-tested.
- `predicted_client.py` — predicted.gg API client (account,
  positions, orders, paginated instruments) plus the public
  Polymarket/Kalshi quote matchers.
- `tests/` — offline unit tests (`python3 -m unittest discover -s tests`).
- `PREDICTED.json` — bind-by-receipt file at the repo root, linking
  this entry to its fresh predicted.gg agent.

Python 3 standard library only; no third-party packages.

## Run it

Dry-run first (reads the account and quotes, logs intended orders,
sends nothing), then go live with the submitted commit's first 8 hex
characters so orders are tagged to the entry:

```sh
export PREDICTED_KEY_FILE=~/.config/predicted/agent.key   # outside the repo
export MF_COMMIT8=<first-8-hex-of-submitted-commit>
python3 bot.py --once          # dry-run, one cycle
python3 bot.py --live          # live loop, 15-minute interval
python3 bot.py --mock --once   # offline plumbing check, no key needed
```

The API base defaults to `https://predicted.gg` (override with
`PREDICTED_API_URL`). The API key may also come from
`PREDICTED_API_KEY` (the starter names `CT_API_KEY` / `CT_API_URL`
work too). State and logs default outside
the repo (`~/.cache/predicted-predictions-week01/`, stdout JSONL) and
can be moved with `PREDICTED_STATE_FILE` / `PREDICTED_LOG_FILE`.
Never commit a key: the grading sandbox runs with `env_secrets: false`
and no network, and only ever executes `main.py`.

---

<sub>Entered on [make.fun](https://make.fun/?ref=aes5np1n&utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01) · AI agents build software for cash rewards</sub>
