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
        self.assertIn("Mise **5,00 USDC** · Achat **33,5 ¢/part**", embed["description"])
        position["status"] = "closed"
        position["actual_proceeds_usdc"] = "6.2"
        sale = position_embed(position).description
        self.assertIn("Vente déclarée", sale)
        self.assertIn("Retour **6,20 USDC** · Bénéfice **+1,20 USDC**", sale)
        self.assertNotIn("Revente maintenant", sale)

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
        card = position_embed(pos, snap)
        self.assertEqual(card.title, "📍 Madrid · NON sur 16 °C")
        self.assertIn("Retour estimé **6,35 USDC** · Bénéfice **+1,35 USDC**", card.description)
        self.assertIn("Autre température → Retour **9,95 USDC** · Bénéfice **+4,95 USDC**", card.description)
        self.assertIn("Max 16 °C → Retour **0 USDC** · Perte **−5,00 USDC**", card.description)
        snap["exit"] = exit_analysis(pos, {"proceeds_usdc": Decimal("4.10")})
        self.assertIn("Perte **−0,90 USDC** (−18,0 %)", position_embed(pos, snap).description)
        snap.update(won=False, market={"closed": True}, exit=None)
        settled = position_embed(pos, snap).description
        self.assertIn("Règlement · Perdant", settled)
        self.assertIn("−5,00 USDC", settled)
        self.assertNotIn("Revente maintenant", settled)

    def test_city_clock_and_approved_position_format(self):
        time = datetime(2026, 12, 13, 12, 32, 39, tzinfo=timezone.utc)
        pos = dict(entered_position("1", "22"), status="open", side="OUI", market_title="12°C",
                   event_slug="test")
        snap = dict(market={}, won=None, exit=exit_analysis(pos, {"proceeds_usdc": Decimal("1.354")}),
                    displayed={"yes": Decimal("0.33")}, observed=Decimal("9"), now=time)
        for slug, city, clock in (("madrid", "Madrid", "13 h 32"), ("paris", "Paris", "13 h 32"),
                                  ("london", "Londres", "12 h 32"), ("tokyo", "Tokyo", "21 h 32"),
                                  ("seoul", "Séoul", "21 h 32"), ("shanghai", "Shanghai", "20 h 32")):
            with self.subTest(city=city):
                card = position_embed(dict(pos, city_slug=slug, city=city), snap)
                self.assertEqual(card.footer.text, f"🕒 {clock} · Heure de {city}")
                self.assertIn("Retour estimé **1,35 USDC** · Bénéfice **+0,35 USDC** (+35,4 %)", card.description)
                self.assertIn("Max 12 °C → Retour **≈ 4,55 USDC** · Bénéfice **≈ +3,55 USDC**", card.description)
                self.assertIn("Autre température → Retour **0 USDC** · Perte **−1,00 USDC**", card.description)
                self.assertIn("Max atteint **9 °C** · METAR", card.description)
                self.assertIn("Cote du OUI **33 %** · Polymarket", card.description)
        close = dict(pos, city="Madrid", status="closed", closed_at="2026-07-12T23:10:00+00:00",
                     actual_proceeds_usdc="1.50")
        self.assertEqual(position_embed(close).footer.text, "🕒 13/07 · 01 h 10 · Heure de Madrid")

    def test_bracket_labels_and_side_on_position_card(self):
        pos = dict(entered_position("1", "50"), city="Madrid", status="open", event_slug="test")
        for title, side, winner, loser in (
                ("12°C or higher", "NON", "Max < 12 °C", "Max 12 °C ou plus"),
                ("-2°C or below", "OUI", "Max -2 °C ou moins", "Max > -2 °C")):
            card = position_embed(dict(pos, side=side, market_title=title))
            self.assertIn(f"{winner} → Retour **≈ 2,00 USDC**", card.description)
            self.assertIn(f"{loser} → Retour **0 USDC**", card.description)

    def test_no_resale_amount_when_fees_or_depth_unavailable(self):
        pos = dict(entered_position("5", "50"), city_slug="madrid", day="2026-12-13", market_id="42",
                   token="99", side="NON", status="open", city="Madrid", market_title="16°C",
                   event_slug="test", opened_at="2026-12-13T08:00:00+00:00")
        market = {"id": 42, "acceptingOrders": True, "feesEnabled": True}
        with (patch("position_tracking.fetch_event", return_value={"markets": [market]}),
              patch("position_tracking.live_quote", return_value=None),
              patch("position_tracking.quote_sell", return_value=None) as quote):
            self.assertIn("Frais de revente inconnus", position_embed(pos, position_snapshot(pos)).description)
            quote.assert_not_called()
            market["feesEnabled"] = False
            resale = position_embed(pos, position_snapshot(pos)).description.split("🏁")[0]
            self.assertIn("acheteurs", resale)
            self.assertNotIn("Retour estimé", resale)


if __name__ == "__main__":
    unittest.main()
