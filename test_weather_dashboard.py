import json
import unittest
from unittest.mock import patch
from datetime import date, datetime, timezone
from decimal import Decimal

from weather_dashboard import forecast_peak, make_embed, market_lines
from weather_strategy import CITIES


class WeatherDashboardTests(unittest.TestCase):
    def test_forecast_peak_uses_station_local_date(self):
        payload = {'timezone': 'Asia/Tokyo', 'hourly': {
            'time': ['2026-12-12T13:00', '2026-12-12T14:00',
                     '2026-12-12T15:00', '2026-12-13T00:00'],
            'temperature_2m': [13.8, 14.4, 14.4, 17.0]}}
        self.assertEqual(forecast_peak(payload, CITIES[0], date(2026, 12, 12)),
                         ('14 h, 15 h', Decimal('14.4')))

    def test_market_lines_show_all_brackets_and_eliminated_cases(self):
        def market(title, yes, no):
            return {'groupItemTitle': title, 'outcomes': json.dumps(['Yes', 'No']),
                    'outcomePrices': json.dumps([yes, no])}
        event = {'markets': [market('15°C or higher', '0.2', '0.8'),
                             market('13°C', '0.0005', '0.9995'),
                             market('14°C', '0.3', '0.7')]}
        lines = market_lines(event, 14)
        self.assertEqual(len(lines), 3)
        self.assertIn('⛔ **13 °C**', lines[0])
        self.assertIn('Cote momentanément indisponible', lines[0])
        self.assertIn('• **14 °C**', lines[1])
        self.assertIn('**≥ 15 °C**', lines[2])

    def test_market_line_matches_polymarket_card_and_buy_buttons(self):
        market = {'groupItemTitle': '11°C', 'outcomes': '["Yes", "No"]',
                  'clobTokenIds': '["123", "456"]'}
        quote = {'yes': Decimal('0.9855'), 'yes_ask': Decimal('0.990'),
                 'no_ask': Decimal('0.019'), 'tick': Decimal('0.001')}
        line = market_lines({'markets': [market]}, 10, {'123': quote})[0]
        self.assertIn('98.6 %', line)
        self.assertIn('OUI **99.0 ¢**', line)
        self.assertIn('NON **1.9 ¢**', line)

    def test_embed_separates_official_max_from_forecast(self):
        now = datetime(2026, 12, 12, 5, tzinfo=timezone.utc)
        data = {'city': CITIES[0], 'day': date(2026, 12, 12), 'now': now,
                'reports': [{'time': '2026-12-12T04:00:00+00:00',
                             'temperature': Decimal('13.9')}],
                'forecast': ('15 h', Decimal('14.4')), 'event': None, 'errors': []}
        embed = make_embed(data).to_dict()
        self.assertIn('14:00 sur place', embed['description'])
        self.assertIn('Tokyo Haneda (RJTT)', embed['description'])
        self.assertIn('→ **14 °C**', embed['fields'][0]['value'])
        self.assertIn('15 h', embed['fields'][1]['value'])
        self.assertIn('Open-Meteo', embed['fields'][-1]['value'])

    def test_embed_groups_possible_and_excluded_odds(self):
        market = lambda title: {'groupItemTitle': title,
                                'outcomes': json.dumps(['Yes', 'No']),
                                'outcomePrices': json.dumps(['0.2', '0.8'])}
        now = datetime(2026, 12, 12, 5, tzinfo=timezone.utc)
        data = {'city': CITIES[0], 'day': date(2026, 12, 12), 'now': now,
                'reports': [{'time': now.isoformat(), 'temperature': Decimal('13.9')}],
                'forecast': None, 'event': {'slug': 'test', 'markets': [market('13°C'), market('14°C')]},
                'errors': []}
        with patch('weather_dashboard.verified_source', return_value='https://aviationweather.gov/api/data/metar'):
            fields = make_embed(data).to_dict()['fields']
        groups = {field['name']: field['value'] for field in fields}
        self.assertIn('14 °C', groups['📊 Cases encore possibles'])
        self.assertIn('13 °C', groups['⛔ Cases déjà dépassées'])


if __name__ == '__main__':
    unittest.main()
