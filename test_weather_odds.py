import json
import unittest
from decimal import Decimal

from weather_odds import buy_prices, instruments, outcome_ids, scan


class Response:
    def __init__(self, value):
        self.value = value

    def raise_for_status(self):
        pass

    def json(self):
        return self.value


class Session:
    def __init__(self, get_values, post_values):
        self.get_values = iter(get_values)
        self.post_values = iter(post_values)

    def get(self, *args, **kwargs):
        return Response(next(self.get_values))

    def post(self, *args, **kwargs):
        return Response(next(self.post_values))


class WeatherOddsTests(unittest.TestCase):
    def setUp(self):
        self.market = {'id': '123', 'version': 'v2', 'positionIds': ['111', '222'],
                       'outcomes': '["Yes", "No"]', 'acceptingOrders': True,
                       'enableOrderBook': True, 'closed': False,
                       'groupItemTitle': '14°C'}
        self.event = {'slug': 'highest-temperature-in-paris-on-december-11-2026',
                      'title': 'Highest temperature in Paris on December 11?',
                      'eventDate': '2026-12-11', 'active': True,
                      'closed': False, 'markets': [self.market]}

    def test_selects_both_outcomes(self):
        self.assertEqual(outcome_ids(self.market), ('111', '222'))
        self.assertEqual([x['side'] for x in instruments([self.event])], ['OUI', 'NON'])
        self.assertIsNone(outcome_ids({**self.market, 'acceptingOrders': False}))

    def test_inclusive_band_uses_buy_prices(self):
        session = Session([{'slug': 'weather', 'id': '84'}, [self.event]],
                          [{'111': {'BUY': '0.80'}, '222': {'BUY': '0.99'}}])
        matches, event_count = scan(session)
        self.assertEqual(event_count, 1)
        self.assertEqual([(x['side'], x['price']) for x in matches],
                         [('OUI', Decimal('.80')), ('NON', Decimal('.99'))])

    def test_excludes_prices_outside_band(self):
        session = Session([{'slug': 'weather', 'id': '84'}, [self.event]],
                          [{'111': {'BUY': '0.799'}, '222': {'BUY': '0.991'}}])
        self.assertEqual(scan(session)[0], [])


if __name__ == '__main__':
    unittest.main()
