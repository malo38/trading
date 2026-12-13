"""Discord weather alerts and user-declared position tracking. No orders."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
from uuid import uuid4
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

import discord
import requests

from weather_dashboard import (CATEGORY_NAME, CHANNEL_SLUGS, REFRESH_SECONDS,
                               CityOddsView, collect_city, make_embed)
from weather_strategy import (CITIES, PARIS, fetch_event, get_text,
                              market_date, parse_reports, quote_buy, settled_no,
                              rounded_celsius, verified_source, buy_book)
from weather_odds import (live_quote, market_label, money, net_result, percent, price_label,
                         temperature, winning_condition, yes_token)
from weather_probability import (FORECAST_MARGIN, OBSERVED_MARGIN, buy_limit, chance, ensemble,
                                 market_fee, observation_window_ok, remaining_maxima)
from position_tracking import entered_position, position_embed, position_snapshot
from position_ui import AlertView, PositionView

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
LOG = logging.getLogger("weather-alerts")
SCAN_SECONDS = 120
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


def city_evidence(session, city, day, now, event):
    source = verified_source(event, city)
    reports = parse_reports(get_text(session, source), city, day, now)
    reports = [r for r in reports if datetime.fromisoformat(r["time"]) <= now]
    if not reports:
        return None, None
    highest = max(reports, key=lambda report: report["temperature"])
    maxima = None
    if observation_window_ok(reports, city, day, now):
        try:
            payload = ensemble(city, day, int(now.timestamp()) // 1800)
            maxima = remaining_maxima(payload, city, day, datetime.fromisoformat(reports[-1]["time"]),
                                      highest["temperature"])
        except (requests.RequestException, ValueError):
            LOG.warning("Ensemble indisponible pour %s", city.name)
    return highest, maxima


def valuation(estimate, rate, tick):
    probability, hits, total = estimate
    margin = FORECAST_MARGIN if total else OBSERVED_MARGIN
    return {"probability": probability, "hits": hits, "members": total, "margin": margin,
            "price_limit": buy_limit(probability, margin, rate, tick)}


def chances_text(probability, hits, members):
    if not members:
        outcome = "gagnant" if Decimal(probability) else "perdant"
        return f"Le relevé officiel rend ce pari **{outcome} si la mesure reste valide**."
    if hits == members:
        return (f"Les **{members} scénarios météo** donnent tous ce pari gagnant. "
                "Même quand tous sont d’accord, la météo peut les démentir.")
    if hits == 0:
        return f"**Aucun des {members} scénarios météo** ne donne ce pari gagnant. La prévision peut changer."
    return (f"Le modèle donne **environ {percent(Decimal(probability))} de chances** à ce pari "
            f"({hits} scénarios favorables sur {members}).")


def buy_prices(limit, quote):
    limit = Decimal(limit)
    lines = []
    if quote is not None:
        lines.append(f"Au relevé, une part coûtait en moyenne **{price_label(Decimal(quote))}** pour un achat de 5 USDC de parts.")
    if limit <= 0:
        lines.append("Avec les frais et la marge de prudence, aucun prix d’achat ne convient actuellement.")
    else:
        lines.append(f"Si tu gardes le pari jusqu’au résultat, le bot fixe la limite à **{price_label(limit)} par part**. "
                     "Au-dessus, il juge le pari trop cher.")
    return " ".join(lines)


def inspect_city(city, now: datetime) -> list[dict]:
    day = market_date(city, now)
    candidates = []
    with requests.Session() as session:
        event = fetch_event(session, city, day)
        highest, maxima = city_evidence(session, city, day, now, event)
        if highest is None:
            return []
        rounded = rounded_celsius(highest["temperature"])
        # Stable tie-break when two final temperatures have the same number of members.
        forecast_peak = min(maxima, key=lambda degree: (-maxima[degree], degree)) if maxima else None
        for market in event.get("markets", []):
            if (market.get("closed") or not market.get("acceptingOrders")
                    or market.get("resolutionStatus") not in (None, "active") or not yes_token(market)):
                continue
            title = market.get("groupItemTitle", "")
            fee_rate = market_fee(market)
            if fee_rate is None:
                continue
            tokens = json.loads(market["clobTokenIds"])
            displayed = None
            for index, side in enumerate(("OUI", "NON")):
                estimate = chance(title, side, rounded, maxima)
                if not estimate or estimate[0] == 0:
                    continue
                try:
                    token = str(tokens[index])
                    book = buy_book(session, token)
                    value = valuation(estimate, fee_rate, Decimal(str(book["tick_size"])))
                    quote = quote_buy(session, token, Decimal("5"), fee_rate, book=book)
                    if not quote or quote["levels"][-1][0] > value["price_limit"]:
                        continue
                    if displayed is None:
                        displayed = live_quote(session, market)
                    if not displayed:
                        continue
                    net_edge = estimate[0] - quote["average_price"] - quote["fee_usdc"] / quote["shares"]
                    candidates.append({"kind": "forecast" if value["members"] else "confirmed",
                                       "city": city.name, "station": city.station, "day": day.isoformat(),
                                       "event": event, "market": market, "side": side,
                                       "max_temp": str(highest["temperature"]), "max_time": highest["time"],
                                       "rounded": rounded, "quote": quote, "displayed": displayed,
                                       "value": value, "net_edge": net_edge,
                                       "signal_peak": forecast_peak if value["members"] else rounded})
                except (requests.RequestException, ValueError, InvalidOperation, KeyError):
                    continue
    return candidates


def current_estimate(alert):
    now = datetime.now(timezone.utc)
    city = next(c for c in CITIES if c.slug == alert["city_slug"])
    day = date.fromisoformat(alert["day"])
    if day != market_date(city, now):
        return "La journée de ce pari est terminée. Ouvre **Bilan** pour voir si le résultat est connu."
    with requests.Session() as session:
        event = fetch_event(session, city, day)
        market = next((m for m in event["markets"] if str(m["id"]) == alert["market_id"]), None)
        if not market or market.get("closed") or not market.get("acceptingOrders"):
            return "Ce marché n’accepte plus d’achats."
        highest, maxima = city_evidence(session, city, day, now, event)
        rate = market_fee(market)
        estimate = chance(alert["market_title"], alert["side"],
                          rounded_celsius(highest["temperature"]) if highest else None, maxima)
        if estimate is None or rate is None:
            return "Il manque les relevés météo ou les frais du marché. Le bot ne peut pas donner de prix maximum fiable pour le moment."
        book = buy_book(session, alert["token"])
        value = valuation(estimate, rate, Decimal(str(book.get("tick_size"))))
        quote = quote_buy(session, alert["token"], Decimal("5"), rate, book=book)
        if not quote:
            verdict = "Le bot ne peut pas vérifier un achat complet de 5 USDC aux prix disponibles."
        elif quote["levels"][-1][0] <= value["price_limit"]:
            verdict = "Au moment de la vérification, toutes ces parts étaient dans la limite."
        else:
            verdict = "Attention, acheter toutes ces parts dépasserait la limite sur au moins une part."
        return (f"**{city.name} · {alert['side']} sur {market_label(alert['market_title'])}**\n"
                + winning_condition(alert["market_title"], alert["side"]) + "\n\n"
                + chances_text(value["probability"], value["hits"], value["members"]) + "\n\n"
                + buy_prices(value["price_limit"], quote["average_price"] if quote else None) + "\n" + verdict
                + f"\n_Vérifié le {now.astimezone(PARIS):%d/%m à %H:%M} (Paris)._")


def alert_embed(alert: dict) -> discord.Embed:
    forecast = alert["kind"] == "forecast"
    kind = "🔭 PRÉVISION" if forecast else "🌡️ RELEVÉ"
    title = alert["market_title"]
    embed = discord.Embed(
        title=f"{kind} · {alert['city']} · {alert['side']} sur {market_label(title)}",
        url=f"https://polymarket.com/event/{alert['event_slug']}",
        description=winning_condition(title, alert["side"]),
        color=discord.Color.orange() if forecast else discord.Color.green())
    evidence = []
    if alert.get("max_temp") is not None:
        high = Decimal(alert["max_temp"])
        rounded = rounded_celsius(high)
        rounding = f" ({rounded} °C après arrondi)" if high != rounded else ""
        evidence.append(f"La station a déjà mesuré **{temperature(high)}**{rounding}.")
    if forecast and alert.get("signal_peak") is not None:
        evidence.append(f"Le maximum le plus fréquent dans les prévisions est **{temperature(alert['signal_peak'])}**.")
    if "probability" in alert:
        evidence.append(chances_text(alert["probability"], alert["hits"], alert["members"]))
    if not evidence and alert.get("forecast_temp") is not None:
        evidence.append(f"À l’envoi, le maximum prévu était de **{temperature(alert['forecast_temp'])}**.")
    if evidence:
        embed.add_field(name="Pourquoi cette alerte ?", value=" ".join(evidence), inline=False)
    if alert.get("price_limit") is not None:
        embed.add_field(name="Quel prix regarder sur Polymarket ?",
                        value=buy_prices(alert["price_limit"], alert.get("quoted_price")), inline=False)
    elif alert.get("quoted_price") is not None:
        embed.add_field(name="Prix à l’envoi", value=f"{price_label(Decimal(alert['quoted_price']))} par part.",
                        inline=False)
    if alert.get("probability") is None or alert.get("price_limit") is None:
        embed.add_field(name="Ancienne alerte", value="Les chances et le prix maximum de l’époque ne sont pas "
                        "tous connus. « Comprendre ce pari » permet de relire le message d’origine.", inline=False)
    day = date.fromisoformat(alert["day"])
    footer = f"Pari du {day:%d/%m} (date locale)"
    if alert.get("quoted_at"):
        seen = datetime.fromisoformat(alert["quoted_at"]).astimezone(PARIS)
        footer += f" · Prix relevé le {seen:%d/%m à %H:%M} (Paris)"
    embed.set_footer(text=footer)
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
        value = candidate["value"]
        record.update(signal_peak=candidate["signal_peak"], probability=str(value["probability"]), price_limit=str(value["price_limit"]),
                      hits=value["hits"], members=value["members"], margin=str(value["margin"]))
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
    candidates.sort(key=lambda c: (c["kind"] == "forecast", -c["net_edge"], c["side"] != "OUI"))
    return candidates, errors


def signal_already_published(candidate, published):
    """Candidates are ranked by net edge. Each weather signal only gets one message."""
    for alert in published:
        if (not alert.get("message_id") or alert["kind"] != candidate["kind"]
                or alert["city"] != candidate["city"] or alert["day"] != candidate["day"]):
            continue
        peak = alert.get("signal_peak")
        if peak is None:
            # Older forecasts may have only a point prediction, or no recorded peak.
            field = "forecast_temp" if alert["kind"] == "forecast" else "max_temp"
            if alert.get(field) is None:
                return True
            peak = rounded_celsius(Decimal(alert[field]))
        if peak == candidate["signal_peak"]:
            return True
    return False


class WeatherBot(discord.Client):
    def __init__(self):
        super().__init__(intents=discord.Intents.default())
        self.state = load_state()
        self.lock = asyncio.Lock()
        self.task = None
        self.dashboard_task = None
        self.city_snapshots = {}
        self.position_task = None
        self.results_task = None
        self.backfilled = False

    async def setup_hook(self):
        for slug, message_id in self.state.get("city_message_ids", {}).items():
            self.add_view(CityOddsView(self.city_snapshots, slug), message_id=message_id)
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
        """Refresh recent alert cards in place while preserving their original quotes."""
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
                    market = next(m for m in event["markets"] if market_label(m.get("groupItemTitle", "")) == market_label(market_title))
                    candidate = {"kind": "forecast" if "PRÉVISION" in parts[0] else "confirmed",
                                 "city": city.name, "day": day.isoformat(), "market": market,
                                 "side": side, "event": event}
                    alert_id, metadata = alert_metadata(candidate)
                    record = self.state.setdefault("alerts", {}).setdefault(alert_id, metadata)
                    if record.get("message_id") not in (None, message.id):
                        continue
                already_visible = any(getattr(button, "custom_id", None) == f"weather:help:{alert_id}"
                                      for row in message.components for button in row.children)
                if record.get("message_id") and already_visible:
                    continue
                if record.get("probability") is None or record.get("price_limit") is None:
                    record.setdefault("original_embed", message.embeds[0].to_dict())
                record["message_id"] = message.id
                record["sent_at"] = message.created_at.isoformat()
                save_state(self.state)
                await message.edit(view=AlertView(self, alert_id), embed=alert_embed(record))
            except Exception:
                LOG.exception("Boutons sur une ancienne alerte")

    async def show_estimate(self, interaction, alert_id):
        await interaction.response.defer(ephemeral=True)
        alert = self.state.get("alerts", {}).get(alert_id)
        if not alert:
            answer = "Alerte introuvable."
        else:
            try:
                answer = await asyncio.to_thread(current_estimate, alert)
            except (requests.RequestException, InvalidOperation, ValueError):
                LOG.exception("Estimation indisponible pour %s", alert_id)
                answer = "Estimation indisponible. Réessaie dans un instant."
        await interaction.followup.send(answer, ephemeral=True)

    async def register_skipped(self, interaction: discord.Interaction, alert_id: str):
        if alert_id not in self.state.get("alerts", {}):
            await interaction.response.send_message("Alerte introuvable.", ephemeral=True)
            return
        async with self.lock:
            self.state.setdefault("choices", {})[f"{interaction.user.id}:{alert_id}"] = "skipped"
            save_state(self.state)
        await interaction.response.send_message("Tu as passé cette alerte.", ephemeral=True)

    async def register_taken(self, interaction: discord.Interaction, alert_id: str,
                             amount_text: str, price_text: str, shares_text: str = ""):
        try:
            entry = entered_position(amount_text, price_text, shares_text)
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
                "Position non enregistrée. Crée #positions-meteo dans la catégorie des alertes, puis réessaie.",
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
        await interaction.followup.send(f"Ton achat est enregistré. [Voir ta fiche et ta valeur de revente]({link}).", ephemeral=True)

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
        await interaction.followup.send("Vente enregistrée dans #positions-meteo.",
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
                    try:
                        snapshot = await asyncio.to_thread(position_snapshot, dict(position))
                    except (requests.RequestException, ValueError, InvalidOperation):
                        LOG.warning("Données de revente indisponibles pour %s", position_id)
                        snapshot = None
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
                    if snapshot is None:
                        continue
                    analysis = snapshot["exit"]
                    if analysis and analysis["review_sale"] and not position.get("sell_notice_sent"):
                        await channel.send(
                            f"<@{position['owner_id']}> 🔔 Revente à examiner · "
                            f"[{position['city']} · {position['side']} {market_label(position['market_title'])}]({message.jump_url})\n"
                            f"Si tu vends toutes tes parts au prix disponible, tu récupérerais environ **{money(analysis['proceeds'])}** après frais, "
                            f"soit **{net_result(analysis['profit'])}** sur ta mise.",
                            allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False))
                        position["sell_notice_sent"] = True
                        save_state(self.state)
                    if snapshot["won"] is not None and not position.get("resolution_notice_sent"):
                        await channel.send(
                            f"<@{position['owner_id']}> 🏁 Ton pari est **{'gagnant' if snapshot['won'] else 'perdant'}** "
                            f"· [{position['city']} · {position['side']} {market_label(position['market_title'])}]({message.jump_url})",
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
                        self.city_snapshots[city.slug] = snapshot
                        view = CityOddsView(self.city_snapshots, city.slug)
                        channel_id = self.state["city_channels"][city.slug]
                        channel = self.get_channel(channel_id) or await self.fetch_channel(channel_id)
                        old_id = self.state["city_message_ids"].get(city.slug)
                        if old_id:
                            try:
                                await (await channel.fetch_message(old_id)).edit(
                                    embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none())
                                continue
                            except discord.NotFound:
                                pass
                        message = await channel.send(embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none())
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
                        if key in sent or signal_already_published(candidate, self.state.get("alerts", {}).values()):
                            continue
                        alert_id, metadata = alert_metadata(candidate)
                        self.state.setdefault("alerts", {})[alert_id] = metadata
                        save_state(self.state)
                        message = await (await self.channel("signals")).send(
                            embed=alert_embed(metadata), view=AlertView(self, alert_id),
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
