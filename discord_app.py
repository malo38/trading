"""Discord weather alerts. Read-only: no orders, positions, or simulations."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import discord
import requests

from weather_dashboard import (CATEGORY_NAME, CHANNEL_SLUGS, REFRESH_SECONDS,
                               collect_city, make_embed)
from weather_strategy import (CITIES, PARIS, eliminated_markets, fetch_event, get_text,
                              in_window, market_date, parse_reports, quote_no,
                              rounded_celsius, verified_source)
from weather_odds import cents, live_quote, percent

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
LOG = logging.getLogger("weather-alerts")
SCAN_SECONDS = 120
DATA_DIR = Path(os.getenv("DATA_DIR", "/data"))
DATA_FILE = DATA_DIR / "weather_alerts.json"
CHANNELS = {"signals": int(os.environ["DISCORD_SIGNALS_CHANNEL_ID"])}


def load_state() -> dict:
    if DATA_FILE.exists():
        data = json.loads(DATA_FILE.read_text())
        if not isinstance(data.get("sent"), list):
            raise ValueError("Historique des alertes invalide")
        return data
    return {"sent": [], "last_scan": None, "last_error": None}


def save_state(data: dict) -> None:
    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=DATA_FILE.parent, delete=False) as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
        temp_name = handle.name
    os.replace(temp_name, DATA_FILE)


def inspect_city(city, now: datetime) -> list[dict]:
    session = requests.Session()
    day = market_date(city, now)
    event = fetch_event(session, city, day)
    reports = parse_reports(get_text(session, verified_source(event, city)), city, day, now)
    if not reports:
        raise ValueError("aucun METAR ordinaire valide")
    highest = max(reports, key=lambda report: report["temperature"])
    rounded = rounded_celsius(highest["temperature"])
    candidates = []
    for item in eliminated_markets(event, rounded):
        market = item["market"]
        schedule = market.get("feeSchedule") or {}
        if market.get("feesEnabled") and schedule.get("exponent") != 1:
            continue  # Fee calculation would not be reliable for this market.
        fee_rate = Decimal(str(schedule.get("rate", "0.05"))) if market.get("feesEnabled") else Decimal(0)
        quote = quote_no(session, item["no_token"], Decimal("5"), fee_rate)
        if not quote or quote["payout_usdc"] - quote["cost_usdc"] < Decimal("0.03"):
            continue
        try:
            displayed = live_quote(session, item["market"])
        except (requests.RequestException, ValueError):
            displayed = None
        if displayed is None:
            continue
        candidates.append({"city": city.name, "station": city.station, "day": day.isoformat(),
                           "event": event, "market": item["market"],
                           "max_temp": str(highest["temperature"]), "max_time": highest["time"],
                           "rounded": rounded, "quote": quote, "displayed": displayed})
    return candidates


def alert_embed(candidate: dict) -> discord.Embed:
    obs = datetime.fromisoformat(candidate["max_time"]).astimezone(PARIS)
    quote = candidate["quote"]
    gain = quote["payout_usdc"] - quote["cost_usdc"]
    embed = discord.Embed(
        title=f"🌡️ {candidate['city']} · NON sur {candidate['market']['groupItemTitle']}",
        url=f"https://polymarket.com/event/{candidate['event']['slug']}",
        description="Case déjà dépassée par un relevé officiel. Cote à vérifier avant toute décision.",
        color=discord.Color.green())
    embed.add_field(name="Pourquoi ?", value=(
        f"{candidate['station']} : **{candidate['max_temp']} °C** observés "
        f"à {obs:%H:%M} (Paris), soit **{candidate['rounded']} °C** après arrondi."), inline=False)
    displayed = candidate["displayed"]
    odds = (f"Case : **{percent(displayed['yes'])}**\n"
            f"Acheter OUI : **{cents(displayed['yes_ask'], displayed['tick'])}** · "
            f"Acheter NON : **{cents(displayed['no_ask'], displayed['tick'])}**")
    embed.add_field(name="Cotes Polymarket", value=odds, inline=False)
    embed.add_field(name="Prix d'achat du NON", value=(
        f"**{quote['average_price'] * 100:.1f} ¢** par part pour un achat de 5 USDC dans le carnet.\n"
        f"Pour 5 USDC : gain théorique **+{gain:.2f} USDC** après frais estimés, "
        "si le NON gagne et si le carnet reste identique."), inline=False)
    seen = displayed["timestamp"].astimezone(PARIS)
    embed.set_footer(text=f"Carnet relevé à {seen:%H:%M:%S} (Paris) · Prix susceptibles de changer · Aucun achat automatique")
    return embed


def scan_sync(now: datetime) -> tuple[list[dict], list[str]]:
    candidates, errors = [], []
    for city in CITIES:
        if not in_window(city, now):
            continue
        try:
            candidates.extend(inspect_city(city, now))
        except Exception as exc:
            LOG.exception("Scan %s", city.name)
            errors.append(f"{city.name} : {exc}")
    candidates.sort(key=lambda c: c["quote"]["payout_usdc"] - c["quote"]["cost_usdc"],
                    reverse=True)
    return candidates, errors


class WeatherBot(discord.Client):
    def __init__(self):
        super().__init__(intents=discord.Intents.default())
        self.state = load_state()
        self.lock = asyncio.Lock()
        self.task = None
        self.dashboard_task = None

    async def on_ready(self):
        LOG.info("Discord connecté : %s", self.user)
        for channel in CHANNELS.values():
            await self.fetch_channel(channel)
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self.scan_loop())
        if self.dashboard_task is None or self.dashboard_task.done():
            self.dashboard_task = asyncio.create_task(self.dashboard_loop())

    async def ensure_city_channels(self):
        signal_channel = await self.channel("signals")
        guild = signal_channel.guild
        category = discord.utils.get(guild.categories, name=CATEGORY_NAME)
        if category is None:
            category = await guild.create_category(CATEGORY_NAME, reason="Tableaux météo par ville")
        channels = self.state.setdefault("city_channels", {})
        self.state.setdefault("city_message_ids", {})
        for city in CITIES:
            name = f"meteo-{CHANNEL_SLUGS[city.slug]}"
            channel = discord.utils.get(category.text_channels, name=name)
            if channel is None:
                channel = await category.create_text_channel(name, reason="Tableau météo quotidien")
            channels[city.slug] = channel.id
        save_state(self.state)

    async def dashboard_loop(self):
        while not self.is_closed():
            try:
                await self.ensure_city_channels()
                now = datetime.now(timezone.utc)
                snapshots = await asyncio.gather(*(asyncio.to_thread(collect_city, city, now)
                                                   for city in CITIES), return_exceptions=True)
                for city, snapshot in zip(CITIES, snapshots):
                    try:
                        if isinstance(snapshot, Exception):
                            raise snapshot
                        embed = make_embed(snapshot)
                        channel_id = self.state["city_channels"][city.slug]
                        channel = self.get_channel(channel_id) or await self.fetch_channel(channel_id)
                        old_id = self.state["city_message_ids"].get(city.slug)
                        if old_id:
                            try:
                                await (await channel.fetch_message(old_id)).edit(
                                    embed=embed, allowed_mentions=discord.AllowedMentions.none())
                                continue
                            except discord.NotFound:
                                pass
                        message = await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
                        self.state["city_message_ids"][city.slug] = message.id
                        save_state(self.state)
                    except Exception:
                        LOG.exception("Tableau météo %s", city.name)
            except Exception:
                LOG.exception("Initialisation des salons météo")
            await asyncio.sleep(REFRESH_SECONDS)

    async def channel(self, name):
        return self.get_channel(CHANNELS[name]) or await self.fetch_channel(CHANNELS[name])

    async def scan_loop(self):
        while not self.is_closed():
            now = datetime.now(timezone.utc)
            async with self.lock:
                try:
                    candidates, errors = await asyncio.to_thread(scan_sync, now)
                    sent = set(self.state["sent"])
                    for candidate in candidates:
                        key = f"{candidate['city']}:{candidate['day']}"
                        if key in sent:
                            continue
                        await (await self.channel("signals")).send(
                            embed=alert_embed(candidate), allowed_mentions=discord.AllowedMentions.none())
                        self.state["sent"].append(key)
                        sent.add(key)
                        save_state(self.state)
                    self.state["sent"] = [key for key in self.state["sent"]
                                          if key.split(":")[-1] >= now.astimezone(PARIS).date().isoformat()]
                    self.state["last_scan"] = now.isoformat()
                    self.state["last_error"] = "; ".join(errors) if errors else None
                    save_state(self.state)
                except Exception as exc:
                    LOG.exception("Cycle bot")
                    self.state["last_error"] = str(exc)
                    save_state(self.state)
            await asyncio.sleep(SCAN_SECONDS)


if __name__ == "__main__":
    WeatherBot().run(os.environ["DISCORD_TOKEN"], log_handler=None)
