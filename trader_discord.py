"""Discord delivery for public trader activity; never copies trades."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
from decimal import Decimal
from datetime import datetime, timedelta, timezone
from pathlib import Path

import discord
import requests

from trader_watch import SELECTION_VERSION, alert_text, fetch_traders, group_buys, recent_buys

LOG = logging.getLogger("trader-monitor")
GUILD_ID = int(os.getenv("DISCORD_GUILD_ID", "1575249386965958908"))
DATA_FILE = Path(os.getenv("DATA_DIR", "/data")) / "trader_watch.json"
POLL_SECONDS = 300
RANK_REFRESH_SECONDS = 6 * 3600
CATEGORY = "📈 TRADERS · SUIVI"
CHANNEL_NAMES = {"alerts": "traders-alertes", "ranking": "traders-classement",
                 "strategy": "traders-strategie", "status": "traders-statut"}
STRATEGY = ("**Suivi des traders Polymarket**\n"
            "Le bot choisit au maximum **deux portefeuilles** dans le classement public "
            "de la Data API. Chacun doit être dans les 100 premiers sur la semaine, "
            "le mois et l'historique complet ; afficher au moins 1 000 USDC de gain "
            "hebdomadaire, 10 000 USDC de gain mensuel et 100 000 parts échangées "
            "sur le mois ; et avoir réalisé une transaction dans les dernières 48 h. "
            "Le classement est recalculé toutes les 6 h. S'il n'y a qu'un seul profil "
            "admissible, le bot n'en suit qu'un.\n"
            "Il relève leurs achats publics toutes les 5 min et regroupe les exécutions "
            "d'un même pari dans une alerte. Le prix indiqué est celui payé par le trader, "
            "pas le prix actuellement disponible. Aucun achat ou simulation n'est créé.\n"
            "Ces filtres repèrent une performance passée, pas un trader fiable à coup sûr. "
            "Les portefeuilles peuvent "
            "couvrir leurs risques, acheter plusieurs issues ou agir avant que l'API "
            "publie leur transaction. Le volume du classement est mesuré en parts, pas "
            "en argent investi.")


def load_state() -> dict:
    if DATA_FILE.exists():
        data = json.loads(DATA_FILE.read_text())
        if isinstance(data.get("seen"), list) and isinstance(data.get("watch_since"), dict):
            return data
        raise ValueError("Historique traders invalide")
    return {"seen": [], "watch_since": {}, "channels": {}, "traders": [],
            "ranking_message_id": None, "strategy_message_id": None,
            "status_message_id": None, "last_poll": None, "rank_refreshed": None,
            "last_error": None, "selection_version": SELECTION_VERSION}


def save_state(data: dict) -> None:
    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=DATA_FILE.parent, delete=False) as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
        temp_name = handle.name
    os.replace(temp_name, DATA_FILE)


def scan_sync(traders: list[dict], since_by_address: dict[str, datetime]) -> list[dict]:
    session = requests.Session()
    result = []
    for trader in traders:
        result.extend(recent_buys(session, trader, since_by_address[trader["address"]]))
    return result


class TraderMonitor:
    def __init__(self, bot: discord.Client):
        self.bot = bot
        self.state = load_state()
        if self.state.get("selection_version") != SELECTION_VERSION:
            self.state["traders"] = []
            self.state["watch_since"] = {}
            self.state["rank_refreshed"] = None
            self.state["selection_version"] = SELECTION_VERSION
            save_state(self.state)
        self.task = None

    async def start(self):
        if self.task and not self.task.done():
            return
        await self.ensure_channels()
        await self.ensure_strategy()
        self.task = asyncio.create_task(self.loop())

    async def ensure_channels(self):
        guild = self.bot.get_guild(GUILD_ID)
        if not guild:
            raise ValueError("Serveur Discord introuvable")
        category = discord.utils.get(guild.categories, name=CATEGORY)
        if category is None:
            category = await guild.create_category(CATEGORY, reason="Suivi public des traders Polymarket")
        for key, name in CHANNEL_NAMES.items():
            channel = discord.utils.get(category.text_channels, name=name)
            if channel is None:
                channel = await category.create_text_channel(name, reason="Suivi public des traders Polymarket")
            self.state["channels"][key] = channel.id
        save_state(self.state)

    async def channel(self, key):
        channel_id = self.state["channels"][key]
        return self.bot.get_channel(channel_id) or await self.bot.fetch_channel(channel_id)

    async def single_message(self, key: str, message: str, state_key: str):
        channel = await self.channel(key)
        old = self.state.get(state_key)
        if old:
            try:
                await (await channel.fetch_message(old)).edit(
                    content=message, allowed_mentions=discord.AllowedMentions.none())
                return
            except discord.NotFound:
                pass
        sent = await channel.send(message, allowed_mentions=discord.AllowedMentions.none())
        self.state[state_key] = sent.id
        save_state(self.state)

    async def ensure_strategy(self):
        await self.single_message("strategy", STRATEGY, "strategy_message_id")

    async def ranking(self):
        traders = self.state["traders"]
        lines = ["📊 **Portefeuilles actuellement suivis**"]
        for index, trader in enumerate(traders, 1):
            lines.append(f"{index}. [{trader['name']}](https://polymarket.com/profile/{trader['address']}) "
                         f"· semaine +{Decimal(trader['week_pnl']):.0f} USDC "
                         f"(rang {trader['week_rank']}) · mois "
                         f"+{Decimal(trader['month_pnl']):.0f} USDC "
                         f"(rang {trader['month_rank']}) · historique "
                         f"+{Decimal(trader['lifetime_pnl']):.0f} USDC "
                         f"(rang {trader['lifetime_rank']})\n"
                         f"   Dernière transaction : <t:{int(datetime.fromisoformat(trader['last_trade']).timestamp())}:R> "
                         f"· {Decimal(trader['month_volume_shares']):.0f} parts/mois")
        if not traders:
            lines.append("Aucun portefeuille ne remplit actuellement les critères.")
        lines.append("Classement par gains passés ; il ne prédit pas les prochains résultats.")
        await self.single_message("ranking", "\n".join(lines), "ranking_message_id")

    async def status(self, now: datetime):
        error = self.state.get("last_error")
        stamp = now.astimezone(__import__("zoneinfo").ZoneInfo("Europe/Paris"))
        message = (f"{'🟢' if not error else '🟠'} **Suivi traders : "
                   f"{'actif' if not error else 'erreur de source'}**\n"
                   f"Dernier passage : {stamp:%d/%m %H:%M} (Paris) · "
                   f"{len(self.state['traders'])} portefeuille(s) suivis · "
                   f"scan toutes les 5 min.\nLecture seule : aucun pari ni simulation."
                   + (f"\nProblème : {str(error)[:250]}" if error else ""))
        await self.single_message("status", message, "status_message_id")

    async def loop(self):
        while not self.bot.is_closed():
            now = datetime.now(timezone.utc)
            try:
                refreshed = self.state.get("rank_refreshed")
                if not refreshed or now - datetime.fromisoformat(refreshed) >= timedelta(seconds=RANK_REFRESH_SECONDS):
                    traders = await asyncio.to_thread(lambda: fetch_traders(requests.Session()))
                    previous = self.state["watch_since"]
                    self.state["watch_since"] = {
                        t["address"]: previous.get(t["address"], now.isoformat()) for t in traders}
                    self.state["traders"] = [{**t, "month_pnl": str(t["month_pnl"]),
                                              "week_pnl": str(t["week_pnl"]),
                                              "lifetime_pnl": str(t["lifetime_pnl"]),
                                              "month_volume_shares": str(t["month_volume_shares"])}
                                             for t in traders]
                    self.state["rank_refreshed"] = now.isoformat()
                    save_state(self.state)
                    await self.ranking()
                last = self.state.get("last_poll")
                floor = now - timedelta(minutes=30)
                if last:
                    floor = max(floor, datetime.fromisoformat(last) - timedelta(minutes=2))
                since = {t["address"]: max(floor, datetime.fromisoformat(
                         self.state["watch_since"][t["address"]]))
                         for t in self.state["traders"]}
                trades = await asyncio.to_thread(scan_sync, self.state["traders"], since)
                seen = set(self.state["seen"])
                new = [trade for trade in trades if trade["key"] not in seen]
                for batch in group_buys(new):
                    await (await self.channel("alerts")).send(
                        alert_text(batch), allowed_mentions=discord.AllowedMentions.none())
                    self.state["seen"].extend(batch["keys"])
                    seen.update(batch["keys"])
                    save_state(self.state)
                self.state["seen"] = self.state["seen"][-10000:]
                self.state["last_poll"] = now.isoformat()
                self.state["last_error"] = None
                save_state(self.state)
                await self.status(now)
            except Exception as exc:
                LOG.exception("Suivi traders")
                self.state["last_error"] = str(exc)
                save_state(self.state)
                try:
                    await self.status(now)
                except Exception:
                    LOG.exception("Statut traders")
            await asyncio.sleep(POLL_SECONDS)
