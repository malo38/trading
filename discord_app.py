"""Discord paper-trading monitor. It never authenticates to Polymarket or sends orders."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import discord
import requests

from weather_strategy import (CITIES, PARIS, eliminated_markets, fetch_event, get_json,
                              get_text, in_window, mark_no, market_date, parse_reports, quote_no,
                              rounded_celsius, settled_no, verified_source)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
LOG = logging.getLogger("weather-paper")
START_EUR = Decimal("50")
STAKE_EUR = Decimal("5")
MAX_OPEN = 3
MAX_DAILY = 2
SCAN_SECONDS = 120
DATA_FILE = Path(os.getenv("DATA_DIR", "/data")) / "weather_paper.json"
CHANNELS = {name: int(os.environ[f"DISCORD_{name.upper()}_CHANNEL_ID"])
            for name in ("signals", "status", "positions", "bilan")}


def dec(value) -> Decimal:
    return Decimal(str(value))


def load_ledger() -> dict:
    if not DATA_FILE.exists():
        return {"cash_eur": str(START_EUR), "positions": [], "status_message_id": None,
                "last_scan": None, "last_error": None}
    data = json.loads(DATA_FILE.read_text())
    if not isinstance(data.get("positions"), list) or dec(data.get("cash_eur", -1)) < 0:
        raise ValueError("Journal de simulation invalide")
    return data


def save_ledger(data: dict) -> None:
    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=DATA_FILE.parent, delete=False) as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
        temp_name = handle.name
    os.replace(temp_name, DATA_FILE)


def eur_usd(session: requests.Session) -> Decimal:
    data = get_json(session, "https://api.frankfurter.dev/v1/latest", {"base": "EUR", "symbols": "USD"})
    rate = dec(data["rates"]["USD"])
    if not Decimal("0.5") <= rate <= Decimal("2"):
        raise ValueError("Taux EUR/USD incohérent")
    return rate


def inspect_city(city, now: datetime, rate: Decimal, data: dict) -> list[dict]:
    session = requests.Session()
    day = market_date(city, now)
    event = fetch_event(session, city, day)
    raw = get_text(session, verified_source(event, city))
    reports = parse_reports(raw, city, day, now)
    if not reports:
        raise ValueError(f"Aucun METAR ordinaire valide pour {city.name}")
    highest = max(reports, key=lambda report: report["temperature"])
    rounded = rounded_celsius(highest["temperature"])
    candidates = []
    for item in eliminated_markets(event, rounded):
        market = item["market"]
        if any(position["market_id"] == str(market["id"]) for position in data["positions"]):
            continue
        quote = quote_no(session, item["no_token"], STAKE_EUR * rate)
        if not quote:
            continue
        net_gain_eur = (quote["payout_usdc"] - quote["cost_usdc"]) / rate
        if net_gain_eur < Decimal("0.03"):
            continue
        candidates.append({"city": city.name, "station": city.station, "day": day.isoformat(),
                           "event": event, "market": market, "token": item["no_token"],
                           "bound": item["bound"], "max_temp": str(highest["temperature"]),
                           "max_time": highest["time"], "rounded": rounded,
                           "quote": quote, "net_gain_eur": net_gain_eur})
    return candidates


def entry_text(candidate: dict, position: dict) -> str:
    obs = datetime.fromisoformat(candidate["max_time"]).astimezone(PARIS)
    return (f"🌡️ **Simulation automatique · {candidate['city']} · {candidate['day']}**\n"
            f"**NON** sur « {candidate['market']['groupItemTitle']} » — cote exécutable moyenne "
            f"{dec(position['entry_price']):.3f} USDC.\n"
            f"Le METAR ordinaire de {candidate['station']} a déjà indiqué "
            f"**{candidate['max_temp']} °C**, soit **{candidate['rounded']} °C** après arrondi "
            f"({obs:%H:%M} heure de Paris). Cette case est dépassée selon les relevés publiés.\n"
            f"Mise fictive **{dec(position['stake_eur']):.2f} €** · gain net estimé si NON gagne "
            f"**{dec(position['gain_if_win_eur']):.2f} €** · risque max **{dec(position['stake_eur']):.2f} €**.\n"
            f"ℹ️ Un relevé peut être corrigé et le règlement peut prendre du temps. "
            f"[Marché](https://polymarket.com/event/{candidate['event']['slug']})")


def position_text(position: dict, current: dict | None = None) -> str:
    state = position["state"]
    title = f"📍 **{position['city']} · {position['day']} · NON « {position['market_title']} »**"
    if state == "open":
        extra = "Prix de sortie indisponible : carnet insuffisant pour vendre toutes les parts."
        if current:
            proceeds_eur = current["proceeds_usdc"] / dec(position["fx_rate"])
            pnl_eur = proceeds_eur - dec(position["stake_eur"])
            extra = (f"Meilleure offre d'achat NON : {current['bid']:.3f} "
                     f"({current['bid'] * 100:.1f} %). "
                     f"Valeur de sortie estimée : {proceeds_eur:.2f} € "
                     f"({pnl_eur:+.2f} € depuis l'entrée, frais estimés inclus).")
        return (f"{title}\nEn cours · mise {dec(position['stake_eur']):.2f} € · entrée "
                f"{dec(position['entry_price']):.3f} · {extra}\n"
                f"[Marché](https://polymarket.com/event/{position['event_slug']})")
    return (f"{title}\n**{'Gagné' if state == 'won' else 'Perdu'}** · résultat net "
            f"{dec(position['pnl_eur']):+.2f} € · clôturé après résolution officielle.\n"
            f"[Marché](https://polymarket.com/event/{position['event_slug']})")


def scan_sync(data: dict, now: datetime) -> tuple[list[dict], list[str], Decimal]:
    session = requests.Session()
    rate = eur_usd(session)
    candidates, errors = [], []
    for city in CITIES:
        if not in_window(city, now):
            continue
        try:
            candidates.extend(inspect_city(city, now, rate, data))
        except Exception as exc:
            LOG.exception("Scan %s", city.name)
            errors.append(f"{city.name} : {exc}")
    candidates.sort(key=lambda c: c["net_gain_eur"], reverse=True)
    return candidates, errors, rate


def due_today(data: dict, now: datetime) -> int:
    today = now.astimezone(PARIS).date().isoformat()
    return sum(p["opened_at"][:10] == today for p in data["positions"])


def open_count(data: dict) -> int:
    return sum(p["state"] == "open" for p in data["positions"])


def create_position(candidate: dict, rate: Decimal, now: datetime) -> dict:
    q = candidate["quote"]
    stake = q["cost_usdc"] / rate
    return {"market_id": str(candidate["market"]["id"]), "no_token": candidate["token"],
            "city": candidate["city"], "day": candidate["day"],
            "event_slug": candidate["event"]["slug"],
            "market_title": candidate["market"]["groupItemTitle"],
            "entry_price": str(q["average_price"]), "shares": str(q["shares"]),
            "stake_eur": str(stake), "gain_if_win_eur": str(candidate["net_gain_eur"]),
            "fee_usdc": str(q["fee_usdc"]),
            "fx_rate": str(rate), "opened_at": now.astimezone(PARIS).isoformat(),
            "state": "open", "message_id": None}


def settle_sync(data: dict) -> list[dict]:
    session = requests.Session()
    settled = []
    for position in data["positions"]:
        if position["state"] != "open":
            continue
        try:
            event = get_json(session, f"https://gamma-api.polymarket.com/events/slug/{position['event_slug']}")
            market = next(m for m in event["markets"] if str(m["id"]) == position["market_id"])
            outcome = settled_no(market)
            if outcome is None:
                continue
            stake = dec(position["stake_eur"])
            payout = ((dec(position["shares"]) - dec(position["fee_usdc"])) /
                      dec(position["fx_rate"])) if outcome else Decimal(0)
            position["state"] = "won" if outcome else "lost"
            position["pnl_eur"] = str(payout - stake)
            position["closed_at"] = datetime.now(PARIS).isoformat()
            data["cash_eur"] = str(dec(data["cash_eur"]) + payout)
            settled.append(position)
        except Exception:
            LOG.exception("Règlement %s", position["market_id"])
    return settled


def marks_sync(data: dict) -> dict[str, dict | None]:
    session = requests.Session()
    marks = {}
    for position in data["positions"]:
        if position["state"] != "open":
            continue
        try:
            marks[position["market_id"]] = mark_no(session, position["no_token"], dec(position["shares"]))
        except Exception:
            LOG.exception("Cotation %s", position["market_id"])
            marks[position["market_id"]] = None
    return marks


class WeatherBot(discord.Client):
    def __init__(self):
        super().__init__(intents=discord.Intents.default())
        self.ledger = load_ledger()
        self.lock = asyncio.Lock()
        self.task = None

    async def on_ready(self):
        LOG.info("Discord connecté : %s", self.user)
        for channel in CHANNELS.values():
            await self.fetch_channel(channel)
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self.scan_loop())

    async def channel(self, name):
        return self.get_channel(CHANNELS[name]) or await self.fetch_channel(CHANNELS[name])

    async def status(self, now):
        channel = await self.channel("status")
        data = self.ledger
        error = data.get("last_error")
        message = (f"{'🟢' if not error else '🟠'} **Bot météo : {'actif' if not error else 'actif, source en erreur'}**\n"
                   f"Dernier passage : {now.astimezone(PARIS):%d/%m %H:%M} (Paris) · scan toutes les 2 min.\n"
                   f"Créneaux : 12 h–13 h 40 (Tokyo, Séoul, Shanghai) et 19 h–22 h "
                   f"(Paris, Londres, Madrid).\n"
                   f"Capital fictif disponible : {dec(data['cash_eur']):.2f} € · "
                   f"{open_count(data)} position(s) en cours."
                   + (f"\nProblème : {error[:300]}" if error else ""))
        old = data.get("status_message_id")
        if old:
            try:
                await (await channel.fetch_message(old)).edit(content=message)
                return
            except discord.NotFound:
                pass
        sent = await channel.send(message)
        data["status_message_id"] = sent.id
        save_ledger(data)

    async def scan_loop(self):
        while not self.is_closed():
            now = datetime.now(timezone.utc)
            async with self.lock:
                try:
                    settled = await asyncio.to_thread(settle_sync, self.ledger)
                    for p in settled:
                        await (await self.channel("bilan")).send(position_text(p))
                        if p.get("message_id"):
                            try:
                                old = await (await self.channel("positions")).fetch_message(p["message_id"])
                                await old.edit(content=position_text(p))
                            except discord.NotFound:
                                pass
                    candidates, errors, rate = await asyncio.to_thread(scan_sync, self.ledger, now)
                    for c in candidates:
                        if (open_count(self.ledger) >= MAX_OPEN or due_today(self.ledger, now) >= MAX_DAILY
                                or dec(self.ledger["cash_eur"]) < STAKE_EUR):
                            break
                        if any(p["city"] == c["city"] and p["day"] == c["day"] for p in self.ledger["positions"]):
                            continue
                        p = create_position(c, rate, now)
                        self.ledger["positions"].append(p)
                        self.ledger["cash_eur"] = str(dec(self.ledger["cash_eur"]) - dec(p["stake_eur"]))
                        save_ledger(self.ledger)
                        await (await self.channel("signals")).send(entry_text(c, p))
                        sent = await (await self.channel("positions")).send(position_text(p))
                        p["message_id"] = sent.id
                        save_ledger(self.ledger)
                    marks = await asyncio.to_thread(marks_sync, self.ledger)
                    for p in self.ledger["positions"]:
                        if p["state"] != "open" or not p.get("message_id"):
                            continue
                        try:
                            message = await (await self.channel("positions")).fetch_message(p["message_id"])
                            new_text = position_text(p, marks.get(p["market_id"]))
                            if message.content != new_text:
                                await message.edit(content=new_text)
                        except discord.NotFound:
                            p["message_id"] = None
                    self.ledger["last_scan"] = now.isoformat()
                    self.ledger["last_error"] = "; ".join(errors) if errors else None
                    save_ledger(self.ledger)
                    await self.status(now)
                except Exception as exc:
                    LOG.exception("Cycle bot")
                    self.ledger["last_error"] = str(exc)
                    save_ledger(self.ledger)
                    try:
                        await self.status(now)
                    except Exception:
                        LOG.exception("Statut Discord")
            await asyncio.sleep(SCAN_SECONDS)


if __name__ == "__main__":
    token = os.environ["DISCORD_TOKEN"]
    WeatherBot().run(token, log_handler=None)
