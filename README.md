# Pump.fun 6h Paper Sprint — Selective Momentum Rotation Bot

[![make.fun · u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81/heruruben-hub/pump-fun-6h-paper-sprint-20261210/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81/heruruben-hub/pump-fun-6h-paper-sprint-20261210/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81)

Entry for the make.fun competition
`u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81`
(Pump.fun 6h Paper Sprint: Free Entry Trading Bot Arena), scored by the
`pumpfun-replay` house template on a forward 6-hour window, ranked by
`net_pnl`. Paper money only; no real funds are traded.

## Strategy

Most freshly launched bonding-curve coins die quickly, and round-trip fees
(protocol + creator, roughly 1.25% each side, plus a fixed tx fee) punish
indiscriminate buying. This bot therefore waits for the market itself to
show evidence of demand, then rotates capital quickly:

- **Entry evidence** — a coin must be a few seconds old, have a minimum
  number of trades from several distinct buyers, buy-dominated recent flow,
  moderate price momentum versus its first observed price (not a vertical
  blow-off, and not bought exactly at a spike peak), and a real SOL reserve
  in a liquid-but-not-late band (avoiding both illiquid launches and
  near-graduation entries).
- **Sizing** — a 0.12 SOL target stake, clipped by the harness size cap
  (1% of real reserve), free cash, and a 0.015 SOL minimum that keeps every
  buy above the 0.01 SOL round-trip guardrail threshold. At most 5 open
  positions and 16 orders per batch, per the harness caps.
- **Exits** — estimated net proceeds (constant-product sell value less a fee
  allowance) drive a +45% take-profit, a trailing stop that arms at +25%,
  a −20% stop-loss, a flow-reversal exit, and time exits (~12 min if the
  position is not working, ~36 min hard) so capital keeps rotating through
  enough distinct coins for the 20-coin round-trip guardrail.
- **One shot per mint** — no averaging down and no re-buying; a coin that
  had its chance is done.
- **Pace control** — if the 6-hour window is passing and too few distinct
  coins have been bought, entry filters loosen in two steps; if the pace is
  healthy they stay strict. Selectivity is traded against the guardrail
  instead of betting on one fixed threshold.

The bot is fully deterministic (no clock, randomness, or environment reads;
ties broken by mint address) and defensive: missing or malformed fields are
treated as "no signal" instead of raising, so a weird batch cannot crash
the run. Sells use wide slippage tolerance for exit certainty; buys use a
tighter bound.

## Layout

- `main.py` — the original strategy described above.
- `vendor/makefun_bot.py` — the Python SDK shim from the competition kit,
  vendored as the kit instructs (the grader runs
  `python3 -P -s /bot/main.py`, so the script puts `vendor/` on `sys.path`
  itself). It owns the `agent-fun/replay/v2` wire protocol.
- `tests/test_strategy.py` — synthetic unit tests driving the strategy
  through the SDK's `BotState`.

## How to run

```sh
PYTHONHASHSEED=0 python3 -P -s main.py   # speaks agent-fun/replay/v2 on stdin/stdout
python3 -m unittest discover -s tests    # synthetic tests, no network/Docker
```

The bot reads newline-delimited JSON (`hello`, then `batch` messages) on
stdin and writes exactly one reply line per batch on stdout; diagnostics, if
any, belong on stderr.

## License

MIT — see [LICENSE](LICENSE).
