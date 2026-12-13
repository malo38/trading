import unittest
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D
from zoneinfo import ZoneInfo

from weather_probability import (buy_limit, chance, market_fee, observation_window_ok, remaining_maxima)
from weather_strategy import CITIES


class ProbabilityTests(unittest.TestCase):
    def test_only_complete_remaining_local_trajectories_and_observed_floor(self):
        city = CITIES[-1]
        day = date(2026, 12, 13)
        start = datetime(2026, 12, 13, 21, tzinfo=ZoneInfo(city.zone))
        stamps = [int((start + timedelta(hours=i)).timestamp()) for i in range(4)]
        hourly = {"time": stamps}
        for i in range(21):
            # The prior 21:00 peak must not override a measured temperature.
            hourly[f"temperature_2m_member{i:02d}"] = [28, 12, 12 if i < 10 else 14.5, 12]
        hourly["temperature_2m_member20"][2] = None
        payload = {"timezone": city.zone, "hourly_units": {"temperature_2m": "°C"}, "hourly": hourly}
        counts = remaining_maxima(payload, city, day, start + timedelta(hours=1), D("13.2"))
        self.assertEqual(counts, {13: 10, 15: 10})
        for title in ("13°C", "13°C or below", "15°C or higher"):
            self.assertEqual(chance(title, "OUI", 13, counts), (D("0.5"), 10, 20))
        self.assertEqual(chance("14°C", "NON", 13, counts), (D(1), 20, 20))
        hourly["temperature_2m_member19"][3] = None
        self.assertIsNone(remaining_maxima(payload, city, day, start + timedelta(hours=1), D("13.2")))

    def test_incomplete_metars_and_conditional_signals(self):
        city = CITIES[-1]
        now = datetime(2026, 12, 13, 14, tzinfo=timezone.utc)
        self.assertFalse(observation_window_ok([{"time": now.isoformat()}], city, now.date(), now))
        self.assertFalse(observation_window_ok([], city, now.date(), now))
        self.assertEqual(chance("15°C or higher", "OUI", 15, None), (1, 0, 0))
        self.assertEqual(chance("14°C", "OUI", 15, None), (0, 0, 0))
        self.assertIsNone(chance("15°C", "OUI", 15, None))

    def test_price_limit_fee_margin_and_tick(self):
        for tick in map(D, ("0.1", "0.01", "0.001", "0.0001")):
            for rate in map(D, ("0", "0.01", "0.05")):
                p, margin = D("0.40"), D("0.05")
                cap = buy_limit(p, margin, rate, tick)
                def cost(x):
                    return x + rate*x*(1-x) + margin
                self.assertLessEqual(cost(cap), p)
                self.assertGreater(cost(cap + tick), p)
        self.assertEqual(buy_limit(D("0.4"), D("0.05"), D("0.01"), D("0.01")), D("0.34"))
        self.assertEqual(buy_limit(D("0.02"), D("0.05"), D("0"), D("0.01")), 0)
        self.assertIsNone(market_fee({"feesEnabled": True}))
        self.assertIsNone(market_fee({}))
