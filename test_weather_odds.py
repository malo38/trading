import json
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import Mock, patch

from weather_odds import dashboard_quotes, cents, displayed_price, live_quote, percent


class WeatherOddsTests(unittest.TestCase):
    def test_midpoint_and_wide_spread_last_trade(self):
        book = {'bids': [{'price': '0.34', 'size': '20'}],
                'asks': [{'price': '0.40', 'size': '10'}]}
        self.assertEqual(displayed_price(book), Decimal('0.37'))
        book['asks'][0]['price'] = '0.50'
        self.assertIsNone(displayed_price(book))
        self.assertEqual(displayed_price(book, Decimal('0.39')), Decimal('0.39'))

    def test_site_style_percent_bounds(self):
        self.assertEqual(percent(Decimal('0.004')), '< 1 %')
        self.assertEqual(percent(Decimal('0.934')), '93 %')
        self.assertEqual(percent(Decimal('0.996')), '> 99 %')
        self.assertEqual(percent(Decimal('0.9855')), '98.6 %')
        self.assertEqual(cents(Decimal('0.019'), Decimal('0.001')), '1.9 ¢')
        self.assertEqual(cents(Decimal('0.99'), Decimal('0.001')), '99.0 ¢')
        self.assertEqual(cents(Decimal('0.999'), Decimal('0.001')), '99.9 ¢')

    def test_live_quote_uses_last_trade_when_spread_is_wide(self):
        market = {'outcomes': json.dumps(['Yes', 'No']),
                  'clobTokenIds': json.dumps(['123', '456'])}
        book = {'asset_id': '123', 'tick_size': '0.001', 'last_trade_price': '0.42',
                'timestamp': str(int(datetime.now(timezone.utc).timestamp() * 1000)),
                'bids': [{'price': '0.3', 'size': '10'}],
                'asks': [{'price': '0.5', 'size': '10'}]}
        with patch('weather_odds.get_json', return_value=book) as get:
            quote = live_quote(None, market)
        self.assertEqual(quote['yes'], Decimal('0.42'))
        self.assertEqual(quote['yes_ask'], Decimal('0.5'))
        self.assertEqual(quote['no_ask'], Decimal('0.7'))
        self.assertEqual(get.call_count, 1)

    def test_dashboards_use_each_tokens_actual_sell_offers(self):
        market = {'outcomes': '["Yes", "No"]', 'clobTokenIds': '["10","11"]'}
        other = dict(market, clobTokenIds='["20","21"]')
        def book(token, bids, asks, last=None):
            return {'asset_id': token, 'bids': [{'price': p, 'size': '9'} for p in bids],
                    'asks': [{'price': p, 'size': '9'} for p in asks], 'tick_size': '.001', 'last_trade_price': last}
        session = Mock()
        session.post.return_value.json.return_value = [
            book('11', [], ['.999']), book('20', [], ['.26']), book('10', ['.004'], ['.005'])]
        quotes = dashboard_quotes(session, [market, other])
        self.assertEqual(quotes['10']['no_ask'], Decimal('.999'))
        self.assertEqual(quotes['10']['yes_ask'], Decimal('.005'))
        self.assertIsNone(quotes['20']['yes'])
        self.assertEqual(quotes['20']['yes_ask'], Decimal('.26'))
        self.assertIsNone(quotes['20']['no_ask'])
        session.post.assert_called_once()

    def test_unchanged_one_sided_book_still_has_visible_price(self):
        market = {'outcomes': '["Yes", "No"]', 'clobTokenIds': '["123", "456"]'}
        book = {'asset_id': '123', 'tick_size': '0.001', 'last_trade_price': '0.999',
                'timestamp': '1000000000000', 'bids': [],
                'asks': [{'price': '0.001', 'size': '50'}]}
        with patch('weather_odds.get_json', return_value=book):
            quote = live_quote(None, market)
        self.assertEqual(percent(quote['yes']), '< 1 %')
        self.assertEqual(cents(quote['yes_ask'], quote['tick']), '0.1 ¢')
        self.assertEqual(cents(quote['no_ask'], quote['tick']), '—')


if __name__ == '__main__':
    unittest.main()
