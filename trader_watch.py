"""Read-only Polymarket trader selection and recent trade detection."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

import requests

API = "https://data-api.polymarket.com/v2"
ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}\Z")
SLUG = re.compile(r"[a-z0-9][a-z0-9-]*\Z")
TIMEOUT = 12
MIN_MONTH_VOLUME_SHARES = Decimal("100000")
MIN_MONTH_PNL_USDC = Decimal("10000")
MIN_WEEK_PNL_USDC = Decimal("1000")
MAX_TRADERS = 2
MAX_ACTIVITY_AGE = timedelta(hours=48)
SELECTION_VERSION = 2


def number(value) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError) as exc:
        raise ValueError("Nombre API invalide") from exc
    if not result.is_finite():
        raise ValueError("Nombre API non fini")
    return result


def rows(session: requests.Session, path: str, params: dict) -> list[dict]:
    response = session.get(f"{API}/{path}", params=params, timeout=TIMEOUT,
                           headers={"User-Agent": "TradingTraderWatch/1.0"})
    response.raise_for_status()
    payload = response.json()
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        raise ValueError(f"Réponse Data API inattendue : {path}")
    return data


def select_traders(month: list[dict], week: list[dict], lifetime: list[dict]) -> list[dict]:
    """Shortlist portfolios ranked in the top 100 over three periods."""
    weekly = {str(r.get("user_id", "")).lower(): r for r in week}
    all_time = {str(r.get("user_id", "")).lower(): r for r in lifetime}
    selected = []
    for row in month:
        address = str(row.get("user_id", "")).lower()
        if not ADDRESS.fullmatch(address) or address not in weekly or address not in all_time:
            continue
        try:
            pnl = number(row.get("pnl"))
            volume = number(row.get("volume"))
            week_pnl = number(weekly[address].get("pnl"))
            lifetime_pnl = number(all_time[address].get("pnl"))
            ranks = (int(row["rank"]), int(weekly[address]["rank"]),
                     int(all_time[address]["rank"]))
        except (ValueError, KeyError, TypeError):
            continue
        if (pnl < MIN_MONTH_PNL_USDC or volume < MIN_MONTH_VOLUME_SHARES
                or week_pnl < MIN_WEEK_PNL_USDC or lifetime_pnl <= 0
                or any(not 1 <= rank <= 100 for rank in ranks)):
            continue
        selected.append({"address": address, "name": str(row.get("user_name") or address[:10]),
                         "month_pnl": pnl, "month_volume_shares": volume,
                         "week_pnl": week_pnl, "lifetime_pnl": lifetime_pnl,
                         "month_rank": ranks[0], "week_rank": ranks[1],
                         "lifetime_rank": ranks[2]})
    selected.sort(key=lambda t: (t["month_rank"] + t["week_rank"] + t["lifetime_rank"],
                                 -t["week_pnl"], -t["month_pnl"]))
    return selected


def fetch_traders(session: requests.Session, now: datetime | None = None) -> list[dict]:
    now = now or datetime.now(timezone.utc)
    params = {"sort_by": "PNL", "limit": 100, "category": "overall"}
    month = rows(session, "leaderboard", {**params, "time_period": "month"})
    week = rows(session, "leaderboard", {**params, "time_period": "week"})
    lifetime = rows(session, "leaderboard", {**params, "time_period": "all"})
    selected = []
    for trader in select_traders(month, week, lifetime):
        response = session.get(f"{API}/activity", params={"user": trader["address"],
                               "type": "TRADE", "limit": 1}, timeout=TIMEOUT,
                               headers={"User-Agent": "TradingTraderWatch/1.0"})
        response.raise_for_status()
        payload = response.json()
        activity = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(activity, list):
            raise ValueError("Réponse activité inattendue")
        if not activity:
            continue
        try:
            last_trade = datetime.fromtimestamp(int(activity[0]["timestamp"]), timezone.utc)
        except (ValueError, KeyError, TypeError, OverflowError):
            continue
        if not timedelta(0) <= now - last_trade <= MAX_ACTIVITY_AGE:
            continue
        selected.append({**trader, "last_trade": last_trade.isoformat()})
        if len(selected) == MAX_TRADERS:
            break
    return selected


def trade_key(address: str, item: dict) -> str:
    return ":".join((address, str(item["transaction_hash"]).lower(),
                     str(item["condition_id"]).lower(), str(item["token_id"]),
                     str(item["side"]), str(item["timestamp"])))


def recent_buys(session: requests.Session, trader: dict, since: datetime) -> list[dict]:
    """Read cursor pages until older than since; fail if the safety page limit is hit."""
    result = []
    cursor = None
    for page in range(5):
        params = {"user": trader["address"], "type": "TRADE", "limit": 100}
        if cursor:
            params["cursor"] = cursor
        response = session.get(f"{API}/activity", params=params, timeout=TIMEOUT,
                               headers={"User-Agent": "TradingTraderWatch/1.0"})
        response.raise_for_status()
        payload = response.json()
        activity = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(activity, list):
            raise ValueError("Réponse activité inattendue")
        oldest = None
        for item in activity:
            try:
                timestamp = datetime.fromtimestamp(int(item["timestamp"]), timezone.utc)
                oldest = timestamp if oldest is None else min(oldest, timestamp)
                if timestamp <= since or item.get("type") != "TRADE" or item.get("side") != "BUY":
                    continue
                cost = number(item.get("usdc_size"))
                price = number(item.get("price"))
                is_combo = item.get("is_combo") is True
                slug = str(item.get("event_slug") or item.get("slug") or "")
                if (cost <= 0 or not 0 < price < 1
                        or (not is_combo and not SLUG.fullmatch(slug))
                        or not item.get("transaction_hash") or not item.get("condition_id")
                        or not item.get("token_id")):
                    continue
                result.append({"trader": trader, "time": timestamp, "cost": cost,
                               "price": price, "outcome": str(item.get("outcome") or "?"),
                               "title": str(item.get("title") or slug or "Panier de marchés"),
                               "slug": slug, "is_combo": is_combo,
                               "condition_id": str(item["condition_id"]),
                               "key": trade_key(trader["address"], item)})
            except (ValueError, KeyError, OverflowError):
                continue
        if oldest is None or oldest <= since:
            break
        cursor = payload.get("pagination", {}).get("next_cursor")
        if not cursor:
            break
    else:
        raise ValueError("Trop de transactions récentes pour un scan complet")
    return sorted(result, key=lambda x: x["time"])


def group_buys(trades: list[dict]) -> list[dict]:
    grouped = {}
    for trade in trades:
        key = (trade["trader"]["address"], trade["condition_id"], trade["outcome"])
        if key not in grouped:
            grouped[key] = {**trade, "fills": 0, "cost": Decimal(0), "shares": Decimal(0), "keys": []}
        batch = grouped[key]
        batch["fills"] += 1
        batch["keys"].append(trade["key"])
        batch["cost"] += trade["cost"]
        batch["shares"] += trade["cost"] / trade["price"]
        batch["time"] = max(batch["time"], trade["time"])
    for trade in grouped.values():
        trade["price"] = trade["cost"] / trade["shares"]
    return sorted(grouped.values(), key=lambda x: x["time"])


def alert_text(trade: dict) -> str:
    trader = trade["trader"]
    stamp = trade["time"].astimezone(__import__("zoneinfo").ZoneInfo("Europe/Paris"))
    link = (f"[Marché](https://polymarket.com/event/{trade['slug']}) · "
            if trade["slug"] and not trade["is_combo"] else "")
    return (f"👤 **Achat repéré · {trader['name']}**\n"
            f"{trade['title']} — **{trade['outcome']}**\n"
            f"Achat public : {trade['cost']:.2f} USDC à {trade['price']:.3f} USDC/part "
            f"· {stamp:%d/%m %H:%M} (Paris) · {trade['fills']} exécution(s).\n"
            f"Classement : +{number(trader['month_pnl']):.0f} USDC sur un mois, "
            f"+{number(trader['week_pnl']):.0f} USDC sur une semaine "
            f"(volume mensuel {number(trader['month_volume_shares']):.0f} parts).\n"
            f"{link}"
            f"[Profil](https://polymarket.com/profile/{trader['address']})\n"
            f"Prix historique du trader, pas une cote actuelle. Aucune copie automatique.")
