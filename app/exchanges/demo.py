"""Simulated exchange for demo mode (DEMO_MODE=true).

The panel normally needs exchange keys and network access to Bybit and Binance before
it shows anything. In demo mode every adapter is replaced by this one: the worker, the
services and the web panel run unchanged, only the data source is simulated. That
makes the whole pipeline (sync, valuation, positions, signals, alerts) visible in a
minute, with no keys and no network.

Prices are a deterministic function of time: a sum of slow waves plus small noise per
minute. The same moment always gives the same price, so a candle, the ticker and the
order book never contradict each other, and a restart doesn't rewrite history.
"""

import asyncio
import hashlib
import math
import time
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal

from app.exchanges.base import (
    SIDE_BUY,
    SIDE_SELL,
    BalanceEntry,
    ExchangeError,
    KeyCheck,
    MarketInfo,
    OhlcvBar,
    OrderResult,
    TickerInfo,
    TradeInfo,
)

QUOTE = "USDT"

# Base price and how much the coin swings compared with BTC.
COINS: dict[str, tuple[Decimal, float]] = {
    "BTC": (Decimal("97000"), 1.0),
    "ETH": (Decimal("3600"), 1.25),
    "SOL": (Decimal("210"), 1.6),
    "BNB": (Decimal("690"), 0.9),
    "XRP": (Decimal("2.30"), 1.7),
    "DOGE": (Decimal("0.38"), 2.0),
    "ADA": (Decimal("1.02"), 1.6),
    "LINK": (Decimal("24.5"), 1.5),
    "AVAX": (Decimal("42"), 1.7),
    "DOT": (Decimal("7.8"), 1.5),
    "LTC": (Decimal("105"), 1.2),
    "TON": (Decimal("5.9"), 1.4),
}

# Binance quotes a hair above Bybit, so the exchange comparison has something to show.
EXCHANGE_SKEW = {"bybit": 0.0, "binance": 0.0004}

# (amplitude of log-price, period in seconds) for BTC; other coins are scaled.
WAVES = (
    (0.11, 41 * 86400),
    (0.055, 11 * 86400),
    (0.028, 2.7 * 86400),
    (0.011, 9 * 3600),
    (0.004, 47 * 60),
)
NOISE = 0.0012

TIMEFRAME_SECONDS = {"1m": 60, "5m": 300, "15m": 900, "1h": 3600, "4h": 14400, "1d": 86400}

# Holdings of the demo account per exchange.
BALANCES: dict[str, dict[str, Decimal]] = {
    "bybit": {
        "BTC": Decimal("0.42"),
        "ETH": Decimal("3.1"),
        "SOL": Decimal("45"),
        "USDT": Decimal("2150"),
    },
    "binance": {
        "BTC": Decimal("0.15"),
        "ETH": Decimal("1.2"),
        "LINK": Decimal("120"),
        "USDT": Decimal("900"),
    },
}

# Trade history that adds up to the balances above: (days ago, side, amount).
TRADES: dict[str, dict[str, list[tuple[float, str, Decimal]]]] = {
    "bybit": {
        "BTC": [(62, SIDE_BUY, Decimal("0.30")), (34, SIDE_BUY, Decimal("0.20")), (9, SIDE_SELL, Decimal("0.08"))],
        "ETH": [(55, SIDE_BUY, Decimal("2.0")), (21, SIDE_BUY, Decimal("1.1"))],
        "SOL": [(40, SIDE_BUY, Decimal("60")), (6, SIDE_SELL, Decimal("15"))],
    },
    "binance": {
        "BTC": [(48, SIDE_BUY, Decimal("0.15"))],
        "ETH": [(27, SIDE_BUY, Decimal("1.2"))],
        "LINK": [(17, SIDE_BUY, Decimal("150")), (3, SIDE_SELL, Decimal("30"))],
    },
}


# --- Price model ---


def _unit(*parts: object) -> float:
    """Stable pseudo-random number in [0, 1) for the given key."""
    digest = hashlib.blake2b(":".join(map(str, parts)).encode(), digest_size=8).digest()
    return int.from_bytes(digest, "big") / 2**64


def price_at(exchange_code: str, base: str, ts: float) -> float:
    """Price of BASE/USDT at a unix timestamp."""
    if base == QUOTE:
        return 1.0
    anchor, vol = COINS[base]
    log_p = 0.0
    for i, (amp, period) in enumerate(WAVES):
        phase = _unit(base, "phase", i) * 2 * math.pi
        log_p += amp * vol * math.sin(2 * math.pi * ts / period + phase)
    log_p += (_unit(base, "noise", int(ts // 60)) - 0.5) * 2 * NOISE * vol
    return float(anchor) * math.exp(log_p) * (1 + EXCHANGE_SKEW.get(exchange_code, 0.0))


def _decimals(price: float) -> int:
    if price >= 1000:
        return 2
    if price >= 10:
        return 3
    if price >= 1:
        return 4
    return 6


def _d(value: float, places: int) -> Decimal:
    return Decimal(str(value)).quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)


def _base_of(symbol: str) -> str:
    base, _, quote = symbol.partition("/")
    if quote != QUOTE or base not in COINS:
        raise ExchangeError(f"В демо-режиме нет пары {symbol}.")
    return base


def _bar(exchange_code: str, base: str, start: float, seconds: int, now: float) -> OhlcvBar:
    end = min(start + seconds, now)
    samples = [price_at(exchange_code, base, start + (end - start) * k / 10) for k in range(11)]
    places = _decimals(samples[0])
    swing = max(samples) / min(samples) - 1
    # Busier when the price moves, and fewer coins traded the pricier the coin is.
    activity = 0.4 + _unit(base, "vol", int(start)) + swing * 40
    # Roughly $4k a minute for a $1 coin, a few million a day for small caps.
    volume = activity * seconds / 60 * 4000 / math.sqrt(float(COINS[base][0]))
    return OhlcvBar(
        open_time=datetime.fromtimestamp(start, tz=timezone.utc),
        open=_d(samples[0], places),
        high=_d(max(samples), places),
        low=_d(min(samples), places),
        close=_d(samples[-1], places),
        volume=_d(volume, 4),
    )


# --- Adapter ---


class DemoAdapter:
    """Same interface as CcxtAdapter, backed by the price model above."""

    def __init__(
        self,
        exchange_code: str,
        *,
        api_key: str | None = None,
        api_secret: str | None = None,
        testnet: bool = False,
        clock=time.time,
    ) -> None:
        if exchange_code not in BALANCES:
            raise ExchangeError(f"Биржа {exchange_code} не поддерживается.")
        self.code = exchange_code
        self.testnet = testnet
        self._clock = clock

    async def __aenter__(self) -> "DemoAdapter":
        return self

    async def __aexit__(self, *exc_info) -> None:
        await self.close()

    async def close(self) -> None:
        return None

    async def check_key(self) -> KeyCheck:
        # Paper trading works without trading rights; live trading stays locked.
        return KeyCheck(is_valid=True, can_trade=False, permissions_known=True)

    async def fetch_balances(self) -> list[BalanceEntry]:
        return [
            BalanceEntry(asset=asset, free=amount, locked=Decimal(0), total=amount)
            for asset, amount in BALANCES[self.code].items()
        ]

    async def fetch_markets(self) -> list[MarketInfo]:
        markets = []
        for base, (anchor, _) in COINS.items():
            places = _decimals(float(anchor))
            markets.append(
                MarketInfo(
                    symbol=f"{base}/{QUOTE}",
                    raw_symbol=f"{base}{QUOTE}",
                    base=base,
                    quote=QUOTE,
                    price_precision=places,
                    amount_precision=6 if anchor > 100 else 2,
                    min_amount=Decimal("0.0001") if anchor > 100 else Decimal("1"),
                    tick_size=Decimal(1).scaleb(-places),
                )
            )
        return markets

    async def fetch_tickers(self, symbols: list[str] | None = None) -> list[TickerInfo]:
        now = self._clock()
        wanted = symbols or [f"{base}/{QUOTE}" for base in COINS]
        tickers = []
        for symbol in wanted:
            try:
                base = _base_of(symbol)
            except ExchangeError:
                continue
            last = price_at(self.code, base, now)
            day = [price_at(self.code, base, now - 86400 * k / 48) for k in range(49)]
            places = _decimals(last)
            spread = last * 0.0001
            volume = sum(b.volume for b in [_bar(self.code, base, now - 86400, 86400, now)])
            tickers.append(
                TickerInfo(
                    symbol=symbol,
                    last=_d(last, places),
                    bid=_d(last - spread, places),
                    ask=_d(last + spread, places),
                    high_24h=_d(max(day), places),
                    low_24h=_d(min(day), places),
                    volume_24h=volume,
                    quote_volume_24h=_d(float(volume) * last, 2),
                    change_24h_pct=_d((last / day[-1] - 1) * 100, 2),
                )
            )
        return tickers

    async def fetch_ohlcv(
        self,
        symbol: str,
        timeframe: str,
        *,
        since: datetime | None = None,
        limit: int = 500,
    ) -> list[OhlcvBar]:
        base = _base_of(symbol)
        seconds = TIMEFRAME_SECONDS.get(timeframe)
        if seconds is None:
            raise ExchangeError(f"Неизвестный таймфрейм {timeframe}.")
        now = self._clock()
        last_open = now // seconds * seconds
        if since is not None:
            first_open = since.timestamp() // seconds * seconds
            first_open = max(first_open, last_open - (limit - 1) * seconds)
        else:
            first_open = last_open - (limit - 1) * seconds
        bars = []
        start = first_open
        while start <= last_open and len(bars) < limit:
            bars.append(_bar(self.code, base, start, seconds, now))
            start += seconds
        return bars

    async def fetch_my_trades(
        self,
        symbol: str,
        *,
        since: datetime | None = None,
        limit: int = 500,
    ) -> list[TradeInfo]:
        base = _base_of(symbol)
        now = self._clock()
        # Trades are anchored to whole days so they keep their ids across restarts.
        today = now // 86400 * 86400
        result = []
        for n, (days_ago, side, amount) in enumerate(TRADES[self.code].get(base, [])):
            ts = today - days_ago * 86400 + 11 * 3600
            executed_at = datetime.fromtimestamp(ts, tz=timezone.utc)
            if since is not None and executed_at <= since:
                continue
            price = price_at(self.code, base, ts)
            places = _decimals(price)
            cost = _d(price * float(amount), 2)
            result.append(
                TradeInfo(
                    external_id=f"demo-{self.code}-{base}-{n}-{int(ts)}",
                    symbol=symbol,
                    side=side,
                    price=_d(price, places),
                    amount=amount,
                    cost=cost,
                    executed_at=executed_at,
                    order_id=f"demo-order-{base}-{n}",
                    fee=_d(float(cost) * 0.001, 4),
                    fee_asset=QUOTE,
                )
            )
        return result[:limit]

    async def create_market_order(self, symbol: str, side: str, amount: Decimal) -> OrderResult:
        if side not in (SIDE_BUY, SIDE_SELL):
            raise ExchangeError(f"Неизвестное направление ордера: {side}")
        base = _base_of(symbol)
        now = self._clock()
        price = _d(price_at(self.code, base, now), _decimals(price_at(self.code, base, now)))
        return OrderResult(
            external_id=f"demo-{int(now * 1000)}",
            symbol=symbol,
            side=side,
            amount=amount,
            price=price,
            status="closed",
            filled=amount,
            average_price=price,
        )


# --- WebSocket stand-in for the live order book and trade feed ---


class DemoStreamClient:
    """Mimics the two ccxt.pro calls the stream hub uses."""

    BOOK_INTERVAL = 1.0
    TRADES_INTERVAL = 0.8

    def __init__(self, exchange_code: str, clock=time.time) -> None:
        self.code = exchange_code
        self._clock = clock

    async def watch_order_book(self, symbol: str, depth: int = 20) -> dict:
        await asyncio.sleep(self.BOOK_INTERVAL)
        base = _base_of(symbol)
        now = self._clock()
        mid = price_at(self.code, base, now)
        step = mid * 0.00015
        tick = int(now)
        bids = [[mid - step * (i + 1), round(0.05 + _unit(base, "bid", tick, i) * 2, 4)] for i in range(depth)]
        asks = [[mid + step * (i + 1), round(0.05 + _unit(base, "ask", tick, i) * 2, 4)] for i in range(depth)]
        scale = 1 / float(COINS[base][0]) ** 0.5 * 30
        for row in bids + asks:
            row[1] = round(row[1] * scale, 4)
        return {"bids": bids, "asks": asks, "timestamp": int(now * 1000)}

    async def watch_trades(self, symbol: str) -> list[dict]:
        await asyncio.sleep(self.TRADES_INTERVAL)
        base = _base_of(symbol)
        now = self._clock()
        price = price_at(self.code, base, now)
        tick = int(now * 10)
        trade = {
            "price": price * (1 + (_unit(base, "tp", tick) - 0.5) * 0.0002),
            "amount": round((0.01 + _unit(base, "ta", tick)) * 20 / float(COINS[base][0]) ** 0.5, 4),
            "side": SIDE_BUY if _unit(base, "ts", tick) > 0.5 else SIDE_SELL,
            "timestamp": int(now * 1000),
        }
        # Like ccxt.pro: each call returns the trades that arrived since the previous one.
        return [trade]

    async def close(self) -> None:
        return None


# --- Market-wide figures normally taken from CoinGecko and alternative.me ---


def global_market_figures(clock=time.time) -> dict[str, Decimal]:
    now = clock()
    btc = price_at("bybit", "BTC", now)
    btc_day = price_at("bybit", "BTC", now - 86400)
    cap = btc / float(COINS["BTC"][0]) * 3.45e12
    return {
        "total_market_cap_usd": _d(cap, 0),
        "total_volume_24h_usd": _d(cap * 0.041, 0),
        "market_cap_change_24h_pct": _d((btc / btc_day - 1) * 100, 2),
        "btc_dominance": _d(57.2 + (btc / float(COINS["BTC"][0]) - 1) * 10, 2),
        "eth_dominance": _d(12.1, 2),
    }


def fear_greed_value(clock=time.time) -> int:
    now = clock()
    btc = price_at("bybit", "BTC", now)
    week = price_at("bybit", "BTC", now - 7 * 86400)
    return max(5, min(95, round(55 + (btc / week - 1) * 400)))


def snapshot_times(days: int, step_hours: int, clock=time.time) -> list[datetime]:
    """Past moments for backfilling the portfolio value chart."""
    now = datetime.fromtimestamp(clock(), tz=timezone.utc)
    count = days * 24 // step_hours
    return [now - timedelta(hours=step_hours * k) for k in range(count, 0, -1)]
