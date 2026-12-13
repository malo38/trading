import asyncio
import os
import unittest
from decimal import Decimal
from unittest.mock import patch

os.environ.setdefault("DISCORD_SIGNALS_CHANNEL_ID", "1")

from discord_app import alert_metadata
from position_tracking import entered_position, exit_analysis, position_embed
from position_ui import AlertView, PositionView
from weather_strategy import quote_sell


class PositionTrackingTests(unittest.TestCase):
    def test_entered_position_uses_actual_amount_and_price(self):
        entry = entered_position("5", "33,5")
        self.assertEqual(Decimal(entry["entry_price"]), Decimal("0.335"))
        self.assertAlmostEqual(float(entry["shares"]), 14.92537, places=4)
        with self.assertRaises(ValueError):
            entered_position("5", "0")

    def test_sale_review_requires_full_depth_and_real_profit(self):
        position = {"amount_usdc": "5"}
        book = {"asset_id": "123", "bids": [
            {"price": "0.40", "size": "10"}, {"price": "0.39", "size": "5"}]}
        with patch("weather_strategy.get_json", return_value=book):
            self.assertIsNone(quote_sell(None, "123", Decimal("16"), Decimal("0.01")))
            sell = quote_sell(None, "123", Decimal("15"), Decimal("0.01"))
        result = exit_analysis(position, sell)
        self.assertFalse(result["review_sale"])
        book["bids"] = [{"price": "0.45", "size": "15"}]
        with patch("weather_strategy.get_json", return_value=book):
            sell = quote_sell(None, "123", Decimal("15"), Decimal("0.01"))
        self.assertTrue(exit_analysis(position, sell)["review_sale"])

    def test_alert_metadata_keeps_the_correct_side_token(self):
        candidate = {"kind": "forecast", "city": "Madrid", "day": "2026-12-13",
                     "side": "NON", "event": {"slug": "test"},
                     "market": {"id": "77", "groupItemTitle": "16°C",
                                "clobTokenIds": '["123", "456"]'}}
        alert_id, metadata = alert_metadata(candidate)
        self.assertEqual(alert_id, "f-77")
        self.assertEqual(metadata["token"], "456")
        async def check_views():
            self.assertTrue(AlertView(None, alert_id).is_persistent())
            self.assertTrue(PositionView(None, "abcd1234").is_persistent())
        asyncio.run(check_views())

    def test_position_embed_distinguishes_estimate_and_realized_sale(self):
        position = {"status": "open", "city": "Madrid", "side": "NON", "market_title": "16°C",
                    "event_slug": "test", "amount_usdc": "5", "entry_price": "0.335",
                    "shares": "14.925373", "opened_at": "2026-12-13T08:00:00+00:00"}
        embed = position_embed(position).to_dict()
        self.assertIn("Position déclarée", embed["description"])
        position["status"] = "closed"
        position["actual_proceeds_usdc"] = "6.2"
        fields = position_embed(position).to_dict()["fields"]
        self.assertIn("+1.20 USDC", fields[-1]["value"])


if __name__ == "__main__":
    unittest.main()
