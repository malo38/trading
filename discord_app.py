"""Discord weather alerts. Read-only: no orders, positions, or simulations."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import discord
import requests

from weather_dashboard import (CATEGORY_NAME, CHANNEL_SLUGS, REFRESH_SECONDS,
                               STATIONS, cached_forecast, collect_city, make_embed)
from weather_strategy import (CITIES, PARIS, eliminated_markets, fetch_event, get_text,
                              market_date, parse_reports, quote_buy, quote_no,
                              rounded_celsius, verified_source)
from weather_odds import cents, live_quote, percent, yes_token

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
LOG = logging.getLogger("weather-alerts")
SCAN_SECONDS = 120
FORECAST_MIN_ASK = Decimal("0.10")
FORECAST_MAX_AVERAGE = Decimal("0.45")
MAX_FORECAST_ALERTS_PER_CITY_DAY = 2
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


def forecast_side(title: str, target: int) -> str | None:
    match = re.fullmatch(r"(-?\d+)°C( or below| or higher)?", title)
    if not match:
        return None
    bound, kind = int(match.group(1)), match.group(2)
    if kind is None and bound == target:
        return "OUI"
    if (kind == " or below" and target >= bound + 2
            or kind == " or higher" and target <= bound - 2
            or kind is None and abs(target - bound) >= 2):
        return "NON"
    return None


def inspect_city(city, now: datetime) -> list[dict]:
    session = requests.Session()
    day = market_date(city, now)
    event = fetch_event(session, city, day)
    source = verified_source(event, city)
    try:
        reports = parse_reports(get_text(session, source), city, day, now)
    except requests.RequestException:
        reports = []
    highest = max(reports, key=lambda report: report["temperature"]) if reports else None
    rounded = rounded_celsius(highest["temperature"]) if highest else None
    candidates = []
    for item in eliminated_markets(event, rounded) if rounded is not None else []:
        market = item["market"]
        schedule = market.get("feeSchedule") or {}
        if market.get("feesEnabled") and schedule.get("exponent") != 1:
            continue  # Fee calculation would not be reliable for this market.
        fee_rate = Decimal(str(schedule.get("rate", "0.05"))) if market.get("feesEnabled") else Decimal(0)
        try:
            quote = quote_no(session, item["no_token"], Decimal("5"), fee_rate)
        except (requests.RequestException, ValueError):
            continue
        if not quote or quote["payout_usdc"] - quote["cost_usdc"] < Decimal("0.03"):
            continue
        try:
            displayed = live_quote(session, item["market"])
        except (requests.RequestException, ValueError):
            displayed = None
        if displayed is None:
            continue
        candidates.append({"kind": "confirmed", "city": city.name, "station": city.station, "day": day.isoformat(),
                           "event": event, "market": item["market"],
                           "max_temp": str(highest["temperature"]), "max_time": highest["time"],
                           "rounded": rounded, "quote": quote, "displayed": displayed})
    try:
        forecast = cached_forecast(city, day, int(now.timestamp()) // 600)
    except (requests.RequestException, ValueError):
        return candidates
    if not forecast or forecast[2] + timedelta(hours=1) <= now.astimezone(ZoneInfo(city.zone)):
        return candidates
    forecast_hour, forecast_temp, _ = forecast
    target = rounded_celsius(forecast_temp)
    # A model prediction close to a rounding boundary is too fragile for a signal.
    if abs(forecast_temp - Decimal(target)) > Decimal("0.35") or (rounded is not None and rounded > target):
        return candidates
    for market in event.get("markets", []):
        title = str(market.get("groupItemTitle") or "")
        side = forecast_side(title, target)
        if side is None:
            continue
        if side == "NON" and rounded is not None and (title.endswith("or below") or title.endswith("°C")):
            bound = int(title.split("°C")[0])
            if bound < rounded:
                continue  # This is a confirmed observation, not a forecast signal.
        if market.get("closed") or not market.get("acceptingOrders") or market.get("resolutionStatus") not in (None, "active"):
            continue
        yes = yes_token(market)
        if not yes:
            continue
        try:
            tokens = json.loads(market["clobTokenIds"])
            token = yes if side == "OUI" else str(tokens[1])
        except (KeyError, TypeError, ValueError, IndexError):
            continue
        schedule = market.get("feeSchedule") or {}
        if market.get("feesEnabled") and schedule.get("exponent") != 1:
            continue
        fee_rate = Decimal(str(schedule.get("rate", "0.05"))) if market.get("feesEnabled") else Decimal(0)
        try:
            displayed = live_quote(session, market)
            quote = quote_buy(session, token, Decimal("5"), fee_rate)
        except (requests.RequestException, ValueError):
            continue
        displayed_ask = displayed["yes_ask" if side == "OUI" else "no_ask"] if displayed else None
        if (not displayed or not quote or displayed_ask is None
                or not FORECAST_MIN_ASK <= displayed_ask <= FORECAST_MAX_AVERAGE
                or quote["average_price"] > FORECAST_MAX_AVERAGE):
            continue
        candidates.append({"kind": "forecast", "city": city.name, "station": city.station,
                           "day": day.isoformat(), "event": event, "market": market,
                           "side": side,
                           "max_temp": str(highest["temperature"]) if highest else None,
                           "forecast_temp": forecast_temp, "forecast_hour": forecast_hour,
                           "quote": quote, "displayed": displayed})
    return candidates


def alert_embed(candidate: dict) -> discord.Embed:
    quote = candidate["quote"]
    gain = quote["payout_usdc"] - quote["cost_usdc"]
    forecast = candidate["kind"] == "forecast"
    side = candidate.get("side", "NON")
    embed = discord.Embed(
        title=(f"🔭 PRÉVISION · {candidate['city']} · {side} sur {candidate['market']['groupItemTitle']}"
               if forecast else f"🌡️ RELEVÉ · {candidate['city']} · NON sur {candidate['market']['groupItemTitle']}"),
        url=f"https://polymarket.com/event/{candidate['event']['slug']}",
        description=("Le modèle prévoit ce résultat ou un maximum incompatible avec cette case. "
                     "Ce n'est pas confirmé : à examiner, pas une certitude."
                     if forecast else "Case déjà dépassée par un relevé officiel. Cote à vérifier avant toute décision."),
        color=discord.Color.orange() if forecast else discord.Color.green())
    if forecast:
        observed = (f"{candidate['max_temp']} °C" if candidate["max_temp"] is not None
                    else "indisponible")
        observation = (f"Open-Meteo près de {STATIONS[candidate['station']][0]} ({candidate['station']}) : "
                       f"pic vers **{candidate['forecast_hour']}**, environ **{candidate['forecast_temp']} °C**.\n"
                       f"Maximum officiel déjà observé : **{observed}**. "
                       "La prévision peut se tromper de plusieurs degrés.")
    else:
        obs = datetime.fromisoformat(candidate["max_time"]).astimezone(PARIS)
        observation = (f"{candidate['station']} : **{candidate['max_temp']} °C** observés "
                       f"à {obs:%H:%M} (Paris), soit **{candidate['rounded']} °C** après arrondi.")
    embed.add_field(name="Pourquoi ?", value=observation, inline=False)
    displayed = candidate["displayed"]
    odds = (f"Case : **{percent(displayed['yes'])}**\n"
            f"Acheter OUI : **{cents(displayed['yes_ask'], displayed['tick'])}** · "
            f"Acheter NON : **{cents(displayed['no_ask'], displayed['tick'])}**")
    embed.add_field(name="Cotes Polymarket", value=odds, inline=False)
    embed.add_field(name=f"Prix d'achat du {side}", value=(
        f"**{quote['average_price'] * 100:.1f} ¢** par part pour un achat de 5 USDC dans le carnet.\n"
        f"Pour 5 USDC : gain théorique **+{gain:.2f} USDC** après frais estimés, "
        f"si le {side} gagne et si le carnet reste identique."), inline=False)
    seen = displayed["timestamp"].astimezone(PARIS)
    embed.set_footer(text=f"Carnet relevé à {seen:%H:%M:%S} (Paris) · Prix susceptibles de changer · Aucun achat automatique")
    return embed


def scan_sync(now: datetime) -> tuple[list[dict], list[str]]:
    candidates, errors = [], []
    with ThreadPoolExecutor(max_workers=len(CITIES)) as pool:
        jobs = {pool.submit(inspect_city, city, now): city for city in CITIES}
        for job in as_completed(jobs):
            try:
                candidates.extend(job.result())
            except Exception as exc:
                LOG.exception("Scan %s", jobs[job].name)
                errors.append(f"{jobs[job].name} : {exc}")
    candidates.sort(key=lambda c: (c["kind"] == "forecast", -c["quote"]["payout_usdc"] + c["quote"]["cost_usdc"]))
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
                        if candidate["kind"] == "forecast":
                            prefix = f"forecast:{candidate['city']}:{candidate['day']}:"
                            if sum(key.startswith(prefix) for key in sent) >= MAX_FORECAST_ALERTS_PER_CITY_DAY:
                                continue
                            key = f"{prefix}{candidate['market']['id']}"
                        else:
                            key = f"{candidate['city']}:{candidate['day']}"
                        if key in sent:
                            continue
                        await (await self.channel("signals")).send(
                            embed=alert_embed(candidate), allowed_mentions=discord.AllowedMentions.none())
                        self.state["sent"].append(key)
                        sent.add(key)
                        save_state(self.state)
                    today = now.astimezone(PARIS).date().isoformat()
                    self.state["sent"] = [key for key in self.state["sent"]
                                          if (key.split(":")[2] if key.startswith("forecast:") else key.split(":")[-1]) >= today]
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
