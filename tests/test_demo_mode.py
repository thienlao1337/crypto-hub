"""Demo mode: the simulated exchange and the switch that puts it in place."""

from datetime import datetime, timezone
from decimal import Decimal

import pytest

from app.config import get_settings
from app.exchanges import demo, factory
from app.exchanges.base import SIDE_BUY
from app.exchanges.ccxt_client import CcxtAdapter
from app.exchanges.demo import DemoAdapter, DemoStreamClient
from app.providers import coingecko, fear_greed

# A fixed moment keeps every number in these tests reproducible.
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc).timestamp()


def clock() -> float:
    return NOW


@pytest.fixture
def demo_on(monkeypatch):
    monkeypatch.setattr(get_settings(), "demo_mode", True, raising=False)


# --- Price model ---


def test_price_is_deterministic():
    assert demo.price_at("bybit", "BTC", NOW) == demo.price_at("bybit", "BTC", NOW)


def test_price_stays_near_anchor_and_positive():
    for base, (anchor, _beta) in demo.COINS.items():
        for days in range(0, 90, 7):
            price = demo.price_at("bybit", base, NOW - days * 86400)
            assert 0.5 * float(anchor) < price < 1.6 * float(anchor), base


def test_exchanges_quote_slightly_apart():
    bybit = demo.price_at("bybit", "ETH", NOW)
    binance = demo.price_at("binance", "ETH", NOW)
    assert bybit != binance
    assert abs(binance / bybit - 1) < 0.001


# --- Adapter ---


async def test_key_check_never_allows_trading():
    async with DemoAdapter("bybit", api_key="k", api_secret="s", clock=clock) as adapter:
        check = await adapter.check_key()
    assert check.is_valid
    assert not check.can_trade


async def test_markets_are_usdt_spot_pairs():
    async with DemoAdapter("bybit", clock=clock) as adapter:
        markets = await adapter.fetch_markets()
    assert {m.symbol for m in markets} == {f"{base}/USDT" for base in demo.COINS}
    assert all(m.quote == "USDT" for m in markets)


async def test_ticker_matches_last_candle_close():
    async with DemoAdapter("binance", clock=clock) as adapter:
        tickers = {t.symbol: t for t in await adapter.fetch_tickers()}
        bars = await adapter.fetch_ohlcv("SOL/USDT", "1h", limit=24)

    assert tickers["SOL/USDT"].last == bars[-1].close
    assert tickers["SOL/USDT"].quote_volume_24h > 0


async def test_candles_are_consistent_and_contiguous():
    async with DemoAdapter("bybit", clock=clock) as adapter:
        bars = await adapter.fetch_ohlcv("BTC/USDT", "1h", limit=100)

    assert len(bars) == 100
    for bar in bars:
        assert bar.low <= min(bar.open, bar.close)
        assert bar.high >= max(bar.open, bar.close)
        assert bar.volume > 0
    gaps = {(b.open_time - a.open_time).total_seconds() for a, b in zip(bars, bars[1:])}
    assert gaps == {3600}


async def test_trades_add_up_to_balances():
    """The portfolio page rebuilds positions from trades, so both must agree."""
    for code in demo.BALANCES:
        async with DemoAdapter(code, api_key="k", api_secret="s", clock=clock) as adapter:
            balances = {b.asset: b.total for b in await adapter.fetch_balances()}
            for base in demo.TRADES[code]:
                trades = await adapter.fetch_my_trades(f"{base}/USDT")
                net = sum(t.amount if t.side == SIDE_BUY else -t.amount for t in trades)
                assert net == balances[base], (code, base)


async def test_trades_respect_since():
    async with DemoAdapter("bybit", api_key="k", api_secret="s", clock=clock) as adapter:
        everything = await adapter.fetch_my_trades("BTC/USDT")
        newest = everything[-1].executed_at
        later = await adapter.fetch_my_trades("BTC/USDT", since=newest)
    assert all(t.executed_at > newest for t in later)


async def test_market_order_fills_at_current_price():
    async with DemoAdapter("bybit", api_key="k", api_secret="s", clock=clock) as adapter:
        order = await adapter.create_market_order("ETH/USDT", SIDE_BUY, Decimal("0.5"))
    assert order.filled == Decimal("0.5")
    assert abs(float(order.average_price) / demo.price_at("bybit", "ETH", NOW) - 1) < 1e-4


async def test_stream_client_returns_book_and_trades(monkeypatch):
    monkeypatch.setattr(DemoStreamClient, "BOOK_INTERVAL", 0)
    monkeypatch.setattr(DemoStreamClient, "TRADES_INTERVAL", 0)
    client = DemoStreamClient("bybit", clock=clock)

    book = await client.watch_order_book("BTC/USDT", 10)
    trades = await client.watch_trades("BTC/USDT")

    assert len(book["bids"]) == len(book["asks"]) == 10
    assert book["bids"][0][0] < book["asks"][0][0]
    assert trades and trades[-1]["side"] in ("buy", "sell")
    # Only new trades each time: the page appends them to its tape.
    assert len(trades) == 1
    assert len(await client.watch_trades("BTC/USDT")) == 1


def test_snapshot_times_cover_the_period_in_order():
    times = demo.snapshot_times(30, 4, clock)
    assert len(times) == 30 * 24 // 4
    assert times == sorted(times)
    assert times[-1].timestamp() < NOW


# --- The switch ---


def test_factory_uses_real_exchanges_by_default():
    assert isinstance(factory.public_adapter("bybit"), CcxtAdapter)


def test_factory_switches_to_demo(demo_on):
    assert isinstance(factory.public_adapter("bybit"), DemoAdapter)
    assert isinstance(factory.keyed_adapter("binance", "k", "s", False), DemoAdapter)


async def test_providers_answer_offline_in_demo(demo_on):
    market = await coingecko.fetch_global()
    index = await fear_greed.fetch()

    assert market is not None and market.total_market_cap_usd > 0
    assert index is not None and 0 <= index.value <= 100
    assert index.label in fear_greed.LABELS.values()


@pytest.mark.parametrize(
    ("value", "label"),
    [(10, "extreme fear"), (30, "fear"), (50, "neutral"), (60, "greed"), (90, "extreme greed")],
)
def test_demo_index_labels_follow_source_bands(value, label):
    assert fear_greed.label_for_value(value) == fear_greed.LABELS[label]
