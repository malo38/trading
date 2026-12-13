"""Read-only market and METAR checks for paper weather positions."""

from __future__ import annotations

import json
import re
from functools import lru_cache
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_FLOOR, ROUND_HALF_UP
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import requests

PARIS = ZoneInfo("Europe/Paris")
SCAN_WINDOWS = ((12 * 60, 13 * 60 + 40), (19 * 60, 22 * 60))
FEE_RATE = Decimal("0.05")  # fallback for older markets without a fee schedule
MIN_GAIN_EUR = Decimal("0.03")
HTTP_TIMEOUT = 12
HEADERS = {"User-Agent": "TradingWeatherPaperBot/1.0 (read-only research)"}


@dataclass(frozen=True)
class City:
    name: str
    slug: str
    station: str
    zone: str
    window: int


CITIES = (
    City("Tokyo", "tokyo", "RJTT", "Asia/Tokyo", 0),
    City("Séoul", "seoul", "RKSI", "Asia/Seoul", 0),
    City("Shanghai", "shanghai", "ZSPD", "Asia/Shanghai", 0),
    City("Paris", "paris", "LFPB", "Europe/Paris", 1),
    City("Londres", "london", "EGLC", "Europe/London", 1),
    City("Madrid", "madrid", "LEMD", "Europe/Madrid", 1),
)


def in_window(city: City, now: datetime) -> bool:
    local = now.astimezone(PARIS)
    minute = local.hour * 60 + local.minute
    start, end = SCAN_WINDOWS[city.window]
    return start <= minute <= end


def market_date(city: City, now: datetime) -> date:
    return now.astimezone(ZoneInfo(city.zone)).date()


def event_slug(city: City, day: date) -> str:
    return f"highest-temperature-in-{city.slug}-on-{day.strftime('%B').lower()}-{day.day}-{day.year}"


def get_json(session: requests.Session, url: str, params: dict | None = None):
    response = session.get(url, params=params, headers=HEADERS, timeout=HTTP_TIMEOUT)
    response.raise_for_status()
    return response.json()


def get_text(session: requests.Session, url: str) -> str:
    response = session.get(url, headers=HEADERS, timeout=HTTP_TIMEOUT)
    response.raise_for_status()
    return response.text


@lru_cache(maxsize=64)
def metar_text(source: str, minute: int) -> str:
    """Share the official station response across prices, alerts and positions."""
    with requests.Session() as session:
        return get_text(session, source)


def fetch_event(session: requests.Session, city: City, day: date) -> dict:
    slug = event_slug(city, day)
    event = get_json(session, f"https://gamma-api.polymarket.com/events/slug/{slug}")
    if not isinstance(event, dict) or event.get("slug") != slug or event.get("eventDate") != day.isoformat():
        raise ValueError(f"Marché inattendu pour {city.name} {day}")
    description = event.get("description", "")
    required = (city.station, "hourly temperature remark", "rounded to the nearest whole degree")
    if not all(word in description for word in required):
        raise ValueError(f"Règles météo non reconnues pour {city.name}")
    return event


def verified_source(event: dict, city: City) -> str:
    source = event.get("resolutionSource", "")
    parsed = urlparse(source)
    query = parse_qs(parsed.query)
    if (parsed.scheme != "https" or parsed.netloc != "aviationweather.gov"
            or parsed.path != "/api/data/metar" or query.get("ids") != [city.station]
            or query.get("format") != ["raw"] or "date" not in query or "hours" not in query):
        raise ValueError(f"Source de résolution inattendue pour {city.name}")
    return source


def _observation_time(token: str, day: date) -> datetime | None:
    if not re.fullmatch(r"\d{6}Z", token):
        return None
    d, hour, minute = int(token[:2]), int(token[2:4]), int(token[4:6])
    if hour > 23 or minute > 59:
        return None
    candidates = []
    for offset in (-1, 0, 1):
        month_day = (day.replace(day=15) + timedelta(days=32 * offset)).replace(day=1)
        try:
            stamp = datetime(month_day.year, month_day.month, d, hour, minute, tzinfo=timezone.utc)
        except ValueError:
            continue
        candidates.append(stamp)
    center = datetime(day.year, day.month, day.day, 12, tzinfo=timezone.utc)
    return min(candidates, key=lambda x: abs(x - center)) if candidates else None


def _temperature(raw: str) -> Decimal | None:
    remark = re.search(r"\bT([01])(\d{3})[01]\d{3}\b", raw)
    if remark:
        value = Decimal(int(remark.group(2))) / 10
        return -value if remark.group(1) == "1" else value
    body = raw.split(" RMK ", 1)[0]
    group = re.search(r"\b(M?\d{2})/(?:M?\d{2}|//)(?=\s|$)", body)
    if group:
        value = group.group(1)
        return Decimal(-int(value[1:]) if value.startswith("M") else int(value))
    return None


def parse_reports(raw: str, city: City, day: date, now: datetime) -> list[dict]:
    """Use the source's latest version of each routine observation timestamp."""
    by_time: dict[str, dict] = {}
    zone = ZoneInfo(city.zone)
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("SPECI"):
            continue
        tokens = line.split()
        if tokens and tokens[0] == "METAR":
            tokens = tokens[1:]
        if tokens and tokens[0] == "COR":
            tokens = tokens[1:]
        if len(tokens) < 2 or tokens[0] != city.station:
            continue
        time_token = next((token for token in tokens[1:4] if re.fullmatch(r"\d{6}Z", token)), "")
        stamp = _observation_time(time_token, day)
        if stamp is None or stamp.astimezone(zone).date() != day or stamp > now + timedelta(minutes=5):
            continue
        temperature = _temperature(line)
        if temperature is None:
            continue
        key = stamp.isoformat()
        report = {"time": key, "temperature": temperature, "raw": line, "corrected": " COR " in f" {line} "}
        if key not in by_time or report["corrected"]:
            by_time[key] = report
    return sorted(by_time.values(), key=lambda x: x["time"])


def rounded_celsius(value: Decimal) -> int:
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP)) if value >= 0 else int((value + Decimal("0.5")).to_integral_value(rounding=ROUND_FLOOR))


def upper_bound(title: str) -> int | None:
    match = re.fullmatch(r"(-?\d+)°C(?: or below)?", title)
    return int(match.group(1)) if match else None


def observed_markets(event: dict, rounded_max: int) -> list[dict]:
    result = []
    for market in event.get("markets", []):
        title = market.get("groupItemTitle") or ""
        bound = upper_bound(title)
        if bound is not None and bound < rounded_max:
            side, index = "NON", 1
        else:
            threshold = re.fullmatch(r"(-?\d+)°C or higher", title)
            if not threshold or rounded_max < int(threshold.group(1)):
                continue
            side, index = "OUI", 0
        if market.get("closed") or not market.get("acceptingOrders") or market.get("resolutionStatus") not in (None, "active"):
            continue
        try:
            outcomes = json.loads(market["outcomes"])
            tokens = json.loads(market["clobTokenIds"])
        except (KeyError, TypeError, json.JSONDecodeError):
            continue
        if outcomes != ["Yes", "No"] or len(tokens) != 2 or not str(tokens[index]).isdigit():
            continue
        result.append({"market": market, "side": side, "token": str(tokens[index])})
    return result


def buy_book(session, token):
    book = get_json(session, "https://clob.polymarket.com/book", {"token_id": token})
    if str(book.get("asset_id")) != token:
        raise ValueError("Carnet associé à un autre jeton")
    return book


def quote_buy(session: requests.Session, token: str, budget_usdc: Decimal,
              fee_rate: Decimal = FEE_RATE, *, book=None) -> dict | None:
    if book is None:
        book = buy_book(session, token)
    asks = []
    for item in book.get("asks", []):
        try:
            price, size = Decimal(str(item["price"])), Decimal(str(item["size"]))
        except (KeyError, ValueError):
            continue
        if 0 < price < 1 and size > 0:
            asks.append((price, size))
    if not asks:
        return None
    asks.sort()
    remaining = budget_usdc
    shares = cost = fee = Decimal("0")
    levels = []
    for price, size in asks:
        take = min(size, remaining / price)
        if take <= 0:
            continue
        paid = take * price
        shares += take
        cost += paid
        fee += take * fee_rate * price * (1 - price)
        levels.append((price, take))
        remaining -= paid
        if remaining < Decimal("0.001"):
            break
    minimum = Decimal(str(book.get("min_order_size", "5")))
    if shares < minimum or cost < budget_usdc - Decimal("0.01"):
        return None
    return {"shares": shares, "cost_usdc": cost, "fee_usdc": fee,
            "payout_usdc": shares - fee, "average_price": cost / shares, "levels": levels}


quote_no = quote_buy


def mark_no(session: requests.Session, token: str, shares: Decimal) -> dict | None:
    """Estimate what an immediate sale could receive from current bids."""
    return quote_sell(session, token, shares, FEE_RATE)


def quote_sell(session: requests.Session, token: str, shares: Decimal,
               fee_rate: Decimal = FEE_RATE) -> dict | None:
    """Estimate executable proceeds by walking bids for the entire holding."""
    book = get_json(session, "https://clob.polymarket.com/book", {"token_id": token})
    if str(book.get("asset_id")) != token:
        raise ValueError("Carnet associé à un autre jeton")
    bids = sorted(((Decimal(str(x["price"])), Decimal(str(x["size"])))
                   for x in book.get("bids", []) if Decimal(str(x["size"])) > 0), reverse=True)
    if not bids or shares <= 0:
        return None
    left = shares
    proceeds = Decimal(0)
    for price, size in bids:
        take = min(left, size)
        proceeds += take * price - take * fee_rate * price * (1 - price)
        left -= take
        if left <= Decimal("0.000001"):
            break
    if left > Decimal("0.000001"):
        return None
    return {"bid": bids[0][0], "proceeds_usdc": proceeds}


def settled_no(market: dict) -> bool | None:
    if market.get("resolutionStatus") != "resolved" or not market.get("closed"):
        return None
    try:
        prices = [Decimal(str(x)) for x in json.loads(market["outcomePrices"])]
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        return None
    if prices == [Decimal(0), Decimal(1)]:
        return True
    if prices == [Decimal(1), Decimal(0)]:
        return False
    return None
