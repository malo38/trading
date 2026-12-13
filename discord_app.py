"""Discord weather alerts and user-declared position tracking. No orders."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import tempfile
from uuid import uuid4
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo

import discord
import requests

from weather_dashboard import (CATEGORY_NAME, CHANNEL_SLUGS, REFRESH_SECONDS,
                               STATIONS, cached_forecast, collect_city, make_embed)
from weather_strategy import (CITIES, PARIS, observed_markets, fetch_event, get_text,
                              market_date, parse_reports, quote_buy, settled_no,
                              rounded_celsius, verified_source)
from weather_odds import cents, live_quote, percent, yes_token
from position_tracking import entered_position, position_embed, position_snapshot
from position_ui import AlertView, PositionView

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
LOG = logging.getLogger("weather-alerts")
SCAN_SECONDS = 120
FORECAST_MIN_ASK = Decimal("0.10")
FORECAST_MAX_AVERAGE = Decimal("0.45")
MAX_FORECAST_ALERTS_PER_CITY_DAY = 2
DATA_DIR = Path(os.getenv("DATA_DIR", "/data"))
DATA_FILE = DATA_DIR / "weather_alerts.json"
CHANNELS = {"signals": int(os.environ["DISCORD_SIGNALS_CHANNEL_ID"])}
POSITION_REFRESH_SECONDS = 120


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
    for item in observed_markets(event, rounded) if rounded is not None else []:
        market = item["market"]
        schedule = market.get("feeSchedule") or {}
        if market.get("feesEnabled") and schedule.get("exponent") != 1:
            continue  # Fee calculation would not be reliable for this market.
        fee_rate = Decimal(str(schedule.get("rate", "0.05"))) if market.get("feesEnabled") else Decimal(0)
        try:
            quote = quote_buy(session, item["token"], Decimal("5"), fee_rate)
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
                           "event": event, "market": item["market"], "side": item["side"],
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
                           "max_time": highest["time"] if highest else None,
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
               if forecast else f"🌡️ RELEVÉ · {candidate['city']} · {side} sur {candidate['market']['groupItemTitle']}"),
        url=f"https://polymarket.com/event/{candidate['event']['slug']}",
        description=("Le modèle prévoit ce résultat ou un maximum incompatible avec cette case. "
                     "Ce n'est pas confirmé : à examiner, pas une certitude."
                     if forecast else "Seuil atteint selon le relevé officiel actuel." if side == "OUI"
                     else "Case déjà dépassée par un relevé officiel. Cote à vérifier avant toute décision."),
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
    embed.add_field(name="Ton choix", value=(
        "**Oui, je l'ai prise** après ton achat réel : saisis le montant et le prix payés. "
        "**Non, je passe** pour ignorer l'alerte."), inline=False)
    seen = displayed["timestamp"].astimezone(PARIS)
    embed.set_footer(text=f"Carnet relevé à {seen:%H:%M:%S} (Paris) · Prix susceptibles de changer · Aucun achat automatique")
    return embed


def alert_metadata(candidate: dict) -> tuple[str, dict]:
    market = candidate["market"]
    side = candidate.get("side", "NON")
    tokens = json.loads(market["clobTokenIds"])
    alert_id = f"{candidate['kind'][0]}-{market['id']}"
    city = next(city for city in CITIES if city.name == candidate["city"])
    record = {"kind": candidate["kind"], "city": city.name, "city_slug": city.slug,
              "day": candidate["day"], "market_id": str(market["id"]),
              "market_title": market["groupItemTitle"], "side": side,
              "token": str(tokens[0] if side == "OUI" else tokens[1]), "event_slug": candidate["event"]["slug"]}
    if "quote" in candidate:
        record.update(quoted_price=str(candidate["quote"]["average_price"]),
                      quoted_at=candidate["displayed"]["timestamp"].isoformat(),
                      max_temp=candidate.get("max_temp"), max_time=candidate.get("max_time"))
        if candidate["kind"] == "forecast":
            record.update(forecast_temp=str(candidate["forecast_temp"]), forecast_hour=candidate["forecast_hour"])
    return alert_id, record


def record_results(alerts: list[dict], event: dict) -> bool:
    markets = {str(market["id"]): market for market in event.get("markets", [])}
    changed = False
    for alert in alerts:
        market = markets.get(alert["market_id"])
        no_won = settled_no(market) if market else None
        if no_won is not None and "won" not in alert:
            alert["won"] = no_won if alert["side"] == "NON" else not no_won
            changed = True
    return changed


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
        self.position_task = None
        self.results_task = None
        self.backfilled = False

    async def setup_hook(self):
        for alert_id, alert in self.state.get("alerts", {}).items():
            if alert.get("message_id"):
                self.add_view(AlertView(self, alert_id), message_id=alert["message_id"])
        for position_id, position in self.state.get("positions", {}).items():
            if position["status"] == "open" and position.get("message_id"):
                self.add_view(PositionView(self, position_id), message_id=position["message_id"])

    async def on_ready(self):
        LOG.info("Discord connecté : %s", self.user)
        for channel in CHANNELS.values():
            await self.fetch_channel(channel)
        try:
            await self.ensure_positions_channel()
        except discord.Forbidden:
            LOG.warning("Discord refuse la création de #positions-meteo ; les alertes restent actives. Crée ce salon manuellement ou accorde Gérer les salons au bot.")
        if not self.backfilled:
            self.backfilled = True
            try:
                await self.backfill_recent_alerts()
            except Exception:
                LOG.exception("Reprise des boutons d'alerte")
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self.scan_loop())
        if self.dashboard_task is None or self.dashboard_task.done():
            self.dashboard_task = asyncio.create_task(self.dashboard_loop())
        if self.position_task is None or self.position_task.done():
            self.position_task = asyncio.create_task(self.position_loop())

        if self.results_task is None or self.results_task.done():
            self.results_task = asyncio.create_task(self.results_loop())

    async def results_loop(self):
        while not self.is_closed():
            pending = {}
            now = datetime.now(timezone.utc)
            cities = {city.slug: city for city in CITIES}
            for alert in self.state.get("alerts", {}).values():
                city = cities[alert["city_slug"]]
                if (alert.get("message_id") and "won" not in alert
                        and alert["day"] < market_date(city, now).isoformat()):
                    pending.setdefault((city, alert["day"]), []).append(alert)
            for (city, day), alerts in pending.items():
                try:
                    event = await asyncio.to_thread(fetch_event, requests.Session(), city, date.fromisoformat(day))
                    if record_results(alerts, event):
                        save_state(self.state)
                except Exception:
                    LOG.exception("Résultats des alertes %s %s", city.name, day)
            await asyncio.sleep(900)

    async def ensure_positions_channel(self):
        signal_channel = await self.channel("signals")
        guild = signal_channel.guild
        channel_id = self.state.get("positions_channel_id")
        channel = guild.get_channel(channel_id) if channel_id else None
        if channel is None:
            category = signal_channel.category
            channel = discord.utils.get(category.text_channels if category else guild.text_channels,
                                        name="positions-meteo")
        if channel is None:
            channel = await guild.create_text_channel("positions-meteo", category=signal_channel.category,
                                                      reason="Suivi des positions météo déclarées")
        if self.state.get("positions_channel_id") != channel.id:
            self.state["positions_channel_id"] = channel.id
            save_state(self.state)
        return channel

    async def backfill_recent_alerts(self):
        """Add buttons to recent alerts, including the first Madrid forecast alert."""
        channel = await self.channel("signals")
        by_message = {record["message_id"]: key for key, record in self.state.get("alerts", {}).items()
                      if record.get("message_id")}
        async for message in channel.history(limit=30):
            if message.author.id != self.user.id or not message.embeds:
                continue
            title = message.embeds[0].title or ""
            parts = title.split(" · ", 2)
            if len(parts) != 3 or parts[0] not in ("🔭 PRÉVISION", "🌡️ RELEVÉ"):
                continue
            city = next((city for city in CITIES if city.name == parts[1]), None)
            if city is None or " sur " not in parts[2]:
                continue
            side, market_title = parts[2].split(" sur ", 1)
            try:
                alert_id = by_message.get(message.id)
                if alert_id is not None:
                    record = self.state["alerts"][alert_id]
                else:
                    day = market_date(city, message.created_at)
                    event = await asyncio.to_thread(fetch_event, requests.Session(), city, day)
                    market = next(m for m in event["markets"] if m.get("groupItemTitle") == market_title)
                    candidate = {"kind": "forecast" if "PRÉVISION" in parts[0] else "confirmed",
                                 "city": city.name, "day": day.isoformat(), "market": market,
                                 "side": side, "event": event}
                    alert_id, metadata = alert_metadata(candidate)
                    record = self.state.setdefault("alerts", {}).setdefault(alert_id, metadata)
                    if record.get("message_id") not in (None, message.id):
                        continue
                already_visible = any(getattr(button, "custom_id", None) == f"weather:stats:{alert_id}"
                                      for row in message.components for button in row.children)
                if record.get("message_id") and already_visible:
                    continue
                record["message_id"] = message.id
                record["sent_at"] = message.created_at.isoformat()
                save_state(self.state)
                await message.edit(view=AlertView(self, alert_id))
            except Exception:
                LOG.exception("Boutons sur une ancienne alerte")

    async def register_skipped(self, interaction: discord.Interaction, alert_id: str):
        if alert_id not in self.state.get("alerts", {}):
            await interaction.response.send_message("Alerte introuvable.", ephemeral=True)
            return
        async with self.lock:
            self.state.setdefault("choices", {})[f"{interaction.user.id}:{alert_id}"] = "skipped"
            save_state(self.state)
        await interaction.response.send_message("Noté : tu n'as pas pris cette position.", ephemeral=True)

    async def register_taken(self, interaction: discord.Interaction, alert_id: str,
                             amount_text: str, price_text: str):
        try:
            entry = entered_position(amount_text, price_text)
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        alert = self.state.get("alerts", {}).get(alert_id)
        if not alert:
            await interaction.response.send_message("Alerte introuvable.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        try:
            channel = await self.ensure_positions_channel()
        except discord.Forbidden:
            await interaction.followup.send(
                "Je ne peux pas créer #positions-meteo avec mes permissions actuelles. "
                "Crée ce salon dans la catégorie des alertes, puis réessaie ; aucune position n'a été enregistrée.",
                ephemeral=True)
            return
        async with self.lock:
            existing = next((position for position in self.state.get("positions", {}).values()
                             if position["alert_id"] == alert_id and position["owner_id"] == interaction.user.id
                             and position["status"] == "open"), None)
            if existing:
                await interaction.followup.send("Cette position est déjà suivie dans #positions-meteo.", ephemeral=True)
                return
            position_id = uuid4().hex[:12]
            position = {**alert, **entry, "id": position_id, "alert_id": alert_id,
                        "owner_id": interaction.user.id, "status": "open",
                        "opened_at": datetime.now(timezone.utc).isoformat(),
                        "pending_message_until": (datetime.now(timezone.utc) + timedelta(seconds=45)).isoformat(),
                        "sell_notice_sent": False, "resolution_notice_sent": False}
            position.pop("message_id", None)
            self.state.setdefault("positions", {})[position_id] = position
            self.state.setdefault("choices", {})[f"{interaction.user.id}:{alert_id}"] = "taken"
            save_state(self.state)
        try:
            snapshot = await asyncio.to_thread(position_snapshot, position)
        except Exception:
            LOG.exception("Premier suivi de position")
            snapshot = None
        message = await channel.send(embed=position_embed(position, snapshot),
                                     view=PositionView(self, position_id),
                                     allowed_mentions=discord.AllowedMentions.none())
        async with self.lock:
            position["message_id"] = message.id
            position.pop("pending_message_until", None)
            save_state(self.state)
        link = f"https://discord.com/channels/{channel.guild.id}/{channel.id}/{message.id}"
        await interaction.followup.send(f"Position ajoutée dans [#positions-meteo]({link}).", ephemeral=True)

    async def register_closed(self, interaction: discord.Interaction, position_id: str, proceeds_text: str):
        try:
            proceeds = Decimal(proceeds_text.strip().replace(",", "."))
            if not proceeds.is_finite() or not 0 <= proceeds <= 100000:
                raise ValueError
        except (ValueError, InvalidOperation, AttributeError):
            await interaction.response.send_message("Indique le montant réellement récupéré en USDC.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        async with self.lock:
            position = self.state.get("positions", {}).get(position_id)
            if not position or position["status"] != "open" or position["owner_id"] != interaction.user.id:
                await interaction.followup.send("Cette position n'est plus ouverte pour toi.", ephemeral=True)
                return
            position["status"] = "closed"
            position["actual_proceeds_usdc"] = str(proceeds)
            position["closed_at"] = datetime.now(timezone.utc).isoformat()
            save_state(self.state)
        channel = await self.ensure_positions_channel()
        if position.get("message_id"):
            await (await channel.fetch_message(position["message_id"])).edit(
                embed=position_embed(position), view=None,
                allowed_mentions=discord.AllowedMentions.none())
        await interaction.followup.send("Vente enregistrée. Le résultat réel est affiché dans #positions-meteo.",
                                        ephemeral=True)

    async def position_loop(self):
        while not self.is_closed():
            for position_id, position in list(self.state.get("positions", {}).items()):
                if position["status"] != "open":
                    continue
                if (not position.get("message_id") and position.get("pending_message_until")
                        and datetime.fromisoformat(position["pending_message_until"]) > datetime.now(timezone.utc)):
                    continue
                try:
                    snapshot = await asyncio.to_thread(position_snapshot, dict(position))
                    if position["status"] != "open":
                        continue
                    channel = await self.ensure_positions_channel()
                    if position.get("message_id"):
                        message = await channel.fetch_message(position["message_id"])
                        await message.edit(embed=position_embed(position, snapshot),
                                           view=PositionView(self, position_id),
                                           allowed_mentions=discord.AllowedMentions.none())
                    else:
                        message = await channel.send(embed=position_embed(position, snapshot),
                                                     view=PositionView(self, position_id),
                                                     allowed_mentions=discord.AllowedMentions.none())
                        position["message_id"] = message.id
                        position.pop("pending_message_until", None)
                        save_state(self.state)
                    analysis = snapshot["exit"]
                    if analysis and analysis["review_sale"] and not position.get("sell_notice_sent"):
                        await channel.send(
                            f"<@{position['owner_id']}> 🔔 **Revente à examiner** · "
                            f"{position['city']} {position['side']} {position['market_title']} : "
                            f"vente estimée **{analysis['proceeds']:.2f} USDC**, "
                            f"soit **{analysis['profit']:+.2f} USDC** après frais estimés. "
                            f"[Voir la position]({message.jump_url}). Le prix peut changer.",
                            allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False))
                        position["sell_notice_sent"] = True
                        save_state(self.state)
                    if snapshot["won"] is not None and not position.get("resolution_notice_sent"):
                        await channel.send(
                            f"<@{position['owner_id']}> 🏁 Marché **{'gagnant' if snapshot['won'] else 'perdant'}** "
                            f"pour [ta position météo]({message.jump_url}). Vérifie le règlement sur Polymarket.",
                            allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False))
                        position["resolution_notice_sent"] = True
                        save_state(self.state)
                except Exception:
                    LOG.exception("Suivi position %s", position_id)
            await asyncio.sleep(POSITION_REFRESH_SECONDS)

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
            try:
                candidates, errors = await asyncio.to_thread(scan_sync, now)
            except Exception as exc:
                LOG.exception("Cycle de scan")
                candidates, errors = [], [str(exc)]
            async with self.lock:
                try:
                    sent = set(self.state["sent"])
                    for candidate in candidates:
                        if candidate["kind"] == "forecast":
                            prefix = f"forecast:{candidate['city']}:{candidate['day']}:"
                            if sum(key.startswith(prefix) for key in sent) >= MAX_FORECAST_ALERTS_PER_CITY_DAY:
                                continue
                            key = f"{prefix}{candidate['market']['id']}"
                        elif candidate.get("side") == "OUI":
                            key = f"seuil:{candidate['city']}:{candidate['day']}"
                        else:
                            key = f"{candidate['city']}:{candidate['day']}"
                        if key in sent:
                            continue
                        alert_id, metadata = alert_metadata(candidate)
                        self.state.setdefault("alerts", {})[alert_id] = metadata
                        save_state(self.state)
                        message = await (await self.channel("signals")).send(
                            embed=alert_embed(candidate), view=AlertView(self, alert_id),
                            allowed_mentions=discord.AllowedMentions.none())
                        metadata["sent_at"] = message.created_at.isoformat()
                        metadata["message_id"] = message.id
                        self.state["sent"].append(key)
                        sent.add(key)
                        save_state(self.state)
                    # Keep keys until every station has moved past that date (London can lag Paris).
                    today = min(market_date(city, now) for city in CITIES).isoformat()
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
