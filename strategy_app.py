"""Discord dashboards for automatically opened, read-only paper strategies."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
from datetime import datetime, timezone
from pathlib import Path

import discord
from discord.ext import tasks

import strategy_scan as scan
import weather_scan as weather

LOG = logging.getLogger(__name__)
NAMES = {"thresholds": "🔗 Seuils NBA", "nba_odds": "🏀 Cotes NBA"}


def load(path: Path) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []


def save(path: Path, value):
    weather.save_positions(path, value)


def money(value: float) -> str:
    return f"{value:+.2f} $"


def format_signal(row: dict) -> str:
    url = f"https://polymarket.com/event/{row['event_slug']}"
    if row["strategy"] == "thresholds":
        low, high = row["legs"]
        return (f"🔗 **Simulation automatique · {row['event_title']}**\n"
                f"Deux contrats : **Over {low['line']}** et **Under {high['line']}**.\n"
                f"Mise fictive totale **{row['stake_usd']:.2f} $** pour {row['shares']:.0f} parts de chaque côté. "
                f"Paiement minimal théorique **{row['minimum_payout_usd']:.2f} $**, "
                f"gain minimal **{money(row['minimum_profit_usd'])}** si les deux marchés se règlent selon leurs règles.\n"
                "Prix et frais vérifiés dans les deux carnets. Les achats réels successifs pourraient différer. "
                f"[Voir les marchés]({url}).")
    leg = row["legs"][0]
    return (f"🏀 **Simulation automatique · {row['event_title']}**\n"
            f"Issue **{leg['outcome']}** · mise fictive **{row['stake_usd']:.2f} $** "
            f"pour {row['shares']:.0f} parts.\n"
            f"Coût réel simulé **{row['stake_usd']/row['shares']:.1%}** par part, frais compris ; "
            f"consensus de {row['bookmakers']} bookmakers **{row['benchmark_probability']:.1%}** "
            f"(écart {row['edge']:.1%}).\n"
            f"Si gagné : **{money(row['shares'] - row['stake_usd'])}** ; "
            f"sinon : **{money(-row['stake_usd'])}**. Les cotes ne garantissent pas le résultat. "
            f"[Voir le marché]({url}).")


def format_positions(strategy: str, positions: list[dict]) -> str:
    active = [p for p in positions if p["status"] in {"open", "awaiting_resolution"}]
    if not active:
        return f"📭 **{NAMES[strategy]} · aucune simulation en cours.**"
    lines = [f"📋 **{NAMES[strategy]} · {len(active)} simulation(s) en cours**"]
    for position in sorted(active, key=lambda p: p["accepted_at"], reverse=True)[:5]:
        legs = " + ".join(f"{leg['outcome']} {leg.get('line', '')}".strip() for leg in position["legs"])
        lines.append(f"\n**{position['event_title']}** · {legs}\n"
                     f"Mise {position['stake_usd']:.2f} $ · "
                     f"[marché](https://polymarket.com/event/{position['event_slug']})")
        if position["status"] == "awaiting_resolution":
            lines.append("Marché terminé · résultat officiel en attente.")
        elif (quote := position.get("exit_quote")) and quote.get("available"):
            lines.append(f"Vente fictive possible : **{quote['proceeds_usd']:.2f} $** récupérés, "
                         f"soit **{money(quote['pnl_usd'])}** net au dernier carnet.")
        else:
            lines.append("Vente fictive indisponible : pas assez d'acheteurs ou carnet absent.")
    return "\n".join(lines)


def format_bilan(strategy: str, positions: list[dict]) -> str:
    done = [p for p in positions if p["status"] in {"settled", "closed"}]
    pnl = sum(p.get("paper_pnl_usd", 0) for p in done)
    wins = sum(p.get("paper_pnl_usd", 0) > 0 for p in done)
    open_count = sum(p["status"] in {"open", "awaiting_resolution"} for p in positions)
    text = (f"📊 **{NAMES[strategy]} · bilan fictif**\n"
            f"Résultat : **{money(pnl)}** sur {len(done)} position(s) terminée(s) "
            f"({wins} gain(s), {len(done)-wins} autre(s)).\n"
            f"Encore suivies : **{open_count}**. Échantillon insuffisant pour conclure à une rentabilité.")
    for p in sorted(done, key=lambda item: item.get("settled_at", item.get("closed_at", "")), reverse=True)[:5]:
        text += f"\n{'✅' if p['paper_pnl_usd'] > 0 else '❌'} {p['event_title']} · {money(p['paper_pnl_usd'])}"
    return text


def sell_quote(position: dict) -> dict:
    proceeds = 0.0
    for leg in position["legs"]:
        book = scan.book_for(leg["token"], leg["condition_id"])
        if not book:
            return {"available": False}
        remaining = position["shares"]
        for item in sorted(book.get("bids") or [], key=lambda row: float(row.get("price") or 0), reverse=True):
            try:
                price, size = float(item["price"]), float(item["size"])
            except (KeyError, TypeError, ValueError):
                continue
            if not 0 < price < 1 or size <= 0:
                continue
            amount = min(size, remaining)
            rate = leg["fee_rate"]
            proceeds += amount * (price - rate * price * (1 - price))
            remaining -= amount
            if remaining <= 1e-8:
                break
        if remaining > 1e-8:
            return {"available": False}
    proceeds = round(proceeds, 5)
    return {"available": True, "proceeds_usd": proceeds,
            "pnl_usd": round(proceeds - position["stake_usd"], 5),
            "quoted_at": datetime.now(timezone.utc).isoformat()}


def resolve(positions: list[dict]):
    cache = {}
    for position in positions:
        if position["status"] not in {"open", "awaiting_resolution"}:
            continue
        payouts = []
        for leg in position["legs"]:
            condition = leg["condition_id"]
            if condition not in cache:
                try:
                    result = weather.get_json(weather.url("https://data-api.polymarket.com/v2/resolutions",
                                                          condition=condition))
                    state = next((r for r in result.get("data") or [] if r.get("condition_id") == condition), None)
                    if state and state.get("status") == "resolved" and state.get("resolved_at"):
                        values = [float(value) / 1_000_000 for value in state["payouts"]]
                        cache[condition] = values if len(values) == 2 and abs(sum(values) - 1) < 1e-8 else None
                    else:
                        cache[condition] = None
                except Exception as error:
                    LOG.warning("Résolution %s : %s", condition, error)
                    cache[condition] = None
            payout = cache[condition]
            if payout is None:
                break
            payouts.append(payout[leg["outcome_index"]])
        if len(payouts) == len(position["legs"]):
            position["status"] = "settled"
            position["paper_pnl_usd"] = round(position["shares"] * sum(payouts) - position["stake_usd"], 5)
            position["settled_at"] = datetime.now(timezone.utc).isoformat()
            continue
        try:
            event = weather.get_json(f"https://gamma-api.polymarket.com/events/slug/{position['event_slug']}")
            if event.get("closed"):
                position["status"] = "awaiting_resolution"
        except Exception as error:
            LOG.warning("État du match %s : %s", position["event_slug"], error)


class CloseButton(discord.ui.Button):
    def __init__(self, manager: "StrategyManager", strategy: str, position: dict):
        super().__init__(label=f"Clore {position['event_title'][:35]}",
                         style=discord.ButtonStyle.primary,
                         custom_id=f"strategy:close:{strategy}:{position['id']}")
        self.manager = manager
        self.strategy = strategy
        self.position_id = position["id"]

    async def callback(self, interaction: discord.Interaction):
        await self.manager.preview_close(interaction, self.strategy, self.position_id)


class CloseView(discord.ui.View):
    def __init__(self, manager: "StrategyManager", strategy: str, positions: list[dict]):
        super().__init__(timeout=None)
        for position in positions[:5]:
            self.add_item(CloseButton(manager, strategy, position))


class ConfirmView(discord.ui.View):
    def __init__(self, manager: "StrategyManager", strategy: str, position_id: str, proceeds: float):
        super().__init__(timeout=60)
        self.manager = manager
        self.strategy = strategy
        self.position_id = position_id
        self.proceeds = proceeds

    @discord.ui.button(label="Confirmer la vente fictive", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.manager.confirm_close(interaction, self.strategy, self.position_id, self.proceeds)

    @discord.ui.button(label="Garder", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content="Position fictive conservée.", view=None)


class StrategyManager:
    def __init__(self, bot: discord.Client, data_dir: Path):
        self.bot = bot
        self.data_dir = data_dir
        self.api_key = os.getenv("ODDS_API_KEY")
        self.channels = {}
        for strategy, prefix in (("thresholds", "THRESHOLDS"), ("nba_odds", "NBA_ODDS")):
            self.channels[strategy] = {kind: int(value) if (value := os.getenv(f"{prefix}_{kind.upper()}_CHANNEL_ID")) else None
                                       for kind in ("alerts", "positions", "bilan", "status")}
        self.lock = asyncio.Lock()

    def path(self, strategy: str, name: str) -> Path:
        return self.data_dir / f"{strategy}_{name}.json"

    def enabled(self, strategy: str) -> bool:
        return bool(self.channels[strategy]["alerts"])

    async def channel(self, strategy: str, kind: str):
        channel_id = self.channels[strategy][kind]
        return self.bot.get_channel(channel_id) or await self.bot.fetch_channel(channel_id)

    async def dashboard(self, strategy: str, kind: str, content: str,
                        view: discord.ui.View | None = None):
        if not self.channels[strategy][kind]:
            return
        path = self.path(strategy, f"{kind}_message")
        try:
            channel = await self.channel(strategy, kind)
            saved = json.loads(path.read_text()) if path.exists() else {}
            if saved.get("message_id") and saved.get("channel_id") == channel.id:
                try:
                    message = await channel.fetch_message(saved["message_id"])
                    await message.edit(content=content, suppress=True, view=view)
                    return
                except discord.NotFound:
                    pass
            message = await channel.send(content, suppress_embeds=True, view=view)
            save(path, {"channel_id": channel.id, "message_id": message.id})
        except (discord.DiscordException, OSError, ValueError) as error:
            LOG.warning("Tableau %s/%s : %s", strategy, kind, error)

    async def run_strategy(self, strategy: str):
        if not self.enabled(strategy):
            return
        if strategy == "nba_odds" and not self.api_key:
            await self.dashboard(strategy, "status", "🟠 **Cotes NBA en attente**\n"
                                 "La clé `ODDS_API_KEY` manque sur Railway. Aucun signal NBA n'est inventé.")
            return
        try:
            rows, report = await asyncio.to_thread(scan.scan, self.api_key if strategy == "nba_odds" else None,
                                                    None, strategy == "nba_odds")
        except Exception as error:
            LOG.warning("Scan %s : %s", strategy, error)
            await self.dashboard(strategy, "status", f"🔴 **Scan {NAMES[strategy]} indisponible** · {error}")
            return
        if report["errors"]:
            await self.dashboard(strategy, "status",
                                 f"🔴 **Scan {NAMES[strategy]} incomplet**\n"
                                 + "\n".join(report["errors"])
                                 + "\nAucune nouvelle simulation créée ; les positions existantes restent suivies.")
            await self.update_strategy(strategy)
            return
        async with self.lock:
            positions_path = self.path(strategy, "positions")
            positions = load(positions_path)
            seen = {p["key"] for p in positions}
            posted = 0
            for row in rows[strategy]:
                if row["key"] in seen or sum(p["event_slug"] == row["event_slug"] for p in positions) >= 1:
                    continue
                try:
                    channel = await self.channel(strategy, "alerts")
                    # The strategy is recomputed at scan time from public source and live books.
                    message = await channel.send(format_signal(row), suppress_embeds=True)
                except discord.DiscordException as error:
                    LOG.warning("Alerte %s : %s", strategy, error)
                    break
                position = {**row, "id": secrets.token_hex(8), "status": "open",
                            "message_id": message.id, "accepted_at": datetime.now(timezone.utc).isoformat()}
                positions.append(position)
                save(positions_path, positions)
                seen.add(row["key"])
                posted += 1
            if strategy == "thresholds":
                detail = f"{report['total_markets']} lignes de total compatibles"
            else:
                detail = (f"{report['external_games']} match(s) dans l'API de cotes · "
                          f"{report['matched_games']} correspondance(s) · "
                          f"{report['fresh_consensus']} consensus récent(s)")
            await self.dashboard(strategy, "status",
                                 f"🟢 **{NAMES[strategy]} actif**\nDernier contrôle : "
                                 f"<t:{int(datetime.now(timezone.utc).timestamp())}:R>\n"
                                 f"{report['events']} match(s) Polymarket examiné(s) · {detail}.\n"
                                 f"{len(rows[strategy])} signal(s) retenu(s) · "
                                 f"{posted} nouvelle(s) simulation(s) fictive(s).")
            await self.update_strategy(strategy, positions)

    async def update_strategy(self, strategy: str, positions: list[dict] | None = None):
        if not self.enabled(strategy):
            return
        path = self.path(strategy, "positions")
        positions = positions if positions is not None else load(path)
        if any(p["status"] in {"open", "awaiting_resolution"} for p in positions):
            await asyncio.to_thread(resolve, positions)
            for position in positions:
                if position["status"] == "open":
                    try:
                        position["exit_quote"] = await asyncio.to_thread(sell_quote, position)
                    except Exception as error:
                        LOG.warning("Prix de sortie %s : %s", strategy, error)
                        position["exit_quote"] = {"available": False}
            save(path, positions)
        closable = [p for p in positions if p["status"] == "open"
                    and (p.get("exit_quote") or {}).get("available")]
        await self.dashboard(strategy, "positions", format_positions(strategy, positions),
                             CloseView(self, strategy, closable) if closable else None)
        await self.dashboard(strategy, "bilan", format_bilan(strategy, positions))

    def allowed(self, interaction: discord.Interaction, strategy: str) -> bool:
        return (interaction.user.id == self.bot.owner_id
                and interaction.channel_id == self.channels[strategy]["positions"])

    async def preview_close(self, interaction: discord.Interaction, strategy: str, position_id: str):
        if not self.allowed(interaction, strategy):
            await interaction.response.send_message("Commande réservée au propriétaire.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.lock:
            positions = load(self.path(strategy, "positions"))
            await asyncio.to_thread(resolve, positions)
            position = next((p for p in positions if p["id"] == position_id and p["status"] == "open"), None)
            if not position:
                await interaction.followup.send("Position déjà terminée ou en attente du résultat officiel.", ephemeral=True)
                await self.update_strategy(strategy, positions)
                return
            try:
                quote = await asyncio.to_thread(sell_quote, position)
            except Exception as error:
                LOG.warning("Clôture %s : %s", strategy, error)
                quote = {"available": False}
            position["exit_quote"] = quote
            save(self.path(strategy, "positions"), positions)
            await self.update_strategy(strategy, positions)
            if not quote.get("available"):
                await interaction.followup.send("Vente fictive impossible au carnet actuel.", ephemeral=True)
                return
            await interaction.followup.send(
                f"**Prévisualisation · {position['event_title']}**\n"
                f"Montant récupérable **{quote['proceeds_usd']:.2f} $** · "
                f"résultat **{money(quote['pnl_usd'])}**. Le carnet sera revérifié.",
                view=ConfirmView(self, strategy, position_id, quote["proceeds_usd"]), ephemeral=True)

    async def confirm_close(self, interaction: discord.Interaction, strategy: str,
                            position_id: str, previous_proceeds: float):
        if not self.allowed(interaction, strategy):
            await interaction.response.send_message("Commande réservée au propriétaire.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.lock:
            positions = load(self.path(strategy, "positions"))
            await asyncio.to_thread(resolve, positions)
            position = next((p for p in positions if p["id"] == position_id and p["status"] == "open"), None)
            if not position:
                await interaction.followup.send("Position déjà terminée ou en attente du résultat officiel.", ephemeral=True)
                await self.update_strategy(strategy, positions)
                return
            try:
                quote = await asyncio.to_thread(sell_quote, position)
            except Exception as error:
                LOG.warning("Confirmation %s : %s", strategy, error)
                quote = {"available": False}
            if not quote.get("available") or quote["proceeds_usd"] < previous_proceeds * 0.95:
                position["exit_quote"] = quote
                save(self.path(strategy, "positions"), positions)
                await self.update_strategy(strategy, positions)
                await interaction.followup.send("Carnet insuffisant ou prix en baisse de plus de 5 % : position conservée.", ephemeral=True)
                return
            position.update(status="closed", exit_quote=quote, closed_at=datetime.now(timezone.utc).isoformat(),
                            paper_pnl_usd=quote["pnl_usd"])
            save(self.path(strategy, "positions"), positions)
            await self.update_strategy(strategy, positions)
            await interaction.followup.send(f"🔒 Vente fictive enregistrée : **{money(quote['pnl_usd'])}**. "
                                            "Aucun ordre réel envoyé.", ephemeral=True)

    @tasks.loop(minutes=30)
    async def threshold_loop(self):
        await self.run_strategy("thresholds")

    @tasks.loop(hours=2)
    async def odds_loop(self):
        await self.run_strategy("nba_odds")

    @tasks.loop(minutes=2)
    async def position_loop(self):
        for strategy in NAMES:
            if self.enabled(strategy):
                async with self.lock:
                    await self.update_strategy(strategy)

    @threshold_loop.before_loop
    @odds_loop.before_loop
    @position_loop.before_loop
    async def before_loop(self):
        await self.bot.wait_until_ready()

    def start(self):
        for strategy in NAMES:
            saved_path = self.path(strategy, "positions_message")
            if saved_path.exists():
                saved = json.loads(saved_path.read_text(encoding="utf-8"))
                closable = [p for p in load(self.path(strategy, "positions")) if p["status"] == "open"
                            and (p.get("exit_quote") or {}).get("available")]
                if saved.get("message_id") and closable:
                    self.bot.add_view(CloseView(self, strategy, closable), message_id=saved["message_id"])
        self.threshold_loop.start()
        self.odds_loop.start()
        self.position_loop.start()
