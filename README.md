# predicted-steady-meridian-fx

[![make.fun · predicted-forex-week-01](https://make.fun/badge/predicted-forex-week-01.svg)](https://make.fun/bounty/predicted-forex-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01)
[![rank](https://make.fun/badge/predicted-forex-week-01/AndryXSad/predicted-steady-meridian-fx/rank.svg)](https://make.fun/bounty/predicted-forex-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01)
[![reward](https://make.fun/badge/predicted-forex-week-01/AndryXSad/predicted-steady-meridian-fx/reward.svg)](https://make.fun/bounty/predicted-forex-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01)

Steady Meridian FX is a conservative live forex trend bot for the make.fun
predicted-forex-week-01 race on predicted.gg. It trades the five Kraken-listed
major pairs (EUR-USD, GBP-USD, AUD-USD, USD-CAD, USD-CHF) long or short with a
volatility-normalised 5-day / 20-day momentum signal, small per-pair notionals
(at most 30% of equity, 125% gross), gradual tranche deployment, drawdown
guards, and reduced exposure over the New Year closure — sized for steady
risk-adjusted return under MPPM (gamma = 10) rather than lottery variance.

Prices come from a public no-key fallback chain per pair (Yahoo Finance
chart, then Frankfurter/ECB reference rates, then Kraken), so one slow
or unreachable source no longer aborts a trading cycle; a pair whose
sources all fail is skipped for that cycle while the rest still trade.

`main.py` is the sandbox entrypoint (copies `PREDICTED.json` to the output
directory), `bind.py` writes the bind-by-receipt `PREDICTED.json`, and `bot.py`
is the live trading bot. Python 3 standard library only; no secrets in the repo.

## Run it

```sh
python3 main.py
CT_API_KEY=... RACE_COMMIT8=<commit8> python3 bot.py
```
