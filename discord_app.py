"""Discord decisions and results for the read-only weather paper simulator."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import secrets
from datetime import datetime, timezone
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import tasks

import weather_scan as scanner


LOG = logging.getLogger(__name__)


def load_alerts(path: Path) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []


def save_alerts(path: Path, alerts: list[dict]):
    scanner.save_positions(path, alerts)


def alert_key(row: dict) -> tuple[str, str, str]:
    return row["city"], row["date"], row["condition_id"]


def make_position(row: dict, alert_id: str, now: datetime) -> dict:
    ask = float(row["no_ask"])
    stake = float(row["paper_stake_usd"])
    cost = ask + scanner.FEE_BUFFER
    if not row["candidate"] or cost <= 0 or cost >= 1:
        raise ValueError("Signal devenu invalide")
    return {
        "alert_id": alert_id, "city": row["city"], "date": row["date"],
        "market": row["market"], "event_slug": row["event_slug"],
        "market_slug": row["market_slug"], "condition_id": row["condition_id"],
        "no_outcome_index": row["no_outcome_index"],
        "status": "open", "accepted_at": now.isoformat(),
        "no_ask": ask, "entry_cost_per_share": cost,
        "stake_usd": stake, "shares": round(stake / cost, 8),
        "fee_buffer_per_share": scanner.FEE_BUFFER,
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
        peak = latest.get("hours_to_forecast_peak")
        if peak is None or not 1 <= peak <= 12:
            return "Le créneau météo prévu n'est plus dans la fenêtre de suivi."
        return (f"L'écart estimé est maintenant de {latest['edge_raw']:.0%}, "
                f"sous le seuil de {scanner.MIN_MARGIN:.0%}.")
    return None


def open_alerts(alerts: list[dict]) -> list[dict]:
    return [alert for alert in alerts if alert["status"] not in {"expired", "unavailable"}]


def format_alert(row: dict) -> str:
    return (
        f"**Signal météo à examiner · {row['city'].title()} · {row['date']}**\n"
        f"Proposition fictive : **NO sur {row['market']}**, mise **{row['paper_stake_usd']:.2f} $**.\n"
        f"Station {row['station']} · maximum observé {row['observed_max_c']:.1f} °C "
        f"({row['observations']} relevés) · pic prévu dans {row['hours_to_forecast_peak']:.1f} h.\n"
        f"Prix vendeur NO {row['no_ask']:.3f} $ · probabilité NO estimée {row['p_no_raw']:.0%} "
        f"· écart indicatif {row['edge_raw']:.0%} après réserve de {scanner.FEE_BUFFER:.2f} $/part.\n"
        "Modèle expérimental, risque de prévision et de liquidité. Le prix sera revérifié au clic.\n"
        f"[Voir le marché]({row['url']}) · **Aucun ordre réel.**"
    )


def format_result(position: dict, total_pnl: float) -> str:
    pnl = position["paper_pnl_usd"]
    verb = "gagné" if position["no_won"] else "perdu"
    return (
        f"**Résultat de simulation · {position['city'].title()} · {position['date']}**\n"
        f"NO sur {position['market']} : {verb}. Mise fictive {position['stake_usd']:.2f} $, "
        f"résultat **{pnl:+.2f} $**. Cumul réglé **{total_pnl:+.2f} $**.\n"
        "Calcul sur le résultat officiel du contrat ; aucun pari réel."
    )


class DecisionButton(discord.ui.Button):
    def __init__(self, app: "PaperDiscordBot", alert_id: str, action: str):
        super().__init__(
            label="Simuler" if action == "accept" else "Passer",
            style=discord.ButtonStyle.success if action == "accept" else discord.ButtonStyle.secondary,
            custom_id=f"paper:{action}:{alert_id}",
        )
        self.app = app
        self.alert_id = alert_id
        self.action = action

    async def callback(self, interaction: discord.Interaction):
        await self.app.handle_decision(interaction, self.alert_id, self.action)


class DecisionView(discord.ui.View):
    def __init__(self, app: "PaperDiscordBot", alert_id: str):
        super().__init__(timeout=None)
        self.add_item(DecisionButton(app, alert_id, "accept"))
        self.add_item(DecisionButton(app, alert_id, "pass"))


class PaperDiscordBot(discord.Client):
    def __init__(self, channel_id: int | None, owner_id: int | None, cities: list[str], sigma: float, data_dir: Path):
        super().__init__(intents=discord.Intents.default())
        self.tree = app_commands.CommandTree(self)
        self.channel_id = channel_id
        self.owner_id = owner_id
        self.cities = cities
        self.sigma = sigma
        self.data_dir = data_dir
        self.alerts_path = data_dir / "pending_alerts.json"
        self.positions_path = data_dir / "paper_positions.json"
        self.decision_lock = asyncio.Lock()
        self.ready_notified = False

    async def setup_hook(self):
        if self.owner_id is None:
            owner = (await self.application_info()).owner
            if not isinstance(owner, discord.User):
                raise RuntimeError("Propriétaire Discord introuvable ; définir DISCORD_OWNER_USER_ID")
            self.owner_id = owner.id
        if self.channel_id is None:
            await self.channel()
        for alert in load_alerts(self.alerts_path):
            if alert["status"] == "pending":
                self.add_view(DecisionView(self, alert["id"]), message_id=alert["message_id"])
        await self.tree.sync()  # Removes the former bot's global trading commands.
        self.monitor.start()

    async def on_ready(self):
        if self.ready_notified:
            return
        self.ready_notified = True
        try:
            await (await self.channel()).send(
                "**Suivi météo en simulation actif.** Je vérifie les marchés toutes les 30 minutes. "
                "Les propositions auront les boutons Simuler et Passer ; aucun ordre réel n'est placé."
            )
        except discord.DiscordException as error:
            LOG.warning("Message de démarrage Discord non envoyé : %s", error)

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
            if action == "pass":
                alert["status"] = "passed"
                save_alerts(self.alerts_path, alerts)
                await interaction.response.edit_message(content=format_alert(row) + "\n**Choix : passé.**", view=None)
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
                await interaction.message.edit(content=format_alert(row) + f"\n**Signal expiré : {reason}**", view=None)
                await interaction.followup.send(reason + " Aucune simulation créée.", ephemeral=True)
                return
            positions = scanner.load_positions(self.positions_path)
            reason = capacity_reason(positions, latest)
            if reason:
                alert["status"] = "unavailable"
                save_alerts(self.alerts_path, alerts)
                await interaction.message.edit(content=format_alert(row) + f"\n**Indisponible : {reason}**", view=None)
                await interaction.followup.send(reason, ephemeral=True)
                return
            position = make_position(latest, alert_id, now)
            positions.append(position)
            scanner.save_positions(self.positions_path, positions)
            alert["status"] = "accepted"
            save_alerts(self.alerts_path, alerts)
            await interaction.message.edit(
                content=format_alert(row) + f"\n**Simulation acceptée** au prix NO actualisé {latest['no_ask']:.3f} $ "
                f"(+ réserve {scanner.FEE_BUFFER:.2f} $/part). Mise fictive {position['stake_usd']:.2f} $.",
                view=None,
            )
            await interaction.followup.send("Simulation enregistrée. Je t'enverrai le gain ou la perte après résolution.", ephemeral=True)

    @tasks.loop(minutes=30)
    async def monitor(self):
        try:
            channel = await self.channel()
        except discord.DiscordException as error:
            LOG.warning("Salon Discord indisponible : %s", error)
            return
        try:
            rows = await asyncio.to_thread(scanner.run_once, self.cities, self.sigma, self.data_dir)
        except Exception as error:
            LOG.warning("Scan météo : %s", error)
            rows = []
        async with self.decision_lock:
            alerts = load_alerts(self.alerts_path)
            active_alerts = open_alerts(alerts)
            seen = {alert_key(a["row"]) for a in active_alerts}
            for row in sorted((r for r in rows if r["candidate"]), key=lambda r: r["edge_raw"], reverse=True):
                if alert_key(row) in seen:
                    continue
                same_day = [a for a in active_alerts if a["row"]["date"] == row["date"]]
                if len(same_day) >= 3 or any(a["row"]["city"] == row["city"] for a in same_day):
                    continue
                alert_id = secrets.token_hex(8)
                try:
                    message = await channel.send(format_alert(row), view=DecisionView(self, alert_id))
                except discord.DiscordException as error:
                    LOG.warning("Alerte Discord non envoyée : %s", error)
                    break
                alerts.append({"id": alert_id, "row": row, "message_id": message.id, "status": "pending"})
                active_alerts.append(alerts[-1])
                seen.add(alert_key(row))
                save_alerts(self.alerts_path, alerts)

            positions = scanner.load_positions(self.positions_path)
            await asyncio.to_thread(scanner.resolve_positions, positions)
            if positions:
                scanner.save_positions(self.positions_path, positions)
            total = sum(p.get("paper_pnl_usd", 0) for p in positions if p["status"] == "settled")
            for position in positions:
                if position["status"] == "settled" and not position.get("result_notified"):
                    try:
                        await channel.send(format_result(position, total))
                    except discord.DiscordException as error:
                        LOG.warning("Résultat Discord non envoyé : %s", error)
                        continue
                    position["result_notified"] = True
                    scanner.save_positions(self.positions_path, positions)

    @monitor.before_loop
    async def before_monitor(self):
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
    owner_id = os.environ.get("DISCORD_OWNER_USER_ID")
    if not token:
        parser.error("DISCORD_BOT_TOKEN ou DISCORD_TOKEN est requis")
    try:
        channel_id = int(channel_id) if channel_id else None
        owner_id = int(owner_id) if owner_id else None
    except ValueError:
        parser.error("Les identifiants Discord doivent être numériques")
    logging.basicConfig(level=logging.INFO)
    PaperDiscordBot(channel_id, owner_id, args.cities, args.sigma, args.data_dir).run(token)


if __name__ == "__main__":
    main()
