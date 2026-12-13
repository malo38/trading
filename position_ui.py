"""Discord controls for user-declared weather trades; never places an order."""

from __future__ import annotations

from decimal import Decimal

import discord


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


class CloseModal(discord.ui.Modal):
    def __init__(self, app, position_id: str):
        super().__init__(title="J'ai vendu / encaissé")
        self.app = app
        self.position_id = position_id
        self.proceeds = discord.ui.TextInput(label="Montant réellement récupéré (USDC)",
                                             placeholder="Ex. 6,20", max_length=15)
        self.add_item(self.proceeds)

    async def on_submit(self, interaction: discord.Interaction):
        await self.app.register_closed(interaction, self.position_id, str(self.proceeds.value))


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
    sales = [p for p in state.get("positions", {}).values()
             if p["owner_id"] == user_id and p["status"] == "closed"]
    if sales:
        net = sum(Decimal(p["actual_proceeds_usdc"]) - Decimal(p["amount_usdc"]) for p in sales)
        lines.append(f"\n**Tes ventes déclarées ({len(sales)})** · Résultat total : **{net:+.2f} USDC**")
    else:
        lines.append("\nTu n’as encore déclaré aucune vente.")
    return "\n".join(lines)


class AlertView(discord.ui.View):
    def __init__(self, app, alert_id: str):
        super().__init__(timeout=None)
        take = discord.ui.Button(label="Oui, je l'ai prise", style=discord.ButtonStyle.success,
                                 custom_id=f"weather:take:{alert_id}")
        skip = discord.ui.Button(label="Non, je passe", style=discord.ButtonStyle.secondary,
                                 custom_id=f"weather:skip:{alert_id}")
        take.callback = self.take
        skip.callback = self.skip
        self.add_item(take)
        self.add_item(skip)
        stats = discord.ui.Button(label="Bilan", custom_id=f"weather:stats:{alert_id}")
        stats.callback = self.stats
        self.add_item(stats)
        estimate = discord.ui.Button(label="Chances et prix max", custom_id=f"weather:estimate:{alert_id}")
        estimate.callback = self.estimate
        self.add_item(estimate)
        self.app = app
        self.alert_id = alert_id

    async def take(self, interaction: discord.Interaction):
        if self.alert_id not in self.app.state.get("alerts", {}):
            await interaction.response.send_message("Cette alerte n'est plus suivie.", ephemeral=True)
            return
        await interaction.response.send_modal(EntryModal(self.app, self.alert_id))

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
        self.app = app
        self.position_id = position_id

    async def close(self, interaction: discord.Interaction):
        position = self.app.state.get("positions", {}).get(self.position_id)
        if position is None or position["status"] != "open":
            await interaction.response.send_message("Cette position est déjà clôturée.", ephemeral=True)
            return
        if position["owner_id"] != interaction.user.id:
            await interaction.response.send_message("Seule la personne qui suit cette position peut la clôturer.", ephemeral=True)
            return
        await interaction.response.send_modal(CloseModal(self.app, self.position_id))
