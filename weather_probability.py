"""Indicative probabilities for the station's local day and fee-aware buy limits."""
from __future__ import annotations

import re
from collections import Counter
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_FLOOR
from functools import lru_cache
from zoneinfo import ZoneInfo

import requests

from weather_dashboard import STATIONS
from weather_strategy import get_json, rounded_celsius

FORECAST_MARGIN = Decimal("0.05")
OBSERVED_MARGIN = Decimal("0.01")
MODEL = "icon_seamless"
MARKET_BRACKET = re.compile(r"(-?\d+)°C(?: or (below|higher))?")


@lru_cache(maxsize=48)
def ensemble(city, day, bucket):
    _, lat, lon = STATIONS[city.station]
    with requests.Session() as session:
        return get_json(session, "https://ensemble-api.open-meteo.com/v1/ensemble", {
            "latitude": lat, "longitude": lon, "timezone": city.zone, "timeformat": "unixtime",
            "models": MODEL, "hourly": "temperature_2m", "start_date": day.isoformat(),
            "end_date": (day + timedelta(days=1)).isoformat(),
        })


def observation_window_ok(reports, city, day, now):
    if not reports:
        return False
    start = datetime.combine(day, time.min, ZoneInfo(city.zone)).astimezone(timezone.utc)
    times = [start, *(datetime.fromisoformat(r["time"]) for r in reports), now]
    return all(timedelta(0) <= end - begin <= timedelta(minutes=90)
               for begin, end in zip(times, times[1:]))


def remaining_maxima(payload, city, day, last_report, high):
    """Sample each trajectory at remaining half hours, including 23:30, across DST."""
    hourly = payload.get("hourly", {})
    units = payload.get("hourly_units", {})
    if payload.get("timezone") != city.zone or units.get("temperature_2m") != "°C":
        return None
    stamps = hourly.get("time", [])
    index = {stamp: i for i, stamp in enumerate(stamps)}
    end = int(datetime.combine(day + timedelta(days=1), time.min, ZoneInfo(city.zone)).timestamp())
    start = (int(last_report.timestamp()) // 1800 + 1) * 1800
    pairs = []
    for stamp in range(start, end, 1800):
        left = stamp // 3600 * 3600
        right = left if left == stamp else left + 3600
        if left not in index or right not in index:
            return None
        pairs.append((index[left], index[right]))
    if not pairs:
        return None
    counts = Counter()
    for name, values in hourly.items():
        if not re.fullmatch(r"temperature_2m(?:_member\d+)?", name):
            continue
        if not isinstance(values, list) or len(values) != len(stamps):
            continue
        try:
            temperatures = [(Decimal(str(values[i])) + Decimal(str(values[j]))) / 2 for i, j in pairs]
            if not all(t.is_finite() for t in temperatures):
                continue
            counts[rounded_celsius(max(high, max(temperatures)))] += 1
        except (InvalidOperation, ValueError):
            continue
    return counts if sum(counts.values()) >= 20 else None


def in_bracket(degree, bound, kind):
    if kind == "higher":
        return degree >= bound
    if kind == "below":
        return degree <= bound
    return degree == bound


def chance(title, side, observed, maxima):
    """Return (probability, agreeing members, total); zero members indicates a METAR implication."""
    match = MARKET_BRACKET.fullmatch(title)
    if not match or observed is None or side not in ("OUI", "NON"):
        return None
    bound, kind = int(match[1]), match[2]
    already_yes = kind == "higher" and observed >= bound
    already_no = kind != "higher" and observed > bound
    if already_yes or already_no:
        return Decimal(int((side == "OUI") == already_yes)), 0, 0
    if not maxima:
        return None
    hits = 0
    for degree, count in maxima.items():
        inside = in_bracket(degree, bound, kind)
        if inside == (side == "OUI"):
            hits += count
    total = sum(maxima.values())
    return Decimal(hits) / total, hits, total


def market_fee(market):
    if market.get("feesEnabled") is False:
        return Decimal(0)
    schedule = market.get("feeSchedule") or {}
    if market.get("feesEnabled") is not True or schedule.get("exponent") != 1:
        return None
    try:
        rate = Decimal(str(schedule.get("rate")))
        return rate if rate.is_finite() and 0 <= rate <= 1 else None
    except InvalidOperation:
        return None


def buy_limit(probability, margin, fee_rate, tick):
    """Greatest valid tick with price + fee per share + margin <= probability."""
    if not tick.is_finite() or not 0 < tick < 1:
        raise ValueError("Pas de cotation invalide")
    budget = probability - margin
    if budget <= 0:
        return Decimal(0)
    # Solve x + r*x*(1-x) = budget with the numerically stable smaller root.
    if fee_rate:
        a = 1 + fee_rate
        root = 2 * budget / (a + (a*a - 4*fee_rate*budget).sqrt())
    else:
        root = budget
    price = (root / tick).to_integral_value(rounding=ROUND_FLOOR) * tick
    # Guard the tick boundary against Decimal square-root rounding.
    if price + fee_rate * price * (1-price) > budget:
        price -= tick
    next_price = price + tick
    if next_price < 1 and next_price + fee_rate * next_price * (1-next_price) <= budget:
        price = next_price
    return price
