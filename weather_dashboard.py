"""Read-only snapshots for the daily weather market of each station."""
from __future__ import annotations

import json
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from zoneinfo import ZoneInfo

import discord
import requests

from weather_strategy import (City, fetch_event, get_json, get_text,
                              market_date, parse_reports, rounded_celsius,
                              verified_source)
from weather_odds import cents, live_quote, market_label, percent, temperature, yes_token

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
REFRESH_SECONDS = 30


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


def bracket_order(title: str) -> int:
    match = re.match(r"(-?\d+)°C", title)
    return int(match.group(1)) if match else 1000


def market_lines(event: dict, rounded_max: int | None,
                 live_odds: dict[str, dict] | None = None, *, preview: bool = False) -> list[str]:
    rows = []
    for market in sorted(event.get("markets", []), key=lambda m: bracket_order(m.get("groupItemTitle", ""))):
        title = str(market.get("groupItemTitle") or "")
        if bracket_order(title) == 1000:
            continue
        try:
            outcomes = json.loads(market["outcomes"])
        except (KeyError, TypeError, ValueError):
            continue
        if outcomes != ["Yes", "No"]:
            continue
        token = yes_token(market)
        quote = live_odds.get(token) if live_odds and token else None
        higher = "or higher" in title
        bound = bracket_order(title)
        eliminated = rounded_max is not None and not higher and bound < rounded_max
        label = market_label(title)
        if preview:
            if quote and not eliminated:
                rows.append((quote["yes"], f"{label} · **{percent(quote['yes'])}**"))
            continue
        marker = "⛔" if eliminated else "•"
        odds = (f"{percent(quote['yes'])} · acheter OUI {cents(quote['yes_ask'], quote['tick'])} "
                f"· acheter NON {cents(quote['no_ask'], quote['tick'])}" if quote else "Cote indisponible")
        rows.append((0, f"{marker} **{label}** · {odds}"))
    if preview:
        rows = sorted(rows, key=lambda row: row[0], reverse=True)[:3]
    return [line for _, line in rows]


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
        raw = get_text(session, source)
        data["reports"] = parse_reports(raw, city, day, now)
        consecutive_failures = 0
        for market in event.get("markets", []):
            token = yes_token(market)
            if not token:
                continue
            try:
                quote = live_quote(session, market)
                if quote is not None:
                    data["live_odds"][token] = quote
                consecutive_failures = 0
            except (requests.RequestException, ValueError):
                consecutive_failures += 1
                if consecutive_failures >= 2:
                    break  # Avoid delaying all city dashboards during a CLOB outage.
    except Exception as exc:
        data["errors"].append(f"Marché ou relevés : {str(exc)[:100]}")
    try:
        data["forecast"] = cached_forecast(city, day, int(now.timestamp()) // 600)
    except Exception as exc:
        data["errors"].append(f"Prévision : {str(exc)[:100]}")
    return data


def make_embed(data: dict) -> discord.Embed:
    city = data["city"]
    zone = ZoneInfo(city.zone)
    local = data["now"].astimezone(zone)
    event, reports = data["event"], data["reports"]
    lines = []
    rounded = None
    if reports:
        latest = reports[-1]
        highest = max(report["temperature"] for report in reports)
        rounded = rounded_celsius(highest)
        seen = datetime.fromisoformat(latest["time"]).astimezone(zone)
        lines.append(f"À {seen:%H:%M}, la station a mesuré **{temperature(latest['temperature'])}**.")
        rounding = f" ({rounded} °C après l’arrondi du marché)" if highest != rounded else ""
        lines.append(f"Le maximum mesuré depuis minuit est de **{temperature(highest)}**{rounding}.")
    else:
        lines.append("La station n’a pas encore fourni de relevé utilisable pour cette journée.")
    peak = data["forecast"]
    if peak:
        lines.append(f"**Prévision météo** · Open-Meteo prévoit un maximum de **{temperature(peak[1])}** vers {peak[0]}.")
        if reports and peak[1] < highest:
            lines.append("La station a déjà dépassé cette prévision.")
    else:
        lines.append("La prévision du maximum est indisponible pour le moment.")
    embed = discord.Embed(title=f"🌤️ {city.name} · {data['day']:%d/%m} · {local:%H:%M} sur place",
                          description="\n".join(lines), color=discord.Color.blue())
    if event:
        embed.url = f"https://polymarket.com/event/{event['slug']}"
    odds = market_lines(event, rounded, data.get("live_odds"), preview=True) if event else []
    market_intro = "Voici les températures encore possibles les mieux cotées sur Polymarket."
    embed.add_field(name="Que pense le marché ?", value=(market_intro + "\n" + "\n".join(odds)
                    if odds else "Les cotes des températures encore possibles sont indisponibles."), inline=False)
    embed.set_footer(text=f"{STATIONS[city.station][0]} ({city.station}) · Prévision Open-Meteo")
    return embed


class CityOddsView(discord.ui.View):
    def __init__(self, snapshots, slug):
        super().__init__(timeout=None)
        self.snapshots = snapshots
        self.slug = slug
        button = discord.ui.Button(label="Toutes les cotes", custom_id=f"weather:odds:{slug}")
        button.callback = self.show_odds
        self.add_item(button)

    async def show_odds(self, interaction):
        data = self.snapshots.get(self.slug)
        if not data or not data["event"]:
            await interaction.response.send_message("Cotes indisponibles pour le moment.", ephemeral=True)
            return
        high = max((report["temperature"] for report in data["reports"]), default=None)
        rounded = rounded_celsius(high) if high is not None else None
        lines = market_lines(data["event"], rounded, data["live_odds"])
        local = data["now"].astimezone(ZoneInfo(data["city"].zone))
        embed = discord.Embed(title=f"{data['city'].name} · Cotes du {local:%d/%m à %H:%M}",
                              description="\n".join(lines) or "Cotes indisponibles.")
        embed.add_field(name="Comment lire une ligne ?",
                        value="Le % est la cote que donne le marché à cette température. "
                              "Les deux prix sont en centimes par part. OUI gagne si la température correspond "
                              "à la case. NON gagne dans les autres cas.", inline=False)
        embed.set_footer(text="Heure locale · ⛔ maximum déjà dépassé pour cette case · — prix indisponible")
        await interaction.response.send_message(embed=embed, ephemeral=True)
