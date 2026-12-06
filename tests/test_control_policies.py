import importlib
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, call, patch

from solala.constants import Constants
from solala.control.control_settings import ControlUpdate
from solala.control.control_mode import BatteryMode, BatteryPolicy, InverterMode, InverterPolicy
from solala.delegates.power_pricer.price import Price
from solala.server.page_session import PageSession
from solala.server.page_updaters import InverterButtonUpdater

control_loop = importlib.import_module('solala.control.control_loop')


class ControlPolicyTestCase(unittest.IsolatedAsyncioTestCase):
    """
    Exercise policy decisions through the real control step without hardware.
    """

    async def asyncSetUp(self) -> None:
        self.state = control_loop._ControlState()
        self.controller = AsyncMock()
        self.state.connections.controller = self.controller
        self.state.connections.pricer = AsyncMock()
        self.state.prev_control.controller = self.controller
        self.state.prev_control.control_mode.battery_mode = BatteryMode.ENABLE
        self.state.prev_control.control_mode.inverter_mode = InverterMode.ENABLE
        await self.state.control.update(ControlUpdate(
            battery_mode=BatteryMode.ENABLE,
            inverter_mode=InverterMode.ENABLE,
            start_charge_price_threshold=10,
            stop_charge_price_threshold=20,
            disable_export_price_threshold=-5,
            enable_export_price_threshold=5,
        ))
        self.state_patch = patch('solala.control.control_loop._CONTROL_STATE', self.state)
        self.state_patch.start()
        self.addCleanup(self.state_patch.stop)
        self.price_mock = AsyncMock()
        self.price_patch = patch('solala.control.control_loop.get_price_now', self.price_mock)
        self.price_patch.start()
        self.addCleanup(self.price_patch.stop)

    async def step(self, buy: float, feed_in: float, *, is_estimate: bool = False) -> None:
        start = datetime(2026, 1, 1, tzinfo=UTC)
        self.price_mock.return_value = Price(
            start_time=start,
            end_time=start + timedelta(minutes=30),
            renewables=50,
            buy_price=buy,
            feed_in_price=feed_in,
            is_estimate=is_estimate,
        )
        async with control_loop._connections_state():
            await control_loop._control_step(self.state)

    async def test_disconnected_controller_acknowledges_control_change(self) -> None:
        """
        A pending change must not cause a busy loop without a controller.
        """
        self.state.connections.controller = None
        self.state.control_changed.set()

        async with control_loop._connections_state():
            await control_loop._control_step(self.state)

        self.assertFalse(self.state.control_changed.is_set())
        self.assertIsNone(self.state.prev_control.controller)
        self.price_mock.assert_not_awaited()

    async def test_battery_charge_hysteresis_and_boundaries(self) -> None:
        await self.state.control.update(ControlUpdate(battery_policy=BatteryPolicy.CHEAP_CHARGE))
        for price, expected in [
            (10, BatteryMode.ENABLE),
            (9, BatteryMode.FORCE_CHARGE),
            (10, BatteryMode.FORCE_CHARGE),
            (15, BatteryMode.FORCE_CHARGE),
            (20, BatteryMode.FORCE_CHARGE),
            (21, BatteryMode.ENABLE),
            (15, BatteryMode.ENABLE),
        ]:
            with self.subTest(buy_price=price):
                await self.step(price, 100)
                self.assertEqual(self.state.prev_control.control_mode.battery_mode, expected)
                self.assertIs((await control_loop.get_control_mode()).battery_mode, expected)
        self.assertEqual(self.controller.force_charge.await_count, 1)
        self.assertEqual(self.controller.enable_battery.await_count, 1)

    async def test_inverter_export_hysteresis_and_boundaries(self) -> None:
        await self.state.control.update(ControlUpdate(inverter_policy=InverterPolicy.NEG_FEED_IN_ZERO_EXPORT))
        enable = MagicMock(text='ENABLE')
        zero_export = MagicMock(text='ZERO EXPORT')
        updater = InverterButtonUpdater(
            {InverterMode.ENABLE: enable, InverterMode.ZERO_EXPORT: zero_export},
            {InverterPolicy.NEG_FEED_IN_ZERO_EXPORT: MagicMock()},
            MagicMock(spec=PageSession, closed=False, controls_locked=False),
        )
        for price, expected in [
            (-5, InverterMode.ENABLE),
            (-6, InverterMode.ZERO_EXPORT),
            (-5, InverterMode.ZERO_EXPORT),
            (0, InverterMode.ZERO_EXPORT),
            (5, InverterMode.ZERO_EXPORT),
            (6, InverterMode.ENABLE),
            (0, InverterMode.ENABLE),
        ]:
            with self.subTest(feed_in_price=price):
                await self.step(100, price)
                self.assertEqual(self.state.prev_control.control_mode.inverter_mode, expected)
                self.assertIs((await control_loop.get_control_mode()).inverter_mode, expected)
                await updater.update()
                for mode, button in ((InverterMode.ENABLE, enable), (InverterMode.ZERO_EXPORT, zero_export)):
                    self.assertEqual(
                        button.classes.call_args.args[0],
                        'solala-button-automatic' if mode is expected else 'solala-button-unselected',
                    )
        self.assertEqual(self.controller.zero_export.await_count, 4)
        self.assertEqual(self.controller.enable_inverter.await_count, 1)
        self.controller.zero_export.assert_any_await(change_duration=Constants.CONTROL_DURATION)

    async def test_automatic_policy_initializes_from_fixed_limit(self) -> None:
        for feed_in, expected in (
                (0, InverterMode.ZERO_EXPORT),
                (5, InverterMode.ZERO_EXPORT),
                (6, InverterMode.ENABLE),
        ):
            with self.subTest(feed_in=feed_in):
                await self.state.control.update(ControlUpdate(
                    inverter_mode=InverterMode.FIXED_LIMIT, inverter_policy=InverterPolicy.MANUAL,
                ))
                await self.step(100, feed_in)
                await self.state.control.update(ControlUpdate(inverter_policy=InverterPolicy.NEG_FEED_IN_ZERO_EXPORT))
                self.controller.fixed_limit.reset_mock()
                await self.step(100, feed_in)
                self.assertEqual((await control_loop.get_control_mode()).inverter_mode, expected)
                await self.step(100, 0)
                self.assertEqual((await control_loop.get_control_mode()).inverter_mode, expected)
                self.controller.fixed_limit.assert_not_awaited()

    async def test_automatic_policy_preserves_fixed_limit_until_valid_price(self) -> None:
        await self.state.control.update(ControlUpdate(inverter_mode=InverterMode.FIXED_LIMIT, fixed_limit_pct=35))
        await self.step(100, 0)
        await self.state.control.update(ControlUpdate(inverter_policy=InverterPolicy.NEG_FEED_IN_ZERO_EXPORT))
        self.controller.fixed_limit.reset_mock()

        with patch('solala.control.control_loop.LOGGER'):
            self.price_mock.side_effect = RuntimeError('price lookup failed')
            await self.step(100, 0)
            self.price_mock.side_effect = None
            await self.step(100, 100, is_estimate=True)
            await self.step(100, float('nan'))

        self.assertEqual((await control_loop.get_control_mode()).inverter_mode, InverterMode.FIXED_LIMIT)
        self.assertEqual(self.state.health.severity, control_loop.Severity.CAUTION)
        self.assertEqual(self.controller.fixed_limit.await_args_list, [
            call(35, change_duration=Constants.CONTROL_DURATION),
        ] * 3)
        await self.step(100, 0)
        self.assertEqual((await control_loop.get_control_mode()).inverter_mode, InverterMode.ZERO_EXPORT)
        self.assertEqual(self.state.health.severity, control_loop.Severity.LIVE)
        self.controller.zero_export.assert_awaited_once_with(change_duration=Constants.CONTROL_DURATION)

    async def test_manual_modes_ignore_prices(self) -> None:
        await self.state.control.update(ControlUpdate(battery_mode=BatteryMode.DISABLE))
        await self.state.control.update(ControlUpdate(inverter_mode=InverterMode.ZERO_EXPORT))
        await self.step(-100, -100)
        self.assertEqual((await self.state.control.snapshot()).battery_mode, BatteryMode.DISABLE)
        self.assertEqual((await self.state.control.snapshot()).inverter_mode, InverterMode.ZERO_EXPORT)
        self.price_mock.assert_not_awaited()
        self.controller.disable_battery.assert_awaited_once()
        self.controller.zero_export.assert_awaited_once_with(change_duration=Constants.CONTROL_DURATION)

    async def test_missing_pricer_does_not_change_automatic_modes(self) -> None:
        await self.state.control.update(ControlUpdate(battery_policy=BatteryPolicy.CHEAP_CHARGE))
        await self.state.control.update(ControlUpdate(inverter_policy=InverterPolicy.NEG_FEED_IN_ZERO_EXPORT))
        self.state.connections.pricer = None
        await self.step(-100, -100)
        self.assertEqual((await self.state.control.snapshot()).battery_mode, BatteryMode.ENABLE)
        self.assertEqual((await self.state.control.snapshot()).inverter_mode, InverterMode.ENABLE)
        self.price_mock.assert_not_awaited()
        self.controller.force_charge.assert_not_awaited()
        self.controller.zero_export.assert_not_awaited()

    async def test_both_automatic_policies_fetch_cached_price(self) -> None:
        await self.state.control.update(ControlUpdate(battery_policy=BatteryPolicy.CHEAP_CHARGE))
        await self.state.control.update(ControlUpdate(inverter_policy=InverterPolicy.NEG_FEED_IN_ZERO_EXPORT))
        await self.step(9, -6)
        self.assertEqual(self.price_mock.await_count, 2)
        self.controller.force_charge.assert_awaited_once()
        self.controller.zero_export.assert_awaited_once_with(change_duration=Constants.CONTROL_DURATION)

    async def test_battery_price_failure_preserves_mode_and_inverter_keep_alive(self) -> None:
        """
        Battery price failure must preserve the effective battery mode and allow inverter safety commands.
        """
        await self.state.control.update(ControlUpdate(battery_policy=BatteryPolicy.CHEAP_CHARGE))
        await self.state.control.update(ControlUpdate(battery_mode=BatteryMode.ENABLE))
        self.state.prev_control.control_mode.battery_policy = BatteryPolicy.CHEAP_CHARGE
        self.state.prev_control.control_mode.battery_mode = BatteryMode.FORCE_CHARGE
        await self.state.control.update(ControlUpdate(inverter_mode=InverterMode.ZERO_EXPORT))
        self.state.prev_control.control_mode.inverter_mode = InverterMode.ZERO_EXPORT
        self.price_mock.side_effect = RuntimeError('battery price lookup failed')

        with patch('solala.control.control_loop.LOGGER') as logger:
            async with control_loop._connections_state():
                await control_loop._control_step(self.state)
        logger.exception.assert_called_once()

        self.controller.enable_battery.assert_not_awaited()
        self.controller.force_charge.assert_not_awaited()
        self.controller.zero_export.assert_awaited_once_with(
            change_duration=Constants.CONTROL_DURATION
        )
        self.assertEqual(
            self.state.prev_control.control_mode.battery_mode,
            BatteryMode.FORCE_CHARGE,
        )
        self.assertEqual(
            self.state.prev_control.control_mode.inverter_mode,
            InverterMode.ZERO_EXPORT,
        )

    async def test_inverter_price_failure_preserves_zero_export_keep_alive(self) -> None:
        """
        A failed price lookup must not suppress the active zero-export keep-alive.
        """
        await self.state.control.update(ControlUpdate(inverter_policy=InverterPolicy.NEG_FEED_IN_ZERO_EXPORT))
        await self.state.control.update(ControlUpdate(inverter_mode=InverterMode.ENABLE))
        self.state.prev_control.control_mode.inverter_policy = InverterPolicy.NEG_FEED_IN_ZERO_EXPORT
        self.state.prev_control.control_mode.inverter_mode = InverterMode.ZERO_EXPORT
        self.price_mock.side_effect = RuntimeError('price lookup failed')

        with patch('solala.control.control_loop.LOGGER') as logger:
            async with control_loop._connections_state():
                await control_loop._control_step(self.state)
        logger.exception.assert_called_once()

        self.controller.zero_export.assert_awaited_once_with(
            change_duration=Constants.CONTROL_DURATION
        )
        self.controller.enable_inverter.assert_not_awaited()
        self.assertEqual(
            self.state.prev_control.control_mode.inverter_mode,
            InverterMode.ZERO_EXPORT,
        )

    async def test_failed_zero_export_is_logged_and_retried(self) -> None:
        await self.state.control.update(ControlUpdate(inverter_mode=InverterMode.ZERO_EXPORT))
        self.controller.zero_export.side_effect = [RuntimeError('command failed'), None]

        with patch('solala.control.control_loop.LOGGER') as logger:
            await self.step(100, 100)
            self.assertEqual(self.state.prev_control.control_mode.inverter_mode, InverterMode.ZERO_EXPORT)
            self.assertEqual(self.state.prev_control.inverter_commanded_mode, InverterMode.UNKNOWN)
            self.assertEqual(self.state.health.severity, control_loop.Severity.WARNING)
            await self.step(100, 100)

        self.assertEqual(self.controller.zero_export.await_count, 2)
        self.controller.zero_export.assert_awaited_with(change_duration=Constants.CONTROL_DURATION)
        logger.exception.assert_called_once()
        self.assertEqual(self.state.health.severity, control_loop.Severity.LIVE)
        self.assertEqual(self.state.prev_control.inverter_commanded_mode, InverterMode.ZERO_EXPORT)

    async def test_fixed_limit_retries_on_failure_and_stops_after_enable(self) -> None:
        await self.state.control.update(ControlUpdate(inverter_mode=InverterMode.FIXED_LIMIT, fixed_limit_pct=37.125))
        self.controller.fixed_limit.side_effect = [RuntimeError('command failed'), None, None]

        with patch('solala.control.control_loop.LOGGER') as logger:
            await self.step(100, 100)
            effective = await control_loop.get_control_mode()
            self.assertEqual(effective.inverter_mode, InverterMode.FIXED_LIMIT)
            self.assertEqual(effective.fixed_limit_pct, 37.125)
            self.assertEqual(self.state.prev_control.inverter_commanded_mode, InverterMode.UNKNOWN)
            self.assertEqual(self.state.health.severity, control_loop.Severity.WARNING)
            self.assertIn('37.125%', logger.exception.call_args.args[0])
            await self.step(100, 100)

        self.assertEqual(self.state.health.severity, control_loop.Severity.LIVE)
        self.assertEqual(self.state.prev_control.inverter_commanded_mode, InverterMode.FIXED_LIMIT)
        await self.state.control.update(ControlUpdate(fixed_limit_pct=20.5))
        await self.step(100, 100)
        await self.state.control.update(ControlUpdate(inverter_mode=InverterMode.ENABLE))
        await self.step(100, 100)
        self.controller.enable_inverter.assert_awaited_once()
        duration = Constants.CONTROL_DURATION
        self.assertEqual(self.controller.fixed_limit.await_args_list, [
            call(37.125, change_duration=duration),
            call(37.125, change_duration=duration),
            call(20.5, change_duration=duration),
        ])

    async def test_failed_keep_alive_supersedes_failed_manual_enable(self) -> None:
        await self.state.control.update(ControlUpdate(inverter_mode=InverterMode.DISABLE))
        await self.step(100, 100)
        duration = Constants.CONTROL_DURATION
        self.controller.enable_inverter.side_effect = RuntimeError('enable failed')

        for mode, command, args in (
                (InverterMode.DISABLE, self.controller.disable_inverter, ()),
                (InverterMode.ZERO_EXPORT, self.controller.zero_export, ()),
                (InverterMode.FIXED_LIMIT, self.controller.fixed_limit, (37.125,)),
        ):
            with self.subTest(mode=mode), self.assertLogs('solala', level='ERROR') as logs:
                await self.state.control.update(ControlUpdate(inverter_mode=InverterMode.ENABLE))
                await self.step(100, 100)
                current = await control_loop.get_control_mode()
                self.assertEqual(current.inverter_mode, InverterMode.UNKNOWN)
                self.assertEqual(current.inverter_policy, InverterPolicy.MANUAL)

                command.reset_mock()
                command.side_effect = [RuntimeError('keep-alive failed'), None]
                await self.state.control.update(ControlUpdate(inverter_mode=mode, fixed_limit_pct=37.125))
                await self.step(100, 100)
                current = await control_loop.get_control_mode()
                self.assertEqual(current.inverter_mode, mode)
                self.assertEqual(current.fixed_limit_pct, 37.125)
                self.assertEqual(self.state.prev_control.inverter_commanded_mode, InverterMode.UNKNOWN)
                self.assertEqual(self.state.health.severity, control_loop.Severity.WARNING)

                await self.step(100, 100)
                self.assertEqual(command.await_args_list, [call(*args, change_duration=duration)] * 2)
                self.assertEqual(self.state.prev_control.inverter_commanded_mode, mode)
                self.assertEqual(self.state.health.severity, control_loop.Severity.LIVE)
                self.assertTrue(any('Inverter command failed' in record.getMessage() for record in logs.records))

    async def test_failed_disable_inverter_is_logged_and_retried(self) -> None:
        await self.state.control.update(ControlUpdate(inverter_mode=InverterMode.DISABLE))
        self.controller.disable_inverter.side_effect = [RuntimeError('command failed'), None]

        with patch('solala.control.control_loop.LOGGER') as logger:
            await self.step(100, 100)
            self.assertEqual(self.state.prev_control.control_mode.inverter_mode, InverterMode.DISABLE)
            self.assertEqual(self.state.prev_control.inverter_commanded_mode, InverterMode.UNKNOWN)
            self.assertEqual(self.state.health.severity, control_loop.Severity.WARNING)
            await self.step(100, 100)

        self.assertEqual(self.controller.disable_inverter.await_count, 2)
        self.controller.disable_inverter.assert_awaited_with(change_duration=Constants.CONTROL_DURATION)
        logger.exception.assert_called_once()
        self.assertEqual(self.state.health.severity, control_loop.Severity.LIVE)
        self.assertEqual(self.state.prev_control.inverter_commanded_mode, InverterMode.DISABLE)


if __name__ == '__main__':
    unittest.main()
