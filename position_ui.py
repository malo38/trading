"""Discord controls for user-declared weather trades; never places an order."""

from __future__ import annotations

from decimal import Decimal

import discord

from weather_odds import market_label, net_result, price_label, winning_condition


class EntryModal(discord.ui.Modal):
    def __init__(self, app, alert_id: str):
        super().__init__(title="Enregistrer un achat déjà effectué")
        self.app = app
        self.alert_id = alert_id
        self.amount = discord.ui.TextInput(label="Total payé, frais compris (USDC)",
                                           placeholder="Le total débité, par exemple 5,00", max_length=15)
        self.price = discord.ui.TextInput(label="Prix moyen payé (centimes)",
                                          placeholder="Si tu as payé 0,335 USDC par part, écris 33,5", max_length=15)
        self.shares = discord.ui.TextInput(label="Parts reçues (facultatif)", placeholder="Laisse vide pour une estimation",
                                            max_length=20, required=False)
        self.add_item(self.amount)
        self.add_item(self.price)
        self.add_item(self.shares)

    async def on_submit(self, interaction: discord.Interaction):
        await self.app.register_taken(interaction, self.alert_id,
                                      str(self.amount.value), str(self.price.value), str(self.shares.value))


class CloseModal(discord.ui.Modal):
    def __init__(self, app, position_id: str):
        super().__init__(title="Enregistrer le résultat de tout le pari")
        self.app = app
        self.position_id = position_id
        self.proceeds = discord.ui.TextInput(label="Total encaissé après frais (USDC)",
                                             placeholder="Toute la vente ou le règlement. Si perdu, 0", max_length=15)
        self.add_item(self.proceeds)

    async def on_submit(self, interaction: discord.Interaction):
        await self.app.register_closed(interaction, self.position_id, str(self.proceeds.value))


def alert_summary(state: dict, alert_id: str, user_id: int) -> str:
    lines = []
    alert = state.get("alerts", {}).get(alert_id)
    if alert:
        result = {True: "Ce pari a gagné.", False: "Ce pari a perdu.",
                  None: "Le résultat officiel de ce pari est encore en attente."}
        lines.append(f"**{alert['city']} · {alert['side']} sur {market_label(alert['market_title'])}**")
        lines.append(result[alert.get("won")])
        if alert.get("quoted_price") is not None:
            price = price_label(Decimal(alert["quoted_price"]))
            line = f"À l’envoi, le prix moyen était de {price} par part"
            if "price_limit" in alert:
                line += f" pour une limite de {price_label(Decimal(alert['price_limit']))}"
            lines.append(line + ".")
    lines.append("\n**Toutes les alertes envoyées par le bot**")
    for kind, label in (("confirmed", "D’après les relevés"), ("forecast", "D’après les prévisions")):
        alerts = [a for a in state.get("alerts", {}).values() if a.get("message_id") and a["kind"] == kind]
        wins = sum(a.get("won") is True for a in alerts)
        losses = sum(a.get("won") is False for a in alerts)
        lines.append(f"{label} · {wins} gagnée{'s' if wins > 1 else ''}, "
                     f"{losses} perdue{'s' if losses > 1 else ''}, {len(alerts) - wins - losses} en attente.")
    lines.append("\n**Ton argent**")
    sales = [p for p in state.get("positions", {}).values()
             if p["owner_id"] == user_id and p["status"] == "closed"]
    if sales:
        net = sum(Decimal(p["actual_proceeds_usdc"]) - Decimal(p["amount_usdc"]) for p in sales)
        lines.append(f"Sur tes ventes et règlements enregistrés, ton résultat total est **{net_result(net)}**.")
    else:
        lines.append("Tu n’as encore enregistré aucune vente ni aucun règlement.")
    return "\n".join(lines)


class AlertView(discord.ui.View):
    def __init__(self, app, alert_id: str):
        super().__init__(timeout=None)
        take = discord.ui.Button(label="J’ai déjà acheté", style=discord.ButtonStyle.success,
                                 custom_id=f"weather:take:{alert_id}")
        skip = discord.ui.Button(label="Je passe", style=discord.ButtonStyle.secondary,
                                 custom_id=f"weather:skip:{alert_id}")
        take.callback = self.take
        skip.callback = self.skip
        self.add_item(take)
        self.add_item(skip)
        stats = discord.ui.Button(label="Bilan", custom_id=f"weather:stats:{alert_id}")
        stats.callback = self.stats
        self.add_item(stats)
        estimate = discord.ui.Button(label="Actualiser les chances et le prix", row=1, custom_id=f"weather:estimate:{alert_id}")
        estimate.callback = self.estimate
        self.add_item(estimate)
        help_button = discord.ui.Button(label="Comprendre ce pari", row=1, custom_id=f"weather:help:{alert_id}")
        help_button.callback = self.explain
        self.add_item(help_button)
        self.app = app
        self.alert_id = alert_id

    async def explain(self, interaction):
        alert = self.app.state.get("alerts", {}).get(self.alert_id)
        if not alert:
            await interaction.response.send_message("Cette alerte n’est plus disponible.", ephemeral=True)
            return
        title, side = alert["market_title"], alert["side"]
        lines = [f"**{alert['city']} · {side} sur {market_label(title)}**", winning_condition(title, side)]
        if alert.get("quoted_price") is not None:
            price = Decimal(alert["quoted_price"])
            unit_price = f"{price:.4f}".rstrip("0").rstrip(".").replace(".", ",")
            lines.append(f"Le prix moyen à l’envoi était de {price_label(price)} par part, "
                         f"soit environ {unit_price} USDC pour une part.")
        lines.extend(["Le marché utilise la température la plus élevée de la journée à la station officielle, "
                      "arrondie au degré. Elle peut encore monter après le dernier relevé.",
                      "**Lire le prix** · 100 ¢ valent 1 USDC. Une part gagnante rapporte 1 USDC au règlement. "
                      "Une part perdante vaut alors 0. Les 5 USDC servent à mesurer le prix disponible. Tu choisis ta mise.",
                      "**Utiliser les boutons** · Vérifie les prix actuels sur Polymarket. "
                      "« J’ai déjà acheté » enregistre un achat que tu as fait toi-même. "
                      "« Bilan » montre les résultats des alertes et de tes ventes."])
        original = alert.get("original_embed")
        await interaction.response.send_message("\n\n".join(lines),
                                                embed=discord.Embed.from_dict(original) if original else None,
                                                ephemeral=True)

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
        close = discord.ui.Button(label="Enregistrer ma vente ou mon règlement", style=discord.ButtonStyle.primary,
                                   custom_id=f"weather:close:{position_id}")
        close.callback = self.close
        self.add_item(close)
        help_button = discord.ui.Button(label="Comprendre ma fiche", custom_id=f"weather:position-help:{position_id}")
        help_button.callback = self.explain
        self.add_item(help_button)
        self.app = app
        self.position_id = position_id

    async def explain(self, interaction):
        position = self.app.state.get("positions", {}).get(self.position_id)
        if not position:
            await interaction.response.send_message("Cette fiche n’est plus disponible.", ephemeral=True)
            return
        source = ("Tu as indiqué le nombre de parts reçu." if position.get("shares_source") == "declared"
                  else "Le bot a estimé ton nombre de parts à partir de la mise et du prix que tu as indiqués.")
        await interaction.response.send_message(
            f"**Ta mise** est le total que tu as payé, frais compris. {source}\n\n"
            "**Revendre** signifie céder tes parts aux acheteurs disponibles. Le total récupéré comprend ta mise. "
            "Pour connaître ton bénéfice ou ta perte, le bot en retire ce que tu as payé. "
            "Le prix peut changer avant la vente.\n\n"
            "**Garder le pari** signifie attendre le résultat officiel. Chaque part vaut alors 1 USDC si ton pari gagne, "
            "ou 0 s’il perd. Enregistre le montant réellement reçu une fois toute la position vendue ou réglée.",
            ephemeral=True)

    async def close(self, interaction: discord.Interaction):
        position = self.app.state.get("positions", {}).get(self.position_id)
        if position is None or position["status"] != "open":
            await interaction.response.send_message("Cette position est déjà clôturée.", ephemeral=True)
            return
        if position["owner_id"] != interaction.user.id:
            await interaction.response.send_message("Seule la personne qui suit cette position peut la clôturer.", ephemeral=True)
            return
        await interaction.response.send_modal(CloseModal(self.app, self.position_id))
