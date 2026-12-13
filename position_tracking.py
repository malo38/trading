"""Pure helpers for user-declared weather positions and indicative exit values."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

import discord
import requests

from weather_alert_card import market_label, number
from weather_dashboard import STATIONS, cached_forecast
from weather_odds import live_quote, percent
from weather_probability import MARKET_BRACKET, chance, in_bracket, market_fee
from weather_strategy import (CITIES, fetch_event, metar_text, parse_reports,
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


@dataclass(frozen=True)
class Holding:
    shares: Decimal
    cost: Decimal
    received: Decimal
    realized: Decimal


def holding(position):
    original = Decimal(position["shares"])
    amount = Decimal(position["amount_usdc"])
    sales = position.get("partial_sales", [])
    sold = sum((Decimal(s["shares"]) for s in sales), Decimal(0))
    received = sum((Decimal(s["proceeds"]) for s in sales), Decimal(0))
    remaining = original - sold
    cost = amount * remaining / original if sales else amount
    return Holding(remaining, cost, received, received - (amount - cost))


def sale_number(text, label):
    value = text.strip().replace(",", ".")
    if len(value) > 20 or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
        raise ValueError(label)
    return Decimal(value)


def record_sale(position, quantity, net, revision, now):
    if position["status"] != "open" or revision != len(position.get("partial_sales", [])):
        raise ValueError("Position modifiée. Rouvre la fiche pour déclarer la vente.")
    cash = sale_number(net, "Indique le montant net récupéré en USDC.")
    if cash > 100000:
        raise ValueError("Montant trop élevé. Vérifie le montant récupéré.")
    current = holding(position)
    if quantity is None:
        position.update(status="closed", closed_at=now.isoformat(),
                        actual_proceeds_usdc=str(current.received + cash), close_card_pending=True)
        return
    quantity = quantity.strip()
    percent = quantity.endswith("%")
    sold = sale_number(quantity.removesuffix("%"), "Indique les parts vendues ou un pourcentage, par exemple 50 %.")
    if percent:
        sold = current.shares * sold / 100
    if not 0 < sold < current.shares:
        raise ValueError("Pour une partie, saisis moins que le solde. Pour tout vendre, utilise « J’ai vendu / encaissé ».")
    position.setdefault("partial_sales", []).append({"shares": str(sold), "proceeds": str(cash), "at": now.isoformat()})


def weather_notice(position, snapshot):
    if not snapshot or snapshot["won"] is not None or snapshot["market"].get("closed"):
        return None
    observed = snapshot["observed"]
    if observed is None:
        return None
    city = next(c for c in CITIES if c.slug == position["city_slug"])
    if snapshot["now"].astimezone(ZoneInfo(city.zone)).date().isoformat() != position["day"]:
        return None
    rounded = rounded_celsius(observed)
    implication = chance(position["market_title"], position["side"], rounded, None)
    if implication is None:
        return None
    verdict = "gagnant" if implication[0] else "perdant"
    high = f"{number(observed)} °C" + (f" (arrondi {rounded} °C)" if observed != rounded else "")
    return (f"🌡️ **{city.name} · {position['side']} sur {market_label(position['market_title'])}**"
            f" · Max METAR **{high}** · {position['side']} {verdict} selon le relevé de {city.station}.")


def position_forecast(position, city, day, now, market, won, observed):
    if (won is not None or market.get("closed") or observed is None
            or now.astimezone(ZoneInfo(city.zone)).date() != day
            or chance(position["market_title"], position["side"], rounded_celsius(observed), None) is not None):
        return None
    try:
        peak = cached_forecast(city, day, int(now.timestamp()) // 600)
    except (requests.RequestException, ValueError):
        return None
    if peak:
        return {"temperature": format(peak[1].normalize(), "f"), "when": peak[0]}
    return None


def forecast_change(position, previous, current, observed):
    """Compare two model peaks against the same observed high and market rules."""
    side, title = position["side"], position["market_title"]
    match = MARKET_BRACKET.fullmatch(title)
    if not match or side not in ("OUI", "NON"):
        return None
    bound, kind = int(match[1]), match[2]
    old, new = Decimal(previous["temperature"]), Decimal(current["temperature"])

    def fit(peak):
        high = max(peak, observed)
        inside = in_bracket(rounded_celsius(high), bound, kind)
        if kind == "higher":
            margin = high - bound
        elif kind == "below":
            margin = bound - high
        else:
            margin = -abs(high - bound)
        return (inside, margin) if side == "OUI" else (not inside, -margin)

    before, after = fit(old), fit(new)
    if new == old:
        direction = "⚪ Seule l’heure du pic change"
    elif after > before:
        direction = "🟢 Ça va dans ton sens"
    elif after < before:
        direction = "🔴 Ça va contre ton pari"
    else:
        direction = "⚪ Même effet pour ton pari"
    temps = number(new) if new == old else f"{number(old)} → {number(new)}"
    times = current["when"]
    if times != previous["when"]:
        times = f"{previous['when']} → {times}"
    projected = rounded_celsius(max(new, observed))
    return (f"🔭 **{position['city']} · {side} sur {market_label(title)}**\n"
            f"Pic prévu **{temps} °C** · **{times}** à {position['city']} (Open-Meteo)\n"
            f"**{direction}** · Maximum projeté **{projected} °C**")


def exit_analysis(position: dict, sell_quote: dict | None) -> dict | None:
    if sell_quote is None:
        return None
    invested = holding(position).cost if position.get("partial_sales") else Decimal(position["amount_usdc"])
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
            sell_issue = "Ordres suspendus"
        elif rate is None:
            sell_issue = "Frais de revente inconnus"
        else:
            try:
                sell = quote_sell(session, position["token"], holding(position).shares, rate)
                if sell is None:
                    sell_issue = "Pas assez d’acheteurs pour toutes les parts"
            except (requests.RequestException, ValueError, InvalidOperation, KeyError, TypeError):
                sell_issue = "Carnet indisponible"
    observed = None
    try:
        reports = parse_reports(metar_text(verified_source(event, city), int(now.timestamp()) // 60), city, day, now)
        observed = max((r["temperature"] for r in reports if datetime.fromisoformat(r["time"]) <= now), default=None)
    except (requests.RequestException, ValueError):
        pass
    forecast = position_forecast(position, city, day, now, market, won, observed)
    return {"market": market, "event": event, "displayed": displayed, "sell": sell, "forecast": forecast,
            "exit": exit_analysis(position, sell), "sell_issue": sell_issue, "won": won, "observed": observed, "now": now}


def usdc(value: Decimal, *, signed=False) -> str:
    text = format(value, "+.2f" if signed else ".2f")
    return text.replace(".", ",").replace("-", "−") + " USDC"


def outcome_line(proceeds: Decimal, amount: Decimal, *, estimated=False, return_label="Retour") -> str:
    profit = proceeds - amount
    label = "Bénéfice" if profit > 0 else "Perte" if profit < 0 else "Résultat"
    approx = "≈ " if estimated else ""
    return f"{return_label} **{approx}{usdc(proceeds)}** · {label} **{approx}{usdc(profit, signed=True)}**"


def settlement_lines(market: str, side: str, shares: Decimal, amount: Decimal, estimated: bool) -> str:
    degree, _, bracket = market.partition(" °C")
    opposite = {" ou plus": f"Max < {degree} °C", " ou moins": f"Max > {degree} °C"}.get(bracket, "Autre température")
    inside = f"Max {market}"
    win, lose = (inside, opposite) if side == "OUI" else (opposite, inside)
    return (f"{win} → {outcome_line(shares, amount, estimated=estimated)}\n"
            f"{lose} → Retour **0 USDC** · Perte **{usdc(-amount)}**")


def position_embed(position: dict, snapshot: dict | None = None,
                   error: str | None = None) -> discord.Embed:
    amount = Decimal(position["amount_usdc"])
    price = Decimal(position["entry_price"])
    current = holding(position)
    shares = current.shares
    estimated = position.get("shares_source") != "declared"
    city = next(c for c in CITIES if c.slug == position.get("city_slug") or c.name == position["city"])
    market = market_label(position["market_title"])
    side = position["side"]
    closed = position["status"] == "closed"
    now = snapshot["now"] if snapshot else None
    embed = discord.Embed(
        title=f"{'✅' if closed else '📍'} {city.name} · {side} sur {market}",
        url=f"https://polymarket.com/event/{position['event_slug']}",
        color=discord.Color.dark_grey() if closed else discord.Color.blue())
    lines = [f"Mise **{usdc(amount)}** · Achat **{number(price * 100)} ¢/part**"]
    partials = position.get("partial_sales", [])
    if partials:
        rounded_shares = round(shares, 6)
        qty = number(rounded_shares)
        qty_label = "≈ " if estimated or rounded_shares != shares else ""
        basis_label = "≈ " if estimated else ""
        lines.extend(("", f"**💰 Ventes partielles ({len(partials)})**",
                      f"Récupéré **{usdc(current.received)}** · Résultat **{basis_label}{usdc(current.realized, signed=True)}**"))
        if not closed:
            lines.append(f"Parts restantes **{qty_label}{qty}**")
    if closed:
        proceeds = Decimal(position["actual_proceeds_usdc"])
        lines.extend(("", "**✅ Vente déclarée**", outcome_line(proceeds, amount)))
        now = datetime.fromisoformat(position["closed_at"]) if position.get("closed_at") else None
    elif snapshot and snapshot["won"] is not None:
        won = snapshot["won"]
        lines.extend(("", f"**🏁 Règlement · {'Gagnant' if won else 'Perdant'}**",
                      outcome_line(shares if won else Decimal(0), current.cost, estimated=won and estimated)))
    else:
        analysis = snapshot["exit"] if snapshot else None
        resale = "Revente des parts restantes" if partials else "Revente maintenant"
        lines.extend(("", f"**💸 {resale} · après frais**"))
        if snapshot and snapshot["market"].get("closed"):
            lines.append("Marché fermé · Règlement en attente")
        elif analysis is None:
            reason = (snapshot.get("sell_issue") if snapshot else error) or "Carnet indisponible"
            lines.append(f"Retour indisponible · {reason}")
        else:
            result = outcome_line(analysis["proceeds"], current.cost, return_label="Retour estimé")
            pct = f"{analysis['return_pct']:+.1f}".replace(".", ",").replace("-", "−")
            lines.append(f"{result} ({pct} %)")
            if analysis["review_sale"]:
                lines.append("🔔 **Revente à examiner**")
        settlement = "À la fin du pari · parts restantes" if partials else "À la fin du pari"
        lines.extend(("", f"**🏁 {settlement}**", settlement_lines(market, side, shares, current.cost, estimated)))
    if not closed:
        observed = snapshot["observed"] if snapshot else None
        high = "indisponible" if observed is None else f"**{number(observed)} °C**"
        if observed is not None and observed != rounded_celsius(observed):
            high += f" (arrondi {rounded_celsius(observed)} °C)"
        displayed = snapshot["displayed"] if snapshot else None
        yes = displayed.get("yes") if displayed else None
        odds = "indisponible" if yes is None else f"**{percent(yes if side == 'OUI' else 1 - yes).replace('.', ',')}**"
        lines.extend(("", f"🌡️ Max atteint {high} · METAR {STATIONS[city.station][0]}",
                      f"📊 Cote du {side} {odds} · Polymarket"))
        if snapshot and (forecast := snapshot.get("forecast")):
            lines.append(f"🔭 Pic prévu **{number(Decimal(forecast['temperature']))} °C**"
                         f" · **{forecast['when']}** · Open-Meteo")
    if now:
        local = now.astimezone(ZoneInfo(city.zone))
        clock = local.strftime("%d/%m · %H h %M" if closed else "%H h %M")
        embed.set_footer(text=f"🕒 {clock} · Heure de {city.name}")
    embed.description = "\n".join(lines)
    return embed
