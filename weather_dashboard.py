"""Read-only snapshots for the daily weather market of each station."""
from __future__ import annotations

import json
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from functools import lru_cache
from zoneinfo import ZoneInfo

import discord
import requests

from weather_strategy import (PARIS, City, fetch_event, get_json, metar_text,
                              market_date, parse_reports, rounded_celsius,
                              verified_source)
from weather_odds import cents, dashboard_quotes, yes_token
from odds_table import OddsRow

# Aviation Weather Center stationinfo coordinates, not city-centre coordinates.
STATIONS = {
    "RJTT": ("Tokyo Haneda", 35.553, 139.781),
    "RKSI": ("Séoul Incheon", 37.469, 126.451),
    "ZSPD": ("Shanghai Pudong", 31.146, 121.800),
    "LFPB": ("Paris Le Bourget", 48.967, 2.428),
    "EGLC": ("London City", 51.505, 0.055),
    "LEMD": ("Madrid Barajas", 40.466, -3.555),
}
CHANNEL_SLUGS = {"tokyo": "tokyo", "seoul": "seoul", "shanghai": "shanghai",
                 "paris": "paris", "london": "londres", "madrid": "madrid"}
CATEGORY_NAME = "🌤️ MÉTÉO · VILLES"
REFRESH_SECONDS = 20


def forecast_peak_detail(payload: dict, city: City, day) -> tuple[str, Decimal, datetime] | None:
    if payload.get("timezone") != city.zone:
        raise ValueError("Fuseau de prévision inattendu")
    hourly = payload.get("hourly") or {}
    times, values = hourly.get("time"), hourly.get("temperature_2m")
    if not isinstance(times, list) or not isinstance(values, list) or len(times) != len(values):
        raise ValueError("Prévision horaire invalide")
    points = []
    for stamp, value in zip(times, values):
        try:
            hour = datetime.fromisoformat(stamp)
            temperature = Decimal(str(value))
        except (ValueError, TypeError, InvalidOperation):
            continue
        if hour.date() == day and temperature.is_finite():
            points.append((hour, temperature))
    if not points:
        return None
    maximum = max(value for _, value in points)
    hours = [stamp for stamp, value in points if value == maximum]
    when = ", ".join(f"{hour:%H} h" for hour in hours[:3])
    if len(hours) > 3:
        when += "…"
    return when, maximum, hours[0].replace(tzinfo=ZoneInfo(city.zone))


def forecast_peak(payload: dict, city: City, day) -> tuple[str, Decimal] | None:
    detail = forecast_peak_detail(payload, city, day)
    return detail[:2] if detail else None


def market_volume(market: dict) -> str:
    for key in ("volumeNum", "volume"):
        try:
            volume = Decimal(str(market.get(key)))
            if volume.is_finite() and volume >= 0:
                rounded = volume.to_integral_value(rounding=ROUND_HALF_UP)
                return f"{rounded:,f} $".replace(",", " ")
        except InvalidOperation:
            continue
    return "—"


def table_price(value, tick):
    label = cents(value, tick)
    if label == "—":
        return label
    number = label.removesuffix(" ¢")
    if "." in number:
        number = number.rstrip("0").rstrip(".")
    return number + "¢"


def table_percent(value):
    if value is None:
        return "—"
    if 0 < value < Decimal("0.01"):
        return "<1%"
    if Decimal("0.99") < value < 1:
        return ">99%"
    return f"{(value * 100).to_integral_value(rounding=ROUND_HALF_UP)}%"


def market_rows(data: dict) -> tuple[OddsRow, ...]:
    high = max((r["temperature"] for r in data["reports"]), default=None)
    rounded = rounded_celsius(high) if high is not None else None
    rows = []
    for market in (data.get("event") or {}).get("markets", []):
        match = re.fullmatch(r"(-?\d+)°C(?: or (below|higher))?", market.get("groupItemTitle") or "")
        if not match:
            continue
        try:
            if json.loads(market["outcomes"]) != ["Yes", "No"]:
                continue
        except (KeyError, TypeError, ValueError):
            continue
        degree, kind = int(match[1]), match[2]
        suffix = {"below": " ou moins", "higher": " ou plus", None: ""}[kind]
        quote = data.get("live_odds", {}).get(yes_token(market)) or {}
        tick = quote.get("tick", Decimal("0.01"))
        can_buy = not market.get("closed") and market.get("acceptingOrders") is not False
        row = OddsRow(f"{degree}°C{suffix}", market_volume(market), table_percent(quote.get("yes")),
                      table_price(quote.get("yes_ask") if can_buy else None, tick),
                      table_price(quote.get("no_ask") if can_buy else None, quote.get("no_tick", tick)),
                      rounded is not None and kind != "higher" and degree < rounded)
        rows.append((degree, row))
    return tuple(row for _, row in sorted(rows, key=lambda item: item[0]))


@lru_cache(maxsize=256)
def cached_forecast(city: City, day, bucket: int):
    _, lat, lon = STATIONS[city.station]
    payload = get_json(requests.Session(), "https://api.open-meteo.com/v1/forecast",
                       {"latitude": lat, "longitude": lon, "hourly": "temperature_2m",
                        "timezone": city.zone, "forecast_days": 1})
    return forecast_peak_detail(payload, city, day)


def collect_city(city: City, now: datetime) -> dict:
    session = requests.Session()
    day = market_date(city, now)
    data = {"city": city, "day": day, "now": now, "event": None, "reports": [],
            "forecast": None, "live_odds": {}, "errors": []}
    try:
        event = fetch_event(session, city, day)
        source = verified_source(event, city)
        data["event"] = event
        raw = metar_text(source, int(now.timestamp()) // 60)
        data["reports"] = parse_reports(raw, city, day, now)
    except Exception as exc:
        data["errors"].append(f"Marché ou relevés : {str(exc)[:100]}")
    if data["event"]:
        try:
            data["live_odds"] = dashboard_quotes(session, data["event"].get("markets", []))
        except (requests.RequestException, ValueError) as exc:
            data["errors"].append(f"Carnets indisponibles : {str(exc)[:100]}")
    try:
        data["forecast"] = cached_forecast(city, day, int(now.timestamp()) // 600)
    except Exception as exc:
        data["errors"].append(f"Prévision : {str(exc)[:100]}")
    return data


def make_embed(data: dict, rows=None, image_name: str | None = None) -> discord.Embed:
    city, day, now = data["city"], data["day"], data["now"]
    zone = ZoneInfo(city.zone)
    local = now.astimezone(zone)
    paris = now.astimezone(PARIS)
    station_name, _, _ = STATIONS[city.station]
    event, reports = data["event"], data["reports"]
    embed = discord.Embed(title=f"🌤️ {city.name} · {day:%d/%m/%Y}",
                          description=(f"🕒 **{local:%H:%M} sur place** · {paris:%H:%M} à Paris\n"
                                       f"📍 **Station des règles : {station_name} ({city.station})**"),
                          color=discord.Color.blue())
    if event:
        embed.url = f"https://polymarket.com/event/{event['slug']}"
    rounded = None
    if reports:
        latest = reports[-1]
        highest = max(reports, key=lambda report: report["temperature"])
        rounded = rounded_celsius(highest["temperature"])
        latest_time = datetime.fromisoformat(latest["time"]).astimezone(zone)
        high_time = datetime.fromisoformat(highest["time"]).astimezone(zone)
        observation = (f"Dernier relevé : **{latest['temperature']} °C** à {latest_time:%H:%M}\n"
                       f"Maximum observé aujourd'hui : **{highest['temperature']} °C** à {high_time:%H:%M} "
                       f"→ **{rounded} °C** après l'arrondi du marché")
    else:
        observation = "Aucun relevé ordinaire valable trouvé pour aujourd'hui."
    embed.add_field(name="🌡️ Relevés officiels", value=observation, inline=False)
    peak = data["forecast"]
    forecast = (f"Vers **{peak[0]}**, environ **{peak[1]} °C** au voisinage de l'aéroport."
                if peak else "Prévision indisponible.")
    embed.add_field(name="☀️ Pic prévu par le modèle", value=forecast, inline=False)
    if rows is None:
        rows = market_rows(data)
    if rows:
        if image_name:
            embed.set_image(url=f"attachment://{image_name}")
        else:
            lines = []
            for row in rows:
                line = row.text()
                if len("\n".join([*lines, line])) > 1000:
                    embed.add_field(name="Cotes Polymarket", value="\n".join(lines), inline=False)
                    lines = []
                lines.append(line)
            embed.add_field(name="Cotes Polymarket", value="\n".join(lines), inline=False)
        embed.add_field(name="Lecture des cotes", value=(
            "Le % est la cote de la température sur Polymarket. Le volume est le montant échangé sur cette case. "
            "Les prix OUI et NON sont en centimes par part. — indique une donnée indisponible. "
            "« Dépassée » indique que la station a déjà mesuré un maximum plus élevé."),
            inline=False)
    else:
        embed.add_field(name="📊 Cotes Polymarket", value="Marché ou cotes indisponibles.", inline=False)
    source = verified_source(event, city) if event else None
    links = ([f"[METAR officiel]({source})"] if source else [])
    links.append("[Prévision Open-Meteo](https://open-meteo.com/en/docs)")
    if event:
        links.append(f"[Marché Polymarket](https://polymarket.com/event/{event['slug']})")
    embed.add_field(name="Sources", value=" · ".join(links), inline=False)
    if data["errors"]:
        embed.add_field(name="⚠️ Donnée indisponible", value="\n".join(data["errors"])[:900], inline=False)
    stamps = [quote["timestamp"] for quote in data.get("live_odds", {}).values()]
    price_time = max(stamps).astimezone(PARIS) if stamps else None
    fresh = f" · Carnet : {price_time:%H:%M:%S}" if price_time else " · Carnet indisponible"
    embed.set_footer(text=f"Mis à jour {paris:%d/%m %H:%M} (Paris){fresh} · Les prix peuvent bouger")
    return embed
