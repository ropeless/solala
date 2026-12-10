"""
Exercise cache refreshes that overlap delegate changes.
"""

import asyncio
import logging
import unittest
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, Mock, call, patch

from solala.constants import Constants
from solala.control import control_loop
from solala.delegates.power_pricer.price import Price
from solala.delegates.solar_forecaster.solar_forecaster import DailySolarForecast
from solala.logger import LOGGER
from solala.registers.errors import RegisterValueUnavailable
from solala.utils.json_extras import json_dict


class ConnectionCacheRaceTestCase(unittest.IsolatedAsyncioTestCase):
    """
    Verify that connection replacement cannot publish stale cached readings.
    """

    async def asyncSetUp(self) -> None:
        logger: logging.Logger = LOGGER
        handlers = patch.object(logger, 'handlers', [logging.NullHandler()])
        propagation = patch.object(logger, 'propagate', False)
        handlers.start()
        propagation.start()
        self.addCleanup(propagation.stop)
        self.addCleanup(handlers.stop)

        self.state = control_loop._ControlState()
        self.state_patch = patch.object(control_loop, '_CONTROL_STATE', self.state)
        self.state_patch.start()
        self.addCleanup(self.state_patch.stop)

    @staticmethod
    def price(value: float) -> Price:
        start = datetime.now(UTC)
        return Price(
            start_time=start,
            end_time=start + timedelta(minutes=30),
            buy_price=value,
            feed_in_price=value,
            renewables=50,
            is_estimate=False,
        )

    async def test_pricer_replacement_during_refresh(self) -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        old_price = self.price(10)
        new_price = self.price(20)

        async def old_get_price() -> Price:
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                # Simulate a delegate that finishes despite cancellation.
                await release.wait()
            return old_price

        old_pricer = Mock(get_price=AsyncMock(side_effect=old_get_price))
        new_pricer = Mock(get_price=AsyncMock(return_value=new_price))
        self.state.connections.pricer_slot.set_occupant(self.state.manage_pricer(old_pricer))

        old_call = asyncio.create_task(control_loop.get_price_now())
        await asyncio.wait_for(started.wait(), timeout=1)
        try:
            async def replace_pricer() -> None:
                """
                Replace the pricer and drain obsolete refreshes outside the locks.
                """
                async with self.state.connections.lock, self.state.cache.lock:
                    refreshes = self.state.set_pricer_slot(self.state.manage_pricer(new_pricer), Mock())
                if refreshes:
                    await asyncio.wait(refreshes)

            replacement = asyncio.create_task(replace_pricer())
            await asyncio.sleep(0)
        finally:
            release.set()

        await asyncio.wait_for(replacement, timeout=1)
        # The old waiter may be cancelled by invalidation; it must not publish old_price.
        await asyncio.gather(old_call, return_exceptions=True)
        self.assertEqual(await control_loop.get_price_now(), new_price)
        self.assertEqual(await control_loop.get_price_now(), new_price)
        new_pricer.get_price.assert_awaited_once()

    async def test_refresh_returning_expired_price_is_unavailable(self) -> None:
        # A fresh cache read must reject an already expired observation returned by the pricer.
        current = self.price(20)
        expired = replace(
            current, start_time=current.start_time - timedelta(minutes=30), end_time=current.start_time,
        )
        pricer = Mock(get_price=AsyncMock(side_effect=[expired, expired, expired, current]))
        self.state.connections.pricer_slot.set_occupant(self.state.manage_pricer(pricer))
        register = control_loop._make_register_manager(self.state).get_register_bank()['status/price/buy_price']

        with self.assertRaises(RegisterValueUnavailable):
            await control_loop.get_price_now()
        with self.assertRaises(RegisterValueUnavailable):
            await register.get()
        self.assertEqual((await control_loop.get_status())['price'], {'status': 'unavailable'})
        self.assertEqual(await register.get(), current.buy_price)

    async def test_price_settlement_retries_an_unavailable_current_price(self) -> None:
        # A gap on the first read or during settlement must allow the price to catch up.
        actual = self.price(20)
        estimate = replace(actual, is_estimate=True)
        self.state.connections.pricer_slot.set_occupant(self.state.manage_pricer(AsyncMock()))
        unavailable = RegisterValueUnavailable('No current price')
        with (
            patch.object(control_loop, 'get_price_now', side_effect=[unavailable, estimate, unavailable, actual]),
            patch('solala.control.control_loop.asyncio.sleep', new_callable=AsyncMock) as sleep,
        ):
            self.assertIs(await control_loop.get_price_now_no_estimate(), actual)
        self.assertEqual(sleep.await_args_list, [call(Constants.PRICE_SETTLE_CHECK.total_seconds())] * 3)

    async def test_price_settlement_reports_unavailability_after_the_retry_budget(self) -> None:
        # Keep the unavailable outcome when an available power pricer never returns a current price.
        self.state.connections.pricer_slot.set_occupant(self.state.manage_pricer(AsyncMock()))
        with (
            patch.object(control_loop, 'get_price_now', side_effect=RegisterValueUnavailable('No current price')),
            patch('solala.control.control_loop.asyncio.sleep', new_callable=AsyncMock) as sleep,
        ):
            with self.assertRaisesRegex(RegisterValueUnavailable, 'No current price'):
                await control_loop.get_price_now_no_estimate(max_tries=3)
        sleep.assert_awaited_once_with(Constants.PRICE_SETTLE_CHECK.total_seconds())

    async def test_price_settlement_does_not_retry_with_no_power_pricer(self) -> None:
        # A vacant power pricer slot cannot supply another price observation.
        with patch('solala.control.control_loop.asyncio.sleep', new_callable=AsyncMock) as sleep:
            with self.assertRaises(RegisterValueUnavailable):
                await control_loop.get_price_now_no_estimate()
        sleep.assert_not_awaited()

    async def test_price_registers_use_the_status_page_price_qualifier(self) -> None:
        # Publish every current price field under the price qualifier used by Status.
        current = replace(self.price(20), tariff_period='peak', tariff_season='summer', tariff_demand_window=True)
        pricer = Mock(get_price=AsyncMock(return_value=current))
        self.state.connections.pricer_slot.set_occupant(self.state.manage_pricer(pricer))
        bank = control_loop._make_register_manager(self.state).get_register_bank()

        status_price = json_dict((await control_loop.get_status())['price'])
        self.assertEqual(
            {name for name in bank if name.startswith('status/price/')},
            {f'status/price/{name}' for name in status_price},
        )
        self.assertTrue(all(f'status/power/{name}' not in bank for name in status_price))
        self.assertEqual(await bank['status/price/buy_price'].get(), current.buy_price)

    async def test_forecaster_replacement_during_refresh(self) -> None:
        day = date(2026, 11, 16)
        started = asyncio.Event()
        release = asyncio.Event()
        old_forecast = DailySolarForecast([])
        new_forecast = DailySolarForecast([])

        async def old_get_forecast(_day: date) -> DailySolarForecast:
            """
            Finish a retired refresh only after the test releases it.
            """
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()
            return old_forecast

        old_forecaster = Mock(get_forecast=AsyncMock(side_effect=old_get_forecast))
        new_forecaster = Mock(get_forecast=AsyncMock(return_value=new_forecast))
        self.state.connections.forecaster_slot.set_occupant(self.state.manage_forecaster(old_forecaster))

        old_call = asyncio.create_task(control_loop.get_solar_forecast(day))
        await asyncio.wait_for(started.wait(), timeout=1)
        try:
            async with self.state.connections.lock, self.state.cache.lock:
                refreshes = self.state.set_forecaster_slot(self.state.manage_forecaster(new_forecaster), Mock())
            self.assertEqual(len(refreshes), 1)
            self.assertFalse(refreshes[0].done())
            result = await control_loop.get_solar_forecast(day)
            self.assertIs(result, new_forecast)
            self.assertIs(await control_loop.get_solar_forecast(day), new_forecast)
            new_forecaster.get_forecast.assert_awaited_once_with(day)
        finally:
            release.set()

        await asyncio.wait_for(asyncio.gather(old_call, *refreshes, return_exceptions=True), timeout=1)
        self.assertIs(await control_loop.get_solar_forecast(day), new_forecast)

    async def test_controller_replacement_waits_for_status_read(self) -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        old_status = replace(control_loop._NO_POWER, solar_power=100)
        new_status = replace(control_loop._NO_POWER, solar_power=200)

        async def old_get_status():
            started.set()
            await release.wait()
            return old_status

        old_controller = Mock(get_status=AsyncMock(side_effect=old_get_status))
        new_controller = Mock(get_status=AsyncMock(return_value=new_status))
        self.state.connections.controller_slot.set_occupant(self.state.manage_controller(old_controller, None))

        old_call = asyncio.create_task(control_loop.get_power_status())
        await asyncio.wait_for(started.wait(), timeout=1)

        async def replace_controller() -> None:
            """
            Publish the replacement after the outstanding power read releases its locks.
            """
            async with self.state.connections.lock, self.state.control.lock, self.state.cache.lock:
                self.state.set_controller_slot(self.state.manage_controller(new_controller, None), Mock())

        replacement = asyncio.create_task(replace_controller())
        try:
            await asyncio.sleep(0)
            self.assertFalse(replacement.done(), 'replacement must wait for the active status read')
        finally:
            release.set()

        self.assertEqual(await asyncio.wait_for(old_call, timeout=1), old_status)
        await asyncio.wait_for(replacement, timeout=1)
        self.assertEqual(await control_loop.get_power_status(), new_status)
        self.assertEqual(await control_loop.get_power_status(), new_status)
        new_controller.get_status.assert_awaited_once()


if __name__ == '__main__':
    unittest.main()
