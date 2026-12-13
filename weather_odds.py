"""Read-only Polymarket display odds from the live CLOB."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

import requests

from weather_strategy import HEADERS, HTTP_TIMEOUT, get_json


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
    if value is None or not 0 < value < 1:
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
                if Decimal(str(level["size"])) > 0 and 0 < Decimal(str(level["price"])) < 1]
        asks = [Decimal(str(level["price"])) for level in book.get("asks", [])
                if Decimal(str(level["size"])) > 0 and 0 < Decimal(str(level["price"])) < 1]
        if not bids or not asks:
            return None
        bid, ask = max(bids), min(asks)
        if not (0 <= bid <= ask <= 1):
            return None
        price = (bid + ask) / 2 if ask - bid <= Decimal("0.10") else last_trade
        return price if price is not None and price.is_finite() and 0 <= price <= 1 else None
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return None


def book_quote(book: dict, token: str) -> dict | None:
    if str(book.get("asset_id")) != token:
        return None
    # The book timestamp is its last *change*, not the age of this HTTP snapshot.
    fetched_at = datetime.now(timezone.utc)
    # CLOB includes the last price in /book; this is also the site's wide-spread fallback.
    try:
        last = Decimal(str(book["last_trade_price"]))
    except (KeyError, TypeError, ValueError, InvalidOperation):
        last = None
    try:
        bids = [Decimal(str(level["price"])) for level in book.get("bids", [])
                if Decimal(str(level["size"])) > 0 and 0 < Decimal(str(level["price"])) < 1]
        asks = [Decimal(str(level["price"])) for level in book.get("asks", [])
                if Decimal(str(level["size"])) > 0 and 0 < Decimal(str(level["price"])) < 1]
        bid = max(bids) if bids else None
        ask = min(asks) if asks else None
        tick = Decimal(str(book["tick_size"]))
        if not (0 < tick < 1 and (bid is None or 0 <= bid <= 1)
                and (ask is None or 0 <= ask <= 1)
                and (bid is None or ask is None or bid <= ask)):
            return None
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return None
    price = displayed_price(book, last)
    # With a one-sided extreme book, the last trade may be very old and even
    # opposite to the current available offer. Prefer the visible quote.
    if price is None and ask is not None and ask < Decimal("0.01"):
        price = ask
    if price is None and bid is not None and bid > Decimal("0.99"):
        price = bid
    if price is None:
        price = last if last is not None and last.is_finite() and 0 <= last <= 1 else None
    return {"yes": price, "yes_ask": ask, "no_ask": 1 - bid if bid is not None else None,
            "tick": tick, "timestamp": fetched_at}


def live_quote(session: requests.Session, market: dict) -> dict | None:
    token = yes_token(market)
    if not token:
        return None
    book = get_json(session, "https://clob.polymarket.com/book", {"token_id": token})
    quote = book_quote(book, token)
    return quote if quote and quote["yes"] is not None else None


def market_books(session: requests.Session, markets: list[dict]) -> dict:
    pairs = []
    for market in markets:
        yes_id = yes_token(market)
        if yes_id and not market.get("closed"):
            no_id = str(json.loads(market["clobTokenIds"])[1])
            if no_id.isdigit() and yes_id != no_id:
                pairs.append((yes_id, no_id))
    if not pairs:
        return {}
    response = session.post("https://clob.polymarket.com/books",
                            json=[{"token_id": token} for pair in pairs for token in pair],
                            headers=HEADERS, timeout=HTTP_TIMEOUT)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, list):
        raise ValueError("Format des carnets de prix inattendu")
    return {str(b["asset_id"]): b for b in payload if isinstance(b, dict) and b.get("asset_id")}


def market_quote(books, market):
    yes_id = yes_token(market)
    if not yes_id or market.get("closed"):
        return None
    no_id = str(json.loads(market["clobTokenIds"])[1])
    yes = book_quote(books.get(yes_id, {}), yes_id)
    no = book_quote(books.get(no_id, {}), no_id)
    if not (yes or no):
        return None
    return {"yes": yes["yes"] if yes else None,
            "yes_ask": yes["yes_ask"] if yes else None,
            "no_ask": no["yes_ask"] if no else None,
            "tick": (yes or no)["tick"], "no_tick": (no or yes)["tick"],
            "timestamp": (yes or no)["timestamp"]}


def dashboard_quotes(session: requests.Session, markets: list[dict]) -> dict:
    books = market_books(session, markets)
    return {yes_token(m): quote for m in markets if (quote := market_quote(books, m))}
