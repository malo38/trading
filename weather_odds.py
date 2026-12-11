"""Read-only scanner for daily high-temperature markets across all cities."""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

import requests

GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
WEATHER_TAG_SLUG = "weather"
MIN_PRICE = Decimal("0.80")
MAX_PRICE = Decimal("0.99")
PAGE_SIZE = 100
MAX_PAGES = 20
PRICE_BATCH = 500
TIMEOUT = 15
SLUG = re.compile(r"highest-temperature-in-[a-z0-9-]+-on-[a-z]+-\d{1,2}-\d{4}\Z")
HEADERS = {"User-Agent": "TradingWeatherOdds/1.0"}


def decimal(value) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError) as exc:
        raise ValueError("Prix Polymarket invalide") from exc
    if not result.is_finite():
        raise ValueError("Prix Polymarket non fini")
    return result


def get_json(session: requests.Session, url: str, params: dict | None = None):
    response = session.get(url, params=params, headers=HEADERS, timeout=TIMEOUT)
    response.raise_for_status()
    return response.json()


def weather_tag_id(session: requests.Session) -> str:
    data = get_json(session, f"{GAMMA}/tags/slug/{WEATHER_TAG_SLUG}")
    if not isinstance(data, dict) or data.get("slug") != WEATHER_TAG_SLUG:
        raise ValueError("Catégorie météo Polymarket introuvable")
    tag_id = str(data.get("id", ""))
    if not tag_id.isdigit():
        raise ValueError("Identifiant météo invalide")
    return tag_id


def daily_events(session: requests.Session) -> list[dict]:
    tag_id = weather_tag_id(session)
    result = []
    for page in range(MAX_PAGES):
        events = get_json(session, f"{GAMMA}/events", {
            "tag_id": tag_id, "closed": "false", "limit": PAGE_SIZE,
            "offset": page * PAGE_SIZE, "order": "id", "ascending": "false"})
        if not isinstance(events, list):
            raise ValueError("Liste des marchés météo invalide")
        for event in events:
            if (isinstance(event, dict) and SLUG.fullmatch(str(event.get("slug", "")))
                    and event.get("active") is True and event.get("closed") is False
                    and isinstance(event.get("markets"), list)):
                result.append(event)
        if len(events) < PAGE_SIZE:
            return result
    raise ValueError("Pagination météo incomplète")


def outcome_ids(market: dict) -> tuple[str, str] | None:
    if (market.get("closed") or not market.get("acceptingOrders")
            or not market.get("enableOrderBook")
            or market.get("resolutionStatus") not in (None, "active")):
        return None
    try:
        outcomes = json.loads(market["outcomes"])
        key = "positionIds" if market.get("version") == "v2" else "clobTokenIds"
        ids = market[key]
        if isinstance(ids, str):
            ids = json.loads(ids)
        if (outcomes != ["Yes", "No"] or not isinstance(ids, list) or len(ids) != 2
                or not all(str(value).isdigit() for value in ids)):
            return None
        return str(ids[0]), str(ids[1])
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        return None


def instruments(events: list[dict]) -> list[dict]:
    result = []
    for event in events:
        for market in event["markets"]:
            ids = outcome_ids(market)
            if not ids:
                continue
            for side, token_id in zip(("OUI", "NON"), ids):
                result.append({"key": f"{market['id']}:{side}", "token_id": token_id,
                               "side": side, "market_title": str(market.get("groupItemTitle") or market.get("question") or "?"),
                               "event_title": str(event.get("title") or event["slug"]),
                               "event_slug": event["slug"], "day": event.get("eventDate"),
                               "market_id": str(market["id"])})
    return result


def buy_prices(session: requests.Session, items: list[dict]) -> dict[str, Decimal]:
    tokens = list(dict.fromkeys(item["token_id"] for item in items))
    prices = {}
    for start in range(0, len(tokens), PRICE_BATCH):
        chunk = tokens[start:start + PRICE_BATCH]
        response = session.post(f"{CLOB}/prices",
                                json=[{"token_id": token, "side": "BUY"} for token in chunk],
                                headers=HEADERS, timeout=TIMEOUT)
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict):
            raise ValueError("Réponse des prix CLOB invalide")
        for token in chunk:
            row = data.get(token)
            if isinstance(row, dict) and "BUY" in row:
                price = decimal(row["BUY"])
                if 0 < price < 1:
                    prices[token] = price
    return prices


def scan(session: requests.Session) -> tuple[list[dict], int]:
    events = daily_events(session)
    items = instruments(events)
    prices = buy_prices(session, items)
    matches = [{**item, "price": prices[item["token_id"]]}
               for item in items if item["token_id"] in prices
               and MIN_PRICE <= prices[item["token_id"]] <= MAX_PRICE]
    return matches, len(events)


def format_line(item: dict) -> str:
    market = item["market_title"][:70]
    event = item["event_title"][:75]
    return (f"**{item['side']} {item['price'] * 100:.1f} %** · "
            f"{market} · "
            f"[{event}](https://polymarket.com/event/{item['event_slug']})")


def alert_text(item: dict) -> str:
    return (f"🌡️ **Cote météo entrée dans la plage 80–99 %**\n"
            f"{format_line(item)}\n"
            "Prix d'achat observé sur Polymarket. Vérifie le carnet avant de décider : "
            "cette cote n'est pas une prévision météo validée.")


def initial_digest(matches: list[dict], limit: int = 8) -> str:
    shown = sorted(matches, key=lambda x: (x["event_slug"], x["market_title"], x["side"]))[:limit]
    lines = [f"🌡️ **Cotes météo actuellement entre 80 % et 99 % : {len(matches)}**",
             "Voici les premières cases repérées :"]
    lines.extend(format_line(item) for item in shown)
    if len(matches) > limit:
        lines.append(f"… et {len(matches) - limit} autres cases. Les prochaines entrées dans la plage seront signalées séparément.")
    lines.append("Cotes de marché uniquement ; aucune validation par prévision météo.")
    return "\n".join(lines)
