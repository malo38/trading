"""Read-only Polymarket weather scanner. It never authenticates or places orders."""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from statistics import NormalDist, median
from zoneinfo import ZoneInfo


CAPITALS = {
    "paris": "Europe/Paris",
    "london": "Europe/London",
    "madrid": "Europe/Madrid",
    "tokyo": "Asia/Tokyo",
    "seoul": "Asia/Seoul",
    "singapore": "Asia/Singapore",
    "beijing": "Asia/Shanghai",
    "amsterdam": "Europe/Amsterdam",
    "buenos-aires": "America/Argentina/Buenos_Aires",
}
USER_AGENT = "WeatherPaperResearch/0.1 (read-only; local simulation)"
WEATHER_TAKER_FEE_RATE = 0.05  # Polymarket weather category, charged in shares on buys
MIN_MARGIN = 0.15  # Conservative research gate, not a calibrated edge
MAX_MODEL_GAP = 0.20
MAX_SPREAD = 0.08
PAPER_STAKE = 2.0  # USD equivalent, never sent to Polymarket


def get_json(url: str, *, timeout: int = 15):
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.load(response)


def url(base: str, **params) -> str:
    return base + "?" + urllib.parse.urlencode(params)


def maybe_json(value):
    if isinstance(value, str):
        return json.loads(value)
    return value


def event_slug(city: str, day) -> str:
    return f"highest-temperature-in-{city}-on-{day.strftime('%B').lower()}-{day.day}-{day.year}"


def station_from_rules(event: dict) -> str | None:
    texts = [str(event.get(key) or "") for key in ("resolutionSource", "description")]
    for market in event.get("markets") or []:
        texts.extend(str(market.get(key) or "") for key in ("resolutionSource", "description"))
    stations = set()
    for text in texts:
        for match in re.finditer(r"https?://[^\s<>\"']+", text):
            parsed = urllib.parse.urlparse(match.group(0).rstrip(".,);"))
            if parsed.hostname not in {"aviationweather.gov", "www.aviationweather.gov"}:
                continue
            ids = urllib.parse.parse_qs(parsed.query).get("ids", [])
            if len(ids) == 1 and re.fullmatch(r"[A-Z]{4}", ids[0]):
                stations.add(ids[0])
    return next(iter(stations)) if len(stations) == 1 else None


def station_info(icao: str) -> tuple[float, float]:
    data = get_json(url("https://aviationweather.gov/api/data/stationinfo", ids=icao, format="json"))
    row = next((r for r in data if r.get("icaoId") == icao), None)
    if not row:
        raise ValueError(f"Station {icao} absente de l'API")
    return float(row["lat"]), float(row["lon"])


def metar_temperature(raw: str) -> float | None:
    """Use the temperature named by the market rules, ignoring SPECI reports."""
    raw = raw.strip()
    if re.match(r"^(?:METAR\s+)?SPECI\b", raw):
        return None
    body, separator, remarks = raw.partition(" RMK ")
    if separator:
        group = re.search(r"(?<!\S)T([01])(\d{3})[01]\d{3}(?=\s|=|$)", remarks)
        if group:
            value = int(group[2]) / 10
            return -value if group[1] == "1" else value
    group = re.search(r"(?<!\S)(M?\d{2})/(?:M?\d{2}|//)(?!\S)", body)
    if group:
        return -float(group[1][1:]) if group[1].startswith("M") else float(group[1])
    return None


def observed_max(icao: str, day, tz: ZoneInfo, now: datetime) -> tuple[float | None, int]:
    data = get_json(url("https://aviationweather.gov/api/data/metar", ids=icao, format="json", hours=30))
    values = []
    for row in data:
        if row.get("icaoId") != icao:
            continue
        stamp = datetime.fromisoformat(row["reportTime"].replace("Z", "+00:00"))
        if stamp <= now and stamp.astimezone(tz).date() == day:
            temperature = metar_temperature(str(row.get("rawOb") or ""))
            if temperature is not None:
                values.append(temperature)
    return (max(values) if values else None), len(values)


def forecast_maxima(lat: float, lon: float, day, tz: ZoneInfo, now: datetime, floor: float) -> tuple[dict[str, list[float]], float | None]:
    data = get_json(url(
        "https://ensemble-api.open-meteo.com/v1/ensemble",
        latitude=lat, longitude=lon, hourly="temperature_2m",
        models="gfs_seamless,ecmwf_ifs025", forecast_days=2,
        timezone=str(tz), temperature_unit="celsius",
    ))
    hourly = data.get("hourly") or {}
    times = hourly.get("time") or []
    indices = []
    for index, value in enumerate(times):
        stamp = datetime.fromisoformat(value).replace(tzinfo=tz)
        if stamp.date() == day and stamp > now.astimezone(tz):
            indices.append(index)
    if not indices:
        return {}, None
    by_model = {}
    peak_hours = []
    for key, series in hourly.items():
        match = re.fullmatch(r"temperature_2m_member\d+_(.+)", key)
        if not match or not isinstance(series, list):
            continue
        future = [(i, float(series[i])) for i in indices if i < len(series) and series[i] is not None]
        if future:
            by_model.setdefault(match.group(1), []).append(max(floor, max(value for _, value in future)))
            peak_index = max(future, key=lambda pair: pair[1])[0]
            peak_time = datetime.fromisoformat(times[peak_index]).replace(tzinfo=tz)
            peak_hours.append((peak_time - now.astimezone(tz)).total_seconds() / 3600)
    return by_model, median(peak_hours) if peak_hours else None


def bracket(label: str):
    # Celsius markets only. Other units and unknown rule shapes are skipped.
    numbers = re.findall(r"(?<!\d)-?\d+(?:\.\d+)?", label)
    if "°C" not in label or not numbers:
        return None
    numbers = [float(n) for n in numbers]
    lowered = label.lower()
    if "below" in lowered or "or less" in lowered or "ou moins" in lowered:
        return (-math.inf, numbers[0] + 0.5)
    if "higher" in lowered or "or above" in lowered or "ou plus" in lowered:
        return (numbers[0] - 0.5, math.inf)
    if len(numbers) == 1:
        return (numbers[0] - 0.5, numbers[0] + 0.5)
    if len(numbers) == 2:
        return (numbers[0] - 0.5, numbers[1] + 0.5)
    return None


def market_label(market: dict) -> str | None:
    label = market.get("groupItemTitle") or market.get("groupItemTitleFr")
    if label and bracket(str(label)):
        return str(label)
    question = str(market.get("question") or "")
    match = re.search(r"(?:be|of)\s+(-?\d+(?:\s*[-–]\s*-?\d+)?°C(?:\s+or\s+(?:higher|below))?)", question, re.I)
    return match.group(1) if match and bracket(match.group(1)) else None


def yes_probability(label: str, maxima: dict[str, list[float]], sigma: float,
                    observed_floor: float | None = None) -> float:
    bounds = bracket(label)
    if not bounds or not maxima:
        raise ValueError("Tranche ou prévisions indisponibles")
    low, high = bounds
    if observed_floor is not None and observed_floor >= high:
        return 0.0
    model_probs = []
    for members in maxima.values():
        probs = []
        for member in members:
            forecast = NormalDist(mu=member, sigma=sigma)
            lower_tail = 0 if observed_floor is not None and observed_floor >= low else forecast.cdf(low)
            probs.append(forecast.cdf(high) - lower_tail)
        if probs:
            model_probs.append(sum(probs) / len(probs))
    if not model_probs:
        raise ValueError("Aucun membre de prévision")
    return sum(model_probs) / len(model_probs)


def model_no_probabilities(label: str, maxima: dict[str, list[float]], sigma: float,
                           observed_floor: float) -> dict[str, float]:
    return {name: min(1 - yes_probability(label, {name: members}, width, observed_floor)
                      for width in (sigma, max(sigma, 2.5)))
            for name, members in maxima.items() if len(members) >= 10}


def no_token(market: dict) -> str | None:
    try:
        outcomes = maybe_json(market.get("outcomes"))
        tokens = maybe_json(market.get("clobTokenIds"))
        return str(tokens[outcomes.index("No")])
    except (ValueError, KeyError, TypeError, IndexError, json.JSONDecodeError):
        return None


def no_outcome_index(market: dict) -> int | None:
    try:
        return maybe_json(market.get("outcomes")).index("No")
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        return None


def market_yes_price(market: dict) -> float | None:
    try:
        outcomes = maybe_json(market.get("outcomes"))
        prices = maybe_json(market.get("outcomePrices"))
        return float(prices[outcomes.index("Yes")])
    except (ValueError, KeyError, TypeError, IndexError, json.JSONDecodeError):
        return None


def weather_fee_usd(shares: float, price: float) -> float:
    return shares * WEATHER_TAKER_FEE_RATE * price * (1 - price)


def paper_fill(asks: list[dict], stake: float, min_order_size: float = 0) -> dict | None:
    """Walk visible asks; simulate a taker buy with a fixed cash budget."""
    remaining = stake
    gross_shares = net_shares = fee_usd = gross_cost = 0.0
    best_price = None
    for level in sorted(asks, key=lambda item: float(item["price"])):
        price, size = float(level["price"]), float(level["size"])
        if not 0 < price < 1 or size <= 0:
            continue
        if best_price is None:
            best_price = price
        unit_fee = WEATHER_TAKER_FEE_RATE * price * (1 - price)
        shares = min(size, remaining / (price + unit_fee))
        gross_shares += shares
        gross_cost += shares * price
        fee_usd += weather_fee_usd(shares, price)
        net_shares += shares
        remaining -= shares * (price + unit_fee)
        if remaining < 1e-8:
            break
    if remaining > 1e-8 or gross_shares < min_order_size or best_price is None:
        return None
    # V2 fees are paid in cash; the fixed paper budget includes them.
    return {"best_ask": best_price, "gross_shares": gross_shares,
            "net_shares": net_shares, "fee_usd": fee_usd,
            "average_ask": gross_cost / gross_shares, "effective_cost": stake / net_shares}


def book_fill(token: str, stake: float) -> dict | None:
    book = get_json(url("https://clob.polymarket.com/book", token_id=token))
    fill = paper_fill(book.get("asks") or [], stake, float(book.get("min_order_size") or 0))
    if fill is None:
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
    fill["best_bid"] = best_bid
    fill["spread"] = fill["best_ask"] - best_bid
    fill["bid_depth_shares"] = sum(size for _, size in bids)
    return fill


def analyze_city(city: str, now: datetime, sigma: float) -> list[dict]:
    tz = ZoneInfo(CAPITALS[city])
    day = now.astimezone(tz).date()
    slug = event_slug(city, day)
    event = get_json(f"https://gamma-api.polymarket.com/events/slug/{slug}")
    if not event.get("active") or event.get("closed"):
        return []
    icao = station_from_rules(event)
    if not icao:
        raise ValueError("Station METAR absente ou source de résolution différente")
    lat, lon = station_info(icao)
    observed, count = observed_max(icao, day, tz, now)
    if observed is None:
        raise ValueError("Aucune observation à la station pour cette journée")
    maxima, peak_hours = forecast_maxima(lat, lon, day, tz, now, observed)
    if not maxima:
        raise ValueError("Aucune prévision restante pour cette journée")
    results = []
    for market in event.get("markets") or []:
        if market.get("closed") or market.get("active") is False:
            continue
        label = market_label(market)
        token = no_token(market)
        if not label or not token or not market.get("conditionId"):
            continue
        yes_price = market_yes_price(market)
        if yes_price is None or not 0.75 <= yes_price <= 0.95:
            continue
        p_yes = yes_probability(label, maxima, sigma, observed)
        model_no = model_no_probabilities(label, maxima, sigma, observed)
        fill = book_fill(token, PAPER_STAKE)
        if not fill:
            continue
        p_no = 1 - p_yes
        edge = p_no - fill["effective_cost"]
        model_gap = max(model_no.values()) - min(model_no.values()) if len(model_no) >= 2 else None
        conservative_no = min(model_no.values()) if model_gap is not None else None
        quality = (model_gap is not None and model_gap <= MAX_MODEL_GAP
                   and conservative_no >= fill["effective_cost"] + MIN_MARGIN
                   and 0 <= fill["spread"] <= MAX_SPREAD
                   and fill["bid_depth_shares"] >= fill["net_shares"])
        if peak_hours is None or not 1 <= peak_hours <= 12:
            signal_reason = "Pic prévu hors du créneau de 1 à 12 h"
        elif model_gap is None:
            signal_reason = "Deux ensembles météo complets requis"
        elif model_gap > MAX_MODEL_GAP:
            signal_reason = "Modèles météo trop en désaccord"
        elif conservative_no < fill["effective_cost"] + MIN_MARGIN:
            signal_reason = "Marge prudente sous 15 points"
        elif not 0 <= fill["spread"] <= MAX_SPREAD:
            signal_reason = "Écart achat/vente trop élevé"
        elif fill["bid_depth_shares"] < fill["net_shares"]:
            signal_reason = "Carnet vendeur trop peu liquide"
        else:
            signal_reason = "Critères vérifiés"
        results.append({
            "city": city, "date": day.isoformat(), "station": icao,
            "market": label, "market_slug": market.get("slug"), "event_slug": slug,
            "condition_id": market["conditionId"], "no_token_id": token,
            "no_outcome_index": no_outcome_index(market),
            "observed_max_c": observed, "observations": count,
            "models": {name: len(members) for name, members in maxima.items()},
            "hours_to_forecast_peak": round(peak_hours, 2) if peak_hours is not None else None,
            "market_yes_price": yes_price, "p_no_raw": round(p_no, 4),
            "no_ask": fill["best_ask"], "average_ask": round(fill["average_ask"], 5),
            "effective_cost": round(fill["effective_cost"], 5),
            "gross_shares": round(fill["gross_shares"], 8),
            "net_shares": round(fill["net_shares"], 8),
            "fee_usd": round(fill["fee_usd"], 5), "edge_raw": round(edge, 4),
            "model_no": {name: round(probability, 4) for name, probability in model_no.items()},
            "conservative_no": round(conservative_no, 4) if conservative_no is not None else None,
            "edge_conservative": round(conservative_no - fill["effective_cost"], 4) if conservative_no is not None else None,
            "model_gap": round(model_gap, 4) if model_gap is not None else None,
            "spread": round(fill["spread"], 5),
            "bid_depth_shares": round(fill["bid_depth_shares"], 4),
            "signal_reason": signal_reason,
            "candidate": peak_hours is not None and 1 <= peak_hours <= 12 and quality,
            "paper_stake_usd": PAPER_STAKE,
            "scanned_at": now.isoformat(),
            "url": f"https://polymarket.com/event/{slug}",
        })
    return results


def append_jsonl(path: Path, rows: list[dict]):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as file:
        for row in rows:
            file.write(json.dumps(row, ensure_ascii=False) + "\n")


def load_positions(path: Path) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []


def save_positions(path: Path, positions: list[dict]):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(positions, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def binary_payouts(state: dict | None) -> list[float] | None:
    """The Data API reports settlement payouts in micro-USDC per share."""
    if not state or state.get("status") != "resolved" or not state.get("resolved_at"):
        return None
    try:
        payouts = [float(value) / 1_000_000 for value in state["payouts"]]
    except (KeyError, TypeError, ValueError):
        return None
    return payouts if len(payouts) == 2 and sorted(payouts) == [0.0, 1.0] else None


def resolve_positions(positions: list[dict]):
    by_condition = {}
    for position in positions:
        if position["status"] not in {"open", "awaiting_resolution"}:
            continue
        condition = position.get("condition_id")
        if not condition:
            continue
        if condition not in by_condition:
            try:
                result = get_json(url("https://data-api.polymarket.com/v2/resolutions", condition=condition))
                by_condition[condition] = next((r for r in result.get("data") or [] if r.get("condition_id") == condition), None)
            except (urllib.error.URLError, TimeoutError, ValueError) as error:
                print(f"Résolution {condition}: {error}", file=sys.stderr)
                by_condition[condition] = None
        state = by_condition[condition]
        payouts = binary_payouts(state)
        if payouts is None:
            continue
        try:
            no_result = payouts[position["no_outcome_index"]]
        except (KeyError, ValueError, TypeError, IndexError):
            continue
        position["status"] = "settled"
        position["no_won"] = bool(no_result)
        position["paper_pnl_usd"] = round(position["shares"] * no_result - position["stake_usd"], 4)
        position["settled_checked_at"] = datetime.now(timezone.utc).isoformat()


def resolve_alerts(alerts: list[dict]):
    """Record official outcomes for offered signals, including those passed."""
    by_condition = {}
    for alert in alerts:
        if "resolved_no" in alert or alert.get("status") not in {"accepted", "passed", "expired"}:
            continue
        row = alert.get("row") or {}
        condition = row.get("condition_id")
        index = row.get("no_outcome_index")
        if not condition or index is None:
            continue
        if condition not in by_condition:
            try:
                result = get_json(url("https://data-api.polymarket.com/v2/resolutions", condition=condition))
                by_condition[condition] = next((r for r in result.get("data") or [] if r.get("condition_id") == condition), None)
            except (urllib.error.URLError, TimeoutError, ValueError) as error:
                print(f"Résolution {condition}: {error}", file=sys.stderr)
                by_condition[condition] = None
        state = by_condition[condition]
        payouts = binary_payouts(state)
        if payouts is None:
            continue
        try:
            no_result = payouts[index]
        except (KeyError, ValueError, TypeError, IndexError):
            continue
        alert["resolved_no"] = bool(no_result)
        alert["resolved_at"] = state["resolved_at"]
        if row.get("net_shares") and row.get("paper_stake_usd"):
            alert["paper_pnl_if_taken"] = round(
                float(row["net_shares"]) * no_result - float(row["paper_stake_usd"]), 4)


def mark_ended_positions(positions: list[dict]):
    """Keep ended markets out of the sellable list while official settlement is pending."""
    events = {}
    for position in positions:
        if position.get("status") != "open" or not position.get("event_slug"):
            continue
        slug = position["event_slug"]
        if slug not in events:
            try:
                events[slug] = get_json(f"https://gamma-api.polymarket.com/events/slug/{slug}")
            except (urllib.error.URLError, TimeoutError, ValueError) as error:
                print(f"État du marché {slug}: {error}", file=sys.stderr)
                events[slug] = None
        event = events[slug]
        if not event:
            continue
        market = next((m for m in event.get("markets") or []
                       if m.get("conditionId") == position.get("condition_id")), None)
        if market and (market.get("closed") or market.get("ended")):
            position["status"] = "awaiting_resolution"
            position["ended_checked_at"] = datetime.now(timezone.utc).isoformat()


def run_once(cities: list[str], sigma: float, data_dir: Path, report: dict | None = None):
    now = datetime.now(timezone.utc)
    rows = []
    errors = []
    for city in cities:
        try:
            rows.extend(analyze_city(city, now, sigma))
        except urllib.error.HTTPError as error:
            print(f"{city}: HTTP {error.code} ({error.reason})", file=sys.stderr)
            errors.append(city)
        except (urllib.error.URLError, TimeoutError, ValueError, KeyError, TypeError) as error:
            print(f"{city}: {error}", file=sys.stderr)
            errors.append(city)
    if report is not None:
        report["errors"] = errors
    if len(errors) == len(cities):
        raise RuntimeError("Scan incomplet : aucune source Polymarket accessible ou aucun marché vérifiable")
    append_jsonl(data_dir / "scans.jsonl", rows)
    for row in sorted(rows, key=lambda x: x["edge_raw"], reverse=True):
        print(json.dumps(row, ensure_ascii=False))
    if not rows:
        print("Aucun marché analysable pour le moment.")
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cities", nargs="+", choices=sorted(CAPITALS), default=list(CAPITALS))
    parser.add_argument("--sigma", type=float, default=1.5, help="Écart-type provisoire en °C")
    parser.add_argument("--data-dir", type=Path, default=Path(__file__).parent / "data")
    parser.add_argument("--loop", action="store_true", help="Répéter le scan toutes les 30 minutes")
    args = parser.parse_args()
    if args.sigma <= 0:
        parser.error("--sigma doit être positif")
    while True:
        try:
            run_once(args.cities, args.sigma, args.data_dir)
        except (RuntimeError, urllib.error.URLError) as error:
            print(f"Scan interrompu : {error}", file=sys.stderr)
            if not args.loop:
                return 1
        if not args.loop:
            break
        time.sleep(30 * 60)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
