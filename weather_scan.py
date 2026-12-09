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
    "beijing": "Asia/Shanghai",
    "buenos-aires": "America/Argentina/Buenos_Aires",
}
USER_AGENT = "WeatherPaperResearch/0.1 (read-only; local simulation)"
FEE_BUFFER = 0.02  # USD per share, deliberately conservative placeholder
MIN_MARGIN = 0.05  # Probability margin, exploratory until calibrated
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


def observed_max(icao: str, day, tz: ZoneInfo, now: datetime) -> tuple[float | None, int]:
    data = get_json(url("https://aviationweather.gov/api/data/metar", ids=icao, format="json", hours=30))
    values = []
    for row in data:
        if row.get("icaoId") != icao or row.get("temp") is None:
            continue
        stamp = datetime.fromisoformat(row["reportTime"].replace("Z", "+00:00"))
        if stamp <= now and stamp.astimezone(tz).date() == day:
            values.append(float(row["temp"]))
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


def yes_probability(label: str, maxima: dict[str, list[float]], sigma: float) -> float:
    bounds = bracket(label)
    if not bounds or not maxima:
        raise ValueError("Tranche ou prévisions indisponibles")
    low, high = bounds
    model_probs = []
    for members in maxima.values():
        probs = [NormalDist(mu=member, sigma=sigma).cdf(high) - NormalDist(mu=member, sigma=sigma).cdf(low) for member in members]
        if probs:
            model_probs.append(sum(probs) / len(probs))
    if not model_probs:
        raise ValueError("Aucun membre de prévision")
    return sum(model_probs) / len(model_probs)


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


def best_ask(token: str) -> tuple[float, float] | None:
    book = get_json(url("https://clob.polymarket.com/book", token_id=token))
    asks = [(float(row["price"]), float(row["size"])) for row in book.get("asks") or []]
    return min(asks) if asks else None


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
        p_yes = yes_probability(label, maxima, sigma)
        quote = best_ask(token)
        if not quote:
            continue
        ask, size = quote
        if ask <= 0 or size * ask < PAPER_STAKE:
            continue
        p_no = 1 - p_yes
        edge = p_no - ask - FEE_BUFFER
        results.append({
            "city": city, "date": day.isoformat(), "station": icao,
            "market": label, "market_slug": market.get("slug"), "event_slug": slug,
            "condition_id": market["conditionId"], "no_token_id": token,
            "no_outcome_index": no_outcome_index(market),
            "observed_max_c": observed, "observations": count,
            "models": {name: len(members) for name, members in maxima.items()},
            "hours_to_forecast_peak": round(peak_hours, 2) if peak_hours is not None else None,
            "market_yes_price": yes_price, "p_no_raw": round(p_no, 4),
            "no_ask": ask, "ask_size": size,
            "fee_buffer_per_share": FEE_BUFFER, "edge_raw": round(edge, 4),
            "candidate": peak_hours is not None and 1 <= peak_hours <= 12 and edge >= MIN_MARGIN,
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


def resolve_positions(positions: list[dict]):
    by_condition = {}
    for position in positions:
        if position["status"] != "open":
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
        if not state or not state.get("resolved_at"):
            continue
        payouts = state.get("payouts")
        if not isinstance(payouts, list) or len(payouts) != 2:
            continue
        try:
            binary_payouts = [float(p) for p in payouts]
            no_result = binary_payouts[position["no_outcome_index"]]
        except (KeyError, ValueError, TypeError, IndexError):
            continue
        if sorted(binary_payouts) != [0.0, 1.0]:
            continue
        position["status"] = "settled"
        position["no_won"] = bool(no_result)
        position["paper_pnl_usd"] = round(position["shares"] * no_result - position["stake_usd"], 4)
        position["settled_checked_at"] = datetime.now(timezone.utc).isoformat()


def run_once(cities: list[str], sigma: float, data_dir: Path):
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
