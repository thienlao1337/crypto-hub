"""Where adapters come from.

Code that needs an exchange asks here instead of constructing CcxtAdapter itself, so
demo mode can swap the data source in one place.
"""

from app.config import get_settings
from app.exchanges.base import ExchangeAdapter
from app.exchanges.ccxt_client import CcxtAdapter
from app.exchanges.demo import DemoAdapter


def public_adapter(exchange_code: str) -> ExchangeAdapter:
    """Connection for public market data: pairs, quotes, candles."""
    if get_settings().demo_mode:
        return DemoAdapter(exchange_code)
    return CcxtAdapter(exchange_code)


def keyed_adapter(
    exchange_code: str,
    api_key: str,
    api_secret: str,
    testnet: bool,
) -> ExchangeAdapter:
    """Connection on behalf of an account: balances, trades, orders."""
    if get_settings().demo_mode:
        return DemoAdapter(exchange_code, api_key=api_key, api_secret=api_secret, testnet=testnet)
    return CcxtAdapter(exchange_code, api_key=api_key, api_secret=api_secret, testnet=testnet)
