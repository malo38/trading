"""Pure helpers for user-declared weather positions and indicative exit values."""

from __future__ import annotations

import re
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation

import discord
import requests

from weather_odds import live_quote, market_label, money, percent, price_label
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
    lines = [f"Mise · **{money(amount)}** à {price_label(price)} par part"]
    if closed:
        proceeds = Decimal(position["actual_proceeds_usdc"])
        lines.append(f"Récupéré · **{money(proceeds)}**")
        lines.append(f"Résultat réel · **{money(proceeds - amount, signed=True)}**")
    elif snapshot and snapshot["won"] is not None:
        payout = shares if snapshot["won"] else Decimal(0)
        lines.append("🏁 Pari gagné" if snapshot["won"] else "🏁 Pari perdu")
        lines.append(f"À l’échéance · ≈ **{money(payout)}** (net **{money(payout - amount, signed=True)}**)")
    elif snapshot and snapshot["market"].get("closed"):
        lines.append("Marché fermé · résultat en attente.")
    else:
        analysis = snapshot["exit"] if snapshot else None
        if analysis is None:
            reason = (snapshot.get("sell_issue") if snapshot else error) or "Prix indisponible."
            lines.append(f"Revente · {reason}")
        else:
            profit = analysis["profit"]
            label = "Bénéfice estimé" if profit > 0 else "Perte estimée" if profit < 0 else "Résultat estimé"
            lines.append(f"Revente après frais · ≈ **{money(analysis['proceeds'])}**")
            lines.append(f"{label} · **{money(profit, signed=True)}**")
            if analysis["review_sale"]:
                lines.append("🔔 Revente à examiner")
        lines.append(f"Si le pari gagne · ≈ {money(shares)} (net {money(shares - amount, signed=True)})")
    embed.description = "\n".join(lines)
    if snapshot and not closed:
        footer = []
        displayed = snapshot["displayed"]
        if displayed:
            chosen = displayed["yes"] if position["side"] == "OUI" else 1 - displayed["yes"]
            footer.append(f"Cote {position['side']} {percent(chosen)}")
        if snapshot["observed"] is not None:
            footer.append(f"Max observé {snapshot['observed']} °C")
        checked = snapshot["now"].astimezone(PARIS)
        footer.append(f"{checked:%d/%m %H:%M} (Paris)")
        embed.set_footer(text=" · ".join(footer))
    return embed
