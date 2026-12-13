import asyncio
import json
import os
import unittest
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord
import requests

os.environ.setdefault("DISCORD_SIGNALS_CHANNEL_ID", "1")

from discord_app import WeatherBot
from position_tracking import (entered_position, exit_analysis, forecast_change, holding, position_embed,
                               position_forecast, record_sale, weather_notice)
from position_ui import AlertView, PositionView, alert_summary
from weather_alert_card import AlertReading
from weather_strategy import CITIES, market_date


def new_position(now):
    return dict(entered_position("5", "50", "10"), id="p", status="open", owner_id=19, token="42",
                city="Madrid", city_slug="madrid", side="OUI", market_title="12°C",
                event_slug="event", day=market_date(CITIES[-1], now).isoformat(), message_id=81)


def interaction(user):
    return SimpleNamespace(user=SimpleNamespace(id=user), response=AsyncMock(), followup=AsyncMock())


class SalesTests(unittest.TestCase):
    def test_partial_quantities_cost_basis_and_final_sale_after_restart(self):
        now = datetime.now(timezone.utc)
        pos = new_position(now)
        record_sale(pos, "50 %", "3,20", 0, now)
        pos = json.loads(json.dumps(pos))
        with self.assertRaises(ValueError):
            record_sale(pos, "50 %", "3,20", 0, now)
        h = holding(pos)
        self.assertEqual((h.shares, h.cost, h.realized), (5, Decimal("2.50"), Decimal(".70")))
        analysis = exit_analysis(pos, {"proceeds_usdc": Decimal("3.10")})
        self.assertTrue(analysis["review_sale"])
        self.assertEqual(analysis["profit"], Decimal(".60"))
        snap = dict(exit=analysis, observed=Decimal(11), market={}, displayed=None, won=None, now=now)
        text = position_embed(pos, snap).description
        for line in ("Récupéré **3,20 USDC**", "Résultat **+0,70 USDC**", "Parts restantes **5**",
                     "Retour estimé **3,10 USDC** · Bénéfice **+0,60 USDC**", "Perte **−2,50 USDC**"):
            self.assertIn(line, text)
        record_sale(pos, "2", "0,60", 1, now)
        self.assertEqual(holding(pos).realized, Decimal(".30"))
        state = {"positions": {"p": pos}}
        self.assertIn("+0.30 USDC", alert_summary(state, "none", 19))
        record_sale(pos, None, "1,80", 2, now)
        self.assertEqual(Decimal(pos["actual_proceeds_usdc"]), Decimal("5.60"))
        self.assertIn("+0,60 USDC", position_embed(pos).description)
        self.assertIn("ventes déclarées (3)", alert_summary(state, "none", 19))
        self.assertIn("+0.60 USDC", alert_summary(state, "none", 19))
        self.assertNotIn("+0.60 USDC", alert_summary(state, "none", 20))

    def test_invalid_sales_leave_state_intact(self):
        now = datetime.now(timezone.utc)
        pos = new_position(now)
        for qty, proceeds in [("0", "1"), ("11", "2"), ("100%", "3"), ("NaN", "1"), ("1", "-0.3")]:
            with self.assertRaises(ValueError):
                record_sale(pos, qty, proceeds, 0, now)
        self.assertNotIn("partial_sales", pos)

    def test_only_decisive_official_max_on_the_market_day(self):
        now = datetime.now(timezone.utc)
        pos = new_position(now)
        snap = dict(observed=None, market={}, won=None, now=now)
        for title, side, temp, verdict in [
                ("12°C", "OUI", None, None), ("12°C", "OUI", "12.4", None), ("12°C", "OUI", "12.5", "perdant"),
                ("12°C", "NON", "13", "gagnant"), ("12°C or higher", "NON", "12", "perdant"),
                ("12°C or higher", "OUI", "12", "gagnant"), ("12°C or below", "OUI", "12", None),
                ("12°C or below", "NON", "13", "gagnant")]:
            snap["observed"] = Decimal(temp) if temp else None
            note = weather_notice(dict(pos, side=side, market_title=title), snap)
            if verdict:
                self.assertIn(f"{side} {verdict} selon le relevé de LEMD", note)
            else:
                self.assertIsNone(note)
        snap.update(observed=Decimal(15), market={"closed": True})
        self.assertIsNone(weather_notice(pos, snap))
        snap.update(market={}, now=now + timedelta(days=1))
        self.assertIsNone(weather_notice(pos, snap))


class ForecastChangeTests(unittest.TestCase):
    def test_exact_and_threshold_markets_for_both_sides(self):
        for title, old, new, observed, oui_direction, projected in (
                ("12°C", "12.3", "12.7", "12", "contre ton pari", 13),
                ("12°C", "11.4", "11.9", "10", "dans ton sens", 12),
                ("12°C", "12.9", "12.7", "11", "dans ton sens", 13),
                ("12°C or higher", "11.3", "11.5", "10", "dans ton sens", 12),
                ("12°C or below", "12.7", "12.3", "11", "dans ton sens", 12),
                ("-2°C", "-2.6", "-2.5", "-3", "dans ton sens", -2)):
            for side in ("OUI", "NON"):
                with self.subTest(title=title, side=side, new=new):
                    pos = dict(city="Madrid", side=side, market_title=title)
                    result = forecast_change(pos, dict(temperature=old, when="15 h"),
                                             dict(temperature=new, when="16 h"), Decimal(observed))
                    reverse = "contre ton pari" if oui_direction == "dans ton sens" else "dans ton sens"
                    self.assertIn(oui_direction if side == "OUI" else reverse, result)
                    self.assertIn(f"Maximum projeté **{projected} °C**", result)

    def test_changes_below_observed_max_and_hour_only_are_neutral(self):
        pos = dict(city="Madrid", side="OUI", market_title="12°C")
        prev = dict(temperature="10.2", when="15 h")
        notice = forecast_change(pos, prev, dict(temperature="11.9", when="15 h"), Decimal(12))
        self.assertIn("Même effet pour ton pari", notice)
        self.assertIn("Maximum projeté **12 °C**", notice)
        notice = forecast_change(pos, prev, dict(prev, when="16 h"), Decimal(12))
        self.assertIn("Seule l’heure du pic change", notice)
        self.assertIn("15 h → 16 h", notice)

    def test_source_is_shared_with_dashboard_and_skips_irrelevant_or_missing_data(self):
        city = CITIES[-1]
        now = datetime(2026, 12, 13, 13, tzinfo=timezone.utc)
        day = market_date(city, now)
        pos = new_position(now)
        with patch("position_tracking.cached_forecast") as fetch:
            for market, won, since, observed in (
                    ({"closed": True}, None, now, 12), ({}, False, now, 12), ({}, None, now, None),
                    ({}, None, now, 13), ({}, None, now.replace(hour=23), 12)):
                high = Decimal(observed) if observed is not None else None
                self.assertIsNone(position_forecast(pos, city, day, since, market, won, high))
            fetch.assert_not_called()
            fetch.return_value = ("16 h", Decimal("12.70"), now)
            self.assertEqual(position_forecast(pos, city, day, now, {}, None, Decimal(12)),
                             {"temperature": "12.7", "when": "16 h"})
            fetch.assert_called_once_with(city, day, int(now.timestamp()) // 600)
            fetch.side_effect = requests.Timeout()
            self.assertIsNone(position_forecast(pos, city, day, now, {}, None, Decimal(12)))


class InteractionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)
        self.pos = new_position(self.now)
        alert = dict(self.pos, message_id=35)
        self.state = {"positions": {"p": self.pos}, "alerts": {"a": alert}}
        self.channel = Mock(send=AsyncMock())
        self.channel.get_partial_message.return_value.jump_url = "https://discord.com/channels/1/2/35"
        self.bot = SimpleNamespace(state=self.state, watch_lock=asyncio.Lock(), user=Mock(id=99),
                                   position_locks=defaultdict(asyncio.Lock), channel=AsyncMock(return_value=self.channel),
                                   ensure_positions_channel=AsyncMock(return_value=self.channel))
        self.bot.send_once = WeatherBot.send_once.__get__(self.bot)
        self.bot.notify_forecast_change = WeatherBot.notify_forecast_change.__get__(self.bot)
        self.bot.update_position = AsyncMock()
        save = patch("discord_app.save_state")
        save.start()
        self.addCleanup(save.stop)

    async def watch_scan(self, readings):
        await WeatherBot.check_price_watches(self.bot, readings, self.now)

    def prepare_alert_buttons(self):
        self.state["positions"] = {}
        self.alert = self.state["alerts"]["a"]
        self.alert.update(kind="forecast")
        self.state["sent"] = ["forecast:Madrid:example:7"]
        self.bot.lock = asyncio.Lock()
        self.bot.live_cards = {35: "cached"}
        self.bot.remove_handled_alert = WeatherBot.remove_handled_alert.__get__(self.bot)
        self.bot.register_skipped = WeatherBot.register_skipped.__get__(self.bot)
        self.bot.register_taken = WeatherBot.register_taken.__get__(self.bot)
        self.card = self.channel.get_partial_message.return_value
        self.card.delete = AsyncMock()
        self.channel.send.return_value = SimpleNamespace(id=100)
        self.view = AlertView(self.bot, "a")

    async def test_skip_removes_only_the_alert_and_preserves_history_and_watches(self):
        self.prepare_alert_buttons()
        user = interaction(19)
        await WeatherBot.register_price_watch(self.bot, user, "a", "30")
        await self.view.skip(user)
        receipt = user.followup.send.await_args.kwargs
        self.assertTrue(receipt["ephemeral"])
        self.assertEqual([button.label for button in receipt["view"].children], ["Bilan"])
        self.assertEqual(self.state["choices"]["19:a"], "skipped")
        self.assertFalse(self.state["positions"])
        self.assertTrue(self.alert["dismissal"]["removed"])
        self.channel.get_partial_message.assert_called_with(35)
        self.card.delete.assert_awaited_once()
        self.assertFalse(self.bot.live_cards)
        self.assertIn("En attente : 1", alert_summary(self.state, "a", 19))
        self.assertEqual(self.state["sent"], ["forecast:Madrid:example:7"])
        self.bot.state = json.loads(json.dumps(self.state))
        await WeatherBot.refresh_alert_prices(self.bot, {}, self.now)
        await self.view.skip(user)
        self.card.delete.assert_awaited_once()
        await self.watch_scan({"42": AlertReading(ask=Decimal(".29"))})
        self.assertIn("Voir le marché", self.channel.send.await_args.args[0])

    async def test_take_removes_after_confirmed_card_only(self):
        self.prepare_alert_buttons()
        user = interaction(19)
        await self.view.take(user)
        user.response.send_modal.assert_awaited_once()
        self.card.delete.assert_not_awaited()
        await self.bot.register_taken(user, "a", "0", "32")
        self.assertNotIn("dismissal", self.alert)
        async def verify_card_before_delete():
            position = next(iter(self.state["positions"].values()))
            self.assertEqual(position["message_id"], 100)
        self.card.delete.side_effect = verify_card_before_delete
        with patch("discord_app.position_snapshot", return_value=None):
            await asyncio.gather(*(self.bot.register_taken(interaction(19), "a", "1", "32") for _ in range(2)))
        self.assertEqual(self.state["choices"]["19:a"], "taken")
        self.assertEqual(len(self.state["positions"]), 1)
        self.card.delete.assert_awaited_once()
        self.channel.send.assert_awaited_once()
        await self.view.skip(user)
        self.assertEqual(self.state["choices"]["19:a"], "taken")

    async def test_position_publish_and_alert_delete_recover_after_restart(self):
        self.prepare_alert_buttons()
        self.channel.send.side_effect = OSError("offline")
        with patch("discord_app.position_snapshot", return_value=None), self.assertLogs("weather-alerts", "WARNING"):
            await self.bot.register_taken(interaction(19), "a", "1", "32")
        self.bot.state = json.loads(json.dumps(self.state))
        await WeatherBot.refresh_alert_prices(self.bot, {}, self.now)
        self.card.delete.assert_not_awaited()
        position_id, position = next(iter(self.bot.state["positions"].items()))
        position.pop("pending_message_until")
        self.channel.send.side_effect = None
        with patch("discord_app.position_snapshot", return_value=None):
            await WeatherBot.update_position(self.bot, position_id, position)
        self.card.delete.side_effect = OSError("offline")
        with self.assertLogs("weather-alerts", "WARNING"):
            await WeatherBot.refresh_alert_prices(self.bot, {}, self.now)
        self.card.delete.side_effect = discord.NotFound(Mock(status=404, reason="Not Found"), "Unknown Message")
        self.bot.state = json.loads(json.dumps(self.bot.state))
        await WeatherBot.refresh_alert_prices(self.bot, {}, self.now)
        self.assertTrue(self.bot.state["alerts"]["a"]["dismissal"]["removed"])
        self.assertEqual(self.bot.state["positions"][position_id]["message_id"], 100)
        self.assertEqual(self.card.delete.await_count, 2)

    async def test_open_position_notifies_once_per_revision_across_refreshes_and_restarts(self):
        base = dict(now=self.now, won=None, market={}, exit=None, observed=Decimal(12), displayed=None)
        old = {"temperature": "12.3", "when": "15 h"}
        new = {"temperature": "12.7", "when": "16 h"}
        message = self.channel.get_partial_message.return_value
        message.edit = AsyncMock()
        with patch("discord_app.position_snapshot", side_effect=[
                dict(base, forecast=peak) for peak in (old, None, new, new, old)]):
            await WeatherBot.update_position(self.bot, "p", self.pos)
            self.channel.send.assert_not_awaited()
            self.assertIn("12,3 °C", message.edit.await_args.kwargs["embed"].description)
            await WeatherBot.update_position(self.bot, "p", self.pos)
            self.assertEqual(self.pos["last_forecast"], old)
            await WeatherBot.update_position(self.bot, "p", self.pos)
            notice = self.channel.send.await_args.args[0]
            for label in ("<@19>", "Madrid · OUI sur 12 °C", "12,3 → 12,7 °C", "15 h → 16 h",
                          "contre ton pari", "Maximum projeté **13 °C**", message.jump_url):
                self.assertIn(label, notice)
            self.bot.state = json.loads(json.dumps(self.state))
            restored = self.bot.state["positions"]["p"]
            await WeatherBot.update_position(self.bot, "p", restored)
            self.channel.send.assert_awaited_once()
            await WeatherBot.update_position(self.bot, "p", restored)
            self.assertIn("dans ton sens", self.channel.send.await_args.args[0])
            self.assertEqual(self.channel.send.await_count, 2)

    async def test_pending_revision_is_recovered_before_comparing_next_forecast(self):
        old = {"temperature": "12.7", "when": "15 h"}
        later = dict(old, when="16 h")
        self.pos["last_forecast"] = old
        self.channel.send.side_effect = TimeoutError()
        snap = dict(forecast=later, observed=Decimal(12))
        with self.assertRaises(TimeoutError):
            await self.bot.notify_forecast_change(self.channel, self.pos, snap, "lien")
        restored = json.loads(json.dumps(self.pos))
        content = restored["forecast_notice"]["content"]
        self.assertIn("Seule l’heure du pic change", content)
        async def history(**kwargs):
            yield SimpleNamespace(author=self.bot.user, content=content)
        self.channel.history = history
        await self.bot.notify_forecast_change(self.channel, restored, snap, "lien")
        self.channel.send.assert_awaited_once()
        self.assertIs(restored["forecast_notice"], True)

    async def test_closed_position_never_checks_for_forecast_changes(self):
        self.pos["status"] = "closed"
        with patch("discord_app.position_snapshot") as snapshot:
            await WeatherBot.update_position(self.bot, "p", self.pos)
            snapshot.assert_not_called()
        self.channel.send.assert_not_awaited()


    async def test_threshold_uses_chosen_side_expires_and_delivers_once(self):
        user = interaction(19)
        await WeatherBot.register_price_watch(self.bot, user, "a", "45,5")
        for readings in ({}, {"42": AlertReading()}, {"99": AlertReading(ask=Decimal(".12"))},
                         {"42": AlertReading(ask=Decimal(".46"))}, {"42": AlertReading(ask=Decimal(".3"), closed=True)}):
            await self.watch_scan(readings)
        hit = {"42": AlertReading(ask=Decimal(".455"))}
        await WeatherBot.check_price_watches(self.bot, hit, self.now - timedelta(minutes=5))
        self.channel.send.assert_not_awaited()
        self.bot.state = json.loads(json.dumps(self.state))
        await self.watch_scan(hit)
        await self.watch_scan(hit)
        self.channel.send.assert_awaited_once()
        self.assertIn("<@19>", self.channel.send.await_args.args[0])
        self.assertIn("45,5 ¢", self.channel.send.await_args.args[0])
        self.assertFalse(self.bot.state["price_watches"])
        await WeatherBot.register_price_watch(self.bot, user, "a", "42")
        await WeatherBot.register_price_watch(self.bot, user, "a", "40")
        self.assertEqual(len(self.bot.state["price_watches"]), 1)
        await WeatherBot.register_price_watch(self.bot, user, "a", "0")
        self.assertFalse(self.bot.state["price_watches"])
        await WeatherBot.register_price_watch(self.bot, user, "a", "42")
        self.bot.state["alerts"]["a"]["day"] = "2020-01-01"
        await self.watch_scan(hit)
        self.assertFalse(self.bot.state["price_watches"])

    async def test_interrupted_notification_recovers_without_second_message(self):
        entry = {"owner_id": 19}
        self.channel.send.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            await self.bot.send_once(self.channel, entry, "weather_notice", "notice")
        restored = json.loads(json.dumps(entry))
        async def history(**kwargs):
            yield SimpleNamespace(author=self.bot.user, content="notice")
        self.channel.history = history
        await self.bot.send_once(self.channel, restored, "weather_notice", "new notice")
        await self.bot.send_once(self.channel, restored, "weather_notice", "new notice")
        self.channel.send.assert_awaited_once()
        self.assertIs(restored["weather_notice"], True)

    async def test_buttons_open_forms_and_stale_or_unauthorized_sale_is_rejected(self):
        user, other = interaction(19), interaction(20)
        view = PositionView(self.bot, "p")
        await view.partial(other)
        other.response.send_modal.assert_not_called()
        await view.partial(user)
        form = user.response.send_modal.await_args.args[0]
        self.assertEqual(form.revision, 0)
        self.assertIsNotNone(form.quantity)
        await WeatherBot.register_sale(self.bot, other, "p", "50 %", "2", 0)
        self.assertNotIn("partial_sales", self.pos)
        await asyncio.gather(*(WeatherBot.register_sale(self.bot, interaction(19), "p", "50 %", "2", 0) for _ in range(2)))
        self.assertEqual(len(self.pos["partial_sales"]), 1)
        await view.close(user)
        self.assertEqual(user.response.send_modal.await_args.args[0].revision, 1)
        await AlertView(self.bot, "a").watch(user)
        self.assertEqual(user.response.send_modal.await_args.args[0].title, "Préviens-moi à ce prix")

    async def test_position_tick_quotes_only_remaining_shares_and_sends_one_weather_notice(self):
        record_sale(self.pos, "4", "2", 0, self.now)
        market = {"id": 7, "feesEnabled": False, "acceptingOrders": True}
        self.pos["market_id"] = "7"
        message = self.channel.get_partial_message.return_value
        message.edit = AsyncMock()
        with (patch("position_tracking.fetch_event", return_value={"markets": [market]}),
              patch("position_tracking.live_quote", return_value=None),
              patch("position_tracking.quote_sell", return_value=None) as sell,
              patch("position_tracking.verified_source", return_value="metar"),
              patch("position_tracking.metar_text", return_value=""),
              patch("position_tracking.parse_reports", return_value=[{"time": self.now.isoformat(), "temperature": Decimal(13)}])):
            await WeatherBot.update_position(self.bot, "p", self.pos)
            await WeatherBot.update_position(self.bot, "p", self.pos)
        self.assertEqual(sell.call_args.args[2], 6)
        self.channel.send.assert_awaited_once()
        self.assertIn("OUI perdant selon le relevé", self.channel.send.await_args.args[0])
        self.assertTrue(self.pos["weather_notice"])
