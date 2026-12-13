"""Read-only Polymarket display odds from the live CLOB."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

import requests

from weather_strategy import get_json


def percent(value: Decimal) -> str:
    """Format the market-card probability, retaining tenths near the ends."""
    if value <= 0:
        return "0 %"
    if value >= 1:
        return "100 %"
    if value < Decimal("0.01"):
        return "< 1 %"
    if value > Decimal("0.99"):
        return "> 99 %"
    precision = Decimal("0.1") if value < Decimal("0.03") or value > Decimal("0.97") else Decimal("1")
    number = f"{(value * 100).quantize(precision, rounding=ROUND_HALF_UP):f}"
    return (number.rstrip("0").rstrip(".") if "." in number else number) + " %"


def cents(value: Decimal | None, tick: Decimal) -> str:
    """Use the site's cent precision for the current tick size."""
    if value is None or value >= Decimal("0.999"):
        return "—"
    places = max(0, -tick.as_tuple().exponent - 2)
    return f"{value * 100:.{places}f} ¢"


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


def live_quote(session: requests.Session, market: dict) -> dict | None:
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
    # CLOB includes the last price in /book; this is also the site's wide-spread fallback.
    try:
        last = Decimal(str(book["last_trade_price"]))
    except (KeyError, TypeError, ValueError, InvalidOperation):
        last = None
    price = displayed_price(book, last)
    if price is None:
        return None
    try:
        bid = max(Decimal(str(level["price"])) for level in book["bids"]
                  if Decimal(str(level["size"])) > 0)
        ask = min(Decimal(str(level["price"])) for level in book["asks"]
                  if Decimal(str(level["size"])) > 0)
        tick = Decimal(str(book["tick_size"]))
        if not (0 < tick < 1 and 0 <= bid <= ask <= 1):
            return None
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return None
    return {"yes": price, "yes_ask": ask, "no_ask": 1 - bid,
            "tick": tick, "timestamp": stamp}
