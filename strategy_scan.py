"""Read-only scanners for NBA threshold bundles and pregame odds comparisons."""

from __future__ import annotations

import json
import math
import os
import statistics
from datetime import datetime, timedelta, timezone

import weather_scan as weather

NBA_SERIES_ID = 10345
MAX_BUNDLE_STAKE = 10.0
MAX_NBA_STAKE = 6.0
MIN_BUNDLE_PROFIT = 0.10
MIN_NBA_EDGE = 0.07
MAX_SPREAD = 0.08


def parsed(value):
    return json.loads(value) if isinstance(value, str) else value


def stamp(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def fee_rate(market: dict) -> float | None:
    schedule = market.get("feeSchedule") or {}
    try:
        rate = float(schedule["rate"])
    except (KeyError, TypeError, ValueError):
        return None
    return rate if market.get("version") == "v2" and 0 <= rate <= 0.2 else None


def tokens(market: dict) -> dict[str, str]:
    try:
        outcomes = parsed(market["outcomes"])
        ids = parsed(market["clobTokenIds"])
        return {str(name): str(token) for name, token in zip(outcomes, ids)}
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        return {}


def eligible(market: dict) -> bool:
    return bool(market.get("active") and not market.get("closed")
                and market.get("acceptingOrders") and market.get("conditionId")
                and market.get("tradingEligible") and fee_rate(market) is not None)


def buy_shares(book: dict, shares: float, rate: float) -> dict | None:
    """Walk public asks for an exact share count; fees are cash paid from budget."""
    try:
        minimum = float(book.get("min_order_size") or 0)
    except (TypeError, ValueError):
        return None
    if shares + 1e-8 < minimum or shares <= 0:
        return None
    levels = []
    for level in book.get("asks") or []:
        try:
            price, size = float(level["price"]), float(level["size"])
        except (KeyError, TypeError, ValueError):
            continue
        if 0 < price < 1 and size > 0:
            levels.append((price, size))
    if not levels:
        return None
    remaining = shares
    cash = 0.0
    for price, size in sorted(levels):
        amount = min(size, remaining)
        cash += amount * (price + rate * price * (1 - price))
        remaining -= amount
        if remaining <= 1e-8:
            break
    if remaining > 1e-8:
        return None
    bids = []
    for level in book.get("bids") or []:
        try:
            price, size = float(level["price"]), float(level["size"])
        except (KeyError, TypeError, ValueError):
            continue
        if 0 < price < 1 and size > 0:
            bids.append((price, size))
    best_bid = max((price for price, _ in bids), default=0.0)
    return {"shares": shares, "cash": round(cash, 5), "best_ask": min(p for p, _ in levels),
            "best_bid": best_bid, "spread": round(min(p for p, _ in levels) - best_bid, 5),
            "bid_depth": sum(size for _, size in bids)}


def book_for(token: str, condition: str) -> dict | None:
    book = weather.get_json(weather.url("https://clob.polymarket.com/book", token_id=token))
    return book if book.get("market") == condition else None


def nba_events(now: datetime) -> list[dict]:
    events = weather.get_json(weather.url("https://gamma-api.polymarket.com/events",
                                          series_id=NBA_SERIES_ID, closed="false", version="v2",
                                          start_time_min=(now + timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                          start_time_max=(now + timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                          limit=20))
    if not isinstance(events, list):
        raise ValueError("Liste des matchs NBA indisponible")
    selected = []
    for event in events:
        if event.get("sport", {}).get("sport") != "nba" or not event.get("startTime"):
            continue
        try:
            start = stamp(event["startTime"])
        except ValueError:
            continue
        if now + timedelta(minutes=15) < start <= now + timedelta(hours=24):
            selected.append(event)
    return sorted(selected, key=lambda e: e["startTime"])[:20]


def total_market(market: dict) -> tuple[float, str, str] | None:
    if not eligible(market) or market.get("sportsMarketType") != "totals":
        return None
    if (market.get("marketMetadata") or {}).get("line_family") != "full.total":
        return None
    try:
        line = float(market["line"])
    except (KeyError, TypeError, ValueError):
        return None
    outcome_tokens = tokens(market)
    description = str(market.get("description") or "")
    if not (math.isfinite(line) and line % 1 == 0.5
            and set(outcome_tokens) == {"Over", "Under"}
            and 'will resolve to "Over"' in description
            and 'will resolve to "Under"' in description
            and "50-50" in description):
        return None
    return line, outcome_tokens["Over"], outcome_tokens["Under"]


def threshold_candidates(event: dict) -> list[dict]:
    markets = [(parsed_line, market) for market in event.get("markets") or []
               if (parsed_line := total_market(market)) is not None]
    markets.sort(key=lambda pair: pair[0][0])
    results = []
    book_cache = {}
    for lower_index, ((low, over_token, _), lower) in enumerate(markets):
        for (high, _, under_token), upper in markets[lower_index + 1:]:
            if high <= low or high - low > 10:
                continue
            if lower.get("resolutionSource") != upper.get("resolutionSource"):
                continue
            try:
                indicated_cost = float(lower["bestAsk"]) + 1 - float(upper["bestBid"])
            except (KeyError, TypeError, ValueError):
                continue
            if indicated_cost > 1.05:
                continue  # Final decision always uses both live order books.
            legs = [(lower, "Over", over_token), (upper, "Under", under_token)]
            try:
                for market, _, token in legs:
                    if token not in book_cache:
                        book_cache[token] = book_for(token, market["conditionId"])
                books = [book_cache[over_token], book_cache[under_token]]
            except Exception:
                continue
            if not all(books):
                continue
            shares = max(5.0, *(float(book.get("min_order_size") or 0) for book in books))
            fills = [buy_shares(book, shares, fee_rate(market))
                     for (market, _, _), book in zip(legs, books)]
            if not all(fills):
                continue
            stake = sum(fill["cash"] for fill in fills)
            profit = shares - stake
            if (stake > MAX_BUNDLE_STAKE or profit < MIN_BUNDLE_PROFIT
                    or any(fill["spread"] < 0 or fill["spread"] > MAX_SPREAD
                           or fill["bid_depth"] < shares for fill in fills)):
                continue
            results.append({"strategy": "thresholds", "event_slug": event["slug"],
                            "event_title": event["title"], "start_time": event["startTime"],
                            "key": f"{lower['conditionId']}:{upper['conditionId']}",
                            "legs": [{"condition_id": market["conditionId"], "market_slug": market["slug"],
                                      "outcome": side, "token": token, "line": low if side == "Over" else high,
                                      "outcome_index": parsed(market["outcomes"]).index(side),
                                      "fee_rate": fee_rate(market), "fill": fill}
                                     for (market, side, token), fill in zip(legs, fills)],
                            "shares": shares, "stake_usd": round(stake, 5),
                            "minimum_payout_usd": shares, "minimum_profit_usd": round(profit, 5),
                            "scanned_at": datetime.now(timezone.utc).isoformat()})
    return sorted(results, key=lambda item: item["minimum_profit_usd"], reverse=True)


def team_key(name: str) -> str:
    return str(name).strip().lower().split()[-1]


def bookmaker_consensus(game: dict, now: datetime) -> dict[str, dict] | None:
    per_team = {}
    for bookmaker in game.get("bookmakers") or []:
        try:
            updated = stamp(bookmaker["last_update"])
        except (KeyError, ValueError):
            continue
        if not now - timedelta(minutes=10) <= updated <= now + timedelta(minutes=1):
            continue
        market = next((m for m in bookmaker.get("markets") or [] if m.get("key") == "h2h"), None)
        if not market or len(market.get("outcomes") or []) != 2:
            continue
        try:
            odds = {team_key(o["name"]): float(o["price"]) for o in market["outcomes"]}
        except (KeyError, TypeError, ValueError):
            continue
        if len(odds) != 2 or any(value <= 1 for value in odds.values()):
            continue
        implied = {name: 1 / value for name, value in odds.items()}
        total = sum(implied.values())
        for name, value in implied.items():
            per_team.setdefault(name, []).append(value / total)
    if not per_team or any(len(values) < 3 for values in per_team.values()):
        return None
    return {name: {"probability": statistics.median(values), "bookmakers": len(values),
                   "range": max(values) - min(values)} for name, values in per_team.items()}


def odds_games(api_key: str) -> list[dict]:
    data = weather.get_json(weather.url("https://api.the-odds-api.com/v4/sports/basketball_nba/odds",
                                        apiKey=api_key, regions="us", markets="h2h", oddsFormat="decimal"))
    if not isinstance(data, list):
        raise ValueError("Cotes NBA indisponibles")
    return data


def matching_odds(event: dict, games: list[dict]) -> dict | None:
    teams = {team_key(t["name"]) for t in event.get("teams") or []}
    if len(teams) != 2:
        return None
    start = stamp(event["startTime"])
    for game in games:
        if {team_key(game.get("home_team")), team_key(game.get("away_team"))} != teams:
            continue
        if abs((stamp(game["commence_time"]) - start).total_seconds()) <= 3600:
            return game
    return None


def moneyline_candidates(event: dict, game: dict, now: datetime) -> list[dict]:
    consensus = bookmaker_consensus(game, now)
    if not consensus:
        return []
    market = next((m for m in event.get("markets") or []
                   if eligible(m) and m.get("sportsMarketType") == "moneyline"), None)
    if market is None:
        return []
    outcomes = tokens(market)
    if len(outcomes) != 2:
        return []
    results = []
    for name, token in outcomes.items():
        benchmark = consensus.get(team_key(name))
        if not benchmark or benchmark["range"] > 0.12:
            continue
        try:
            book = book_for(token, market["conditionId"])
        except Exception:
            continue
        if not book:
            continue
        shares = max(5.0, float(book.get("min_order_size") or 0))
        fill = buy_shares(book, shares, fee_rate(market))
        if not fill or fill["cash"] > MAX_NBA_STAKE or fill["spread"] < 0 or fill["spread"] > MAX_SPREAD:
            continue
        if fill["bid_depth"] < shares:
            continue
        cost_per_share = fill["cash"] / shares
        edge = benchmark["probability"] - cost_per_share
        if edge < MIN_NBA_EDGE:
            continue
        results.append({"strategy": "nba_odds", "event_slug": event["slug"],
                        "event_title": event["title"], "start_time": event["startTime"],
                        "key": market["conditionId"] + ":" + name,
                        "legs": [{"condition_id": market["conditionId"], "market_slug": market["slug"],
                                  "outcome": name, "token": token, "fill": fill,
                                  "outcome_index": parsed(market["outcomes"]).index(name),
                                  "fee_rate": fee_rate(market)}],
                        "shares": shares, "stake_usd": fill["cash"],
                        "benchmark_probability": round(benchmark["probability"], 5),
                        "bookmakers": benchmark["bookmakers"], "edge": round(edge, 5),
                        "scanned_at": now.isoformat()})
    return sorted(results, key=lambda item: item["edge"], reverse=True)


def scan(api_key: str | None, now: datetime | None = None,
         scan_odds: bool | None = None) -> tuple[dict[str, list[dict]], dict]:
    now = now or datetime.now(timezone.utc)
    events = nba_events(now)
    results = {"thresholds": [], "nba_odds": []}
    report = {"events": len(events), "errors": [], "external_games": 0,
              "matched_games": 0, "fresh_consensus": 0, "total_markets": 0}
    games = []
    if scan_odds is False:
        pass
    elif api_key:
        try:
            games = odds_games(api_key)
            report["external_games"] = len(games)
        except Exception as error:
            report["errors"].append(f"Cotes externes : {error}")
    else:
        report["errors"].append("ODDS_API_KEY manquante")
    for event in events:
        if scan_odds is not True:
            report["total_markets"] += sum(total_market(market) is not None
                                            for market in event.get("markets") or [])
            results["thresholds"].extend(threshold_candidates(event))
        game = matching_odds(event, games) if games else None
        if game:
            report["matched_games"] += 1
            if bookmaker_consensus(game, now):
                report["fresh_consensus"] += 1
            results["nba_odds"].extend(moneyline_candidates(event, game, now))
    report["signals"] = {key: len(rows) for key, rows in results.items()}
    return results, report


if __name__ == "__main__":
    rows, report = scan(os.getenv("ODDS_API_KEY"))
    print(json.dumps({"report": report, "signals": rows}, ensure_ascii=False, indent=2))
