import asyncio
import os
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import patch

os.environ.setdefault("DISCORD_SIGNALS_CHANNEL_ID", "1")

from discord_app import alert_metadata
from position_tracking import entered_position, exit_analysis, position_embed, position_snapshot
from position_ui import AlertView, PositionView
from weather_odds import winning_condition, net_result
from weather_strategy import quote_sell


class PositionTrackingTests(unittest.TestCase):
    def test_conditions_cover_both_sides_and_inclusive_limits(self):
        for title, yes_text, no_text in (
            ("-2°C", "exactement -2 °C", "différent de -2 °C"),
            ("12°C or higher", "d’au moins 12 °C", "inférieur à 12 °C"),
            ("12°C or below", "de 12 °C ou moins", "supérieur à 12 °C"),
        ):
            self.assertIn(yes_text, winning_condition(title, "OUI"))
            self.assertIn(no_text, winning_condition(title, "NON"))
        self.assertEqual(net_result(Decimal("-0.001")), "0,00 USDC de gain ou de perte")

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
        self.assertIn("différent de 16 °C", embed["description"])
        self.assertIn("Prix de vente indisponible.", embed["fields"][0]["value"])
        position["status"] = "closed"
        position["actual_proceeds_usdc"] = "6.2"
        result, = position_embed(position).fields
        self.assertIn("réellement récupéré", result.name)
        self.assertIn("6,20 USDC", result.value)
        self.assertIn("1,20 USDC de bénéfice", result.value)

    def test_position_shows_immediate_net_proceeds_and_separate_settlement(self):
        entry = entered_position("5", "50", "9,95")
        pos = dict(entry, status="open", city="Madrid", side="NON", market_title="16°C",
                   event_slug="test", opened_at="2026-12-13T08:00:00+00:00")
        self.assertEqual(Decimal(pos["shares"]), Decimal("9.95"))
        with self.assertRaises(ValueError):
            entered_position("5", "50", "nan")
        book = {"asset_id": "42", "bids": [{"price": "0.66", "size": "5"}, {"price": "0.62", "size": "5"}]}
        with patch("weather_strategy.get_json", return_value=book):
            sell = quote_sell(None, "42", Decimal(pos["shares"]), Decimal("0.01"))
        snap = dict(market={}, won=None, sell=sell, exit=exit_analysis(pos, sell), observed=None,
                    displayed=None, now=datetime.now(timezone.utc))
        sale, hold = position_embed(pos, snap).fields
        self.assertIn("revends tout", sale.name)
        self.assertIn("6,35 USDC", sale.value)
        self.assertIn("1,35 USDC de bénéfice", sale.value)
        self.assertIn("Revente à examiner", sale.value)
        for expected in ("9,95 USDC", "4,95 USDC de bénéfice", "tu perds ta mise de 5,00 USDC"):
            self.assertIn(expected, hold.value)
        snap["exit"] = exit_analysis(pos, {"proceeds_usdc": Decimal("4.10")})
        self.assertIn("0,90 USDC de perte", position_embed(pos, snap).fields[0].value)
        snap.update(won=False, market={"closed": True}, exit=None)
        settled, = position_embed(pos, snap).fields
        self.assertIn("Pari perdu", settled.name)
        self.assertIn("5,00 USDC de perte", settled.value)

    def test_no_resale_amount_when_fees_or_depth_unavailable(self):
        pos = dict(entered_position("5", "50"), city_slug="madrid", day="2026-12-13", market_id="42",
                   token="99", side="NON", status="open", city="Madrid", market_title="16°C",
                   event_slug="test", opened_at="2026-12-13T08:00:00+00:00")
        market = {"id": 42, "acceptingOrders": True, "feesEnabled": True}
        with (patch("position_tracking.fetch_event", return_value={"markets": [market]}),
              patch("position_tracking.live_quote", return_value=None),
              patch("position_tracking.quote_sell", return_value=None) as quote):
            self.assertIn("Frais de vente inconnus", position_embed(pos, position_snapshot(pos)).fields[0].value)
            quote.assert_not_called()
            market["feesEnabled"] = False
            body = position_embed(pos, position_snapshot(pos)).fields[0].value
            self.assertIn("acheteurs", body)
            self.assertNotIn("USDC", body)


if __name__ == "__main__":
    unittest.main()
