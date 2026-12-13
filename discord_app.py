"""Discord weather alerts and user-declared position tracking. No orders."""
from __future__ import annotations

import asyncio
from collections import defaultdict
import json
import logging
import os
import re
import tempfile
from time import monotonic
from uuid import uuid4
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from io import BytesIO
from pathlib import Path
from zoneinfo import ZoneInfo

import discord
import requests

from weather_dashboard import (CATEGORY_NAME, CHANNEL_SLUGS, REFRESH_SECONDS,
                               STATIONS, cached_forecast, collect_city, make_embed, market_rows, market_volume,
                               table_percent, table_price)
from odds_table import render_odds_table
from weather_alert_card import AlertReading, alert_embed, finish_alert, market_label, number
from weather_strategy import (CITIES, PARIS, fetch_event, metar_text,
                              market_date, parse_reports, quote_buy, settled_no,
                              rounded_celsius, verified_source, buy_book)
from weather_odds import market_books, market_quote, yes_token
from weather_probability import (FORECAST_MARGIN, OBSERVED_MARGIN, buy_limit, chance, ensemble,
                                 market_fee, observation_window_ok, remaining_maxima)
from position_tracking import (entered_position, forecast_change, position_embed, position_snapshot,
                               record_sale, sale_number, weather_notice)
from position_ui import AlertView, PositionView

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
LOG = logging.getLogger("weather-alerts")
SCAN_SECONDS = 30
MAX_FORECAST_ALERTS_PER_CITY_DAY = 2
DATA_DIR = Path(os.getenv("DATA_DIR", "/data"))
DATA_FILE = DATA_DIR / "weather_alerts.json"
CHANNELS = {"signals": int(os.environ["DISCORD_SIGNALS_CHANNEL_ID"])}
POSITION_REFRESH_SECONDS = 30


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
    reports = parse_reports(metar_text(source, int(now.timestamp()) // 60), city, day, now)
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


def estimate_text(value, side):
    if value["members"]:
        basis = (f"**≈ {value['probability'] * 100:.0f} %** · "
                 f"{value['hits']}/{value['members']} scénarios météo favorables (estimation brute du modèle)")
    else:
        basis = ("**100 % si le relevé reste valable**" if value["probability"]
                 else "**0 % si le relevé reste valable**")
    if value["price_limit"] <= 0:
        limit = "Aucun prix d’achat positif avec la marge retenue."
    else:
        limit = f"**Prix limite du {side} : {value['price_limit'] * 100:.2f} ¢** par part."
    return (f"Chances du {side} : {basis}.\n{limit} "
            f"Frais d’achat et marge de {value['margin'] * 100:.0f} ¢ pris en compte, pour une détention jusqu’au règlement.")


def purchase_status(value, quote, tick):
    limit = table_price(value["price_limit"], tick)
    if value["price_limit"] <= 0:
        return "🔴 Aucun prix d’achat dans la limite actuelle."
    if not quote:
        return f"⚪ Achat complet indisponible · limite **{limit}**."
    highest = quote["levels"][-1][0]
    average = f"{quote['average_price'] * 100:.2f}".rstrip("0").rstrip(".").replace(".", ",")
    label = "🟢 Dans la limite" if highest <= value["price_limit"] else "🔴 Trop cher"
    price = f"**{average} ¢** en moyenne"
    if len(quote["levels"]) > 1:
        price += f" (jusqu’à {table_price(highest, tick)})"
    return f"{label} · {price} · limite **{limit}**."


def inspect_city(city, now: datetime):
    day = market_date(city, now)
    candidates, readings = [], {}
    with requests.Session() as session:
        event = fetch_event(session, city, day)
        try:
            highest, maxima = city_evidence(session, city, day, now, event)
        except (requests.RequestException, ValueError):
            LOG.warning("Relevés indisponibles pour %s", city.name)
            highest, maxima = None, None
        try:
            peak = cached_forecast(city, day, int(now.timestamp()) // 600)
        except (requests.RequestException, ValueError):
            LOG.warning("Pic prévu indisponible pour %s", city.name)
            peak = None
        rounded = rounded_celsius(highest["temperature"]) if highest else None
        forecast_peak = min(maxima, key=lambda degree: (-maxima[degree], degree)) if maxima else None
        markets = event.get("markets", [])
        try:
            books = market_books(session, markets)
        except (requests.RequestException, ValueError):
            LOG.warning("Carnets indisponibles pour %s", city.name)
            books = {}
        for market in markets:
            if not yes_token(market):
                continue
            title = market.get("groupItemTitle", "")
            fee_rate = market_fee(market)
            tokens = json.loads(market["clobTokenIds"])
            displayed = market_quote(books, market)
            for raw_token, side in zip(tokens, ("OUI", "NON")):
                token = str(raw_token)
                closed = (market.get("closed") or not market.get("acceptingOrders")
                          or market.get("resolutionStatus") not in (None, "active"))
                ask_key = "yes_ask" if side == "OUI" else "no_ask"
                ask = displayed.get(ask_key) if displayed and not closed else None
                readings[token] = AlertReading(highest, peak, ask, closed)
                if closed:
                    continue
                estimate = chance(title, side, rounded, maxima)
                book = books.get(token)
                if estimate is None or fee_rate is None or book is None:
                    continue
                try:
                    tick = Decimal(str(book["tick_size"]))
                    value = valuation(estimate, fee_rate, tick)
                    quote = quote_buy(session, token, Decimal("5"), fee_rate, book=book) if value["price_limit"] > 0 else None
                    if (not quote or quote["levels"][-1][0] > value["price_limit"]
                            or not displayed or displayed["yes"] is None):
                        continue
                    net_edge = estimate[0] - quote["average_price"] - quote["fee_usdc"] / quote["shares"]
                    candidates.append({"kind": "forecast" if value["members"] else "confirmed",
                                       "city": city.name, "station": city.station, "day": day.isoformat(),
                                       "event": event, "market": market, "side": side,
                                       "max_temp": str(highest["temperature"]), "max_time": highest["time"],
                                       "rounded": rounded, "quote": quote, "displayed": displayed,
                                       "value": value, "net_edge": net_edge,
                                       "signal_peak": forecast_peak if value["members"] else rounded})
                except (ValueError, InvalidOperation, KeyError, TypeError):
                    continue
    return candidates, readings


def current_estimate(alert):
    now = datetime.now(timezone.utc)
    city = next(c for c in CITIES if c.slug == alert["city_slug"])
    day = date.fromisoformat(alert["day"])
    if day != market_date(city, now):
        return "La journée de ce marché est terminée. Son résultat figure dans Bilan."
    with requests.Session() as session:
        event = fetch_event(session, city, day)
        market = next((m for m in event["markets"] if str(m["id"]) == alert["market_id"]), None)
        if (not market or market.get("closed") or not market.get("acceptingOrders")
                or market.get("resolutionStatus") not in (None, "active")):
            return "Ce marché n’accepte plus d’achats."
        highest, maxima = city_evidence(session, city, day, now, event)
        rate = market_fee(market)
        estimate = chance(alert["market_title"], alert["side"],
                          rounded_celsius(highest["temperature"]) if highest else None, maxima)
        if estimate is None or rate is None:
            return "Données météo ou frais insuffisants pour calculer un prix limite maintenant."
        book = buy_book(session, alert["token"])
        value = valuation(estimate, rate, Decimal(str(book.get("tick_size"))))
        quote = quote_buy(session, alert["token"], Decimal("5"), rate, book=book)
        indication = "Pour 5 USDC de parts · " + purchase_status(value, quote, Decimal(str(book["tick_size"])))
        return (f"**{city.name} · {alert['side']} sur {alert['market_title']}**\n"
                + estimate_text(value, alert["side"]) + "\n" + indication)


def archived_alert_embed(candidate: dict) -> discord.Embed:
    quote = candidate["quote"]
    forecast = candidate["kind"] == "forecast"
    side = candidate.get("side", "NON")
    embed = discord.Embed(
        title=(f"🔭 PRÉVISION · {candidate['city']} · {side} sur {candidate['market']['groupItemTitle']}"
               if forecast else f"🌡️ RELEVÉ · {candidate['city']} · {side} sur {candidate['market']['groupItemTitle']}"),
        url=f"https://polymarket.com/event/{candidate['event']['slug']}",
        description=("Les scénarios météo et le relevé officiel favorisent ce prix. "
                     "Ce n'est pas confirmé : à examiner, pas une certitude."
                     if forecast else "Seuil atteint selon le relevé officiel actuel." if side == "OUI"
                     else "Case déjà dépassée par un relevé officiel. Cote à vérifier avant toute décision."),
        color=discord.Color.orange() if forecast else discord.Color.green())
    value = candidate["value"]
    embed.add_field(name=f"Estimation du {side}", value=estimate_text(value, side) if value else
                    "Estimation à l’envoi non archivée.", inline=False)
    observed = "Relevé à l’envoi non archivé."
    if candidate["max_temp"] is not None:
        observed = f"{STATIONS[candidate['station']][0]} : **{candidate['max_temp']} °C**"
        if candidate["max_time"]:
            zone = next(c.zone for c in CITIES if c.station == candidate["station"])
            obs = datetime.fromisoformat(candidate["max_time"]).astimezone(ZoneInfo(zone))
            observed += f" à {obs:%H:%M} (heure locale)."
    embed.add_field(name="Maximum déjà observé", value=observed, inline=False)
    displayed = candidate["displayed"]
    odds = "Cotes OUI et NON à l’envoi non archivées."
    if "yes" in displayed:
        odds = (f"**{candidate['market']['groupItemTitle']}** · **{table_percent(displayed['yes'])}** "
                f"· Vol. {market_volume(candidate['market'])}\n"
                f"🟢 Acheter OUI **{table_price(displayed['yes_ask'], displayed['tick'])}**   "
                f"🔴 Acheter NON **{table_price(displayed['no_ask'], displayed.get('no_tick', displayed['tick']))}**")
    embed.add_field(name="Cotes Polymarket", value=odds, inline=False)
    price_text = "Prix d’achat à l’envoi non archivé."
    if quote:
        price_text = f"**{quote['average_price'] * 100:.1f} ¢** par part pour 5 USDC de parts, hors frais d’achat."
        if "payout_usdc" in quote:
            gain = quote["payout_usdc"] - quote["cost_usdc"]
            price_text += (f"\nPour 5 USDC : gain théorique **+{gain:.2f} USDC** après frais estimés, "
                           f"si le {side} gagne et si le carnet reste identique.")
        else:
            price_text += "\nGain théorique après frais à l’envoi non archivé."
    embed.add_field(name=f"Prix d'achat du {side}", value=price_text, inline=False)
    embed.add_field(name="Ton choix", value=(
        "**Oui, je l'ai prise** après ton achat réel : saisis le montant et le prix payés. "
        "**Non, je passe** pour ignorer l'alerte."), inline=False)
    if displayed.get("timestamp"):
        seen = displayed["timestamp"].astimezone(PARIS)
        embed.set_footer(text=f"Carnet relevé à {seen:%H:%M:%S} (Paris) · Prix susceptibles de changer · Aucun achat automatique")
    else:
        embed.set_footer(text="Prix susceptibles de changer · Aucun achat automatique")
    return embed


def restored_alert_embed(record, city):
    """Use the original card or only the values captured when the alert was sent."""
    if record.get("original_embed"):
        return discord.Embed.from_dict(record["original_embed"])
    value = None
    if all(record.get(key) is not None for key in ("probability", "margin", "price_limit", "hits", "members")):
        value = {key: Decimal(record[key]) for key in ("probability", "margin", "price_limit")}
        value.update(hits=record["hits"], members=record["members"])
    price = record.get("quoted_price")
    stamp = record.get("quoted_at")
    return archived_alert_embed({
        "city": city.name, "station": city.station, "kind": record["kind"], "side": record["side"],
        "market": {"groupItemTitle": record["market_title"]}, "event": {"slug": record["event_slug"]},
        "value": value, "max_temp": record.get("max_temp"), "max_time": record.get("max_time"),
        "quote": {"average_price": Decimal(price)} if price is not None else None,
        "displayed": {"timestamp": datetime.fromisoformat(stamp) if stamp else None},
    })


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


def scan_sync(now: datetime):
    candidates, readings, errors = [], {}, []
    with ThreadPoolExecutor(max_workers=len(CITIES)) as pool:
        jobs = {pool.submit(inspect_city, city, now): city for city in CITIES}
        for job in as_completed(jobs):
            try:
                signals, prices = job.result()
                candidates.extend(signals)
                readings.update(prices)
            except Exception as exc:
                LOG.exception("Scan %s", jobs[job].name)
                errors.append(f"{jobs[job].name} : {exc}")
    candidates.sort(key=lambda c: (c["kind"] == "forecast", -c["net_edge"], c["side"] != "OUI"))
    return candidates, readings, errors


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


async def publish_dashboard(channel, old_id, snapshot):
    rows = market_rows(snapshot)
    image = None
    if rows and channel.permissions_for(channel.guild.me).attach_files:
        image = await asyncio.to_thread(render_odds_table, rows)
    embed = make_embed(snapshot, rows, image[0] if image else None)
    mentions = discord.AllowedMentions.none()

    def new_file():
        description = "\n".join(row.text() for row in rows)
        return discord.File(BytesIO(image[1]), filename=image[0], description=description[:1024])

    if old_id:
        try:
            message = await channel.fetch_message(old_id)
            attachment = next((a for a in message.attachments if image and a.filename == image[0]), None)
            files = [attachment or new_file()] if image else []
            return await message.edit(embed=embed, attachments=files, view=None, allowed_mentions=mentions)
        except discord.NotFound:
            pass
    if image:
        return await channel.send(embed=embed, file=new_file(), allowed_mentions=mentions)
    return await channel.send(embed=embed, allowed_mentions=mentions)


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
        self.live_cards = {}
        self.position_locks = defaultdict(asyncio.Lock)
        self.watch_lock = asyncio.Lock()

    async def setup_hook(self):
        for alert_id, alert in self.state.get("alerts", {}).items():
            if alert.get("message_id") and "dismissal" not in alert:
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
                restoring = not self.state.get("detailed_messages_restored")
                alerts_ok = await self.backfill_recent_alerts(limit=None if restoring else 30)
                if restoring:
                    await self.restore_closed_cards()
                    if alerts_ok:
                        self.state["detailed_messages_restored"] = True
                        save_state(self.state)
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

    async def restore_closed_cards(self):
        positions = [p for p in self.state.get("positions", {}).values()
                     if p["status"] == "closed" and p.get("message_id")]
        if not positions:
            return
        channel = await self.ensure_positions_channel()
        for position in positions:
            try:
                message = await channel.fetch_message(position["message_id"])
            except discord.NotFound:
                continue
            if (message.author.id == self.user.id and message.embeds and
                    (message.embeds[0].title or "").startswith("✅ Vendue / encaissée ·")):
                await message.edit(embed=position_embed(position), view=None,
                                   allowed_mentions=discord.AllowedMentions.none())

    async def backfill_recent_alerts(self, limit=30):
        """Restore edited alerts in place and attach controls to older alerts."""
        success = True
        channel = await self.channel("signals")
        by_message = {record["message_id"]: key for key, record in self.state.get("alerts", {}).items()
                      if record.get("message_id")}
        async for message in channel.history(limit=limit):
            if message.author.id != self.user.id or not message.embeds:
                continue
            title = message.embeds[0].title or ""
            parts = re.fullmatch(r"(🔭|🌡️)(?: PRÉVISION ·| RELEVÉ ·)? (.+?) · (OUI|NON) sur (.+)", title)
            if not parts:
                continue
            icon, city_name, side, market_title = parts.groups()
            city = next((city for city in CITIES if city.name == city_name), None)
            if city is None:
                continue
            try:
                alert_id = by_message.get(message.id)
                if alert_id is not None:
                    record = self.state["alerts"][alert_id]
                else:
                    day = market_date(city, message.created_at)
                    event = await asyncio.to_thread(fetch_event, requests.Session(), city, day)
                    lookup_title = market_title.replace(" °C", "°C").replace(" ou plus", " or higher").replace(" ou moins", " or below")
                    market = next(m for m in event["markets"] if m.get("groupItemTitle") == lookup_title)
                    candidate = {"kind": "forecast" if icon == "🔭" else "confirmed",
                                 "city": city.name, "day": day.isoformat(), "market": market,
                                 "side": side, "event": event}
                    alert_id, metadata = alert_metadata(candidate)
                    record = self.state.setdefault("alerts", {}).setdefault(alert_id, metadata)
                    if record.get("message_id") not in (None, message.id):
                        continue
                if "dismissal" in record:
                    continue
                already_visible = any(getattr(button, "custom_id", None) == f"weather:watch:{alert_id}"
                                      for row in message.components for button in row.children)
                footer = message.embeds[0].footer.text or ""
                reformatted = (footer.startswith(("Prix du ", "Pari du ")) or
                               (message.embeds[0].description or "").startswith("Chances de gagner ·"))
                help_button = any(getattr(button, "custom_id", None) == f"weather:help:{alert_id}"
                                  for row in message.components for button in row.children)
                if record.get("message_id") and already_visible and not (reformatted or help_button):
                    continue
                record["message_id"] = message.id
                record["sent_at"] = message.created_at.isoformat()
                save_state(self.state)
                edits = {"embed": restored_alert_embed(record, city)} if reformatted else {}
                await message.edit(view=AlertView(self, alert_id), **edits)
            except Exception:
                success = False
                LOG.exception("Boutons sur une ancienne alerte")
        return success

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
                answer = "Estimation momentanément indisponible. Réessaie dans quelques minutes."
        await interaction.followup.send(answer, ephemeral=True)

    async def send_once(self, channel, record, field, content):
        """Recover an interrupted Discord delivery before attempting another mention."""
        if record.get(field) is True:
            return
        pending = record.get(field)
        if pending:
            since = datetime.fromisoformat(pending["since"])
            async for message in channel.history(after=since, limit=None):
                if message.author.id == self.user.id and message.content == pending["content"]:
                    record[field] = True
                    save_state(self.state)
                    return
            content = pending["content"]
        else:
            record[field] = {"since": datetime.now(timezone.utc).isoformat(), "content": content}
            save_state(self.state)
        await channel.send(content, allowed_mentions=discord.AllowedMentions(
            users=[discord.Object(id=record["owner_id"])], everyone=False, roles=False, replied_user=False))
        record[field] = True
        save_state(self.state)

    async def register_price_watch(self, interaction, alert_id, text):
        try:
            cents = sale_number(text, "Indique un prix en centimes, par exemple 45,5.")
            if cents >= 100:
                raise ValueError("Le prix doit être inférieur à 100 ¢.")
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        async with self.watch_lock:
            alert = self.state.get("alerts", {}).get(alert_id)
            if not alert:
                await interaction.followup.send("Alerte introuvable.", ephemeral=True)
                return
            watches = self.state.setdefault("price_watches", {})
            key = f"{interaction.user.id}:{alert['token']}"
            city = next(c for c in CITIES if c.slug == alert["city_slug"])
            if cents == 0:
                watches.pop(key, None)
                response = "🔕 Suivi du prix annulé."
            elif alert["day"] != market_date(city, datetime.now(timezone.utc)).isoformat() or "won" in alert:
                response = "Marché terminé."
            else:
                watches[key] = {"owner_id": interaction.user.id, "alert_id": alert_id, "target": str(cents / 100)}
                response = f"🔔 {city.name} · {alert['side']} sur {market_label(alert['market_title'])} · à {number(cents)} ¢ ou moins."
            save_state(self.state)
        await interaction.followup.send(response, ephemeral=True)

    async def check_price_watches(self, readings, checked):
        watches = self.state.get("price_watches", {})
        for key in list(watches):
            try:
                async with self.watch_lock:
                    watch = watches.get(key)
                    if watch is None:
                        continue
                    alert = self.state["alerts"][watch["alert_id"]]
                    city = next(c for c in CITIES if c.slug == alert["city_slug"])
                    now = datetime.now(timezone.utc)
                    if watch.get("delivered") is True or market_date(city, now).isoformat() != alert["day"] or "won" in alert:
                        del watches[key]
                        save_state(self.state)
                        continue
                    reading = readings.get(alert["token"])
                    target = Decimal(watch["target"])
                    content = ""
                    if not watch.get("delivered"):
                        if (not reading or reading.closed or reading.ask is None or reading.ask > target
                                or (now - checked).total_seconds() > 90):
                            continue
                        label = f"{city.name} · {alert['side']} sur {market_label(alert['market_title'])}"
                        content = (f"<@{watch['owner_id']}> 🔔 **{label}** · prix relevé **{number(reading.ask * 100)} ¢** "
                                   f"à <t:{int(checked.timestamp())}:T> · ton seuil **{number(target * 100)} ¢**.")
                    channel = await self.channel("signals")
                    if content and "dismissal" in alert:
                        content += f" [Voir le marché](https://polymarket.com/event/{alert['event_slug']})"
                    elif content:
                        link = channel.get_partial_message(alert["message_id"]).jump_url
                        content += f" [Voir l’alerte]({link})"
                    await self.send_once(channel, watch, "delivered", content)
                    del watches[key]
                    save_state(self.state)
            except Exception:
                LOG.exception("Notification de prix %s", key)

    async def remove_handled_alert(self, alert):
        removal = alert["dismissal"]
        if removal.get("removed") or not alert.get("message_id"):
            return
        position_id = removal.get("position_id")
        if position_id and not self.state["positions"][position_id].get("message_id"):
            return
        try:
            channel = await self.channel("signals")
            await channel.get_partial_message(alert["message_id"]).delete()
        except discord.NotFound:
            pass
        except (discord.HTTPException, OSError):
            LOG.warning("Retrait différé de l’alerte %s", alert["message_id"], exc_info=True)
            return
        removal["removed"] = True
        self.live_cards.pop(alert["message_id"], None)
        save_state(self.state)

    async def register_skipped(self, interaction: discord.Interaction, alert_id: str):
        alert = self.state.get("alerts", {}).get(alert_id)
        if alert is None:
            await interaction.response.send_message("Alerte introuvable.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.lock:
            choices = self.state.setdefault("choices", {})
            choice = choices.setdefault(f"{interaction.user.id}:{alert_id}", "skipped")
            alert.setdefault("dismissal", {})
            save_state(self.state)
        await self.remove_handled_alert(alert)
        answer = "Alerte passée." if choice == "skipped" else "Ton achat est déjà enregistré."
        await interaction.followup.send(answer, ephemeral=True, view=AlertView(self, alert_id, receipt=True))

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
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            channel = await self.ensure_positions_channel()
        except discord.Forbidden:
            await interaction.followup.send(
                "Je ne peux pas créer #positions-meteo avec mes permissions actuelles. "
                "Crée ce salon dans la catégorie des alertes, puis réessaie ; aucune position n'a été enregistrée.",
                ephemeral=True)
            return
        async with self.lock:
            choices = self.state.setdefault("choices", {})
            choice_key = f"{interaction.user.id}:{alert_id}"
            if "dismissal" in alert and choices.get(choice_key) == "skipped":
                await interaction.followup.send("Tu as déjà passé cette alerte.", ephemeral=True)
                return
            existing = next((position for position in self.state.get("positions", {}).values()
                             if position["alert_id"] == alert_id and position["owner_id"] == interaction.user.id
                             and (position["status"] == "open" or "dismissal" in alert)), None)
            if existing:
                alert.setdefault("dismissal", {"position_id": existing["id"]})
                save_state(self.state)
                await interaction.followup.send("Cette position est déjà enregistrée dans #positions-meteo.", ephemeral=True)
                return
            position_id = uuid4().hex[:12]
            position = {**alert, **entry, "id": position_id, "alert_id": alert_id,
                        "owner_id": interaction.user.id, "status": "open",
                        "opened_at": datetime.now(timezone.utc).isoformat(),
                        "pending_message_until": (datetime.now(timezone.utc) + timedelta(seconds=45)).isoformat(),
                        "sell_notice_sent": False, "resolution_notice_sent": False}
            position.pop("message_id", None)
            position.pop("dismissal", None)
            self.state.setdefault("positions", {})[position_id] = position
            choices[choice_key] = "taken"
            alert.setdefault("dismissal", {"position_id": position_id})
            save_state(self.state)
        async with self.position_locks[position_id]:
            if not position.get("message_id"):
                try:
                    snapshot = await asyncio.to_thread(position_snapshot, position)
                except Exception:
                    LOG.exception("Premier suivi de position")
                    snapshot = None
                if snapshot and snapshot.get("forecast"):
                    position["last_forecast"] = snapshot["forecast"]
                try:
                    message = await channel.send(embed=position_embed(position, snapshot),
                                                 view=PositionView(self, position_id),
                                                 allowed_mentions=discord.AllowedMentions.none())
                except (discord.HTTPException, OSError):
                    LOG.warning("Publication différée de la position %s", position_id, exc_info=True)
                    await interaction.followup.send("Achat enregistré. La fiche sera publiée dans #positions-meteo dès que possible.",
                                                    ephemeral=True)
                    return
                position["message_id"] = message.id
                position.pop("pending_message_until", None)
                save_state(self.state)
        link = f"https://discord.com/channels/{channel.guild.id}/{channel.id}/{position['message_id']}"
        await interaction.followup.send(f"Position ajoutée dans [#positions-meteo]({link}).", ephemeral=True,
                                       view=AlertView(self, alert_id, receipt=True))
        await self.remove_handled_alert(alert)

    async def register_sale(self, interaction, position_id, quantity, net, revision):
        await interaction.response.defer(ephemeral=True)
        async with self.position_locks[position_id]:
            position = self.state.get("positions", {}).get(position_id)
            if not position or position["owner_id"] != interaction.user.id:
                await interaction.followup.send("Cette position ne t’appartient pas.", ephemeral=True)
                return
            try:
                record_sale(position, quantity, net, revision, datetime.now(timezone.utc))
            except ValueError as exc:
                await interaction.followup.send(str(exc), ephemeral=True)
                return
            save_state(self.state)
            try:
                await self.update_position(position_id, position)
            except Exception:
                LOG.exception("Mise à jour de la fiche après vente %s", position_id)
        response = "Vente partielle enregistrée · solde en suivi." if quantity is not None else "Vente enregistrée · position clôturée."
        await interaction.followup.send(response, ephemeral=True)

    async def notify_forecast_change(self, channel, position, snapshot, link):
        current = snapshot.get("forecast")
        if not current:
            return
        field = "forecast_notice"
        if isinstance(position.get(field), dict):
            await self.send_once(channel, position, field, position[field]["content"])
        previous = position.get("last_forecast")
        if previous == current:
            return
        position["last_forecast"] = current
        if previous is None:
            save_state(self.state)
            return
        notice = forecast_change(position, previous, current, snapshot["observed"])
        if notice:
            position.pop(field, None)
            # send_once persists this new baseline and the pending mention together.
            await self.send_once(channel, position, field, f"<@{position['owner_id']}> {notice}\n{link}")
        else:
            save_state(self.state)

    async def update_position(self, position_id, position):
        if position["status"] != "open":
            if position.get("close_card_pending") and position.get("message_id"):
                channel = await self.ensure_positions_channel()
                await channel.get_partial_message(position["message_id"]).edit(embed=position_embed(position), view=None)
                position.pop("close_card_pending")
                save_state(self.state)
            return
        if (not position.get("message_id") and position.get("pending_message_until")
                and datetime.fromisoformat(position["pending_message_until"]) > datetime.now(timezone.utc)):
            return
        try:
            snapshot = await asyncio.to_thread(position_snapshot, dict(position))
        except (requests.RequestException, ValueError, InvalidOperation):
            LOG.warning("Données de revente indisponibles pour %s", position_id)
            snapshot = None
        channel = await self.ensure_positions_channel()
        card = {"embed": position_embed(position, snapshot), "view": PositionView(self, position_id),
                "allowed_mentions": discord.AllowedMentions.none()}
        if position.get("message_id"):
            message = channel.get_partial_message(position["message_id"])
            await message.edit(**card)
        else:
            message = await channel.send(**card)
            position["message_id"] = message.id
            position.pop("pending_message_until", None)
            save_state(self.state)
        if snapshot is None:
            return
        owner = f"<@{position['owner_id']}>"
        link = f"[Voir la position]({message.jump_url})"
        if position.get("weather_notice") is not True:
            weather = weather_notice(position, snapshot)
            if weather or position.get("weather_notice"):
                await self.send_once(channel, position, "weather_notice", f"{owner} {weather} {link}")
        analysis = snapshot["exit"]
        if analysis and analysis["review_sale"] and not position.get("sell_notice_sent"):
            await channel.send(
                f"{owner} 🔔 **Revente à examiner** · "
                f"{position['city']} {position['side']} {position['market_title']} : "
                f"vente estimée **{analysis['proceeds']:.2f} USDC**, "
                f"soit **{analysis['profit']:+.2f} USDC** après frais estimés. "
                f"{link}. Le prix peut changer.",
                allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False))
            position["sell_notice_sent"] = True
            save_state(self.state)
        if snapshot["won"] is not None and not position.get("resolution_notice_sent"):
            await channel.send(
                f"{owner} 🏁 Marché **{'gagnant' if snapshot['won'] else 'perdant'}** "
                f"pour [ta position météo]({message.jump_url}). Vérifie le règlement sur Polymarket.",
                allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False))
            position["resolution_notice_sent"] = True
            save_state(self.state)
        await self.notify_forecast_change(channel, position, snapshot, link)

    async def position_loop(self):
        while not self.is_closed():
            started = monotonic()
            for position_id, position in list(self.state.get("positions", {}).items()):
                if position["status"] != "open" and not position.get("close_card_pending"):
                    continue
                try:
                    async with self.position_locks[position_id]:
                        await self.update_position(position_id, position)
                except Exception:
                    LOG.exception("Suivi position %s", position_id)
            await asyncio.sleep(max(1, started + POSITION_REFRESH_SECONDS - monotonic()))

    async def ensure_city_channels(self):
        signal_channel = await self.channel("signals")
        guild = signal_channel.guild
        category = discord.utils.get(guild.categories, name=CATEGORY_NAME)
        if category is None:
            category = await guild.create_category(CATEGORY_NAME, reason="Tableaux météo par ville")
        channels = self.state.setdefault("city_channels", {})
        self.state.setdefault("city_message_ids", {})
        previous_channels = channels.copy()
        for city in CITIES:
            name = f"meteo-{CHANNEL_SLUGS[city.slug]}"
            channel = discord.utils.get(category.text_channels, name=name)
            if channel is None:
                channel = await category.create_text_channel(name, reason="Tableau météo quotidien")
            channels[city.slug] = channel.id
        if channels != previous_channels:
            save_state(self.state)

    async def update_city_dashboard(self, city, now):
        try:
            snapshot = await asyncio.to_thread(collect_city, city, now)
            channel_id = self.state["city_channels"][city.slug]
            channel = self.get_channel(channel_id) or await self.fetch_channel(channel_id)
            old_id = self.state["city_message_ids"].get(city.slug)
            message = await publish_dashboard(channel, old_id, snapshot)
            if message.id != old_id:
                self.state["city_message_ids"][city.slug] = message.id
                save_state(self.state)
        except Exception:
            LOG.exception("Tableau météo %s", city.name)

    async def dashboard_loop(self):
        while not self.is_closed():
            started = monotonic()
            try:
                await self.ensure_city_channels()
                now = datetime.now(timezone.utc)
                await asyncio.gather(*(self.update_city_dashboard(city, now) for city in CITIES))
            except Exception:
                LOG.exception("Initialisation des salons météo")
            await asyncio.sleep(max(1, started + REFRESH_SECONDS - monotonic()))

    async def channel(self, name):
        return self.get_channel(CHANNELS[name]) or await self.fetch_channel(CHANNELS[name])

    async def refresh_alert_prices(self, readings, checked):
        days = {city.slug: market_date(city, datetime.now(timezone.utc)).isoformat() for city in CITIES}
        for alert_id, alert in list(self.state.get("alerts", {}).items()):
            if "dismissal" in alert:
                await self.remove_handled_alert(alert)
                continue
            message_id = alert.get("message_id")
            if not message_id or alert.get("live_finished"):
                continue
            ended = alert["day"] != days.get(alert["city_slug"])
            if ended and not alert.get("live_tracking"):
                continue
            reading = readings.get(alert.get("token"), AlertReading())
            previous = self.live_cards.get(message_id)
            if not ended and previous and previous[0] == reading and (checked - previous[1]).total_seconds() < 120:
                continue
            try:
                channel = await self.channel("signals")
                if ended:
                    message = await channel.fetch_message(message_id)
                    card = finish_alert(message.embeds[0] if message.embeds else alert_embed(alert, AlertReading(), checked))
                else:
                    card = alert_embed(alert, reading, checked)
                controls = {"view": AlertView(self, alert_id)} if not previous and not ended else {}
                await channel.get_partial_message(message_id).edit(
                    embed=card, allowed_mentions=discord.AllowedMentions.none(), **controls)
                if ended:
                    alert["live_finished"] = True
                    save_state(self.state)
                    self.live_cards.pop(message_id, None)
                else:
                    if not alert.get("live_tracking"):
                        alert["live_tracking"] = True
                        save_state(self.state)
                    self.live_cards[message_id] = (reading, checked)
            except discord.NotFound:
                alert["live_finished"] = True
                save_state(self.state)
                self.live_cards.pop(message_id, None)
            except discord.HTTPException:
                LOG.exception("Actualisation de l’alerte %s", message_id)

    async def scan_loop(self):
        while not self.is_closed():
            started = monotonic()
            now = datetime.now(timezone.utc)
            try:
                candidates, readings, errors = await asyncio.to_thread(scan_sync, now)
            except Exception as exc:
                LOG.exception("Cycle de scan")
                candidates, readings, errors = [], {}, [str(exc)]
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
                        reading = readings.get(metadata["token"], AlertReading())
                        message = await (await self.channel("signals")).send(
                            embed=alert_embed(metadata, reading, now), view=AlertView(self, alert_id),
                            allowed_mentions=discord.AllowedMentions.none())
                        metadata["live_tracking"] = True
                        self.live_cards[message.id] = (reading, now)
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
            try:
                await self.check_price_watches(readings, now)
                await self.refresh_alert_prices(readings, now)
            except Exception:
                LOG.exception("Actualisation des alertes")
            await asyncio.sleep(max(1, started + SCAN_SECONDS - monotonic()))


if __name__ == "__main__":
    WeatherBot().run(os.environ["DISCORD_TOKEN"], log_handler=None)
