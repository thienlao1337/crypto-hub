"""Fear & Greed index (alternative.me).

The source only returns the current value, so we accumulate history ourselves - as
snapshots in global_stats. No key required.
"""

import logging
from dataclasses import dataclass

import httpx

from app.config import get_settings

logger = logging.getLogger(__name__)

URL = "https://api.alternative.me/fng/"
TIMEOUT = 10.0

# The source returns the label in English; we translate it here so the UI
# doesn't have to deal with a dictionary.
LABELS = {
    "extreme fear": "крайний страх",
    "fear": "страх",
    "neutral": "нейтрально",
    "greed": "жадность",
    "extreme greed": "крайняя жадность",
}


@dataclass(frozen=True)
class FearGreed:
    value: int
    label: str


async def fetch() -> FearGreed | None:
    """Current index value. None if the source is unavailable.

    A widget without data is better than a failed job: the other dashboard metrics don't
    depend on it.
    """
    if get_settings().demo_mode:
        from app.exchanges.demo import fear_greed_value

        value = fear_greed_value()
        return FearGreed(value=value, label=label_for_value(value))
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            response = await client.get(URL, params={"limit": 1})
            response.raise_for_status()
            payload = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Fear & Greed index unavailable: %s", exc)
        return None

    rows = payload.get("data") or []
    if not rows:
        return None

    row = rows[0]
    try:
        value = int(row["value"])
    except (KeyError, TypeError, ValueError):
        logger.warning("Unexpected index response: %s", row)
        return None

    raw_label = str(row.get("value_classification") or "").strip().lower()
    return FearGreed(value=value, label=LABELS.get(raw_label, raw_label or "—"))


def label_for_value(value: int) -> str:
    """Same bands alternative.me uses."""
    if value < 25:
        return LABELS["extreme fear"]
    if value < 46:
        return LABELS["fear"]
    if value < 55:
        return LABELS["neutral"]
    if value < 76:
        return LABELS["greed"]
    return LABELS["extreme greed"]
