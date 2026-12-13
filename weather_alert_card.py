"""Public weather alert shown both at publication and on price updates."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import discord

from weather_dashboard import STATIONS
from weather_strategy import CITIES


@dataclass(frozen=True)
class AlertReading:
    highest: dict | None = None
    peak: tuple | None = None
    ask: Decimal | None = None
    closed: bool = False


def number(value: Decimal) -> str:
    return format(value.normalize(), "f").replace(".", ",")


def market_label(title: str) -> str:
    label = title.replace("°C", " °C").replace(" or higher", " ou plus").replace(" or below", " ou moins")
    return " ".join(label.split())


def euro(value: Decimal) -> str:
    if 0 < value < Decimal("0.005"):
        return "moins de 0,01 €"
    return f"{value:.2f} €".replace(".", ",")


def alert_embed(alert: dict, reading: AlertReading, checked: datetime) -> discord.Embed:
    city = next(c for c in CITIES if c.slug == alert["city_slug"])
    side = alert["side"]
    market = market_label(alert["market_title"])
    icon = "🔭" if alert["kind"] == "forecast" else "🌡️"
    title = f"{icon} {city.name} · {side} sur {market}"
    embed = discord.Embed(title=title, url=f"https://polymarket.com/event/{alert['event_slug']}",
                          color=discord.Color.orange() if alert["kind"] == "forecast" else discord.Color.green())
    observed = "indisponible"
    if reading.highest:
        hour = datetime.fromisoformat(reading.highest["time"]).astimezone(ZoneInfo(city.zone))
        observed = f"**{number(reading.highest['temperature'])} °C** à **{hour:%H h %M}**"
    forecast = "indisponible"
    if reading.peak:
        hours, temperature, _ = reading.peak
        forecast = f"**{number(temperature)} °C** vers **{hours}** (heure locale)"
    lines = [f"🌡️ **Max déjà atteint** · {observed} — METAR de {STATIONS[city.station][0]}",
             f"☀️ **Max prévu** · {forecast} — Open-Meteo", ""]
    price_label = f"**Prix actuel du {side} sur {market}**"
    if reading.closed:
        lines.append(f"{price_label} · achats fermés sur Polymarket.")
    elif reading.ask is None:
        lines.append(f"{price_label} · prix indisponible sur Polymarket.")
    else:
        price = number(reading.ask * 100)
        total = Decimal(1) / reading.ask
        lines.append(f"{price_label} · **{price} ¢** la part sur Polymarket.")
        lines.append(f"\n💶 À ce prix, si le **{side}** gagne, **1 €** te rapporte environ "
                     f"**{euro(total)} au total**, soit **{euro(total - 1)} de bénéfice brut**.")
        if side == "NON":
            other = "À toute autre température" if " ou " not in market else "Sinon"
            lines.append(f"Si le maximum officiel arrondi est de **{market}**, tu perds **1 €**. {other}, le NON gagne.")
        else:
            lines.append(f"Le OUI gagne si le maximum officiel arrondi est de **{market}**. Sinon, tu perds **1 €**.")
        local = checked.astimezone(ZoneInfo(city.zone))
        embed.set_footer(text=f"Prix relevé à {local:%H:%M:%S} · heure locale")
    embed.description = "\n".join(lines)
    return embed


def finish_alert(embed: discord.Embed) -> discord.Embed:
    """Keep the last weather and quote on the original card after local midnight."""
    notice = "🏁 Journée terminée. Consulte **Bilan** pour le résultat."
    content = (embed.description or "").replace("**Prix actuel du ", "**Dernier prix relevé du ")
    if not content.startswith(notice):
        embed.description = (notice + "\n\n" + content).rstrip()
    for i, field in enumerate(embed.fields):
        if field.name == "Prix actuel pour 5 USDC de parts":
            embed.set_field_at(i, name="Dernier prix relevé pour 5 USDC de parts", value=field.value, inline=field.inline)
    return embed
