"""Read-only Polymarket display odds from the live CLOB."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

import requests

from weather_strategy import get_json


def percent(value: Decimal) -> str:
    """Use the whole-percent presentation of Polymarket's market cards."""
    if value <= 0:
        return "0 %"
    if value >= 1:
        return "100 %"
    if value < Decimal("0.01"):
        return "< 1 %"
    if value > Decimal("0.99"):
        return "> 99 %"
    return f"{(value * 100).quantize(Decimal('1'), rounding=ROUND_HALF_UP)} %"


def yes_no_percent(yes: Decimal) -> tuple[str, str]:
    """Keep the displayed whole-percent sides complementary after rounding."""
    if yes < Decimal("0.01"):
        return percent(yes), percent(1 - yes)
    if yes > Decimal("0.99"):
        return percent(yes), percent(1 - yes)
    yes_whole = int((yes * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return f"{yes_whole} %", f"{100 - yes_whole} %"


def gamma_price(market: dict) -> Decimal | None:
    try:
        values = json.loads(market["outcomePrices"])
        value = Decimal(str(values[0]))
        return value if len(values) == 2 and value.is_finite() and 0 <= value <= 1 else None
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return None


def yes_token(market: dict) -> str | None:
    try:
        outcomes = json.loads(market["outcomes"])
        tokens = json.loads(market["clobTokenIds"])
        if outcomes == ["Yes", "No"] and len(tokens) == 2 and str(tokens[0]).isdigit():
            return str(tokens[0])
    except (KeyError, TypeError, ValueError):
        pass
    return None


def displayed_price(book: dict, last_trade: Decimal | None = None) -> Decimal | None:
    """Polymarket uses bid/ask midpoint, or last trade for spread > 10 cents."""
    try:
        bids = [Decimal(str(level["price"])) for level in book.get("bids", [])
                if Decimal(str(level["size"])) > 0]
        asks = [Decimal(str(level["price"])) for level in book.get("asks", [])
                if Decimal(str(level["size"])) > 0]
        if not bids or not asks:
            return None
        bid, ask = max(bids), min(asks)
        if not (0 <= bid <= ask <= 1):
            return None
        price = (bid + ask) / 2 if ask - bid <= Decimal("0.10") else last_trade
        return price if price is not None and price.is_finite() and 0 <= price <= 1 else None
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return None


def live_price(session: requests.Session, market: dict) -> Decimal | None:
    token = yes_token(market)
    if not token:
        return None
    book = get_json(session, "https://clob.polymarket.com/book", {"token_id": token})
    if str(book.get("asset_id")) != token:
        return None
    try:
        stamp = datetime.fromtimestamp(int(book["timestamp"]) / 1000, tz=timezone.utc)
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    if abs((datetime.now(timezone.utc) - stamp).total_seconds()) > 90:
        return None
    price = displayed_price(book)
    if price is not None:
        return price
    # A missing side or a wide spread needs the last transaction, not a midpoint.
    trade = get_json(session, "https://clob.polymarket.com/last-trade-price",
                     {"token_id": token})
    try:
        return displayed_price(book, Decimal(str(trade["price"])))
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return None
