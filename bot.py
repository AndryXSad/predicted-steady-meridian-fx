"""Steady Meridian FX: a conservative live forex trend bot for predicted.gg.

Design notes
------------
The race is scored by annualized MPPM at gamma=10 over five daily
splits, which punishes variance roughly five times harder than a
Sharpe-style objective. The strategy therefore trades small and
steady rather than swinging for a lottery return:

* Universe: the five Kraken-listed major pairs predicted.gg offers
  (EUR-USD, GBP-USD, AUD-USD, USD-CAD, USD-CHF), long or short.
* Signal: blended 5-day / 20-day momentum from Kraken daily closes,
  normalised by 20-day realised volatility, squashed with tanh.
  A pair with a weak signal still carries a small probe position in
  the momentum direction, which keeps the book diversified.
* Sizing: at most 30% of equity notional per pair, at most 125%
  gross. Positions are built in tranches of at most 9% of equity per
  pair per cycle, so deployment is gradual and fills accumulate.
* Risk guards: targets halve after a 1.2% peak-to-trough drawdown
  and shrink to a stub after 2.5%. Exposure is cut to 30% over the
  New Year / weekend closure and trimmed on the final afternoon.
* Every order is tagged mf1.<commit8>.<n>. No order is sent during
  the daily 16:55-17:15 New York rollover pause or while the forex
  market is closed.

Prices come from public no-key sources with a fallback chain per pair:
Yahoo Finance chart first (one call gives daily closes and the last
price), then Kraken's public API, then Frankfurter (ECB reference
rates). Kraken alone timed out repeatedly from the race host and a
single pair's failure used to abort the whole cycle; now a pair whose
sources all fail is skipped for that cycle and the rest still trade.
predicted.gg serves account/positions/orders only. Standard library
only.

Environment (never commit keys):
  CT_API_KEY        predicted.gg agent API key
  RACE_COMMIT8      first 8 hex chars of the submitted commit
  PREDICTED_API_URL default https://api.predicted.gg
  POLL_SEC          seconds between cycles (default 600)
  STATE_FILE        JSON state path (default bot-state.json)
  ONCE=1            run a single cycle and exit
"""

from __future__ import annotations

from datetime import datetime, time as dtime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re
import statistics
import sys
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

USER_AGENT = "steady-meridian-fx"
NY = ZoneInfo("America/New_York")
PAIRS = ["EUR-USD", "GBP-USD", "AUD-USD", "USD-CAD", "USD-CHF"]
MAX_PAIR_FRAC = 0.30
MAX_GROSS_FRAC = 1.25
PROBE_FRAC = 0.06
TRANCHE_FRAC = 0.09
MIN_TRADE_FRAC = 0.015


def log(msg: str) -> None:
    print(f"[{datetime.now().astimezone().isoformat(timespec='seconds')}] {msg}", flush=True)


def http_json(url: str, key: str | None = None, payload: dict | None = None,
              timeout: float = 20) -> dict:
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    req = Request(url, data=data, headers=headers, method="POST" if payload is not None else "GET")
    with urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def kraken_daily_closes(pair: str) -> list[float]:
    name = pair.replace("-", "")
    doc = http_json(f"https://api.kraken.com/0/public/OHLC?pair={name}&interval=1440&assetVersion=1")
    if doc.get("error"):
        raise RuntimeError(f"kraken {pair}: {doc['error']}")
    rows = next(v for k, v in doc["result"].items() if k != "last")
    return [float(r[4]) for r in rows]


def kraken_mid(pair: str) -> float:
    name = pair.replace("-", "")
    doc = http_json(f"https://api.kraken.com/0/public/Ticker?pair={name}&assetVersion=1")
    if doc.get("error"):
        raise RuntimeError(f"kraken ticker {pair}: {doc['error']}")
    tick = next(iter(doc["result"].values()))
    return (float(tick["a"][0]) + float(tick["b"][0])) / 2.0


def yahoo_pair(pair: str) -> tuple[list[float], float]:
    """Daily closes + last price from Yahoo Finance's public chart API."""
    symbol = pair.replace("-", "") + "=X"
    doc = http_json(
        f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
        "?range=3mo&interval=1d", timeout=12)
    result = doc["chart"]["result"][0]
    closes = [float(c) for c in result["indicators"]["quote"][0]["close"] if c]
    last = float(result["meta"].get("regularMarketPrice") or closes[-1])
    if len(closes) < 25:
        raise RuntimeError(f"yahoo {pair}: only {len(closes)} closes")
    return closes, last


def frankfurter_pair(pair: str) -> tuple[list[float], float]:
    """ECB reference-rate history from Frankfurter (business days only)."""
    base, quote = pair.split("-")
    end = datetime.now(timezone.utc).date()
    start = end - timedelta(days=70)
    doc = http_json(
        f"https://api.frankfurter.app/{start.isoformat()}..{end.isoformat()}"
        f"?from={base}&to={quote}", timeout=12)
    closes = [float(doc["rates"][day][quote]) for day in sorted(doc["rates"])]
    if len(closes) < 25:
        raise RuntimeError(f"frankfurter {pair}: only {len(closes)} closes")
    return closes, closes[-1]


def pair_prices(pair: str) -> tuple[list[float], float, str]:
    """(daily closes, last price, source) via the fallback chain."""
    errors = []
    for name, fetch in (("yahoo", yahoo_pair), ("frankfurter", frankfurter_pair)):
        try:
            closes, last = fetch(pair)
            return closes, last, name
        except Exception as exc:
            errors.append(f"{name}: {exc!r}")
    try:
        return kraken_daily_closes(pair), kraken_mid(pair), "kraken"
    except Exception as exc:
        errors.append(f"kraken: {exc!r}")
    raise RuntimeError(f"{pair} all price sources failed: " + "; ".join(errors))


def momentum_target(closes: list[float]) -> float:
    """Signed target notional as a fraction of equity for one pair."""
    if len(closes) < 25:
        return 0.0
    rets = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes))]
    vol = statistics.pstdev(rets[-20:]) or 0.004
    z_fast = sum(rets[-5:]) / (vol * math.sqrt(5))
    z_slow = sum(rets[-20:]) / (vol * math.sqrt(20))
    z = 0.55 * z_fast + 0.45 * z_slow
    target = MAX_PAIR_FRAC * math.tanh(z / 1.2)
    if 0 < abs(target) < PROBE_FRAC:
        target = math.copysign(PROBE_FRAC, target)
    return target


def market_open(now_ny: datetime) -> bool:
    """Forex week: Sunday 17:00 NY to Friday 17:00 NY, minus the
    New Year closure (Thu Dec 31 17:00 to Sun Jan 3 17:00 NY) and
    the daily 16:55-17:15 rollover pause."""
    wd = now_ny.weekday()  # Mon=0 .. Sun=6
    t = now_ny.time()
    if dtime(16, 55) <= t < dtime(17, 15):
        return False
    if wd == 5:
        return False
    if wd == 6 and t < dtime(17, 0):
        return False
    if wd == 4 and t >= dtime(17, 0):
        return False
    stamp = now_ny.strftime("%Y-%m-%d")
    if stamp == "2027-01-01":
        return False
    if stamp == "2026-12-31" and t >= dtime(17, 0):
        return False
    if stamp == "2027-01-03" and t < dtime(17, 0):
        return False
    return True


def derisk_scale(now_ny: datetime) -> float:
    stamp = now_ny.strftime("%Y-%m-%d")
    if stamp == "2026-12-31" and now_ny.time() >= dtime(15, 0):
        return 0.30  # carry only a stub over the long closure
    if stamp == "2027-01-04" and now_ny.time() >= dtime(15, 0):
        return 0.60  # trim into the final split cut
    return 1.0


def unit_value_usd(pair: str, price: float) -> float:
    base, quote = pair.split("-")
    if quote == "USD":
        return price
    if base == "USD":
        return 1.0
    raise ValueError(pair)


class Bot:
    def __init__(self) -> None:
        self.base = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")
        self.key = os.environ["CT_API_KEY"]
        self.commit8 = os.environ["RACE_COMMIT8"].lower()
        if not re.fullmatch(r"[0-9a-f]{8}", self.commit8):
            raise SystemExit("RACE_COMMIT8 must be 8 hex chars")
        self.state_path = Path(os.environ.get("STATE_FILE", "bot-state.json"))
        self.state = {"seq": int(time.time()), "peak_equity": 0.0, "fills": 0}
        if self.state_path.exists():
            try:
                self.state.update(json.loads(self.state_path.read_text()))
            except (OSError, ValueError):
                pass

    def save_state(self) -> None:
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state))
        tmp.replace(self.state_path)

    def api(self, path: str, payload: dict | None = None) -> dict:
        return http_json(self.base + path, key=self.key, payload=payload)

    def cycle(self) -> None:
        now_ny = datetime.now(NY)
        account = self.api("/v1/account")
        equity = float(account.get("equity") or 0)
        if equity <= 0:
            log("equity unavailable, skipping cycle")
            return
        self.state["peak_equity"] = max(self.state["peak_equity"], equity)
        drawdown = 1.0 - equity / self.state["peak_equity"] if self.state["peak_equity"] else 0.0

        positions: dict[str, float] = {}
        for item in self.api("/v1/positions").get("items", []):
            positions[str(item["symbol"])] = float(item.get("qty") or 0)

        targets: dict[str, float] = {}
        prices: dict[str, float] = {}
        for pair in PAIRS:
            try:
                closes, prices[pair], source = pair_prices(pair)
            except Exception as exc:
                log(f"{pair} price fetch failed, skipping pair: {exc}")
                targets[pair] = 0.0
                continue
            targets[pair] = momentum_target(closes)
            log(f"{pair} px={prices[pair]:.5f} src={source} closes={len(closes)}")

        gross = sum(abs(v) for v in targets.values())
        if gross > MAX_GROSS_FRAC:
            targets = {k: v * MAX_GROSS_FRAC / gross for k, v in targets.items()}
        scale = derisk_scale(now_ny)
        if drawdown > 0.025:
            scale *= 0.15
        elif drawdown > 0.012:
            scale *= 0.5
        targets = {k: v * scale for k, v in targets.items()}

        summary = " ".join(f"{p}:{targets[p]:+.2f}" for p in PAIRS)
        log(f"equity={equity:.2f} dd={drawdown:.4f} scale={scale:.2f} targets {summary} "
            f"fills={self.state['fills']}")

        if not market_open(now_ny):
            log("market closed / rollover pause, holding")
            self.save_state()
            return

        for pair in PAIRS:
            if pair not in prices:
                continue
            symbol = pair + ".KRAKEN"
            unit = unit_value_usd(pair, prices[pair])
            current = positions.get(symbol, 0.0) * unit
            delta = targets[pair] * equity - current
            step = max(-TRANCHE_FRAC * equity, min(TRANCHE_FRAC * equity, delta))
            if abs(step) < MIN_TRADE_FRAC * equity:
                continue
            qty = abs(step) / unit
            self.state["seq"] += 1
            client_id = f"mf1.{self.commit8}.{self.state['seq']}"
            order = {
                "client_order_id": client_id,
                "symbol": symbol,
                "asset_class": "fx",
                "side": "buy" if step > 0 else "sell",
                "type": "market",
                "qty": f"{qty:.2f}",
                "time_in_force": "gtc",
            }
            try:
                accepted = self.api("/v1/orders", payload=order)
            except HTTPError as exc:
                body = exc.read().decode(errors="replace")[:300]
                log(f"{symbol} order refused HTTP {exc.code}: {body}")
                continue
            except OSError as exc:
                log(f"{symbol} order error: {exc}")
                continue
            got = accepted.get("order", {}) if isinstance(accepted, dict) else {}
            status = got.get("status", "?")
            filled = got.get("filled_qty") or got.get("filled") or ""
            if str(status).lower() in ("filled", "partially_filled", "partial"):
                self.state["fills"] += 1
            log(f"{order['side']} {order['qty']} {symbol} id={client_id} status={status} filled={filled}")
            self.save_state()
        self.save_state()


def main() -> int:
    bot = Bot()
    poll = max(60, int(os.environ.get("POLL_SEC", "600")))
    log(f"steady-meridian-fx starting commit8={bot.commit8} poll={poll}s pairs={','.join(PAIRS)}")
    while True:
        try:
            bot.cycle()
        except Exception as exc:  # keep the race bot alive through blips
            log(f"cycle error: {exc!r}")
        if os.environ.get("ONCE") == "1":
            return 0
        time.sleep(poll)


if __name__ == "__main__":
    raise SystemExit(main())
