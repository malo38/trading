import unittest
from datetime import datetime, timezone
from decimal import Decimal

from trader_watch import alert_text, fetch_traders, group_buys, recent_buys, select_traders


A = '0x' + 'a' * 40
B = '0x' + 'b' * 40
C = '0x' + 'c' * 40


class FakeResponse:
    def __init__(self, value):
        self.value = value

    def raise_for_status(self):
        pass

    def json(self):
        return self.value


class FakeSession:
    def __init__(self, pages):
        self.pages = iter(pages)

    def get(self, *args, **kwargs):
        return FakeResponse(next(self.pages))


class TraderWatchTests(unittest.TestCase):
    def test_select_requires_three_ranked_periods_and_volume(self):
        month = [{'user_id': A, 'user_name': 'A', 'pnl': 30000, 'volume': 160000, 'rank': 3},
                 {'user_id': B, 'user_name': 'B', 'pnl': 80000, 'volume': 0, 'rank': 1},
                 {'user_id': C, 'user_name': 'C', 'pnl': 20000, 'volume': 150000, 'rank': 4}]
        week = [{'user_id': A, 'pnl': 2000, 'rank': 10},
                {'user_id': B, 'pnl': 1000, 'rank': 2},
                {'user_id': C, 'pnl': 2000, 'rank': 20}]
        lifetime = [{'user_id': A, 'pnl': 90000, 'rank': 20},
                    {'user_id': B, 'pnl': 80000, 'rank': 3}]
        self.assertEqual([x['address'] for x in select_traders(month, week, lifetime)], [A])

    def test_fetch_skips_inactive_and_limits_to_two(self):
        month = [{'user_id': address, 'user_name': address[-4:], 'pnl': 30000,
                  'volume': 160000, 'rank': rank}
                 for rank, address in enumerate((A, B, C), 1)]
        week = [{'user_id': address, 'pnl': 2000, 'rank': rank}
                for rank, address in enumerate((A, B, C), 1)]
        lifetime = [{'user_id': address, 'pnl': 90000, 'rank': rank}
                    for rank, address in enumerate((A, B, C), 1)]
        now = datetime.fromtimestamp(300000, timezone.utc)
        session = FakeSession([{'data': month}, {'data': week}, {'data': lifetime},
                               {'data': [{'timestamp': 100000}]},
                               {'data': [{'timestamp': 299000}]},
                               {'data': [{'timestamp': 299500}]}])
        self.assertEqual([x['address'] for x in fetch_traders(session, now)], [B, C])

    def test_recent_buys_ignores_old_activity_and_sells(self):
        since = datetime.fromtimestamp(1000, timezone.utc)
        base = {'proxy_wallet': A, 'condition_id': '0x1', 'token_id': '123',
                'transaction_hash': '0xabc', 'type': 'TRADE', 'side': 'BUY',
                'usdc_size': 20, 'price': .4, 'event_slug': 'event',
                'outcome': 'Yes', 'title': 'Test'}
        pages = [{'data': [{**base, 'timestamp': 1200},
                           {**base, 'timestamp': 900, 'transaction_hash': '0xdef'},
                           {**base, 'timestamp': 1100, 'side': 'SELL'}],
                  'pagination': {'next_cursor': None}}]
        result = recent_buys(FakeSession(pages), {'address': A}, since)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['cost'], Decimal(20))

    def test_groups_fills_of_same_bet(self):
        trader = {'address': A}
        start = datetime.fromtimestamp(1200, timezone.utc)
        buys = [{'trader': trader, 'condition_id': '0x1', 'outcome': 'Yes',
                 'cost': Decimal(10), 'price': Decimal('.5'), 'time': start,
                 'key': 'one'},
                {'trader': trader, 'condition_id': '0x1', 'outcome': 'Yes',
                 'cost': Decimal(20), 'price': Decimal('.4'), 'time': start,
                 'key': 'two'}]
        result = group_buys(buys)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['cost'], Decimal(30))
        self.assertEqual(result[0]['fills'], 2)
        self.assertEqual(result[0]['price'], Decimal(30) / Decimal(70))
        self.assertEqual(result[0]['keys'], ['one', 'two'])

    def test_alert_formats_trader_numbers_restored_from_json(self):
        trader = {'address': A, 'name': 'Trader', 'month_pnl': '1234.5',
                  'week_pnl': '52.4', 'month_volume_shares': '60100'}
        trade = {'trader': trader, 'time': datetime.fromtimestamp(1200, timezone.utc),
                 'slug': 'test-market', 'is_combo': False, 'title': 'Test',
                 'outcome': 'Yes', 'cost': Decimal('10'), 'price': Decimal('.5'),
                 'fills': 1}
        message = alert_text(trade)
        self.assertIn('Classement : +1234 USDC', message)
        self.assertIn('60100 parts', message)


if __name__ == '__main__':
    unittest.main()
