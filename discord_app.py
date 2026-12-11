"""Discord decisions and results for the read-only weather paper simulator."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import secrets
import urllib.error
from datetime import datetime, timezone
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import tasks

import weather_scan as scanner
import strategy_app


LOG = logging.getLogger(__name__)


def load_alerts(path: Path) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []


def save_alerts(path: Path, alerts: list[dict]):
    scanner.save_positions(path, alerts)


def alert_key(row: dict) -> tuple[str, str, str]:
    return row["city"], row["date"], row["condition_id"]


def make_position(row: dict, alert_id: str, now: datetime) -> dict:
    stake = float(row["paper_stake_usd"])
    shares = float(row["net_shares"])
    cost = float(row["effective_cost"])
    if not row["candidate"] or shares <= 0 or cost <= 0 or cost >= 1:
        raise ValueError("Signal devenu invalide")
    return {
        "alert_id": alert_id, "city": row["city"], "date": row["date"],
        "market": row["market"], "event_slug": row["event_slug"],
        "market_slug": row["market_slug"], "condition_id": row["condition_id"],
        "no_token_id": row.get("no_token_id"),
        "no_outcome_index": row["no_outcome_index"],
        "status": "open", "accepted_at": now.isoformat(),
        "no_ask": float(row["no_ask"]), "average_ask": float(row["average_ask"]),
        "entry_cost_per_share": cost, "fee_usd": float(row["fee_usd"]),
        "stake_usd": stake, "shares": shares,
    }


def capacity_reason(positions: list[dict], row: dict) -> str | None:
    today = [p for p in positions if p.get("date") == row["date"]]
    if any(p.get("city") == row["city"] for p in today):
        return "Une simulation existe déjà pour cette capitale aujourd'hui."
    if len(today) >= 3:
        return "La limite de trois simulations par jour est atteinte."
    return None


def recheck_reason(latest: dict | None, original: dict) -> str | None:
    if latest is None:
        return "Le marché ou son carnet est momentanément indisponible. Réessaie dans quelques minutes."
    if latest["date"] != original["date"]:
        return "La journée du marché est terminée."
    if not latest["candidate"]:
        return f"Signal écarté : {latest.get('signal_reason') or 'critères non remplis'}."
    return None


def open_alerts(alerts: list[dict]) -> list[dict]:
    return [alert for alert in alerts if alert["status"] not in {"expired", "unavailable"}]


CITY_NAMES = {"london": "Londres", "tokyo": "Tokyo", "paris": "Paris",
              "madrid": "Madrid", "beijing": "Pékin", "buenos-aires": "Buenos Aires",
              "seoul": "Séoul (Incheon)", "amsterdam": "Amsterdam", "singapore": "Singapour"}


def city_name(city: str) -> str:
    return CITY_NAMES.get(city, city.title())


def format_alert(row: dict, status: str | None = None) -> str:
    extra = f"\n**État : {status}**" if status else ""
    effective_cost = float(row.get("effective_cost", row.get("no_ask", 0)))
    stake = float(row["paper_stake_usd"])
    shares = float(row.get("net_shares") or stake / effective_cost)
    conservative = row.get("conservative_no", row.get("p_no_raw"))
    return (
        f"🌤️ **Signal météo · {city_name(row['city'])} · {row['date']}**\n"
        f"**Idée : NON à {row['market']}** · mise fictive **{stake:.0f} $**\n"
        f"Prix NON avec frais : **{effective_cost:.3f} $/part** · OUI affiché : **{row['market_yes_price']:.0%}**\n"
        f"Estimation prudente des modèles pour NON : **{conservative:.0%}** "
        f"(hypothèse non calibrée)\n"
        f"Si NON gagne : **+{shares - stake:.2f} $** ; sinon : **−{stake:.2f} $**.\n"
        f"Pourquoi ce signal : deux modèles proches, marge ≥ {scanner.MIN_MARGIN:.0%}, "
        f"carnet vérifié. [Voir le marché]({row['url']})."
        f"{extra}"
    )


def format_details(row: dict) -> str:
    average_ask = row.get("average_ask", row["no_ask"])
    effective_cost = row.get("effective_cost", row["no_ask"] + 0.02)
    fee_usd = row.get("fee_usd", 0)
    model_no = row.get("model_no") or {}
    models = ", ".join(f"{name} {value:.0%}" for name, value in model_no.items()) or "non disponible"
    return (
        f"**Détails · {city_name(row['city'])} · {row['date']}**\n"
        f"Station {row['station']} : maximum déjà observé {row['observed_max_c']:.1f} °C "
        f"sur {row['observations']} relevés. Pic prévu dans {row['hours_to_forecast_peak']:.1f} h.\n"
        f"NO {row['market']} · meilleure offre {row['no_ask']:.3f} $ · "
        f"prix moyen pour {row['paper_stake_usd']:.0f} $ : {average_ask:.3f} $.\n"
        f"Frais simulés inclus dans la mise : {fee_usd:.3f} $ · coût effectif {effective_cost:.3f} $/part.\n"
        f"Probabilité NON par modèle (incertitude élargie) : {models}. "
        f"Écart achat/vente : {row.get('spread', 0):.3f} $.\n"
        "Ces chiffres ne sont pas calibrés sur l'historique. La simulation peut perdre toute sa mise. Aucun ordre réel."
    )


def format_result(position: dict, total_pnl: float) -> str:
    pnl = position["paper_pnl_usd"]
    verb = "gagné" if position["no_won"] else "perdu"
    return (
        f"{'✅' if position['no_won'] else '❌'} **{city_name(position['city'])} · {position['date']} : {verb}**\n"
        f"NO {position['market']} · mise fictive {position['stake_usd']:.0f} $ · "
        f"résultat **{pnl:+.2f} $**\n"
        f"Cumul des simulations réglées : **{total_pnl:+.2f} $**."
    )


def format_bilan(positions: list[dict], alerts: list[dict]) -> str:
    settled = [p for p in positions if p.get("status") in {"settled", "closed"}]
    wins = sum(float(p.get("paper_pnl_usd", 0)) > 0 for p in settled)
    losses = sum(float(p.get("paper_pnl_usd", 0)) < 0 for p in settled)
    open_count = sum(p.get("status") == "open" for p in positions)
    waiting_count = sum(p.get("status") == "awaiting_resolution" for p in positions)
    pnl = sum(float(p.get("paper_pnl_usd", 0)) for p in settled)
    unique = {}
    for alert in alerts:
        row = alert.get("row") or {}
        if "resolved_no" in alert and row.get("p_no_raw") is not None:
            unique.setdefault(row.get("condition_id"), alert)
    brier = (sum((float(a["row"]["p_no_raw"]) - float(a["resolved_no"])) ** 2
                 for a in unique.values()) / len(unique)) if unique else None
    score = f"{brier:.3f}" if brier is not None else "à mesurer"
    summary = (
        "📊 **Bilan météo · simulations uniquement**\n"
        f"**Résultat fictif : {pnl:+.2f} $** sur {len(settled)} position(s) terminée(s) "
        f"({wins} gain(s), {losses} perte(s)).\n"
        f"Encore suivies : {open_count} négociable(s), {waiting_count} en attente du résultat officiel.\n"
        f"Prévisions vérifiées : {len(unique)} · erreur moyenne de probabilité : {score} "
        "(0 = parfaite, 1 = très mauvaise).\n"
        "Échantillon encore trop petit pour juger la stratégie."
    )
    recent = sorted(settled, key=lambda p: p.get("closed_at") or p.get("settled_checked_at", ""), reverse=True)[:5]
    if recent:
        summary += "\n\n**Derniers résultats**"
        for position in recent:
            summary += (f"\n{'🔒' if position['status'] == 'closed' else ('✅' if position.get('no_won') else '❌')} "
                        f"{city_name(position['city'])} · {position['date']} "
                        f"({'vente simulée' if position['status'] == 'closed' else 'résolution'}) · "
                        f"{float(position['paper_pnl_usd']):+.2f} $")
    return summary


def format_positions(positions: list[dict]) -> str:
    pending = sorted(
        (p for p in positions if p.get("status") in {"open", "awaiting_resolution"}),
        key=lambda p: p.get("accepted_at", ""), reverse=True,
    )
    if not pending:
        return "📭 **Aucune simulation en cours.** Les résultats sont dans le salon bilan."
    total_stake = sum(float(p["stake_usd"]) for p in pending)
    lines = [f"📋 **{len(pending)} simulation(s) sans résultat officiel** · mises fictives : **{total_stake:.2f} $**"]
    for position in pending[:5]:
        stake = float(position["stake_usd"])
        shares = float(position["shares"])
        cost = float(position.get("entry_cost_per_share") or stake / shares)
        win = shares - stake
        slug = position.get("event_slug")
        market_slug = position.get("market_slug")
        market_url = f"https://polymarket.com/event/{slug}"
        if market_slug:
            market_url += f"?marketSlug={market_slug}"
        lines.append(
            f"\n**{city_name(position['city'])} · {position['date']}** — NON à {position['market']}\n"
            f"Mise {stake:.2f} $ · entrée {cost:.3f} $/part · "
            f"si gagné **+{win:.2f} $**, sinon **−{stake:.2f} $** · [Marché]({market_url})"
        )
        if position["status"] == "awaiting_resolution":
            lines.append("Marché terminé · résolution officielle en attente. Vente fictive indisponible.")
            continue
        quote = position.get("exit_quote") or {}
        if quote.get("available"):
            stamp = int(datetime.fromisoformat(quote["quoted_at"]).timestamp())
            lines.append(
                f"OUI indicatif **{1 - float(position['no_ask']):.0%} → {quote['yes_indicative']:.0%}** · "
                f"NON vendeur **{quote['best_bid']:.3f} $/part** · "
                f"si clôturé : **{quote['proceeds_usd']:.2f} $ récupérés**, "
                f"**{quote['pnl_usd']:+.2f} $** net (frais estimés inclus) · <t:{stamp}:R>"
            )
        else:
            lines.append("Vente fictive impossible actuellement : aucun acheteur pour toute la position, ou carnet indisponible.")
    if len(pending) > 5:
        lines.append(f"\n{len(pending) - 5} autre(s) simulation(s) en cours.")
    lines.append("\nRésultat en attente de la résolution officielle. Aucun gain n'est encore acquis.")
    return "\n".join(lines)


def sell_fill(bids: list[dict], shares: float, fee_rate: float, min_order_size: float = 0) -> dict | None:
    """Estimate an immediate sale by walking bids for the whole position."""
    if shares <= 0 or shares < min_order_size or not 0 <= fee_rate <= 1:
        return None
    remaining = shares
    gross = fee = 0.0
    valid = []
    for level in bids:
        try:
            price, size = float(level["price"]), float(level["size"])
        except (KeyError, TypeError, ValueError):
            continue
        if 0 < price < 1 and size > 0:
            valid.append((price, size))
    if not valid:
        return None
    for price, size in sorted(valid, reverse=True):
        amount = min(remaining, size)
        gross += amount * price
        fee += amount * fee_rate * price * (1 - price)
        remaining -= amount
        if remaining <= 1e-8:
            break
    if remaining > 1e-8:
        return None
    return {"best_bid": max(price for price, _ in valid),
            "gross_usd": round(gross, 5), "fee_usd": round(fee, 5),
            "proceeds_usd": round(gross - fee, 5)}


def quote_exit(position: dict, token_id: str) -> dict:
    """Read public CLOB data only; never submit an order."""
    info = scanner.get_json(f"https://clob.polymarket.com/clob-markets/{position['condition_id']}")
    fee_config = info.get("fd")
    fee_rate = float(fee_config.get("r", 0)) if isinstance(fee_config, dict) else 0.0
    book = scanner.get_json(scanner.url("https://clob.polymarket.com/book", token_id=token_id))
    if book.get("market") != position["condition_id"]:
        raise ValueError("Le carnet ne correspond pas au marché suivi")
    fill = sell_fill(book.get("bids") or [], float(position["shares"]), fee_rate,
                     float(book.get("min_order_size") or 0))
    if not fill:
        return {"available": False, "quoted_at": datetime.now(timezone.utc).isoformat()}
    asks = [float(a["price"]) for a in book.get("asks") or []
            if a.get("price") is not None and 0 < float(a["price"]) < 1]
    no_mid = (fill["best_bid"] + min(asks)) / 2 if asks else fill["best_bid"]
    return {"available": True, **fill,
            "yes_indicative": round(1 - no_mid, 4),
            "pnl_usd": round(fill["proceeds_usd"] - float(position["stake_usd"]), 5),
            "quoted_at": datetime.now(timezone.utc).isoformat()}


class DecisionButton(discord.ui.Button):
    def __init__(self, app: "PaperDiscordBot", alert_id: str, action: str):
        super().__init__(
            label={"accept": "Simuler", "pass": "Passer", "detail": "Détails"}[action],
            style=discord.ButtonStyle.success if action == "accept" else discord.ButtonStyle.secondary,
            custom_id=f"paper:{action}:{alert_id}",
        )
        self.app = app
        self.alert_id = alert_id
        self.action = action

    async def callback(self, interaction: discord.Interaction):
        await self.app.handle_decision(interaction, self.alert_id, self.action)


class DecisionView(discord.ui.View):
    def __init__(self, app: "PaperDiscordBot", alert_id: str, url: str | None = None):
        super().__init__(timeout=None)
        self.add_item(DecisionButton(app, alert_id, "accept"))
        self.add_item(DecisionButton(app, alert_id, "pass"))
        self.add_item(DecisionButton(app, alert_id, "detail"))
        if url:
            self.add_item(discord.ui.Button(label="Marché", url=url))


class ClosePositionButton(discord.ui.Button):
    def __init__(self, app: "PaperDiscordBot", position: dict):
        super().__init__(label=f"Clore {city_name(position['city'])}",
                         style=discord.ButtonStyle.primary,
                         custom_id=f"paper:close:{position['alert_id']}")
        self.app = app
        self.alert_id = position["alert_id"]

    async def callback(self, interaction: discord.Interaction):
        await self.app.preview_close(interaction, self.alert_id)


class ClosePositionView(discord.ui.View):
    def __init__(self, app: "PaperDiscordBot", positions: list[dict]):
        super().__init__(timeout=None)
        for position in positions[:5]:
            self.add_item(ClosePositionButton(app, position))


class ConfirmCloseView(discord.ui.View):
    def __init__(self, app: "PaperDiscordBot", alert_id: str, preview_proceeds: float):
        super().__init__(timeout=60)
        self.app = app
        self.alert_id = alert_id
        self.preview_proceeds = preview_proceeds

    @discord.ui.button(label="Confirmer la clôture fictive", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.app.confirm_close(interaction, self.alert_id, self.preview_proceeds)

    @discord.ui.button(label="Garder la position", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content="Position conservée.", view=None)


class PaperDiscordBot(discord.Client):
    def __init__(self, channel_id: int | None, owner_id: int | None, cities: list[str], sigma: float,
                 data_dir: Path, status_channel_id: int | None = None,
                 positions_channel_id: int | None = None, bilan_channel_id: int | None = None):
        super().__init__(intents=discord.Intents.default())
        self.tree = app_commands.CommandTree(self)
        self.channel_id = channel_id
        self.status_channel_id = status_channel_id
        self.positions_channel_id = positions_channel_id
        self.bilan_channel_id = bilan_channel_id
        self.owner_id = owner_id
        self.cities = cities
        self.sigma = sigma
        self.data_dir = data_dir
        self.alerts_path = data_dir / "pending_alerts.json"
        self.positions_path = data_dir / "paper_positions.json"
        self.status_message_path = data_dir / "status_message.json"
        self.positions_message_path = data_dir / "positions_message.json"
        self.bilan_message_path = data_dir / "bilan_message.json"
        self.decision_lock = asyncio.Lock()
        self.strategy_manager = strategy_app.StrategyManager(self, data_dir)

    async def setup_hook(self):
        if self.owner_id is None:
            owner = (await self.application_info()).owner
            if not isinstance(owner, discord.User):
                raise RuntimeError("Propriétaire Discord introuvable ; définir DISCORD_OWNER_USER_ID")
            self.owner_id = owner.id
        if self.channel_id is None:
            await self.channel()
        # New weather signals are recorded automatically; old decision views are retired.
        if self.positions_message_path.exists():
            saved = json.loads(self.positions_message_path.read_text(encoding="utf-8"))
            pending = [p for p in scanner.load_positions(self.positions_path)
                       if p.get("status") == "open" and (p.get("exit_quote") or {}).get("available")]
            if saved.get("message_id") and pending:
                self.add_view(ClosePositionView(self, pending), message_id=saved["message_id"])
        @self.tree.command(name="bilan", description="Bilan des simulations météo")
        async def bilan(interaction: discord.Interaction):
            if interaction.user.id != self.owner_id or interaction.channel_id not in {self.channel_id, self.bilan_channel_id}:
                await interaction.response.send_message("Ce bilan est réservé au propriétaire.", ephemeral=True)
                return
            await interaction.response.send_message(
                format_bilan(scanner.load_positions(self.positions_path), load_alerts(self.alerts_path)),
                ephemeral=True,
            )
        @self.tree.command(name="positions", description="Voir les simulations météo en cours")
        async def positions(interaction: discord.Interaction):
            if interaction.user.id != self.owner_id or interaction.channel_id not in {self.channel_id, self.positions_channel_id}:
                await interaction.response.send_message("Ces positions sont réservées au propriétaire.", ephemeral=True)
                return
            await interaction.response.send_message(
                format_positions(scanner.load_positions(self.positions_path)), ephemeral=True,
                suppress_embeds=True,
            )
        await self.tree.sync()  # Removes the former bot's global trading commands.
        self.monitor.start()
        self.position_monitor.start()
        self.strategy_manager.start()

    async def upsert_dashboard(self, channel_id: int | None, path: Path, content: str, label: str,
                               view: discord.ui.View | None = None):
        if channel_id is None:
            return
        try:
            channel = self.get_channel(channel_id) or await self.fetch_channel(channel_id)
            saved = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
            if saved.get("channel_id") == channel_id and saved.get("message_id"):
                try:
                    message = await channel.fetch_message(saved["message_id"])
                    await message.edit(content=content, suppress=True, view=view)
                    return
                except discord.NotFound:
                    pass
            message = await channel.send(content, suppress_embeds=True, view=view)
            scanner.save_positions(path, {"channel_id": channel_id, "message_id": message.id})
        except (discord.DiscordException, OSError, ValueError) as error:
            LOG.warning("Salon %s non mis à jour : %s", label, error)

    async def update_dashboards(self, positions: list[dict], alerts: list[dict]):
        pending = sorted((p for p in positions if p.get("status") == "open"
                          and (p.get("exit_quote") or {}).get("available")),
                         key=lambda p: p.get("accepted_at", ""), reverse=True)
        await self.upsert_dashboard(self.positions_channel_id, self.positions_message_path,
                                    format_positions(positions), "positions",
                                    ClosePositionView(self, pending) if pending else None)
        await self.upsert_dashboard(self.bilan_channel_id, self.bilan_message_path,
                                    format_bilan(positions, alerts), "bilan")

    def token_for_position(self, position: dict, alerts: list[dict]) -> str | None:
        if position.get("no_token_id"):
            return str(position["no_token_id"])
        alert = next((a for a in alerts if a.get("id") == position.get("alert_id")), None)
        token = (alert or {}).get("row", {}).get("no_token_id")
        if token:
            position["no_token_id"] = str(token)
            return str(token)
        return None

    async def refresh_quotes(self, positions: list[dict], alerts: list[dict]):
        for position in positions:
            if position.get("status") != "open":
                continue
            token = self.token_for_position(position, alerts)
            if not token:
                position["exit_quote"] = {"available": False}
                continue
            try:
                position["exit_quote"] = await asyncio.to_thread(quote_exit, position, token)
            except Exception as error:
                if isinstance(error, urllib.error.HTTPError) and error.code == 404:
                    LOG.info("Carnet fermé ou indisponible pour %s", position.get("city"))
                else:
                    LOG.warning("Prix de sortie %s : %s", position.get("city"), error)
                position["exit_quote"] = {"available": False}

    async def preview_close(self, interaction: discord.Interaction, alert_id: str):
        if interaction.user.id != self.owner_id or interaction.channel_id != self.positions_channel_id:
            await interaction.response.send_message("Ce choix est réservé au propriétaire.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.decision_lock:
            positions = scanner.load_positions(self.positions_path)
            await asyncio.to_thread(scanner.resolve_positions, positions)
            await asyncio.to_thread(scanner.mark_ended_positions, positions)
            scanner.save_positions(self.positions_path, positions)
            position = next((p for p in positions if p.get("alert_id") == alert_id and p.get("status") == "open"), None)
            if not position:
                await self.update_dashboards(positions, load_alerts(self.alerts_path))
                await interaction.followup.send("Le marché est terminé ou la position est déjà réglée. Voir le bilan.", ephemeral=True)
                return
            alerts = load_alerts(self.alerts_path)
            token = self.token_for_position(position, alerts)
            if not token:
                await interaction.followup.send("Identifiant du contrat indisponible : clôture impossible.", ephemeral=True)
                return
            try:
                quote = await asyncio.to_thread(quote_exit, position, token)
            except Exception as error:
                LOG.warning("Prévisualisation de clôture : %s", error)
                quote = {"available": False}
            position["exit_quote"] = quote
            scanner.save_positions(self.positions_path, positions)
            await self.update_dashboards(positions, alerts)
            if not quote.get("available"):
                await interaction.followup.send("Pas assez d'acheteurs dans le carnet pour clore toute la position.", ephemeral=True)
                return
            await interaction.followup.send(
                f"**Clôture fictive · {city_name(position['city'])}**\n"
                f"Vente de {position['shares']:.2f} parts NON sur les offres d'achat.\n"
                f"Montant récupéré : **{quote['proceeds_usd']:.2f} $** · "
                f"gain/perte : **{quote['pnl_usd']:+.2f} $** après frais estimés.\n"
                "Le prix sera revérifié à la confirmation.",
                view=ConfirmCloseView(self, alert_id, quote["proceeds_usd"]), ephemeral=True)

    async def confirm_close(self, interaction: discord.Interaction, alert_id: str, preview_proceeds: float):
        if interaction.user.id != self.owner_id or interaction.channel_id != self.positions_channel_id:
            await interaction.response.send_message("Ce choix est réservé au propriétaire.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.decision_lock:
            positions = scanner.load_positions(self.positions_path)
            await asyncio.to_thread(scanner.resolve_positions, positions)
            await asyncio.to_thread(scanner.mark_ended_positions, positions)
            scanner.save_positions(self.positions_path, positions)
            position = next((p for p in positions if p.get("alert_id") == alert_id and p.get("status") == "open"), None)
            if not position:
                await self.update_dashboards(positions, load_alerts(self.alerts_path))
                await interaction.followup.send("Le marché est terminé ou la position est déjà réglée. Voir le bilan.", ephemeral=True)
                return
            alerts = load_alerts(self.alerts_path)
            token = self.token_for_position(position, alerts)
            if not token:
                await interaction.followup.send("Identifiant du contrat indisponible.", ephemeral=True)
                return
            try:
                await asyncio.to_thread(scanner.resolve_positions, [position])
                if position["status"] == "settled":
                    scanner.save_positions(self.positions_path, positions)
                    await self.update_dashboards(positions, alerts)
                    await interaction.followup.send("Le marché est déjà résolu : résultat officiel affiché au bilan.", ephemeral=True)
                    return
                quote = await asyncio.to_thread(quote_exit, position, token)
            except Exception as error:
                LOG.warning("Confirmation de clôture : %s", error)
                await interaction.followup.send("Prix ou résolution indisponible : position conservée.", ephemeral=True)
                return
            if not quote.get("available"):
                await interaction.followup.send("Liquidité insuffisante : position conservée.", ephemeral=True)
                return
            if quote["proceeds_usd"] < preview_proceeds * 0.95:
                position["exit_quote"] = quote
                scanner.save_positions(self.positions_path, positions)
                await self.update_dashboards(positions, alerts)
                await interaction.followup.send("Le montant récupérable a baissé de plus de 5 % : position conservée. Relance la clôture pour voir le nouveau prix.", ephemeral=True)
                return
            position.update(status="closed", closed_at=datetime.now(timezone.utc).isoformat(),
                            exit_quote=quote, paper_pnl_usd=quote["pnl_usd"],
                            exit_proceeds_usd=quote["proceeds_usd"])
            scanner.save_positions(self.positions_path, positions)
            await self.update_dashboards(positions, alerts)
            await interaction.followup.send(
                f"🔒 Position clôturée **en simulation** : {quote['proceeds_usd']:.2f} $ récupérés, "
                f"**{quote['pnl_usd']:+.2f} $**. Aucun ordre réel envoyé.", ephemeral=True)

    async def update_status(self, errors: list[str], reason: str | None = None,
                            scan_summary: str | None = None):
        if self.status_channel_id is None:
            return
        stamp = int(datetime.now(timezone.utc).timestamp())
        if reason:
            state = "🔴 **Scan indisponible**"
        elif errors:
            state = "🟠 **Fonctionnement partiel**"
        else:
            state = "🟢 **Fonctionnel**"
        details = f"\nProblème : {reason}" if reason else ""
        if errors:
            details += f"\nVilles non vérifiées : {', '.join(errors)}"
        if scan_summary:
            details += f"\n{scan_summary}"
        content = (f"{state}\nDernier contrôle : <t:{stamp}:F> (<t:{stamp}:R>)"
                   f"\nScan prévu toutes les 30 min · {len(self.cities)} villes suivies."
                   f"{details}\nSi le dernier contrôle date de plus de 45 min, le bot peut être arrêté.")
        try:
            channel = self.get_channel(self.status_channel_id) or await self.fetch_channel(self.status_channel_id)
            saved = json.loads(self.status_message_path.read_text()) if self.status_message_path.exists() else {}
            if saved.get("channel_id") == self.status_channel_id and saved.get("message_id"):
                try:
                    message = await channel.fetch_message(saved["message_id"])
                    await message.edit(content=content)
                    return
                except discord.NotFound:
                    pass
            message = await channel.send(content)
            scanner.save_positions(self.status_message_path,
                                   {"channel_id": self.status_channel_id, "message_id": message.id})
        except (discord.DiscordException, OSError, ValueError) as error:
            LOG.warning("Statut Discord non mis à jour : %s", error)

    async def channel(self):
        if self.channel_id is None:
            owner = await self.fetch_user(self.owner_id)
            direct_message = owner.dm_channel or await owner.create_dm()
            self.channel_id = direct_message.id
            return direct_message
        channel = self.get_channel(self.channel_id)
        return channel or await self.fetch_channel(self.channel_id)

    async def handle_decision(self, interaction: discord.Interaction, alert_id: str, action: str):
        if interaction.user.id != self.owner_id or interaction.channel_id != self.channel_id:
            await interaction.response.send_message("Ce choix est réservé au propriétaire du suivi.", ephemeral=True)
            return
        async with self.decision_lock:
            alerts = load_alerts(self.alerts_path)
            alert = next((a for a in alerts if a["id"] == alert_id), None)
            if not alert or alert["status"] != "pending":
                await interaction.response.send_message("Cette proposition a déjà été traitée.", ephemeral=True)
                return
            row = alert["row"]
            if action == "detail":
                await interaction.response.send_message(format_details(row), ephemeral=True)
                return
            if action == "pass":
                alert["status"] = "passed"
                save_alerts(self.alerts_path, alerts)
                await interaction.response.edit_message(content=format_alert(row, "Passé"), view=None)
                return

            await interaction.response.defer(ephemeral=True, thinking=True)
            now = datetime.now(timezone.utc)
            try:
                fresh = await asyncio.to_thread(scanner.analyze_city, row["city"], now, self.sigma)
                latest = next((r for r in fresh if r["condition_id"] == row["condition_id"]), None)
            except Exception as error:
                LOG.warning("Vérification du signal : %s", error)
                await interaction.followup.send("Prix ou météo indisponible : réessaie plus tard.", ephemeral=True)
                return
            reason = recheck_reason(latest, row)
            if latest is None:
                LOG.info("Revérification sans marché analysable pour %s %s", row["city"], row["market"])
                await interaction.followup.send(reason, ephemeral=True)
                return
            if reason:
                LOG.info("Signal écarté pour %s %s : %s", row["city"], row["market"], reason)
                alert["status"] = "expired"
                save_alerts(self.alerts_path, alerts)
                await interaction.message.edit(content=format_alert(row, "Signal expiré"), view=None)
                await interaction.followup.send(reason + " Aucune simulation créée.", ephemeral=True)
                return
            positions = scanner.load_positions(self.positions_path)
            reason = capacity_reason(positions, latest)
            if reason:
                alert["status"] = "unavailable"
                save_alerts(self.alerts_path, alerts)
                await interaction.message.edit(content=format_alert(row, "Indisponible"), view=None)
                await interaction.followup.send(reason, ephemeral=True)
                return
            position = make_position(latest, alert_id, now)
            positions.append(position)
            scanner.save_positions(self.positions_path, positions)
            alert["status"] = "accepted"
            save_alerts(self.alerts_path, alerts)
            await self.refresh_quotes(positions, alerts)
            scanner.save_positions(self.positions_path, positions)
            await self.update_dashboards(positions, alerts)
            await interaction.message.edit(
                content=format_alert(latest, "Simulation acceptée · suivi dans le salon positions"),
                view=None,
            )
            await interaction.followup.send(
                "Simulation enregistrée. Elle apparaît dans le salon positions ; le résultat ira dans le bilan.",
                ephemeral=True,
            )

    @tasks.loop(minutes=30)
    async def monitor(self):
        try:
            channel = await self.channel()
        except discord.DiscordException as error:
            LOG.warning("Salon Discord indisponible : %s", error)
            await self.update_status([], "Salon d'alertes indisponible")
            return
        scan_report = {}
        try:
            rows = await asyncio.to_thread(scanner.run_once, self.cities, self.sigma, self.data_dir,
                                           report=scan_report)
        except Exception as error:
            LOG.warning("Scan météo : %s", error)
            await self.update_status(scan_report.get("errors", []), "Aucun marché vérifiable")
            rows = []
        else:
            await self.update_status(scan_report.get("errors", []))
        async with self.decision_lock:
            alerts = load_alerts(self.alerts_path)
            for alert in alerts:
                if alert.get("status") == "pending":
                    alert["status"] = "expired"
                    try:
                        old = await channel.fetch_message(alert["message_id"])
                        await old.edit(content=format_alert(alert["row"], "Ancienne proposition expirée"), view=None)
                    except (discord.DiscordException, KeyError):
                        pass
            save_alerts(self.alerts_path, alerts)
            active_alerts = open_alerts(alerts)
            seen = {alert_key(a["row"]) for a in active_alerts}
            posted = 0
            for row in sorted((r for r in rows if r["candidate"]),
                              key=lambda r: r.get("edge_conservative") or r["edge_raw"], reverse=True):
                if alert_key(row) in seen:
                    continue
                positions = scanner.load_positions(self.positions_path)
                if capacity_reason(positions, row):
                    continue
                alert_id = secrets.token_hex(8)
                position = make_position(row, alert_id, datetime.now(timezone.utc))
                try:
                    message = await channel.send(
                        format_alert(row, "Simulation fictive ouverte automatiquement") + "\n" + format_details(row),
                        suppress_embeds=True)
                except discord.DiscordException as error:
                    LOG.warning("Alerte Discord non envoyée : %s", error)
                    await self.update_status([], "Envoi des alertes impossible")
                    break
                positions.append(position)
                scanner.save_positions(self.positions_path, positions)
                alerts.append({"id": alert_id, "row": row, "message_id": message.id, "status": "accepted"})
                active_alerts.append(alerts[-1])
                seen.add(alert_key(row))
                save_alerts(self.alerts_path, alerts)
                posted += 1

            if not scan_report.get("errors") or rows:
                summary = (f"Dernier scan : {len(rows)} tranches analysables, "
                           f"{sum(bool(r['candidate']) for r in rows)} signaux, "
                           f"{posted} nouvelle(s) simulation(s) fictive(s).")
                if not rows:
                    summary += " Aucun marché analysable dans la fenêtre de prix actuelle."
                elif not posted and any(r["candidate"] for r in rows):
                    summary += " Signaux déjà suivis ou limite de 3 simulations par date atteinte."
                await self.update_status(scan_report.get("errors", []), scan_summary=summary)

            positions = scanner.load_positions(self.positions_path)
            await asyncio.to_thread(scanner.resolve_positions, positions)
            await asyncio.to_thread(scanner.mark_ended_positions, positions)
            if positions:
                scanner.save_positions(self.positions_path, positions)
            await asyncio.to_thread(scanner.resolve_alerts, alerts)
            if alerts:
                save_alerts(self.alerts_path, alerts)
            await self.refresh_quotes(positions, alerts)
            if positions:
                scanner.save_positions(self.positions_path, positions)
            await self.update_dashboards(positions, alerts)

    @tasks.loop(minutes=2)
    async def position_monitor(self):
        async with self.decision_lock:
            positions = scanner.load_positions(self.positions_path)
            if not any(p.get("status") in {"open", "awaiting_resolution"} for p in positions):
                return
            alerts = load_alerts(self.alerts_path)
            await asyncio.to_thread(scanner.resolve_positions, positions)
            await asyncio.to_thread(scanner.mark_ended_positions, positions)
            await asyncio.to_thread(scanner.resolve_alerts, alerts)
            await self.refresh_quotes(positions, alerts)
            scanner.save_positions(self.positions_path, positions)
            save_alerts(self.alerts_path, alerts)
            await self.update_dashboards(positions, alerts)

    @monitor.before_loop
    async def before_monitor(self):
        await self.wait_until_ready()

    @position_monitor.before_loop
    async def before_position_monitor(self):
        await self.wait_until_ready()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cities", nargs="+", choices=sorted(scanner.CAPITALS), default=list(scanner.CAPITALS))
    parser.add_argument("--sigma", type=float, default=1.5)
    parser.add_argument("--data-dir", type=Path, default=Path(os.environ.get("DATA_DIR", Path(__file__).parent / "data")))
    args = parser.parse_args()
    if args.sigma <= 0:
        parser.error("--sigma doit être positif")
    token = os.environ.get("DISCORD_BOT_TOKEN") or os.environ.get("DISCORD_TOKEN")
    channel_id = os.environ.get("DISCORD_CHANNEL_ID")
    status_channel_id = os.environ.get("DISCORD_STATUS_CHANNEL_ID")
    positions_channel_id = os.environ.get("DISCORD_POSITIONS_CHANNEL_ID")
    bilan_channel_id = os.environ.get("DISCORD_BILAN_CHANNEL_ID")
    owner_id = os.environ.get("DISCORD_OWNER_USER_ID")
    if not token:
        parser.error("DISCORD_BOT_TOKEN ou DISCORD_TOKEN est requis")
    try:
        channel_id = int(channel_id) if channel_id else None
        status_channel_id = int(status_channel_id) if status_channel_id else None
        positions_channel_id = int(positions_channel_id) if positions_channel_id else None
        bilan_channel_id = int(bilan_channel_id) if bilan_channel_id else None
        owner_id = int(owner_id) if owner_id else None
    except ValueError:
        parser.error("Les identifiants Discord doivent être numériques")
    logging.basicConfig(level=logging.INFO)
    PaperDiscordBot(channel_id, owner_id, args.cities, args.sigma, args.data_dir, status_channel_id,
                    positions_channel_id, bilan_channel_id).run(token)


if __name__ == "__main__":
    main()
