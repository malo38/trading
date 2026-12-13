"""Discord controls for user-declared weather trades; never places an order."""

from __future__ import annotations

from decimal import Decimal

import discord

from position_tracking import holding
from weather_alert_card import number


class EntryModal(discord.ui.Modal):
    def __init__(self, app, alert_id: str):
        super().__init__(title="J'ai pris cette position")
        self.app = app
        self.alert_id = alert_id
        self.amount = discord.ui.TextInput(label="Total payé, frais compris (USDC)",
                                           placeholder="Ex. 5", max_length=15)
        self.price = discord.ui.TextInput(label="Prix moyen payé (centimes)",
                                          placeholder="Ex. 33,5", max_length=15)
        self.shares = discord.ui.TextInput(label="Parts reçues (facultatif)", placeholder="Ex. 14,87",
                                            max_length=20, required=False)
        self.add_item(self.amount)
        self.add_item(self.price)
        self.add_item(self.shares)

    async def on_submit(self, interaction: discord.Interaction):
        await self.app.register_taken(interaction, self.alert_id,
                                      str(self.amount.value), str(self.price.value), str(self.shares.value))


class SaleModal(discord.ui.Modal):
    def __init__(self, app, position, partial):
        super().__init__(title="J’ai vendu une partie" if partial else "J’ai vendu / encaissé")
        self.app = app
        self.position_id = position["id"]
        self.revision = len(position.get("partial_sales", []))
        self.quantity = None
        if partial:
            self.quantity = discord.ui.TextInput(label="Parts vendues ou % des parts restantes",
                                                placeholder="Ex. 2,5 ou 50 %", max_length=20)
            self.add_item(self.quantity)
        self.proceeds = discord.ui.TextInput(label="Net récupéré pour cette vente (USDC)",
                                            placeholder="Ex. 1,20", max_length=15)
        self.add_item(self.proceeds)

    async def on_submit(self, interaction):
        quantity = self.quantity.value if self.quantity is not None else None
        await self.app.register_sale(interaction, self.position_id, quantity, self.proceeds.value, self.revision)


class PriceWatchModal(discord.ui.Modal):
    def __init__(self, app, alert_id, current):
        super().__init__(title="Préviens-moi à ce prix")
        self.app = app
        self.alert_id = alert_id
        self.price = discord.ui.TextInput(label="Prix maximum en ¢ · 0 pour annuler",
                                          default=number(Decimal(current) * 100) if current else None,
                                          placeholder="Ex. 45 ou 45,5", max_length=12)
        self.add_item(self.price)

    async def on_submit(self, interaction):
        await self.app.register_price_watch(interaction, self.alert_id, self.price.value)


def alert_summary(state: dict, alert_id: str, user_id: int) -> str:
    lines = []
    alert = state.get("alerts", {}).get(alert_id)
    if alert:
        result = {True: "juste", False: "manquée", None: "en attente du règlement"}
        lines.append(f"**{alert['city']} · {alert['side']} sur {alert['market_title']}** — "
                     f"{result[alert.get('won')]}")
        if alert.get("quoted_price") is not None:
            price = Decimal(alert["quoted_price"]) * 100
            lines.append(f"Prix moyen à l’alerte pour 5 USDC : {price:.2f} ¢ par part.")
        else:
            lines.append("Prix à l’alerte non archivé.")
        if "price_limit" in alert:
            lines.append(f"À l’envoi : {Decimal(alert['probability']) * 100:.0f} % "
                         f"({'scénarios météo' if alert['members'] else 'si le relevé reste valable'}), "
                         f"prix limite {Decimal(alert['price_limit']) * 100:.2f} ¢.")
    lines.append("\n**Toutes les alertes envoyées**")
    for kind, label in (("confirmed", "Relevés"), ("forecast", "Prévisions")):
        alerts = [a for a in state.get("alerts", {}).values() if a.get("message_id") and a["kind"] == kind]
        wins = sum(a.get("won") is True for a in alerts)
        losses = sum(a.get("won") is False for a in alerts)
        lines.append(f"{label} · Réussites : {wins} · Échecs : {losses} · En attente : {len(alerts) - wins - losses}")
    sales = 0
    net = Decimal(0)
    for position in state.get("positions", {}).values():
        if position["owner_id"] != user_id:
            continue
        partials = position.get("partial_sales", [])
        sales += len(partials)
        if position["status"] == "closed":
            sales += 1
            net += Decimal(position["actual_proceeds_usdc"]) - Decimal(position["amount_usdc"])
        elif partials:
            net += holding(position).realized
    if sales:
        lines.append(f"\n**Tes ventes déclarées ({sales})** · Résultat total : **{net:+.2f} USDC**")
    else:
        lines.append("\nTu n’as encore déclaré aucune vente.")
    return "\n".join(lines)


class AlertView(discord.ui.View):
    def __init__(self, app, alert_id: str, *, receipt=False):
        super().__init__(timeout=900 if receipt else None)
        self.app = app
        self.alert_id = alert_id
        stats = discord.ui.Button(label="Bilan", custom_id=f"weather:stats:{alert_id}")
        stats.callback = self.stats
        if receipt:
            self.add_item(stats)
            return
        take = discord.ui.Button(label="Oui, je l'ai prise", style=discord.ButtonStyle.success,
                                 custom_id=f"weather:take:{alert_id}")
        skip = discord.ui.Button(label="Non, je passe", style=discord.ButtonStyle.secondary,
                                 custom_id=f"weather:skip:{alert_id}")
        take.callback = self.take
        skip.callback = self.skip
        self.add_item(take)
        self.add_item(skip)
        self.add_item(stats)
        estimate = discord.ui.Button(label="Chances et prix max", custom_id=f"weather:estimate:{alert_id}")
        estimate.callback = self.estimate
        self.add_item(estimate)
        watch = discord.ui.Button(label="Préviens-moi à ce prix", emoji="🔔", custom_id=f"weather:watch:{alert_id}")
        watch.callback = self.watch
        self.add_item(watch)

    async def take(self, interaction: discord.Interaction):
        alert = self.app.state.get("alerts", {}).get(self.alert_id)
        if alert is None or "dismissal" in alert:
            await interaction.response.send_message("Cette alerte n'est plus suivie.", ephemeral=True)
            return
        await interaction.response.send_modal(EntryModal(self.app, self.alert_id))

    async def watch(self, interaction):
        alert = self.app.state.get("alerts", {}).get(self.alert_id)
        if not alert:
            await interaction.response.send_message("Alerte introuvable.", ephemeral=True)
            return
        key = f"{interaction.user.id}:{alert['token']}"
        watch = self.app.state.get("price_watches", {}).get(key, {})
        await interaction.response.send_modal(PriceWatchModal(self.app, self.alert_id, watch.get("target")))

    async def estimate(self, interaction: discord.Interaction):
        await self.app.show_estimate(interaction, self.alert_id)

    async def stats(self, interaction: discord.Interaction):
        summary = alert_summary(self.app.state, self.alert_id, interaction.user.id)
        await interaction.response.send_message(summary, ephemeral=True)

    async def skip(self, interaction: discord.Interaction):
        await self.app.register_skipped(interaction, self.alert_id)


class PositionView(discord.ui.View):
    def __init__(self, app, position_id: str):
        super().__init__(timeout=None)
        close = discord.ui.Button(label="J'ai vendu / encaissé", style=discord.ButtonStyle.primary,
                                   custom_id=f"weather:close:{position_id}")
        close.callback = self.close
        self.add_item(close)
        partial = discord.ui.Button(label="J’ai vendu une partie", custom_id=f"weather:partial:{position_id}")
        partial.callback = self.partial
        self.add_item(partial)
        self.app = app
        self.position_id = position_id

    async def partial(self, interaction):
        await self.open_sale(interaction, partial=True)

    async def close(self, interaction):
        await self.open_sale(interaction, partial=False)

    async def open_sale(self, interaction, partial):
        position = self.app.state.get("positions", {}).get(self.position_id)
        if position is None or position["status"] != "open":
            await interaction.response.send_message("Cette position est déjà clôturée.", ephemeral=True)
            return
        if position["owner_id"] != interaction.user.id:
            await interaction.response.send_message("Seule la personne qui suit cette position peut la clôturer.", ephemeral=True)
            return
        await interaction.response.send_modal(SaleModal(self.app, position, partial))
