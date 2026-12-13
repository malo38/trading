"""Read-only Polymarket display odds from the live CLOB."""

from __future__ import annotations

import json
import re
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
    number = number.rstrip("0").rstrip(".") if "." in number else number
    return number.replace(".", ",") + " %"


def cents(value: Decimal | None, tick: Decimal) -> str:
    """Use the site's cent precision for the current tick size."""
    if value is None or value >= Decimal("0.999"):
        return "—"
    places = max(0, -tick.as_tuple().exponent - 2)
    return f"{value * 100:.{places}f} ¢".replace(".", ",")


def market_label(title: str) -> str:
    return title.replace(" °C", "°C").replace("°C", " °C").replace(" or higher", " ou plus").replace(" or below", " ou moins")


def winning_condition(title: str, side: str) -> str:
    """Explain a bracket using the market's final, rounded daily maximum."""
    match = re.fullmatch(r"(-?\d+)°C(?: or (higher|below))?", title)
    if not match or side not in ("OUI", "NON"):
        return f"Vérifie la condition « {market_label(title)} » du côté {side} sur Polymarket."
    value, kind = match.groups()
    comparisons = {
        None: (f"exactement {value} °C", f"différent de {value} °C"),
        "higher": (f"d’au moins {value} °C", f"inférieur à {value} °C"),
        "below": (f"de {value} °C ou moins", f"supérieur à {value} °C"),
    }
    comparison = comparisons[kind][side == "NON"]
    condition = f"Tu gagnes si le maximum officiel de la journée est **{comparison}**."
    if kind is None and side == "NON":
        degree = int(value)
        condition += f" Par exemple, {degree - 1} °C et {degree + 1} °C font tous les deux gagner ce pari."
    return condition


def net_result(change: Decimal) -> str:
    if change.quantize(Decimal("0.01")) == 0:
        return "0,00 USDC de gain ou de perte"
    return f"{money(abs(change))} de {'bénéfice' if change > 0 else 'perte'}"


def temperature(value) -> str:
    return f"{str(value).replace('.', ',')} °C"


def price_label(price: Decimal) -> str:
    cents_text = f"{price * 100:.2f}".rstrip("0").rstrip(".")
    return cents_text.replace(".", ",") + " ¢"


def money(amount: Decimal, signed: bool = False) -> str:
    number = f"{amount:+.2f}" if signed else f"{amount:.2f}"
    return number.replace(".", ",") + " USDC"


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
    # The book timestamp is its last *change*, not the age of this HTTP snapshot.
    fetched_at = datetime.now(timezone.utc)
    # CLOB includes the last price in /book; this is also the site's wide-spread fallback.
    try:
        last = Decimal(str(book["last_trade_price"]))
    except (KeyError, TypeError, ValueError, InvalidOperation):
        last = None
    try:
        bids = [Decimal(str(level["price"])) for level in book.get("bids", [])
                if Decimal(str(level["size"])) > 0]
        asks = [Decimal(str(level["price"])) for level in book.get("asks", [])
                if Decimal(str(level["size"])) > 0]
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
    if price is None:
        return None
    return {"yes": price, "yes_ask": ask, "no_ask": 1 - bid if bid is not None else None,
            "tick": tick, "timestamp": fetched_at}
