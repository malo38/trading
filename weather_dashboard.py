"""Read-only snapshots for the daily weather market of each station."""
from __future__ import annotations

import json
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

import discord
import requests

from weather_strategy import (PARIS, City, fetch_event, get_json, get_text,
                              market_date, parse_reports, rounded_celsius,
                              verified_source)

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
REFRESH_SECONDS = 10 * 60


def forecast_peak(payload: dict, city: City, day) -> tuple[str, Decimal] | None:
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
    return when, maximum


def bracket_order(title: str) -> int:
    match = re.match(r"(-?\d+)°C", title)
    return int(match.group(1)) if match else 1000


def price_percent(value: Decimal) -> str:
    if 0 < value < Decimal("0.001"):
        return "< 0,1 %"
    if Decimal("0.999") < value < 1:
        return "> 99,9 %"
    return f"{value * 100:.1f} %".replace(".", ",")


def market_lines(event: dict, rounded_max: int | None) -> list[str]:
    lines = []
    for market in sorted(event.get("markets", []), key=lambda m: bracket_order(m.get("groupItemTitle", ""))):
        title = str(market.get("groupItemTitle") or "")
        if bracket_order(title) == 1000:
            continue
        try:
            outcomes = json.loads(market["outcomes"])
            prices = [Decimal(str(x)) for x in json.loads(market["outcomePrices"])]
        except (KeyError, TypeError, ValueError, InvalidOperation):
            continue
        if (outcomes != ["Yes", "No"] or len(prices) != 2
                or any(not p.is_finite() or p < 0 or p > 1 for p in prices)):
            continue
        below = "or below" in title
        higher = "or higher" in title
        bound = bracket_order(title)
        eliminated = rounded_max is not None and not higher and bound < rounded_max
        label = (f"≤ {bound} °C" if below else f"≥ {bound} °C" if higher else f"{bound} °C")
        marker = "⛔" if eliminated else "•"
        lines.append(f"{marker} **{label}**  |  Oui **{price_percent(prices[0])}**  ·  Non **{price_percent(prices[1])}**")
    return lines


def collect_city(city: City, now: datetime) -> dict:
    session = requests.Session()
    day = market_date(city, now)
    data = {"city": city, "day": day, "now": now, "event": None, "reports": [],
            "forecast": None, "errors": []}
    try:
        event = fetch_event(session, city, day)
        source = verified_source(event, city)
        data["event"] = event
        raw = get_text(session, source)
        data["reports"] = parse_reports(raw, city, day, now)
    except Exception as exc:
        data["errors"].append(f"Marché ou relevés : {str(exc)[:100]}")
    try:
        _, lat, lon = STATIONS[city.station]
        payload = get_json(session, "https://api.open-meteo.com/v1/forecast",
                           {"latitude": lat, "longitude": lon, "hourly": "temperature_2m",
                            "timezone": city.zone, "forecast_days": 1})
        data["forecast"] = forecast_peak(payload, city, day)
    except Exception as exc:
        data["errors"].append(f"Prévision : {str(exc)[:100]}")
    return data


def make_embed(data: dict) -> discord.Embed:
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
    lines = market_lines(event, rounded) if event else []
    if lines:
        for title, group in (("📊 Cases encore possibles", [line for line in lines if not line.startswith("⛔")]),
                             ("⛔ Cases déjà dépassées", [line for line in lines if line.startswith("⛔")])):
            if not group:
                continue
            parts, current = [], []
            for line in group:
                if len("\n".join(current + [line])) > 950:
                    parts.append("\n".join(current))
                    current = []
                current.append(line)
            if current:
                parts.append("\n".join(current))
            for index, part in enumerate(parts):
                embed.add_field(name=title if index == 0 else f"{title} (suite)",
                                value=part, inline=False)
        embed.add_field(name="Lecture des cotes", value="Oui / Non = prix indicatifs de Gamma. "
                        "⛔ signifie que le maximum officiel observé a déjà dépassé la case. "
                        "Le prix réellement achetable se vérifie dans le carnet.", inline=False)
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
    embed.set_footer(text=f"Mis à jour {paris:%d/%m %H:%M} (Paris) · Le pic prévu n'est pas le résultat officiel")
    return embed
