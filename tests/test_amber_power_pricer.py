"""
Verify how the Amber power pricer interprets API price intervals.
"""

import unittest
from datetime import datetime
from unittest.mock import patch

from solala.delegates.power_pricer.amber_power_pricer.amber_power_pricer import AmberPowerPricer


class AmberPowerPricerTestCase(unittest.IsolatedAsyncioTestCase):
    """
    Exercise pricing with Amber API responses supplied locally.
    """

    async def test_current_price_truncates_interval_boundaries_to_minutes(self) -> None:
        # Prices cover the whole scheduled interval, including its first second.
        general = {
            'startTime': '2026-12-11T01:20:01.125000+11:00',
            'endTime': '2026-12-11T01:25:00.500000+11:00',
            'channelType': 'general',
            'perKwh': 25.76,
            'renewables': 2.034,
            'estimate': False,
            'tariffInformation': {'period': 'offPeak', 'season': 'summer', 'demandWindow': False},
        }
        feed_in = {**general, 'channelType': 'feedIn', 'perKwh': -16.92}
        pricer = AmberPowerPricer('test-token', 'test-nmi')
        with patch.object(pricer, '_get', return_value=[general, feed_in]):
            price = await pricer.get_price()

        self.assertEqual(price.start_time, datetime.fromisoformat('2026-12-11T01:20:00+11:00'))
        self.assertEqual(price.end_time, datetime.fromisoformat('2026-12-11T01:25:00+11:00'))
