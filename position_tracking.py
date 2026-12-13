"""Pure helpers for user-declared weather positions and indicative exit values."""

from __future__ import annotations

import re
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation

import discord
import requests

from weather_odds import live_quote, percent
from weather_probability import market_fee
from weather_strategy import (CITIES, PARIS, fetch_event, metar_text, parse_reports,
                              quote_sell, rounded_celsius, settled_no, verified_source)

TAKE_PROFIT_RATIO = Decimal("1.20")
TAKE_PROFIT_MIN_USDC = Decimal("0.50")


def entered_position(amount_text: str, price_cents_text: str, shares_text: str = "") -> dict[str, str]:
    try:
        amount = Decimal(amount_text.strip().replace(",", "."))
        cents = Decimal(price_cents_text.strip().replace(",", "."))
    except (InvalidOperation, AttributeError):
        raise ValueError("Indique un montant et un prix numériques.") from None
    if not (amount.is_finite() and cents.is_finite() and 0 < amount <= 1000 and 0 < cents < 100):
        raise ValueError("Le montant doit être entre 0 et 1 000 USDC, le prix entre 0 et 100 ¢.")
    price = cents / 100
    exact = shares_text.strip().replace(",", ".")
    if exact:
        # Fixed-point input also keeps the amount small enough to display in Discord.
        if len(exact) > 20 or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", exact):
            raise ValueError("Indique un nombre de parts positif, ou laisse ce champ vide.")
        shares = Decimal(exact)
        if shares <= 0:
            raise ValueError("Le nombre de parts doit être supérieur à zéro.")
    else:
        shares = amount / price
    return {"amount_usdc": str(amount), "entry_price": str(price), "shares": str(shares),
            "shares_source": "declared" if exact else "estimated"}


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
    sell_issue = None
    if won is None and not market.get("closed"):
        try:
            displayed = live_quote(session, market)
        except (requests.RequestException, ValueError, InvalidOperation):
            pass
        rate = market_fee(market)
        if market.get("acceptingOrders") is False:
            sell_issue = "Les ordres sont suspendus sur cette case."
        elif rate is None:
            sell_issue = "Les frais de revente de cette case sont indisponibles."
        else:
            try:
                sell = quote_sell(session, position["token"], Decimal(position["shares"]), rate)
                if sell is None:
                    sell_issue = "Pas assez d’acheteurs pour revendre toutes tes parts."
            except (requests.RequestException, ValueError, InvalidOperation, KeyError, TypeError):
                sell_issue = "Le carnet des acheteurs est momentanément indisponible."
    observed = None
    try:
        reports = parse_reports(metar_text(verified_source(event, city), int(now.timestamp()) // 60), city, day, now)
        if reports:
            observed = max(report["temperature"] for report in reports)
    except (requests.RequestException, ValueError):
        pass
    return {"market": market, "event": event, "displayed": displayed, "sell": sell,
            "exit": exit_analysis(position, sell), "sell_issue": sell_issue, "won": won, "observed": observed, "now": now}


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
    if closed:
        proceeds = Decimal(position["actual_proceeds_usdc"])
        embed.add_field(name="Vente déclarée", value=(
            f"Montant récupéré : **{proceeds:.2f} USDC**\n"
            f"Résultat après ton achat de {amount:.2f} USDC : **{proceeds - amount:+.2f} USDC**"), inline=False)
    elif snapshot and snapshot["won"] is not None:
        payout = shares if snapshot["won"] else Decimal(0)
        embed.add_field(name="Règlement · " + ("Gagnant" if snapshot["won"] else "Perdant"), value=(
            f"Montant à l’échéance : **≈ {payout:.2f} USDC**\n"
            f"Résultat par rapport à ton achat : **{payout - amount:+.2f} USDC**"), inline=False)
    elif snapshot and snapshot["market"].get("closed"):
        embed.add_field(name="Marché fermé", value="Revente fermée. En attente du résultat officiel.", inline=False)
    else:
        analysis = snapshot["exit"] if snapshot else None
        if analysis is None:
            reason = (snapshot.get("sell_issue") if snapshot else error) or "Le carnet est momentanément indisponible."
            value = f"Montant et bénéfice indisponibles. {reason}"
        else:
            profit = analysis["profit"]
            label = "Bénéfice" if profit > 0 else "Perte" if profit < 0 else "Résultat"
            value = (f"Tu récupérerais **{analysis['proceeds']:.2f} USDC** après frais de vente.\n"
                     f"{label} sur tes **{amount:.2f} USDC** investis : "
                     f"**{profit:+.2f} USDC** ({analysis['return_pct']:+.1f} %).")
        embed.add_field(name="Si tu revends toutes tes parts maintenant · estimation", value=value, inline=False)
        if analysis and analysis["review_sale"]:
            embed.add_field(name="🔔 Revente à examiner", value="Les seuils de +20 % et +0,50 USDC sont atteints.",
                            inline=False)
        embed.add_field(name="Si ton pari gagne et que tu le gardes jusqu’au règlement", value=(
            f"Tu récupérerais **≈ {shares:.2f} USDC**, soit **{shares - amount:+.2f} USDC** "
            f"par rapport à ton achat."), inline=False)

    opened = datetime.fromisoformat(position["opened_at"]).astimezone(PARIS)
    shares_prefix = "" if position.get("shares_source") == "declared" else "≈ "
    embed.add_field(name="Ton entrée", value=(
        f"**{amount:.2f} USDC** à **{price * 100:.1f} ¢** par part · "
        f"**{shares_prefix}{shares:.2f} parts**\nDéclarée le {opened:%d/%m à %H:%M} (Paris)"), inline=False)
    if snapshot and not closed:
        displayed = snapshot["displayed"]
        if displayed:
            chosen = displayed["yes"] if position["side"] == "OUI" else 1 - displayed["yes"]
            embed.add_field(name="Cote actuelle", value=f"{position['side']} : **{percent(chosen)}**", inline=True)
        if snapshot["observed"] is not None:
            observed = snapshot["observed"]
            embed.add_field(name="Maximum officiel relevé", value=(
                f"**{observed} °C**, soit **{rounded_celsius(observed)} °C** après arrondi"), inline=True)
        checked = snapshot["now"].astimezone(PARIS)
        embed.set_footer(text=f"Actualisé le {checked:%d/%m à %H:%M:%S} (Paris)")
    return embed
