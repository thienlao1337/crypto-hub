"""Fill a fresh database with a believable demo account.

    DEMO_MODE=true python -m app.demo_seed

Runs the same worker jobs as production, only against the simulated exchange, and then
backfills a month of history the worker would otherwise need a month to collect.
Safe to run again: existing accounts, watchlist items and alerts are kept.
"""

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import func, select

from app.config import get_settings
from app.db import session_scope
from app.exchanges import demo
from app.models import Alert, Exchange, ExchangeAccount, Market, PortfolioSnapshot, User
from app.models.market import Timeframe
from app.models.signal import Signal
from app.models.market import GlobalStats
from app.providers.fear_greed import label_for_value
from app.services import (
    alert_service,
    candle_service,
    signal_service,
    user_service,
    watchlist_service,
)
from app.services import exchange_keys_service as keys_service
from app.worker import tasks

logger = logging.getLogger("demo_seed")

ACCOUNTS = {"bybit": "Основной", "binance": "Долгосрок"}
WATCHLIST = {"bybit": ["BTC/USDT", "ETH/USDT", "SOL/USDT"], "binance": ["BTC/USDT", "ETH/USDT", "LINK/USDT"]}
HISTORY_DAYS = 30
SNAPSHOT_STEP_HOURS = 4
SIGNAL_REPLAY_CANDLES = 240


async def seed() -> None:
    settings = get_settings()
    if not settings.demo_mode:
        raise SystemExit("Demo data is only seeded with DEMO_MODE=true.")

    async with session_scope() as session:
        await user_service.ensure_owner(
            session, email=settings.seed_owner_email, password=settings.seed_owner_password
        )
        await session.commit()

    # Pairs and quotes first: accounts, watchlist and alerts refer to markets.
    await tasks.refresh_markets()
    await tasks.refresh_tickers()

    async with session_scope() as session:
        owner = await _owner(session)
        await _ensure_accounts(session, owner)
        await _ensure_watchlist(session, owner)
        await _ensure_alerts(session, owner)
        await session.commit()

    await tasks.sync_balances()
    await tasks.sync_trades()
    await tasks.refresh_tickers()
    await tasks.poll_candles()

    async with session_scope() as session:
        owner = await _owner(session)
        await _backfill_snapshots(session, owner)
        await _backfill_global_stats(session)
        await _backfill_signals(session)
        await session.commit()

    await tasks.evaluate_signals()
    await tasks.evaluate_signal_outcomes()

    await tasks.refresh_global_stats()
    await tasks.snapshot_portfolios()
    logger.info("Demo data ready. Log in as %s", settings.seed_owner_email)


async def _owner(session) -> User:
    user = await user_service.get_by_email(session, get_settings().seed_owner_email)
    if user is None:
        raise SystemExit("Owner account is missing; check SEED_OWNER_EMAIL.")
    return user


async def _ensure_accounts(session, owner: User) -> None:
    existing = set(await _account_exchange_codes(session, owner))
    for code, label in ACCOUNTS.items():
        if code in existing:
            continue
        await keys_service.add_account(
            session,
            owner,
            exchange_code=code,
            api_key=f"demo-{code}-key",
            api_secret=f"demo-{code}-secret",
            label=label,
        )


async def _account_exchange_codes(session, owner: User) -> list[str]:
    result = await session.execute(
        select(Exchange.code)
        .join(ExchangeAccount, ExchangeAccount.exchange_id == Exchange.id)
        .where(ExchangeAccount.user_id == owner.id)
        .distinct()
    )
    return list(result.scalars())


async def _market(session, exchange_code: str, symbol: str) -> Market:
    exchange = await keys_service.get_exchange_by_code(session, exchange_code)
    result = await session.execute(
        select(Market).where(Market.exchange_id == exchange.id, Market.symbol == symbol)
    )
    return result.scalar_one()


async def _ensure_watchlist(session, owner: User) -> None:
    for code, symbols in WATCHLIST.items():
        for symbol in symbols:
            market = await _market(session, code, symbol)
            # add() ignores pairs already on the list.
            await watchlist_service.add(session, owner, market.id)


async def _ensure_alerts(session, owner: User) -> None:
    count = await session.scalar(select(func.count(Alert.id)).where(Alert.user_id == owner.id))
    if count:
        return

    now = datetime.now(timezone.utc).timestamp()
    btc = await _market(session, "bybit", "BTC/USDT")
    eth = await _market(session, "bybit", "ETH/USDT")
    sol = await _market(session, "bybit", "SOL/USDT")
    btc_price = demo.price_at("bybit", "BTC", now)
    eth_price = demo.price_at("bybit", "ETH", now)

    await alert_service.create_alert(
        session, owner, market_id=btc.id, type_code=alert_service.TYPE_PRICE_ABOVE,
        params={"level": str(round(btc_price * 1.03, -2))}, notify_telegram=False,
    )
    await alert_service.create_alert(
        session, owner, market_id=eth.id, type_code=alert_service.TYPE_PRICE_BELOW,
        params={"level": str(round(eth_price * 0.95, -1))}, notify_telegram=False,
    )
    await alert_service.create_alert(
        session, owner, market_id=sol.id, type_code=alert_service.TYPE_RSI,
        params={"threshold": "70", "direction": "above"}, notify_telegram=False,
    )


async def _backfill_snapshots(session, owner: User) -> None:
    """Value chart for the last month, priced the way the worker would have priced it."""
    has_history = await session.scalar(
        select(func.count(PortfolioSnapshot.id)).where(PortfolioSnapshot.user_id == owner.id)
    )
    if has_history:
        return

    codes = await _account_exchange_codes(session, owner)

    for moment in demo.snapshot_times(HISTORY_DAYS, SNAPSHOT_STEP_HOURS):
        by_exchange: dict[str, Decimal] = {}
        by_asset: dict[str, Decimal] = {}
        for code in codes:
            for asset, amount in demo.BALANCES[code].items():
                price = 1.0 if asset == demo.QUOTE else demo.price_at(code, asset, moment.timestamp())
                value = Decimal(str(round(float(amount) * price, 2)))
                by_exchange[code] = by_exchange.get(code, Decimal(0)) + value
                by_asset[asset] = by_asset.get(asset, Decimal(0)) + value

        session.add(
            PortfolioSnapshot(
                user_id=owner.id,
                captured_at=moment,
                total_usd=sum(by_exchange.values(), Decimal(0)),
                breakdown={
                    "by_exchange": {k: f"{v:.2f}" for k, v in by_exchange.items()},
                    "by_asset": {k: f"{v:.2f}" for k, v in by_asset.items()},
                },
            )
        )


async def _backfill_global_stats(session) -> None:
    """Daily market metrics, so the Fear & Greed chart has a trend from day one."""
    if await session.scalar(select(func.count(GlobalStats.id))):
        return

    for moment in demo.snapshot_times(HISTORY_DAYS, 24):
        clock = moment.timestamp
        figures = demo.global_market_figures(clock)
        value = demo.fear_greed_value(clock)
        session.add(
            GlobalStats(captured_at=moment, fng_value=value, fng_label=label_for_value(value), **figures)
        )


async def _backfill_signals(session) -> None:
    """Replay the signal engine over stored candles, as if it had run all along."""
    if await session.scalar(select(func.count(Signal.id))):
        return

    for rule in await signal_service.active_rules(session):
        timeframe = await session.get(Timeframe, rule.timeframe_id)
        for market_id in await tasks._rule_markets(session, rule):
            market = await session.get(Market, market_id)
            candles = await candle_service.stored_candles(session, market, timeframe, limit=500)
            seen = set()
            # Leave the newest candles to the regular job, so it has something to do.
            for end in range(len(candles) - SIGNAL_REPLAY_CANDLES, len(candles) - 1):
                decision = signal_service.analyse(candles[max(0, end - 300) : end], rule.config)
                if decision is None or decision.candle_time in seen:
                    continue
                seen.add(decision.candle_time)
                session.add(
                    Signal(
                        rule_id=rule.id,
                        market_id=market.id,
                        timeframe_id=timeframe.id,
                        direction=decision.direction,
                        price=decision.price,
                        reason=decision.reason,
                        indicators=decision.indicators,
                        candle_time=decision.candle_time,
                        created_at=candles[end - 1].open_time + timedelta(seconds=timeframe.seconds),
                    )
                )
        await session.flush()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    asyncio.run(seed())


if __name__ == "__main__":
    main()
