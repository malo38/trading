"""Pure helpers for user-declared weather positions and indicative exit values."""

from __future__ import annotations

import re
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation

import discord
import requests

from weather_odds import live_quote, market_label, money, net_result, percent, price_label, temperature, winning_condition
from weather_probability import market_fee
from weather_strategy import (CITIES, PARIS, fetch_event, get_text, parse_reports,
                              quote_sell, settled_no, verified_source)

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
            sell_issue = "Ventes suspendues."
        elif rate is None:
            sell_issue = "Frais de vente inconnus."
        else:
            try:
                sell = quote_sell(session, position["token"], Decimal(position["shares"]), rate)
                if sell is None:
                    sell_issue = "Pas assez d’acheteurs pour toutes tes parts."
            except (requests.RequestException, ValueError, InvalidOperation, KeyError, TypeError):
                sell_issue = "Prix des acheteurs indisponibles."
    observed = None
    try:
        reports = parse_reports(get_text(session, verified_source(event, city)), city, day, now)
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
        title=f"{'✅ Vendue / encaissée' if closed else '📍 Position'} · {position['city']} · "
              f"{position['side']} sur {market_label(position['market_title'])}",
        url=f"https://polymarket.com/event/{position['event_slug']}",
        color=discord.Color.dark_grey() if closed else discord.Color.blue())
    day = f" du {date.fromisoformat(position['day']):%d/%m}" if position.get("day") else ""
    entry = f"Pour ce pari{day}, tu as payé **{money(amount)}** au total, à {price_label(price)} par part."
    embed.description = entry if closed or (snapshot and snapshot["won"] is not None) else (
        winning_condition(position["market_title"], position["side"]) + "\n" + entry)
    if closed:
        proceeds = Decimal(position["actual_proceeds_usdc"])
        embed.add_field(name="Ce que tu as réellement récupéré",
                        value=f"Tu as déclaré **{money(proceeds)}** encaissés. "
                              f"Ton résultat sur ta mise est **{net_result(proceeds - amount)}**.", inline=False)
    elif snapshot and snapshot["won"] is not None:
        payout = shares if snapshot["won"] else Decimal(0)
        embed.add_field(name="🏁 Pari gagné" if snapshot["won"] else "🏁 Pari perdu",
                        value=f"Le montant au règlement est estimé à **{money(payout)}** au total, "
                              f"soit **{net_result(payout - amount)}** sur ta mise. "
                              "Une fois le montant vérifié, tu peux enregistrer ton résultat.", inline=False)
    elif snapshot and snapshot["market"].get("closed"):
        embed.add_field(name="Le marché est fermé", value="Les ventes sont terminées. "
                        "Ta fiche affichera le résultat dès sa publication.", inline=False)
    else:
        analysis = snapshot["exit"] if snapshot else None
        if analysis is None:
            reason = (snapshot.get("sell_issue") if snapshot else error) or "Prix de vente indisponible."
            resale = f"{reason} Le bot ne peut pas estimer combien tu récupérerais maintenant."
        else:
            resale = (f"Tu récupérerais environ **{money(analysis['proceeds'])}** au total après frais. "
                      f"Par rapport à ta mise, cela représente **{net_result(analysis['profit'])}**.")
            if analysis["review_sale"]:
                resale += "\n🔔 **Revente à examiner** · le gain estimé atteint au moins 20 % de ta mise et 0,50 USDC."
        embed.add_field(name="Si tu revends tout maintenant", value=resale, inline=False)
        embed.add_field(name="Si tu gardes le pari jusqu’au résultat",
                        value=f"S’il gagne, tu récupérerais environ **{money(shares)}** au total "
                              f"(**{net_result(shares - amount)}**). "
                              f"S’il perd, tu perds ta mise de {money(amount)}.", inline=False)
    if snapshot and not closed:
        footer = []
        displayed = snapshot["displayed"]
        if displayed:
            chosen = displayed["yes"] if position["side"] == "OUI" else 1 - displayed["yes"]
            footer.append(f"Cote du {position['side']} sur Polymarket {percent(chosen)}")
        if snapshot["observed"] is not None:
            footer.append(f"Maximum mesuré {temperature(snapshot['observed'])}")
        checked = snapshot["now"].astimezone(PARIS)
        footer.append(f"Actualisé le {checked:%d/%m à %H:%M} (Paris)")
        embed.set_footer(text=" · ".join(footer))
    return embed
