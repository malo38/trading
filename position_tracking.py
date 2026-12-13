"""Pure helpers for user-declared weather positions and indicative exit values."""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation

import discord
import requests

from weather_odds import live_quote, percent
from weather_strategy import (CITIES, PARIS, fetch_event, get_text, parse_reports,
                              quote_sell, rounded_celsius, settled_no, verified_source)

TAKE_PROFIT_RATIO = Decimal("1.20")
TAKE_PROFIT_MIN_USDC = Decimal("0.50")


def entered_position(amount_text: str, price_cents_text: str) -> dict[str, str]:
    try:
        amount = Decimal(amount_text.strip().replace(",", "."))
        cents = Decimal(price_cents_text.strip().replace(",", "."))
    except (InvalidOperation, AttributeError):
        raise ValueError("Indique un montant et un prix numériques.") from None
    if not (amount.is_finite() and cents.is_finite() and 0 < amount <= 1000 and 0 < cents < 100):
        raise ValueError("Le montant doit être entre 0 et 1 000 USDC, le prix entre 0 et 100 ¢.")
    price = cents / 100
    shares = amount / price
    return {"amount_usdc": str(amount), "entry_price": str(price), "shares": str(shares)}


def exit_analysis(position: dict, sell_quote: dict | None) -> dict | None:
    if sell_quote is None:
        return None
    invested = Decimal(position["amount_usdc"])
    proceeds = sell_quote["proceeds_usdc"]
    profit = proceeds - invested
    return {"proceeds": proceeds, "profit": profit,
            "return_pct": profit / invested * 100,
            "review_sale": (proceeds >= invested * TAKE_PROFIT_RATIO
                            and profit >= TAKE_PROFIT_MIN_USDC)}


def position_snapshot(position: dict) -> dict:
    """Fetch only public market and METAR data; no account or wallet access."""
    city = next(city for city in CITIES if city.slug == position["city_slug"])
    day = date.fromisoformat(position["day"])
    now = datetime.now(timezone.utc)
    session = requests.Session()
    event = fetch_event(session, city, day)
    market = next((market for market in event.get("markets", [])
                   if str(market.get("id")) == position["market_id"]), None)
    if market is None:
        raise ValueError("Case Polymarket introuvable")
    resolved_no = settled_no(market)
    won = (not resolved_no if position["side"] == "OUI" else resolved_no) if resolved_no is not None else None
    displayed = sell = None
    if won is None and not market.get("closed"):
        try:
            displayed = live_quote(session, market)
        except (requests.RequestException, ValueError):
            pass
        schedule = market.get("feeSchedule") or {}
        fee_rate = Decimal(str(schedule.get("rate", "0.01"))) if market.get("feesEnabled") else Decimal(0)
        if not market.get("feesEnabled") or schedule.get("exponent") == 1:
            try:
                sell = quote_sell(session, position["token"], Decimal(position["shares"]), fee_rate)
            except (requests.RequestException, ValueError):
                pass
    observed = None
    try:
        reports = parse_reports(get_text(session, verified_source(event, city)), city, day, now)
        if reports:
            observed = max(report["temperature"] for report in reports)
    except (requests.RequestException, ValueError):
        pass
    return {"market": market, "event": event, "displayed": displayed, "sell": sell,
            "exit": exit_analysis(position, sell), "won": won, "observed": observed, "now": now}


def position_embed(position: dict, snapshot: dict | None = None,
                   error: str | None = None) -> discord.Embed:
    amount = Decimal(position["amount_usdc"])
    price = Decimal(position["entry_price"])
    shares = Decimal(position["shares"])
    closed = position["status"] == "closed"
    embed = discord.Embed(
        title=f"{'✅ Clôturée' if closed else '📍 Position suivie'} · {position['city']} · "
              f"{position['side']} sur {position['market_title']}",
        url=f"https://polymarket.com/event/{position['event_slug']}",
        description="Position déclarée par toi. Le bot suit les prix publics, sans accès à ton compte Polymarket.",
        color=discord.Color.dark_grey() if closed else discord.Color.blue())
    opened = datetime.fromisoformat(position["opened_at"]).astimezone(PARIS)
    embed.add_field(name="Ton entrée", value=(
        f"**{amount:.2f} USDC** à **{price * 100:.1f} ¢** par part · "
        f"≈ **{shares:.2f} parts**\nDéclarée le {opened:%d/%m à %H:%M} (Paris)"), inline=False)
    if closed:
        proceeds = Decimal(position["actual_proceeds_usdc"])
        embed.add_field(name="Vente déclarée", value=(
            f"Récupéré : **{proceeds:.2f} USDC** · Résultat : **{proceeds - amount:+.2f} USDC**"), inline=False)
        return embed
    if snapshot:
        if snapshot["observed"] is not None:
            observed = snapshot["observed"]
            embed.add_field(name="Maximum officiel relevé", value=(
                f"**{observed} °C**, soit **{rounded_celsius(observed)} °C** après arrondi"), inline=False)
        if snapshot["won"] is not None:
            won = snapshot["won"]
            embed.add_field(name="Résultat du marché", value=(
                f"**{'Gagnant' if won else 'Perdant'}** · "
                f"valeur à l'échéance indicative : **{shares if won else Decimal(0):.2f} USDC**. "
                "Vérifie le règlement sur Polymarket."), inline=False)
        elif snapshot["market"].get("closed"):
            embed.add_field(name="Marché", value="Fermé, en attente du résultat officiel.", inline=False)
        else:
            displayed = snapshot["displayed"]
            if displayed:
                chosen = displayed["yes"] if position["side"] == "OUI" else 1 - displayed["yes"]
                embed.add_field(name="Cote actuelle", value=(
                    f"Case OUI : **{percent(displayed['yes'])}** · "
                    f"ton côté {position['side']} : **{percent(chosen)}**"), inline=False)
            sell, analysis = snapshot["sell"], snapshot["exit"]
            if sell and analysis:
                embed.add_field(name="Vente immédiate estimée", value=(
                    f"Meilleur acheteur : **{sell['bid'] * 100:.1f} ¢** · "
                    f"pour toutes tes parts : **{analysis['proceeds']:.2f} USDC** après frais estimés\n"
                    f"Résultat estimé : **{analysis['profit']:+.2f} USDC** "
                    f"(**{analysis['return_pct']:+.1f} %**)"), inline=False)
                if analysis["review_sale"]:
                    embed.add_field(name="🔔 Revente à examiner", value=(
                        "Le carnet permettrait actuellement de sécuriser au moins +20 % "
                        "et +0,50 USDC. Le prix peut changer avant ton ordre."), inline=False)
            else:
                embed.add_field(name="Vente immédiate", value=(
                    "Pas assez d'acheteurs visibles pour vendre toutes les parts à cet instant."), inline=False)
        checked = snapshot["now"].astimezone(PARIS)
        embed.set_footer(text=f"Carnet vérifié {checked:%d/%m %H:%M:%S} (Paris) · Estimations, aucun ordre automatique")
    elif error:
        embed.add_field(name="Suivi momentanément indisponible", value=error[:200], inline=False)
    return embed
