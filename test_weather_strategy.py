import json
import unittest
from datetime import date, datetime, timezone
from decimal import Decimal
from unittest.mock import patch

from weather_strategy import (CITIES, observed_markets, in_window, parse_reports,
                              mark_no, metar_text, quote_no, rounded_celsius, settled_no, upper_bound)


class WeatherStrategyTests(unittest.TestCase):
    def test_metar_reused_within_minute_and_station_only(self):
        metar_text.cache_clear()
        self.addCleanup(metar_text.cache_clear)
        with patch("weather_strategy.get_text", side_effect=["A", "B", "C"]) as fetch:
            self.assertEqual(metar_text("station-a", 1), "A")
            self.assertEqual(metar_text("station-b", 1), "B")
            self.assertEqual(metar_text("station-a", 1), "A")
            self.assertEqual(metar_text("station-a", 2), "C")
            self.assertEqual(fetch.call_count, 3)

    def test_windows_use_paris_time(self):
        now = datetime(2026, 12, 12, 11, 30, tzinfo=timezone.utc)
        self.assertTrue(in_window(CITIES[0], now))
        self.assertFalse(in_window(CITIES[3], now))

    def test_metar_routine_correction_local_day_and_rounding(self):
        raw = '\n'.join([
            'METAR RJTT 120100Z 00000KT 9999 13/10 Q1010 RMK T01390133',
            'SPECI RJTT 120200Z 00000KT 9999 19/10 Q1010 RMK T01900100',
            'METAR RJTT 120300Z 00000KT 9999 14/10 Q1010 RMK T01400100',
            'METAR COR RJTT 120300Z 00000KT 9999 15/10 Q1010 RMK T01500100',
            'METAR RJTT 121500Z 00000KT 9999 22/10 Q1010 RMK T02200100',
        ])
        reports = parse_reports(raw, CITIES[0], date(2026, 12, 12),
                                datetime(2026, 12, 12, 16, tzinfo=timezone.utc))
        self.assertEqual([x['temperature'] for x in reports], [Decimal('13.9'), Decimal('15')])
        self.assertEqual(rounded_celsius(Decimal('-8.5')), -8)
        self.assertEqual(rounded_celsius(Decimal('13.9')), 14)

    def test_only_below_observed_max(self):
        market = lambda title: {'id': title, 'groupItemTitle': title, 'closed': False,
                                'acceptingOrders': True, 'resolutionStatus': 'active',
                                'outcomes': json.dumps(['Yes', 'No']),
                                'clobTokenIds': json.dumps(['123', '456'])}
        event = {'markets': [market('12°C or below'), market('13°C'),
                             market('14°C'), market('15°C or higher')]}
        self.assertEqual([x['market']['groupItemTitle'] for x in observed_markets(event, 14)], ['12°C or below', '13°C'])
        self.assertIsNone(upper_bound('15°C or higher'))

    def test_requires_executable_ask(self):
        token = '456'
        book = {'asset_id': token, 'timestamp': str(int(datetime.now(timezone.utc).timestamp() * 1000)),
                'asks': [], 'min_order_size': '5'}
        with patch('weather_strategy.get_json', return_value=book):
            self.assertIsNone(quote_no(None, token, Decimal('5')))
        book['asks'] = [{'price': '0.95', 'size': '10'}]
        with patch('weather_strategy.get_json', return_value=book):
            result = quote_no(None, token, Decimal('5'))
        self.assertEqual(result['cost_usdc'], Decimal('5'))
        self.assertGreater(result['payout_usdc'], result['cost_usdc'])
        with patch('weather_strategy.get_json', return_value=book):
            cheaper_fee = quote_no(None, token, Decimal('5'), Decimal('0.01'))
        self.assertGreater(cheaper_fee['payout_usdc'], result['payout_usdc'])

    def test_settlement_requires_official_binary_result(self):
        market = {'closed': True, 'resolutionStatus': 'active', 'outcomePrices': '["0", "1"]'}
        self.assertIsNone(settled_no(market))
        market['resolutionStatus'] = 'resolved'
        self.assertTrue(settled_no(market))

    def test_exit_mark_requires_bid_depth(self):
        token = '456'
        book = {'asset_id': token,
                'timestamp': str(int(datetime.now(timezone.utc).timestamp() * 1000)),
                'bids': [{'price': '0.97', 'size': '3'}, {'price': '0.96', 'size': '2'}]}
        with patch('weather_strategy.get_json', return_value=book):
            self.assertIsNone(mark_no(None, token, Decimal('6')))
            mark = mark_no(None, token, Decimal('5'))
        self.assertEqual(mark['bid'], Decimal('0.97'))
        self.assertLess(mark['proceeds_usdc'], Decimal('4.83'))


if __name__ == '__main__':
    unittest.main()
