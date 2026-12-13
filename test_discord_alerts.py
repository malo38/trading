import asyncio
import os
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, Mock, patch

os.environ.setdefault("DISCORD_SIGNALS_CHANNEL_ID", "1")

from discord_app import alert_embed, alert_metadata, inspect_city, record_results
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
        embed = alert_embed(found[0]).to_dict()
        self.assertIn("PRÉVISION", embed["title"])
        self.assertIn("pas une certitude", embed["description"])
        self.assertIn("33", embed["fields"][3]["value"])
        self.assertIn("45 %", embed["fields"][0]["value"])
        self.assertIn("40.00 ¢", embed["fields"][0]["value"])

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
            self.assertIn("OUI sur 15°C or higher", alert_embed(found).title)
            key, record = alert_metadata(found)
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
        for expected in ("81.00 ¢", "Relevés · Réussites : 1 · Échecs : 0 · En attente : 1",
                         "Prévisions · Réussites : 0 · Échecs : 1", "-0.80 USDC"):
            self.assertIn(expected, summary)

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
