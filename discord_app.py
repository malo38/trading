"""Read-only Discord alerts for weather odds and public trader activity."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import discord
import requests

from trader_discord import TraderMonitor
from weather_odds import alert_text, initial_digest, scan

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
LOG = logging.getLogger("trading-alerts")
SCAN_SECONDS = 120
DATA_DIR = Path(os.getenv("DATA_DIR", "/data"))
DATA_FILE = DATA_DIR / "weather_odds.json"
OLD_DATA_FILE = DATA_DIR / "weather_alerts.json"
SIGNALS_ID = int(os.environ["DISCORD_SIGNALS_CHANNEL_ID"])
STATUS_ID = int(os.environ["DISCORD_STATUS_CHANNEL_ID"])
STRATEGY_ID = int(os.getenv("DISCORD_STRATEGY_CHANNEL_ID", "1581025280359669943"))
STRATEGY_TEXT = ("**Alertes météo : cotes de 80 % à 99 %**\n"
                 "Le bot parcourt les marchés actifs de température maximale quotidienne "
                 "de toutes les villes disponibles dans la catégorie météo Polymarket. "
                 "Toutes les 2 min, il lit le prix d'achat OUI et NON sur le CLOB. "
                 "Il signale une case quand sa cote entre dans la plage 80–99 %, "
                 "sans doublon pendant un passage continu dans la plage.\n"
                 "Au démarrage, il publie un récapitulatif des cases déjà dans la plage "
                 "(un échantillon lisible si elles sont nombreuses). Le statut affiche le "
                 "nombre total repéré. Les prix peuvent bouger avant ton clic.\n"
                 "**80 % est un prix de marché, pas une probabilité validée par le bot.** "
                 "Cette version ne compare pas les cotes à des prévisions ni aux relevés METAR. "
                 "Aucun pari ni simulation n'est créé.")


def load_state() -> dict:
    if DATA_FILE.exists():
        data = json.loads(DATA_FILE.read_text())
        if not isinstance(data.get("in_band"), list):
            raise ValueError("Historique météo invalide")
        return data
    status_id = None
    if OLD_DATA_FILE.exists():
        try:
            status_id = json.loads(OLD_DATA_FILE.read_text()).get("status_message_id")
        except (OSError, ValueError):
            LOG.warning("Ancien état météo illisible")
    return {"in_band": [], "last_alert_at": {}, "initial_sent": False,
            "status_message_id": status_id, "strategy_message_id": None,
            "last_scan": None, "last_error": None, "event_count": 0, "match_count": 0}


def save_state(data: dict) -> None:
    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=DATA_FILE.parent, delete=False) as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
        temp_name = handle.name
    os.replace(temp_name, DATA_FILE)


class WeatherBot(discord.Client):
    def __init__(self):
        super().__init__(intents=discord.Intents.default())
        self.state = load_state()
        self.task = None
        self.trader_monitor = TraderMonitor(self)
        self.trader_setup_task = None

    async def on_ready(self):
        LOG.info("Discord connecté : %s", self.user)
        for channel_id in (SIGNALS_ID, STATUS_ID, STRATEGY_ID):
            await self.fetch_channel(channel_id)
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

    async def channel(self, channel_id: int):
        return self.get_channel(channel_id) or await self.fetch_channel(channel_id)

    async def single_message(self, channel_id: int, state_key: str, content: str):
        channel = await self.channel(channel_id)
        old = self.state.get(state_key)
        if old:
            try:
                await (await channel.fetch_message(old)).edit(
                    content=content, allowed_mentions=discord.AllowedMentions.none())
                return
            except discord.NotFound:
                pass
        sent = await channel.send(content, allowed_mentions=discord.AllowedMentions.none())
        self.state[state_key] = sent.id
        save_state(self.state)

    async def status(self, now: datetime):
        error = self.state.get("last_error")
        stamp = now.astimezone(__import__("zoneinfo").ZoneInfo("Europe/Paris"))
        message = (f"{'🟢' if not error else '🟠'} **Météo : "
                   f"{'surveillance active' if not error else 'source en erreur'}**\n"
                   f"Dernier scan : {stamp:%d/%m %H:%M} (Paris) · toutes les 2 min.\n"
                   f"{self.state['event_count']} événements de température maximale suivis · "
                   f"{self.state['match_count']} cotes OUI/NON actuellement entre 80 % et 99 %.\n"
                   "Alertes de prix uniquement ; aucun pari ni simulation."
                   + (f"\nProblème : {str(error)[:250]}" if error else ""))
        await self.single_message(STATUS_ID, "status_message_id", message)

    async def scan_loop(self):
        while not self.is_closed():
            now = datetime.now(timezone.utc)
            try:
                await self.single_message(STRATEGY_ID, "strategy_message_id", STRATEGY_TEXT)
                matches, event_count = await asyncio.to_thread(lambda: scan(requests.Session()))
                current = {item["key"] for item in matches}
                previous = set(self.state["in_band"])
                self.state["event_count"] = event_count
                self.state["match_count"] = len(matches)
                if not self.state["initial_sent"]:
                    if matches:
                        await (await self.channel(SIGNALS_ID)).send(
                            initial_digest(matches), allowed_mentions=discord.AllowedMentions.none())
                    self.state["initial_sent"] = True
                    for item in matches:
                        self.state["last_alert_at"][item["key"]] = now.isoformat()
                    save_state(self.state)
                else:
                    for item in matches:
                        if item["key"] in previous:
                            continue
                        last = self.state["last_alert_at"].get(item["key"])
                        if last and now - datetime.fromisoformat(last) < timedelta(minutes=30):
                            continue
                        await (await self.channel(SIGNALS_ID)).send(
                            alert_text(item), allowed_mentions=discord.AllowedMentions.none())
                        self.state["last_alert_at"][item["key"]] = now.isoformat()
                        save_state(self.state)
                self.state["in_band"] = list(current)
                cutoff = now - timedelta(days=3)
                self.state["last_alert_at"] = {key: stamp for key, stamp in self.state["last_alert_at"].items()
                                               if datetime.fromisoformat(stamp) >= cutoff}
                self.state["last_scan"] = now.isoformat()
                self.state["last_error"] = None
                save_state(self.state)
                await self.status(now)
            except Exception as exc:
                LOG.exception("Scan météo")
                self.state["last_error"] = str(exc)
                save_state(self.state)
                try:
                    await self.status(now)
                except Exception:
                    LOG.exception("Statut météo")
            await asyncio.sleep(SCAN_SECONDS)


if __name__ == "__main__":
    WeatherBot().run(os.environ["DISCORD_TOKEN"], log_handler=None)
