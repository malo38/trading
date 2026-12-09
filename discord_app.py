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
    stake = float(row["paper_stake_usd"])
    shares = float(row["net_shares"])
    cost = float(row["effective_cost"])
    if not row["candidate"] or shares <= 0 or cost <= 0 or cost >= 1:
        raise ValueError("Signal devenu invalide")
    return {
        "alert_id": alert_id, "city": row["city"], "date": row["date"],
        "market": row["market"], "event_slug": row["event_slug"],
        "market_slug": row["market_slug"], "condition_id": row["condition_id"],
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
        peak = latest.get("hours_to_forecast_peak")
        if peak is None or not 1 <= peak <= 12:
            return "Le créneau météo prévu n'est plus dans la fenêtre de suivi."
        return (f"L'écart estimé est maintenant de {latest['edge_raw']:.0%}, "
                f"sous le seuil de {scanner.MIN_MARGIN:.0%}.")
    return None


def open_alerts(alerts: list[dict]) -> list[dict]:
    return [alert for alert in alerts if alert["status"] not in {"expired", "unavailable"}]


CITY_NAMES = {"london": "Londres", "tokyo": "Tokyo", "paris": "Paris",
              "madrid": "Madrid", "beijing": "Pékin", "buenos-aires": "Buenos Aires",
              "seoul": "Séoul (Incheon)", "amsterdam": "Amsterdam", "singapore": "Singapour"}


def city_name(city: str) -> str:
    return CITY_NAMES.get(city, city.title())


def format_alert(row: dict, status: str | None = None) -> str:
    extra = f"\n**{status}**" if status else ""
    effective_cost = row.get("effective_cost", row.get("no_ask", 0) + 0.02)
    return (
        f"🌤️ **{city_name(row['city'])} · {row['date']}**\n"
        f"**Scénario : NON à {row['market']}** · mise fictive **{row['paper_stake_usd']:.0f} $**\n"
        f"Prix avec frais : **{effective_cost:.3f} $/part** · chance estimée : **{row['p_no_raw']:.0%}**\n"
        f"Écart estimé : **+{row['edge_raw']:.0%}** · prix revérifié si tu cliques sur Simuler."
        f"{extra}"
    )


def format_details(row: dict) -> str:
    average_ask = row.get("average_ask", row["no_ask"])
    effective_cost = row.get("effective_cost", row["no_ask"] + 0.02)
    fee_usd = row.get("fee_usd", 0)
    return (
        f"**Détails · {city_name(row['city'])} · {row['date']}**\n"
        f"Station {row['station']} : maximum déjà observé {row['observed_max_c']:.1f} °C "
        f"sur {row['observations']} relevés. Pic prévu dans {row['hours_to_forecast_peak']:.1f} h.\n"
        f"NO {row['market']} · meilleure offre {row['no_ask']:.3f} $ · "
        f"prix moyen pour {row['paper_stake_usd']:.0f} $ : {average_ask:.3f} $.\n"
        f"Frais simulés : {fee_usd:.3f} $ en parts · prix effectif {effective_cost:.3f} $.\n"
        f"Probabilité modèle {row['p_no_raw']:.0%} · seuil du signal {scanner.MIN_MARGIN:.0%}. "
        "Prévision expérimentale, sans rentabilité démontrée. Aucun ordre réel."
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
    settled = [p for p in positions if p.get("status") == "settled"]
    open_count = sum(p.get("status") == "open" for p in positions)
    pnl = sum(float(p.get("paper_pnl_usd", 0)) for p in settled)
    unique = {}
    for alert in alerts:
        row = alert.get("row") or {}
        if "resolved_no" in alert and row.get("p_no_raw") is not None:
            unique.setdefault(row.get("condition_id"), alert)
    brier = (sum((float(a["row"]["p_no_raw"]) - float(a["resolved_no"])) ** 2
                 for a in unique.values()) / len(unique)) if unique else None
    score = f"{brier:.3f}" if brier is not None else "en attente de données"
    summary = (
        "📊 **Bilan météo · simulations uniquement**\n"
        f"Positions réglées : **{len(settled)}** · en cours : **{open_count}**\n"
        f"Gain/perte fictif : **{pnl:+.2f} $**\n"
        f"Signaux résolus pour évaluer la prévision : **{len(unique)}** · score de Brier : **{score}** "
        "(plus bas = mieux).\n"
        "Un petit échantillon ne prouve pas une stratégie rentable."
    )
    recent = sorted(settled, key=lambda p: p.get("settled_checked_at", ""), reverse=True)[:5]
    if recent:
        summary += "\n\n**Derniers résultats**"
        for position in recent:
            summary += (f"\n{'✅' if position.get('no_won') else '❌'} "
                        f"{city_name(position['city'])} · {position['date']} · "
                        f"{float(position['paper_pnl_usd']):+.2f} $")
    return summary


def format_positions(positions: list[dict]) -> str:
    pending = sorted(
        (p for p in positions if p.get("status") == "open"),
        key=lambda p: p.get("accepted_at", ""), reverse=True,
    )
    if not pending:
        return "📭 **Aucune simulation en cours.** Les résultats sont dans le salon bilan."
    total_stake = sum(float(p["stake_usd"]) for p in pending)
    lines = [f"📋 **{len(pending)} simulation(s) en cours** · mises fictives : **{total_stake:.2f} $**"]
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
    if len(pending) > 5:
        lines.append(f"\n{len(pending) - 5} autre(s) simulation(s) en cours.")
    lines.append("\nRésultat en attente de la résolution officielle. Aucun gain n'est encore acquis.")
    return "\n".join(lines)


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
                self.add_view(DecisionView(self, alert["id"], alert["row"].get("url")), message_id=alert["message_id"])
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

    async def upsert_dashboard(self, channel_id: int | None, path: Path, content: str, label: str):
        if channel_id is None:
            return
        try:
            channel = self.get_channel(channel_id) or await self.fetch_channel(channel_id)
            saved = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
            if saved.get("channel_id") == channel_id and saved.get("message_id"):
                try:
                    message = await channel.fetch_message(saved["message_id"])
                    await message.edit(content=content, suppress=True)
                    return
                except discord.NotFound:
                    pass
            message = await channel.send(content, suppress_embeds=True)
            scanner.save_positions(path, {"channel_id": channel_id, "message_id": message.id})
        except (discord.DiscordException, OSError, ValueError) as error:
            LOG.warning("Salon %s non mis à jour : %s", label, error)

    async def update_dashboards(self, positions: list[dict], alerts: list[dict]):
        await self.upsert_dashboard(self.positions_channel_id, self.positions_message_path,
                                    format_positions(positions), "positions")
        await self.upsert_dashboard(self.bilan_channel_id, self.bilan_message_path,
                                    format_bilan(positions, alerts), "bilan")

    async def update_status(self, errors: list[str], reason: str | None = None):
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
                    message = await channel.send(format_alert(row), view=DecisionView(self, alert_id, row.get("url")), suppress_embeds=True)
                except discord.DiscordException as error:
                    LOG.warning("Alerte Discord non envoyée : %s", error)
                    await self.update_status([], "Envoi des alertes impossible")
                    break
                alerts.append({"id": alert_id, "row": row, "message_id": message.id, "status": "pending"})
                active_alerts.append(alerts[-1])
                seen.add(alert_key(row))
                save_alerts(self.alerts_path, alerts)

            positions = scanner.load_positions(self.positions_path)
            await asyncio.to_thread(scanner.resolve_positions, positions)
            if positions:
                scanner.save_positions(self.positions_path, positions)
            await asyncio.to_thread(scanner.resolve_alerts, alerts)
            if alerts:
                save_alerts(self.alerts_path, alerts)
            await self.update_dashboards(positions, alerts)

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
