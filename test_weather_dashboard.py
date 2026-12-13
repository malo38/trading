import asyncio
import json
import os
from io import BytesIO
import unittest
from unittest.mock import AsyncMock, Mock, patch
from datetime import date, datetime, timezone
from decimal import Decimal

from PIL import Image

from odds_table import render_odds_table
from weather_dashboard import forecast_peak, make_embed, market_rows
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
        rows = market_rows({'event': event, 'reports': [{'temperature': Decimal('14')}]})
        self.assertEqual([r.temperature for r in rows], ['13°C', '14°C', '15°C ou plus'])
        self.assertEqual([r.exceeded for r in rows], [True, False, False])
        self.assertEqual((rows[0].volume, rows[0].yes, rows[0].no, rows[0].probability), ('—',) * 4)

    def test_market_line_matches_polymarket_card_and_buy_buttons(self):
        market = {'groupItemTitle': '11°C', 'outcomes': '["Yes", "No"]',
                  'clobTokenIds': '["123", "456"]'}
        quote = {'yes': Decimal('0.9855'), 'yes_ask': Decimal('0.990'),
                 'no_ask': Decimal('0.019'), 'tick': Decimal('0.001')}
        market['volumeNum'] = 2015.25
        row, = market_rows({'event': {'markets': [market]}, 'reports': [], 'live_odds': {'123': quote}})
        self.assertEqual((row.probability, row.yes, row.no, row.volume), ('99%', '99¢', '1.9¢', '2 015 $'))
        filename, data = render_odds_table((row,))
        self.assertTrue(filename.endswith('.png'))
        image = Image.open(BytesIO(data))
        self.assertEqual(image.format, 'PNG')
        self.assertEqual(image.getpixel((430, 80)), (228, 243, 233))
        self.assertEqual(image.getpixel((600, 80)), (251, 234, 236))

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
        self.assertIn('13°C (dépassée)', groups['Cotes Polymarket'])
        self.assertIn('14°C ·', groups['Cotes Polymarket'])

    def test_dashboard_edits_replace_and_reuse_the_image_with_text_fallback(self):
        os.environ.setdefault("DISCORD_SIGNALS_CHANNEL_ID", "1")
        from discord_app import publish_dashboard
        market = {'groupItemTitle': '12°C', 'outcomes': '["Yes","No"]', 'volume': '250'}
        now = datetime.now(timezone.utc)
        data = {'city': CITIES[0], 'day': now.date(), 'now': now, 'reports': [], 'forecast': None,
                'event': {'slug': 'test', 'markets': [market]}, 'errors': []}
        async def run():
            channel = Mock(send=AsyncMock(), fetch_message=AsyncMock())
            message = Mock(id=12, attachments=[], edit=AsyncMock())
            channel.fetch_message.return_value = message
            with patch('weather_dashboard.verified_source', return_value=None):
                await publish_dashboard(channel, None, data)
                sent = channel.send.await_args.kwargs
                self.assertEqual(sent['embed'].image.url, 'attachment://' + sent['file'].filename)
                self.assertIn('250 $', sent['file'].description)
                await publish_dashboard(channel, 12, data)
                uploaded, = message.edit.await_args.kwargs['attachments']
                self.assertEqual(uploaded.filename, sent['file'].filename)
                existing = Mock(filename=uploaded.filename)
                message.attachments = [existing]
                await publish_dashboard(channel, 12, data)
                self.assertEqual(message.edit.await_args.kwargs['attachments'], [existing])
                market['volume'] = '300'
                await publish_dashboard(channel, 12, data)
                updated, = message.edit.await_args.kwargs['attachments']
                self.assertNotEqual(updated.filename, uploaded.filename)
                channel.permissions_for.return_value.attach_files = False
                await publish_dashboard(channel, 12, data)
                result = message.edit.await_args.kwargs
                self.assertEqual(result['attachments'], [])
                self.assertFalse(result['embed'].image.url)
                self.assertIn('Vol. 300 $', next(f.value for f in result['embed'].fields if f.name == 'Cotes Polymarket'))
            channel.send.assert_awaited_once()
        asyncio.run(run())


if __name__ == '__main__':
    unittest.main()
