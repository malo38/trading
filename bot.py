import asyncio
import json
import os
import requests
import discord
from discord import app_commands
from discord.ext import tasks

# Le token est lu depuis une variable d'environnement (ne jamais l'écrire dans le code)
TOKEN = os.environ["DISCORD_TOKEN"]
API = "https://api.coingecko.com/api/v3"
SYMBOLES = {"eur": "€", "usd": "$"}
FICHIER_ALERTES = "alertes.json"

intents = discord.Intents.default()
client = discord.Client(intents=intents)
tree = app_commands.CommandTree(client)


# ---------- Alertes : sauvegarde dans un fichier ----------

def charger_alertes():
    try:
        with open(FICHIER_ALERTES, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def sauver_alertes():
    with open(FICHIER_ALERTES, "w", encoding="utf-8") as f:
        json.dump(alertes, f, ensure_ascii=False, indent=2)


alertes = charger_alertes()


# ---------- Appels à CoinGecko ----------

def get_price(crypto: str, devise: str):
    """Renvoie (prix, variation sur 24h en %) ou (None, None) si introuvable."""
    params = {
        "ids": crypto.lower(),
        "vs_currencies": devise,
        "include_24hr_change": "true",
    }
    r = requests.get(f"{API}/simple/price", params=params, timeout=10)
    r.raise_for_status()
    info = r.json().get(crypto.lower())
    if not info:
        return None, None
    return info.get(devise), info.get(f"{devise}_24h_change")


def get_prices_eur(ids: list):
    """Renvoie les prix en euros de plusieurs cryptos en une seule requête."""
    params = {"ids": ",".join(ids), "vs_currencies": "eur"}
    r = requests.get(f"{API}/simple/price", params=params, timeout=10)
    r.raise_for_status()
    return r.json()


def get_top(devise: str):
    params = {
        "vs_currency": devise,
        "order": "market_cap_desc",
        "per_page": 10,
        "page": 1,
    }
    r = requests.get(f"{API}/coins/markets", params=params, timeout=10)
    r.raise_for_status()
    return r.json()


def fleche(variation):
    if variation is None:
        return ""
    return f"📈 {variation:+.1f} % (24h)" if variation >= 0 else f"📉 {variation:+.1f} % (24h)"


DEVISES = [
    app_commands.Choice(name="Euro", value="eur"),
    app_commands.Choice(name="Dollar", value="usd"),
]


# ---------- Commandes ----------

@tree.command(name="prix", description="Affiche le prix d'une crypto")
@app_commands.describe(
    crypto="Nom de la crypto, ex : bitcoin, ethereum, solana",
    devise="Euro ou dollar (euro par défaut)",
)
@app_commands.choices(devise=DEVISES)
async def prix(
    interaction: discord.Interaction,
    crypto: str,
    devise: app_commands.Choice[str] = None,
):
    await interaction.response.defer()
    code = devise.value if devise else "eur"
    try:
        valeur, variation = await asyncio.to_thread(get_price, crypto, code)
    except requests.RequestException:
        await interaction.followup.send("Impossible de joindre CoinGecko, réessaie plus tard.")
        return
    if valeur is None:
        await interaction.followup.send(f"Crypto « {crypto} » introuvable. Essaie par ex. `bitcoin`.")
        return
    await interaction.followup.send(
        f"💰 **{crypto.lower()}** : {valeur:,.2f} {SYMBOLES[code]}  {fleche(variation)}"
    )


@tree.command(name="top", description="Affiche les 10 plus grosses cryptos")
@app_commands.describe(devise="Euro ou dollar (euro par défaut)")
@app_commands.choices(devise=DEVISES)
async def top(interaction: discord.Interaction, devise: app_commands.Choice[str] = None):
    await interaction.response.defer()
    code = devise.value if devise else "eur"
    try:
        coins = await asyncio.to_thread(get_top, code)
    except requests.RequestException:
        await interaction.followup.send("Impossible de joindre CoinGecko, réessaie plus tard.")
        return
    lignes = []
    for i, c in enumerate(coins, start=1):
        var = fleche(c.get("price_change_percentage_24h"))
        lignes.append(
            f"{i}. **{c['name']}** ({c['symbol'].upper()}) : "
            f"{c['current_price']:,.2f} {SYMBOLES[code]}  {var}"
        )
    await interaction.followup.send("🏆 **Top 10 des cryptos**\n" + "\n".join(lignes))


@tree.command(name="alerte", description="Sois prévenu quand une crypto atteint un prix (en euros)")
@app_commands.describe(
    crypto="Nom de la crypto, ex : bitcoin",
    seuil="Prix en euros à surveiller, ex : 60000",
)
async def alerte(interaction: discord.Interaction, crypto: str, seuil: float):
    await interaction.response.defer(ephemeral=True)
    crypto = crypto.lower()
    try:
        actuel, _ = await asyncio.to_thread(get_price, crypto, "eur")
    except requests.RequestException:
        await interaction.followup.send("Impossible de joindre CoinGecko, réessaie plus tard.", ephemeral=True)
        return
    if actuel is None:
        await interaction.followup.send(f"Crypto « {crypto} » introuvable. Essaie par ex. `bitcoin`.", ephemeral=True)
        return

    # Le sens est choisi automatiquement selon le prix actuel
    sens = "au-dessus" if seuil > actuel else "en-dessous"
    alertes.append(
        {
            "user_id": interaction.user.id,
            "channel_id": interaction.channel_id,
            "crypto": crypto,
            "seuil": seuil,
            "sens": sens,
        }
    )
    sauver_alertes()
    mot = "dépasse" if sens == "au-dessus" else "passe sous"
    await interaction.followup.send(
        f"🔔 Alerte créée : je te préviens dans ce salon quand **{crypto}** {mot} "
        f"**{seuil:,.2f} €** (prix actuel : {actuel:,.2f} €).",
        ephemeral=True,
    )


@tree.command(name="alertes", description="Liste tes alertes en cours")
async def liste_alertes(interaction: discord.Interaction):
    mes = [a for a in alertes if a["user_id"] == interaction.user.id]
    if not mes:
        await interaction.response.send_message("Tu n'as aucune alerte en cours.", ephemeral=True)
        return
    lignes = [
        f"• **{a['crypto']}** {a['sens']} de {a['seuil']:,.2f} €" for a in mes
    ]
    await interaction.response.send_message("🔔 **Tes alertes :**\n" + "\n".join(lignes), ephemeral=True)


@tree.command(name="annuler", description="Supprime toutes tes alertes")
async def annuler(interaction: discord.Interaction):
    avant = len(alertes)
    alertes[:] = [a for a in alertes if a["user_id"] != interaction.user.id]
    sauver_alertes()
    supprimees = avant - len(alertes)
    await interaction.response.send_message(f"🗑️ {supprimees} alerte(s) supprimée(s).", ephemeral=True)


# ---------- Vérification des alertes toutes les 60 secondes ----------

@tasks.loop(seconds=60)
async def verifier_alertes():
    if not alertes:
        return
    ids = sorted({a["crypto"] for a in alertes})
    try:
        data = await asyncio.to_thread(get_prices_eur, ids)
    except requests.RequestException:
        return  # on réessaiera à la prochaine minute

    declenchees = []
    for a in alertes:
        prix_actuel = data.get(a["crypto"], {}).get("eur")
        if prix_actuel is None:
            continue
        if a["sens"] == "au-dessus" and prix_actuel >= a["seuil"]:
            declenchees.append((a, prix_actuel))
        elif a["sens"] == "en-dessous" and prix_actuel <= a["seuil"]:
            declenchees.append((a, prix_actuel))

    for a, prix_actuel in declenchees:
        alertes.remove(a)
        salon = client.get_channel(a["channel_id"])
        if salon:
            await salon.send(
                f"🔔 <@{a['user_id']}> **{a['crypto']}** a atteint ton seuil de "
                f"{a['seuil']:,.2f} € (prix actuel : {prix_actuel:,.2f} €)."
            )
    if declenchees:
        sauver_alertes()


@client.event
async def on_ready():
    await tree.sync()
    if not verifier_alertes.is_running():
        verifier_alertes.start()
    print(f"Connecté en tant que {client.user}")


client.run(TOKEN)
