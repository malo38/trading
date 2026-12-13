"""Discord controls for user-declared weather trades; never places an order."""

from __future__ import annotations

import discord


class EntryModal(discord.ui.Modal):
    def __init__(self, app, alert_id: str):
        super().__init__(title="J'ai pris cette position")
        self.app = app
        self.alert_id = alert_id
        self.amount = discord.ui.TextInput(label="Montant réellement investi (USDC)",
                                           placeholder="Ex. 5", max_length=15)
        self.price = discord.ui.TextInput(label="Prix moyen payé (centimes)",
                                          placeholder="Ex. 33,5", max_length=15)
        self.add_item(self.amount)
        self.add_item(self.price)

    async def on_submit(self, interaction: discord.Interaction):
        await self.app.register_taken(interaction, self.alert_id,
                                      str(self.amount.value), str(self.price.value))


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
        self.app = app
        self.alert_id = alert_id

    async def take(self, interaction: discord.Interaction):
        if self.alert_id not in self.app.state.get("alerts", {}):
            await interaction.response.send_message("Cette alerte n'est plus suivie.", ephemeral=True)
            return
        await interaction.response.send_modal(EntryModal(self.app, self.alert_id))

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
