import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
import strategy_scan as scan
import strategy_app


def market(line, condition, over, under):
    threshold = int(line + 0.5)
    return {
        "active": True, "closed": False, "acceptingOrders": True, "tradingEligible": True,
        "conditionId": condition, "slug": f"total-{line}", "version": "v2",
        "feeSchedule": {"rate": 0.05}, "sportsMarketType": "totals", "line": line,
        "marketMetadata": {"line_family": "full.total"},
        "outcomes": '["Over", "Under"]', "clobTokenIds": f'["{over}", "{under}"]',
        "description": f'This market will resolve to "Over" if score is {threshold}. '
                       f'This market will resolve to "Under" if score is less. 50-50.',
        "resolutionSource": "https://www.nba.com/", "bestAsk": 0.45, "bestBid": 0.55,
    }


class StrategyTests(unittest.TestCase):
    def test_exact_share_fill_includes_fees_and_minimum(self):
        book = {"min_order_size": "5", "asks": [{"price": "0.4", "size": "3"},
                                                  {"price": "0.5", "size": "4"}],
                "bids": [{"price": "0.39", "size": "8"}]}
        self.assertIsNone(scan.buy_shares(book, 4, 0.05))
        fill = scan.buy_shares(book, 5, 0.05)
        self.assertAlmostEqual(fill["cash"], 2.261)
        self.assertEqual(fill["best_bid"], 0.39)

    def test_threshold_bundle_requires_both_books_and_positive_guarantee(self):
        lower = market(209.5, "a", "over-low", "under-low")
        upper = market(213.5, "b", "over-high", "under-high")
        books = {
            "over-low": {"min_order_size": "5", "asks": [{"price": "0.41", "size": "10"}],
                         "bids": [{"price": "0.40", "size": "10"}]},
            "under-high": {"min_order_size": "5", "asks": [{"price": "0.51", "size": "10"}],
                           "bids": [{"price": "0.50", "size": "10"}]},
        }
        event = {"slug": "game", "title": "Match", "startTime": "2026-12-12T01:00:00Z",
                 "markets": [lower, upper]}
        with patch.object(scan, "book_for", side_effect=lambda token, condition: books[token]):
            rows = scan.threshold_candidates(event)
        self.assertEqual(len(rows), 1)
        self.assertGreater(rows[0]["minimum_profit_usd"], 0.1)
        books["under-high"]["asks"][0]["price"] = "0.60"
        with patch.object(scan, "book_for", side_effect=lambda token, condition: books[token]):
            self.assertEqual(scan.threshold_candidates(event), [])

    def test_bookmaker_probabilities_remove_overround(self):
        now = datetime.now(timezone.utc)
        game = {"bookmakers": [{"last_update": now.isoformat(),
                                "markets": [{"key": "h2h", "outcomes": [
                                    {"name": "San Antonio Spurs", "price": 2.0},
                                    {"name": "Boston Celtics", "price": 2.0}]}]}
                               for _ in range(3)]}
        consensus = scan.bookmaker_consensus(game, now)
        self.assertEqual(consensus["spurs"]["probability"], 0.5)
        self.assertEqual(consensus["celtics"]["bookmakers"], 3)

    def test_equal_split_resolution_settles_bundle_without_invented_profit(self):
        position = {"status": "open", "event_slug": "game", "shares": 5,
                    "stake_usd": 4.7, "legs": [
                        {"condition_id": "a", "outcome_index": 0},
                        {"condition_id": "b", "outcome_index": 1}]}
        def fake_json(url):
            condition = url.split("condition=")[-1]
            return {"data": [{"condition_id": condition, "status": "resolved",
                              "resolved_at": "2026-12-11T00:00:00Z",
                              "payouts": [500000, 500000]}]}
        with patch.object(strategy_app.weather, "get_json", side_effect=fake_json):
            strategy_app.resolve([position])
        self.assertEqual(position["status"], "settled")
        self.assertAlmostEqual(position["paper_pnl_usd"], 0.3)


if __name__ == "__main__":
    unittest.main()
