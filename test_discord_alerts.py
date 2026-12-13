import asyncio
import json
import os
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, Mock, patch

os.environ.setdefault("DISCORD_SIGNALS_CHANNEL_ID", "1")

from discord_app import (WeatherBot, alert_embed, alert_metadata, inspect_city, record_results,
                        chances_text, current_estimate, signal_already_published)
from position_ui import AlertView
from weather_strategy import CITIES


class AlertTests(unittest.TestCase):
    def test_ensemble_prices_selected_side_in_alert_and_rejects_expensive_depth(self):
        now = datetime(2026, 12, 13, 0, tzinfo=timezone.utc)
        market = {"id": "case-14", "groupItemTitle": "14°C", "closed": False,
                  "acceptingOrders": True, "resolutionStatus": "active",
                  "outcomes": '["Yes", "No"]', "clobTokenIds": '["123", "456"]'}
        event = {"slug": "test", "markets": [market]}
        high = {"time": now.isoformat(), "temperature": Decimal("12")}
        market["feesEnabled"] = False
        book_quote = {"yes": Decimal("0.32"), "yes_ask": Decimal("0.33"),
                      "no_ask": Decimal("0.69"), "tick": Decimal("0.01"), "timestamp": now}
        def book(session, token):
            price = "0.33" if token == "123" else "0.80"
            return {"asset_id": token, "tick_size": "0.01", "asks": [{"price": price, "size": "50"}]}
        with (patch("discord_app.fetch_event", return_value=event),
              patch("discord_app.city_evidence", return_value=(high, {14: 18, 15: 22})),
              patch("discord_app.buy_book", side_effect=book),
              patch("discord_app.live_quote", return_value=book_quote)):
            found = inspect_city(CITIES[0], now)
            # Cheap first level, affordable average, but the last part is above the 40-cent cap.
            split = {"asset_id": "123", "tick_size": "0.01", "asks": [
                {"price": "0.32", "size": "14"}, {"price": "0.41", "size": "10"}]}
            with patch("discord_app.buy_book", side_effect=lambda ses, t: split if t == "123" else book(ses, t)):
                self.assertEqual(inspect_city(CITIES[0], now), [])
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["kind"], "forecast")
        self.assertEqual(alert_metadata(found[0])[1]["signal_peak"], 15)
        embed = alert_embed(alert_metadata(found[0])[1]).to_dict()
        self.assertIn("PRÉVISION", embed["title"])
        self.assertIn("exactement 14 °C", embed["description"])
        evidence, price = embed["fields"]
        for expected in ("45 % de chances", "18 scénarios favorables sur 40", "12 °C"):
            self.assertIn(expected, evidence["value"])
        self.assertIn("coûtait en moyenne **33 ¢**", price["value"])
        self.assertIn("fixe la limite à **40 ¢ par part**", price["value"])

    def test_single_forecast_alert_even_after_restart_and_price_change(self):
        day = datetime.now(timezone.utc).date().isoformat()
        def candidate(market_id, title, side, edge):
            return {"kind": "forecast", "city": "Madrid", "day": day, "signal_peak": 12,
                    "side": side, "net_edge": Decimal(edge), "event": {"slug": "event"},
                    "quote": {"average_price": Decimal("0.30")},
                    "displayed": {"timestamp": datetime.now(timezone.utc)},
                    "value": {"probability": Decimal("0.5"), "price_limit": Decimal("0.45"),
                              "hits": 20, "members": 40, "margin": Decimal("0.05")},
                    "market": {"id": market_id, "groupItemTitle": title, "clobTokenIds": '["11","22"]'}}
        yes = candidate("a", "12°C", "OUI", "0.12")
        no = candidate("b", "13°C", "NON", "0.16")

        async def scan(state):
            bot = Mock(state=state, lock=asyncio.Lock(), is_closed=Mock(side_effect=[False, True]))
            channel = AsyncMock()
            channel.send.return_value = Mock(id=32, created_at=datetime.now(timezone.utc))
            bot.channel = AsyncMock(return_value=channel)
            with (patch("discord_app.CITIES", [CITIES[-1]]),
                  patch("discord_app.inspect_city", return_value=[yes, no]),
                  patch("discord_app.alert_embed"), patch("discord_app.save_state"),
                  patch("discord_app.asyncio.sleep", new_callable=AsyncMock)):
                await WeatherBot.scan_loop(bot)
            return channel.send.await_count
        state = {"sent": []}
        self.assertEqual(asyncio.run(scan(state)), 1)
        self.assertEqual(list(state["alerts"]), ["f-b"])  # Higher edge wins, even when presented second.
        persisted = json.loads(json.dumps(state))
        yes["net_edge"] = Decimal("0.20")
        self.assertEqual(asyncio.run(scan(persisted)), 0)
        yes["signal_peak"] = no["signal_peak"] = 14
        self.assertEqual(asyncio.run(scan(persisted)), 1)

    def test_old_alerts_and_independent_weather_signals(self):
        candidate = {"kind": "forecast", "city": "Paris", "day": "2026-12-13", "signal_peak": 12}
        old = {"kind": "forecast", "city": "Paris", "day": "2026-12-13", "message_id": 1}
        self.assertTrue(signal_already_published(candidate, [old]))
        self.assertTrue(signal_already_published(candidate, [dict(old, forecast_temp="12.2")]))
        for different in ({"message_id": None}, {"city": "Madrid"}, {"day": "2026-12-12"},
                          {"kind": "confirmed"}, {"signal_peak": 14}):
            self.assertFalse(signal_already_published(candidate, [dict(old, **different)]))

    def test_observed_top_bracket_requires_reached_threshold_and_prices_yes(self):
        now = datetime(2026, 12, 13, 9, tzinfo=timezone.utc)
        market = {"id": "42", "feesEnabled": False, "groupItemTitle": "15°C or higher", "acceptingOrders": True,
                  "outcomes": '["Yes", "No"]', "clobTokenIds": '["123", "456"]'}
        quote = {"average_price": Decimal("0.90"), "cost_usdc": Decimal("5"), "payout_usdc": Decimal("5.52"), "levels": [(Decimal("0.90"), 6)],
                 "shares": Decimal("5.56"), "fee_usdc": Decimal("0.001")}
        displayed = {"yes": Decimal("0.90"), "tick": Decimal("0.01"), "yes_ask": Decimal("0.90"),
                     "no_ask": None, "timestamp": now}
        with (patch("discord_app.fetch_event", return_value={"markets": [market], "slug": "event"}),
              patch("discord_app.verified_source"), patch("discord_app.get_text") as metar,
              patch("discord_app.buy_book", return_value={"tick_size": "0.01"}),
              patch("discord_app.quote_buy", return_value=quote) as buy,
              patch("discord_app.live_quote", return_value=displayed)):
            metar.return_value = "RJTT 130900Z 00000KT 15/01 RMK T01440010"
            self.assertEqual(inspect_city(CITIES[0], now), [])
            buy.assert_not_called()
            metar.return_value = "RJTT 130900Z 00000KT 15/01 RMK T01450010"
            found, = inspect_city(CITIES[0], now)
            self.assertEqual(buy.call_args.args[1], "123")
            key, record = alert_metadata(found)
            self.assertIn("OUI sur 15 °C ou plus", alert_embed(record).title)
            self.assertIn("d’au moins 15 °C", alert_embed(record).description)
            self.assertIn("gagnant si la mesure reste valide", alert_embed(record).fields[0].value)
            self.assertEqual((key, record["token"], record["quoted_price"], record["max_temp"]),
                             ("c-42", "123", "0.90", "14.5"))
            buy.return_value = None
            self.assertEqual(inspect_city(CITIES[0], now), [])

    def test_bilan_counts_published_alerts_and_only_my_closed_sales(self):
        alert = {"city": "Madrid", "side": "OUI", "market_title": "15°C or higher", "kind": "confirmed",
                 "market_id": "42", "message_id": 300, "quoted_price": "0.81"}
        opposite = dict(alert, side="NON", kind="forecast", message_id=301)
        pending = dict(alert, market_id="43", message_id=302)
        unpublished = dict(alert, message_id=None)
        alerts = {"c-42": alert, "f-42": opposite, "c-43": pending, "draft": unpublished}
        event = {"markets": [{"id": 42, "closed": True, "resolutionStatus": "resolved", "outcomePrices": '["1","0"]'},
                             {"id": 43, "closed": True, "outcomePrices": '["1","0"]'}]}
        sale = {"status": "closed", "owner_id": 1, "actual_proceeds_usdc": "4.20", "amount_usdc": "5"}
        state = {"alerts": alerts, "choices": {"1:c-42": "skipped"},
                 "positions": {"mine": sale, "open": dict(sale, status="open"), "other": dict(sale, owner_id=2)}}
        self.assertTrue(record_results([alert, opposite, pending], event))
        self.assertFalse(record_results([alert, opposite, pending], event))
        self.assertNotIn("won", pending)

        async def click():
            view = AlertView(Mock(state=state), "c-42")
            button = next(item for item in view.children if item.label == "Bilan")
            interaction = Mock(user=Mock(id=1), response=AsyncMock())
            await button.callback(interaction)
            response = interaction.response.send_message.await_args
            self.assertTrue(response.kwargs["ephemeral"])
            return response.args[0]
        summary = asyncio.run(click())
        for expected in ("81 ¢", "relevés · 1 gagnée, 0 perdue, 1 en attente",
                         "prévisions · 0 gagnée, 1 perdue", "0,80 USDC de perte"):
            self.assertIn(expected, summary)

    def test_unanimity_is_a_model_count_and_not_certain_winnings(self):
        for probability, hits in ((1, 40), (0, 0)):
            text = chances_text(probability, hits, 40)
            self.assertIn("40 scénarios", text)
            self.assertNotIn("100 %", text)
            self.assertNotIn("0 %", text)
        self.assertIn("perdant si la mesure reste valide", chances_text(0, 0, 0))

    def test_refresh_warns_when_last_share_is_above_limit_or_no_full_quote(self):
        alert = {"city_slug": "madrid", "market_title": "12°C", "side": "OUI",
                 "market_id": "42", "token": "123", "day": "2026-12-13"}
        market = {"id": 42, "acceptingOrders": True, "feesEnabled": False}
        with (patch("discord_app.market_date", return_value=datetime.fromisoformat(alert["day"]).date()),
              patch("discord_app.fetch_event", return_value={"markets": [market]}),
              patch("discord_app.city_evidence", return_value=({"temperature": Decimal(10)}, {12: 25, 13: 25})),
              patch("discord_app.buy_book", return_value={"tick_size": "0.01"}),
              patch("discord_app.quote_buy") as quote):
            quote.return_value = {"average_price": Decimal(".42"), "levels": [(Decimal(".46"), 10)]}
            refreshed = current_estimate(alert)
            for detail in ("exactement 12 °C", "25 scénarios favorables sur 50", "42 ¢", "45 ¢",
                           "dépasserait la limite", "Vérifié"):
                self.assertIn(detail, refreshed)
            quote.return_value = None
            self.assertIn("ne peut pas vérifier", current_estimate(alert))

    def test_help_reads_the_existing_bet_without_registering_a_trade(self):
        alert = {"city": "Madrid", "side": "NON", "market_title": "13°C", "quoted_price": "0.33"}
        state = {"alerts": {"a": alert}}
        async def click():
            view = AlertView(Mock(state=state), "a")
            button = next(b for b in view.children if b.label == "Comprendre ce pari")
            response = AsyncMock()
            await button.callback(Mock(response=response))
            self.assertTrue(response.send_message.await_args.kwargs["ephemeral"])
            return response.send_message.await_args.args[0]
        message = asyncio.run(click())
        for detail in ("différent de 13 °C", "12 °C et 14 °C", "0,33 USDC", "J’ai déjà acheté"):
            self.assertIn(detail, message)
        self.assertNotIn("positions", state)

    def test_rewrites_existing_cards_once_and_preserves_legacy_evidence(self):
        async def migrate():
            record = {"city": "Madrid", "side": "NON", "market_title": "13°C",
                      "kind": "forecast", "event_slug": "x", "day": "2026-12-13", "message_id": 1}
            from discord import Embed
            original = Embed(title="🔭 PRÉVISION · Madrid · NON sur 13 °C", description="Prévision d’origine.")
            msg = Mock(id=1, author=Mock(id=9), created_at=datetime.now(timezone.utc), embeds=[original],
                       components=[], edit=AsyncMock())
            async def history(limit):
                yield msg
            channel = Mock(history=history)
            app = Mock(state={"alerts": {"f-1": record}}, user=Mock(id=9), channel=AsyncMock(return_value=channel))
            with patch("discord_app.save_state"):
                await WeatherBot.backfill_recent_alerts(app)
                rebuilt = msg.edit.await_args.kwargs["embed"]
                self.assertIn("différent de 13 °C", rebuilt.description)
                self.assertIn("Ancienne alerte", [f.name for f in rebuilt.fields])
                self.assertEqual(record["original_embed"], original.to_dict())
                msg.embeds = [rebuilt]
                msg.components = [Mock(children=[Mock(custom_id="weather:help:f-1")])]
                await WeatherBot.backfill_recent_alerts(app)
                msg.edit.assert_awaited_once()
        asyncio.run(migrate())

    def test_forecast_outage_does_not_hide_confirmed_case(self):
        now = datetime(2026, 12, 13, 9, tzinfo=timezone.utc)
        market = {"id": "case-12", "feesEnabled": False, "groupItemTitle": "12°C", "closed": False,
                  "acceptingOrders": True, "resolutionStatus": "active",
                  "outcomes": '["Yes", "No"]', "clobTokenIds": '["123", "456"]'}
        report = {"time": now.isoformat(), "temperature": Decimal("13.8")}
        displayed = {"yes": Decimal("0.01"), "yes_ask": Decimal("0.02"),
                     "no_ask": Decimal("0.99"), "tick": Decimal("0.01"), "timestamp": now}
        quote = {"average_price": Decimal("0.99"), "cost_usdc": Decimal("5"),
                 "payout_usdc": Decimal("5.05"), "levels": [(Decimal("0.99"), 6)],
                 "shares": Decimal("5.05"), "fee_usdc": Decimal("0")}
        with (patch("discord_app.fetch_event", return_value={"slug": "test", "markets": [market]}),
              patch("discord_app.verified_source", return_value="https://aviationweather.gov/api/data/metar"),
              patch("discord_app.get_text", return_value=""),
              patch("discord_app.parse_reports", return_value=[report]),
              patch("discord_app.quote_buy", return_value=quote),
              patch("discord_app.live_quote", return_value=displayed),
              patch("discord_app.buy_book", return_value={"tick_size": "0.01"}),
              patch("discord_app.ensemble", side_effect=ValueError("offline"))):
            found = inspect_city(CITIES[0], now)
        self.assertEqual([item["kind"] for item in found], ["confirmed"])


if __name__ == "__main__":
    unittest.main()
