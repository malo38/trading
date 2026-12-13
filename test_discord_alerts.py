import os
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import patch

os.environ.setdefault("DISCORD_SIGNALS_CHANNEL_ID", "1")

from discord_app import alert_embed, forecast_side, inspect_city
from weather_strategy import CITIES


class AlertTests(unittest.TestCase):
    def test_forecast_signal_before_peak_with_executable_yes_price(self):
        now = datetime(2026, 12, 13, 0, tzinfo=timezone.utc)
        market = {"id": "case-14", "groupItemTitle": "14°C", "closed": False,
                  "acceptingOrders": True, "resolutionStatus": "active",
                  "outcomes": '["Yes", "No"]', "clobTokenIds": '["123", "456"]'}
        event = {"slug": "test", "markets": [market]}
        forecast = ("14 h", Decimal("14.1"), datetime.fromisoformat("2026-12-13T14:00:00+09:00"))
        book_quote = {"yes": Decimal("0.32"), "yes_ask": Decimal("0.33"),
                      "no_ask": Decimal("0.69"), "tick": Decimal("0.01"), "timestamp": now}
        order_quote = {"average_price": Decimal("0.33"), "cost_usdc": Decimal("5"),
                       "payout_usdc": Decimal("15")}
        with (patch("discord_app.fetch_event", return_value=event),
              patch("discord_app.verified_source", return_value="https://aviationweather.gov/api/data/metar"),
              patch("discord_app.get_text", return_value=""),
              patch("discord_app.cached_forecast", return_value=forecast),
              patch("discord_app.live_quote", return_value=book_quote),
              patch("discord_app.quote_buy", return_value=order_quote)):
            found = inspect_city(CITIES[0], now)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["kind"], "forecast")
        embed = alert_embed(found[0]).to_dict()
        self.assertIn("PRÉVISION", embed["title"])
        self.assertIn("pas une certitude", embed["description"])
        self.assertIn("33", embed["fields"][2]["value"])

    def test_forecast_sides_respect_two_degree_margin(self):
        self.assertEqual(forecast_side("14°C", 14), "OUI")
        self.assertEqual(forecast_side("16°C", 14), "NON")
        self.assertEqual(forecast_side("12°C or below", 14), "NON")
        self.assertIsNone(forecast_side("15°C", 14))

    def test_forecast_outage_does_not_hide_confirmed_case(self):
        now = datetime(2026, 12, 13, 9, tzinfo=timezone.utc)
        market = {"id": "case-12", "groupItemTitle": "12°C", "closed": False,
                  "acceptingOrders": True, "resolutionStatus": "active",
                  "outcomes": '["Yes", "No"]', "clobTokenIds": '["123", "456"]'}
        report = {"time": now.isoformat(), "temperature": Decimal("13.8")}
        displayed = {"yes": Decimal("0.01"), "yes_ask": Decimal("0.02"),
                     "no_ask": Decimal("0.99"), "tick": Decimal("0.01"), "timestamp": now}
        quote = {"average_price": Decimal("0.99"), "cost_usdc": Decimal("5"),
                 "payout_usdc": Decimal("5.05")}
        with (patch("discord_app.fetch_event", return_value={"slug": "test", "markets": [market]}),
              patch("discord_app.verified_source", return_value="https://aviationweather.gov/api/data/metar"),
              patch("discord_app.get_text", return_value=""),
              patch("discord_app.parse_reports", return_value=[report]),
              patch("discord_app.quote_no", return_value=quote),
              patch("discord_app.live_quote", return_value=displayed),
              patch("discord_app.cached_forecast", side_effect=ValueError("offline"))):
            found = inspect_city(CITIES[0], now)
        self.assertEqual([item["kind"] for item in found], ["confirmed"])


if __name__ == "__main__":
    unittest.main()
