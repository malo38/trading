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

from trader_discord import TraderMonitor

from weather_strategy import (CITIES, PARIS, eliminated_markets, fetch_event, get_text,
                              in_window, market_date, parse_reports, quote_no,
                              rounded_celsius, verified_source)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
LOG = logging.getLogger("weather-alerts")
SCAN_SECONDS = 120
DATA_DIR = Path(os.getenv("DATA_DIR", "/data"))
DATA_FILE = DATA_DIR / "weather_alerts.json"
OLD_DATA_FILE = DATA_DIR / "weather_paper.json"
CHANNELS = {name: int(os.environ[f"DISCORD_{name.upper()}_CHANNEL_ID"])
            for name in ("signals", "status")}


def load_state() -> dict:
    if DATA_FILE.exists():
        data = json.loads(DATA_FILE.read_text())
        if not isinstance(data.get("sent"), list):
            raise ValueError("Historique des alertes invalide")
        return data
    status_id = None
    if OLD_DATA_FILE.exists():
        try:
            status_id = json.loads(OLD_DATA_FILE.read_text()).get("status_message_id")
        except (OSError, ValueError):
            LOG.warning("Ancien journal illisible ; nouveau statut créé")
    return {"sent": [], "status_message_id": status_id, "last_scan": None, "last_error": None}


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
        quote = quote_no(session, item["no_token"], Decimal("5"))
        if not quote or quote["payout_usdc"] - quote["cost_usdc"] < Decimal("0.03"):
            continue
        candidates.append({"city": city.name, "station": city.station, "day": day.isoformat(),
                           "event": event, "market": item["market"],
                           "max_temp": str(highest["temperature"]), "max_time": highest["time"],
                           "rounded": rounded, "quote": quote})
    return candidates


def alert_text(candidate: dict) -> str:
    obs = datetime.fromisoformat(candidate["max_time"]).astimezone(PARIS)
    quote = candidate["quote"]
    return (f"🌡️ **Signal météo · {candidate['city']} · {candidate['day']}**\n"
            f"**À examiner : NON** sur « {candidate['market']['groupItemTitle']} ».\n"
            f"Pourquoi : le METAR ordinaire de {candidate['station']} a déjà indiqué "
            f"**{candidate['max_temp']} °C**, soit **{candidate['rounded']} °C** après arrondi "
            f"({obs:%H:%M} à Paris). La température maximale du jour ne peut plus être "
            f"inférieure à ce relevé, sous réserve d'une correction de la source.\n"
            f"Prix moyen indicatif pour un ordre de 5 USDC : **{quote['average_price']:.3f} USDC** "
            f"par part NON. Vérifie le carnet et les règles avant toute décision.\n"
            f"[Voir le marché](https://polymarket.com/event/{candidate['event']['slug']})")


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
        self.trader_monitor = TraderMonitor(self)
        self.trader_setup_task = None

    async def on_ready(self):
        LOG.info("Discord connecté : %s", self.user)
        for channel in CHANNELS.values():
            await self.fetch_channel(channel)
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self.scan_loop())
        if self.trader_setup_task is None or self.trader_setup_task.done():
            self.trader_setup_task = asyncio.create_task(self.start_trader_monitor())

    async def start_trader_monitor(self):
        while not self.is_closed():
            try:
                await self.trader_monitor.start()
                return
            except Exception:
                LOG.exception("Initialisation du suivi traders")
                await asyncio.sleep(300)

    async def channel(self, name):
        return self.get_channel(CHANNELS[name]) or await self.fetch_channel(CHANNELS[name])

    async def status(self, now):
        error = self.state.get("last_error")
        message = (f"{'🟢' if not error else '🟠'} **Bot météo : "
                   f"{'actif' if not error else 'source en erreur'}**\n"
                   f"Dernier passage : {now.astimezone(PARIS):%d/%m %H:%M} (Paris) · "
                   f"scan toutes les 2 min.\n"
                   f"Alertes seulement : aucun pari, aucune simulation.\n"
                   f"Créneaux : 12 h–13 h 40 (Tokyo, Séoul, Shanghai) et "
                   f"19 h–22 h (Paris, Londres, Madrid)."
                   + (f"\nProblème : {error[:300]}" if error else ""))
        channel = await self.channel("status")
        old = self.state.get("status_message_id")
        if old:
            try:
                await (await channel.fetch_message(old)).edit(content=message)
                return
            except discord.NotFound:
                pass
        sent = await channel.send(message)
        self.state["status_message_id"] = sent.id
        save_state(self.state)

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
                        await (await self.channel("signals")).send(alert_text(candidate))
                        self.state["sent"].append(key)
                        sent.add(key)
                        save_state(self.state)
                    self.state["sent"] = [key for key in self.state["sent"]
                                          if key.split(":")[-1] >= now.astimezone(PARIS).date().isoformat()]
                    self.state["last_scan"] = now.isoformat()
                    self.state["last_error"] = "; ".join(errors) if errors else None
                    save_state(self.state)
                    await self.status(now)
                except Exception as exc:
                    LOG.exception("Cycle bot")
                    self.state["last_error"] = str(exc)
                    save_state(self.state)
                    try:
                        await self.status(now)
                    except Exception:
                        LOG.exception("Statut Discord")
            await asyncio.sleep(SCAN_SECONDS)


if __name__ == "__main__":
    WeatherBot().run(os.environ["DISCORD_TOKEN"], log_handler=None)
