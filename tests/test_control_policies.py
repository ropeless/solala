"""
Test policy evaluation and device command dispatch in control steps.
"""

import importlib
import unittest
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, call, patch

from solala.constants import Constants
from solala.control.control_settings import ControlStepSettings, ControlUpdate
from solala.delegates.power_pricer.price import Price
from solala.modes.modes import (
    BatteryCommand, BatteryMode, FixedLimitInverterMode, InverterCommand, InverterMode, SimpleInverterMode,
)
from solala.policies.policy import NoChange
from solala.policies.standard_portfolio import BUY_PRICE, FEED_IN_PRICE, IS_ESTIMATE
from solala.registers.bank_manager import BankManager
from solala.registers.types import RegisterValue
from solala.runtime.request_deadline import RequestTimeout
from solala.server.page_session import PageSession
from solala.server.page_updaters import InverterButtonUpdater
from solala.utils.json_extras import json_dict

control_loop = importlib.import_module('solala.control.control_loop')
CONTROL_DURATION_SECONDS = int(Constants.CONTROL_DURATION.total_seconds())


class ControlPolicyTestCase(unittest.IsolatedAsyncioTestCase):
    """
    Exercise policy decisions through the real control step without hardware.
    """

    async def asyncSetUp(self) -> None:
        """
        Install an isolated controller, control state, and price source for policy tests.
        """
        self.state = control_loop._ControlState()
        self.controller = AsyncMock()
        self.state.connections.controller_slot.set_occupant(self.state.manage_controller(self.controller, None))
        self.state.connections.pricer_slot.set_occupant(self.state.manage_pricer(AsyncMock()))
        self.state.prev_control.controller = self.controller
        self.state.prev_control.control_mode.battery_mode = BatteryMode(command=BatteryCommand.ENABLE)
        self.state.prev_control.control_mode.inverter_mode = SimpleInverterMode(command=InverterCommand.ENABLE)
        self.state.prev_control.battery_commanded_mode = self.state.prev_control.control_mode.battery_mode
        self.state.prev_control.inverter_commanded_mode = self.state.prev_control.control_mode.inverter_mode
        await self.state.control.update(ControlUpdate(
            battery_mode=BatteryMode(command=BatteryCommand.ENABLE),
            inverter_mode=SimpleInverterMode(command=InverterCommand.ENABLE),
            start_charge_price_threshold=10,
            stop_charge_price_threshold=20,
            disable_export_price_threshold=-5,
            enable_export_price_threshold=5,
        ))
        self.state_patch = patch('solala.control.control_loop._CONTROL_STATE', self.state)
        self.state_patch.start()
        self.addCleanup(self.state_patch.stop)
        self.enterContext(patch.object(control_loop, '_BANK_MANAGER', BankManager()))
        self.enterContext(patch.object(control_loop, '_REGISTERS', control_loop._make_register_manager(self.state)))
        self.price_mock = AsyncMock()
        self.enterContext(patch.object(self.state.cache, 'price_cache', self.price_mock))

    async def step(self, buy: float, feed_in: float, *, is_estimate: bool = False, expired: bool = False) -> None:
        """
        Run one control step with a configurable price sample.

        Args:
            buy: Buy price for the sample.
            feed_in: Feed-in price for the sample.
            is_estimate: Mark the sample as estimated.
            expired: Place the sample outside the current pricing interval.
        """
        start = datetime.now(UTC) - timedelta(minutes=60 if expired else 1)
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
        # A pending change must not cause a busy loop without a controller.
        self.state.connections.controller_slot.set_occupant(None)
        self.state.control_changed.set()

        async with control_loop._connections_state():
            await control_loop._control_step(self.state)

        self.assertFalse(self.state.control_changed.is_set())
        self.assertIsNone(self.state.prev_control.controller)
        self.price_mock.assert_not_awaited()

    async def test_battery_charge_hysteresis_and_boundaries(self) -> None:
        # Verify battery charging transitions at the configured price thresholds.
        await self.state.control.update(ControlUpdate(battery_policy='CHEAP_CHARGE'))
        for price, expected in [
            (10, BatteryMode(command=BatteryCommand.ENABLE)),
            (9, BatteryMode(command=BatteryCommand.FORCE_CHARGE)),
            (10, BatteryMode(command=BatteryCommand.FORCE_CHARGE)),
            (15, BatteryMode(command=BatteryCommand.FORCE_CHARGE)),
            (20, BatteryMode(command=BatteryCommand.FORCE_CHARGE)),
            (21, BatteryMode(command=BatteryCommand.ENABLE)),
            (15, BatteryMode(command=BatteryCommand.ENABLE)),
        ]:
            with self.subTest(buy_price=price):
                await self.step(price, 100)
                self.assertEqual(self.state.prev_control.control_mode.battery_mode, expected)
                self.assertEqual((await control_loop.get_control_mode()).battery_mode, expected)
        self.assertEqual(self.controller.force_charge.await_count, 1)
        self.assertEqual(self.controller.enable_battery.await_count, 1)

    async def test_inverter_export_hysteresis_and_boundaries(self) -> None:
        # Verify inverter export transitions at the configured price thresholds.
        await self.state.control.update(ControlUpdate(inverter_policy='NEG_FEED_IN_ZERO_EXPORT'))
        enable = MagicMock(text='ENABLE')
        zero_export = MagicMock(text='ZERO EXPORT')
        updater = InverterButtonUpdater(
            {InverterCommand.ENABLE: enable, InverterCommand.ZERO_EXPORT: zero_export},
            {'NEG_FEED_IN_ZERO_EXPORT': MagicMock()},
            MagicMock(spec=PageSession, closed=False, controls_locked=False),
        )
        for price, expected in [
            (-5, SimpleInverterMode(command=InverterCommand.ENABLE)),
            (-6, SimpleInverterMode(command=InverterCommand.ZERO_EXPORT)),
            (-5, SimpleInverterMode(command=InverterCommand.ZERO_EXPORT)),
            (0, SimpleInverterMode(command=InverterCommand.ZERO_EXPORT)),
            (5, SimpleInverterMode(command=InverterCommand.ZERO_EXPORT)),
            (6, SimpleInverterMode(command=InverterCommand.ENABLE)),
            (0, SimpleInverterMode(command=InverterCommand.ENABLE)),
        ]:
            with self.subTest(feed_in_price=price):
                await self.step(100, price)
                self.assertEqual(self.state.prev_control.control_mode.inverter_mode, expected)
                self.assertEqual((await control_loop.get_control_mode()).inverter_mode, expected)
                await updater.update()
                for mode, button in ((InverterCommand.ENABLE, enable), (InverterCommand.ZERO_EXPORT, zero_export)):
                    self.assertEqual(
                        button.classes.call_args.args[0],
                        'solala-button-automatic' if mode is expected.command else 'solala-button-unselected',
                    )
        self.assertEqual(self.controller.zero_export.await_count, 4)
        self.assertEqual(self.controller.enable_inverter.await_count, 1)
        self.controller.zero_export.assert_any_await(change_duration=CONTROL_DURATION_SECONDS)

    async def test_automatic_policy_initializes_from_fixed_limit(self) -> None:
        # Verify the automatic inverter policy can take over from a fixed limit.
        for feed_in, expected in (
                (0, SimpleInverterMode(command=InverterCommand.ZERO_EXPORT)),
                (5, SimpleInverterMode(command=InverterCommand.ZERO_EXPORT)),
                (6, SimpleInverterMode(command=InverterCommand.ENABLE)),
        ):
            with self.subTest(feed_in=feed_in):
                await self.state.control.update(ControlUpdate(
                    inverter_mode=FixedLimitInverterMode(limit_pct=10), inverter_policy='MANUAL(FIXED_LIMIT)',
                ))
                await self.step(100, feed_in)
                await self.state.control.update(ControlUpdate(inverter_policy='NEG_FEED_IN_ZERO_EXPORT'))
                self.controller.fixed_limit.reset_mock()
                await self.step(100, feed_in)
                self.assertEqual((await control_loop.get_control_mode()).inverter_mode, expected)
                await self.step(100, 0)
                self.assertEqual((await control_loop.get_control_mode()).inverter_mode, expected)
                self.controller.fixed_limit.assert_not_awaited()

    async def test_automatic_policy_preserves_fixed_limit_until_valid_price(self) -> None:
        # Verify the fixed limit stays active until the policy receives a usable price.
        await self.state.control.update(ControlUpdate(inverter_policy='MANUAL(FIXED_LIMIT)', fixed_limit_pct=35))
        await self.step(100, 0)
        await self.state.control.update(ControlUpdate(fixed_limit_pct=42))
        await self.state.control.update(ControlUpdate(inverter_policy='NEG_FEED_IN_ZERO_EXPORT'))
        self.controller.fixed_limit.reset_mock()

        with patch('solala.control.control_loop.LOGGER'):
            self.price_mock.side_effect = RuntimeError('price lookup failed')
            await self.step(100, 0)
            self.price_mock.side_effect = None
            await self.step(100, 100, is_estimate=True)
            await self.step(100, float('nan'))

        self.assertEqual((await control_loop.get_control_mode()).inverter_mode, FixedLimitInverterMode(limit_pct=35))
        self.assertEqual(self.state.health.severity, control_loop.Severity.CAUTION)
        self.assertEqual(self.controller.fixed_limit.await_args_list, [
            call(35, change_duration=CONTROL_DURATION_SECONDS),
        ] * 3)
        await self.step(100, 0)
        self.assertEqual((await control_loop.get_control_mode()).inverter_mode, SimpleInverterMode(command=InverterCommand.ZERO_EXPORT))
        self.assertEqual(self.state.health.severity, control_loop.Severity.LIVE)
        self.controller.zero_export.assert_awaited_once_with(change_duration=CONTROL_DURATION_SECONDS)

    async def test_manual_modes_ignore_prices(self) -> None:
        # Verify manual commands do not need a price sample.
        await self.state.control.update(ControlUpdate(battery_mode=BatteryMode(command=BatteryCommand.DISABLE)))
        await self.state.control.update(ControlUpdate(inverter_mode=SimpleInverterMode(command=InverterCommand.ZERO_EXPORT)))
        await self.step(-100, -100)
        self.assertEqual((await self.state.control.snapshot()).battery_mode, BatteryMode(command=BatteryCommand.DISABLE))
        self.assertEqual((await self.state.control.snapshot()).inverter_mode, SimpleInverterMode(command=InverterCommand.ZERO_EXPORT))
        self.price_mock.assert_not_awaited()
        self.controller.disable_battery.assert_awaited_once()
        self.controller.zero_export.assert_awaited_once_with(change_duration=CONTROL_DURATION_SECONDS)

    async def test_automatic_policies_keep_previous_requests_when_selected_in_the_band(self) -> None:
        # Use the previous requested modes when newly selected policies return NOCHANGE.
        await self.state.control.update(ControlUpdate(
            battery_policy='MANUAL(FORCE_CHARGE)', inverter_policy='MANUAL(ZERO_EXPORT)',
        ))
        await self.step(15, 0)
        await self.state.control.update(ControlUpdate(battery_policy='MANUAL(ENABLE)', inverter_policy='MANUAL(ENABLE)'))
        await self.state.control.update(ControlUpdate(
            battery_policy='CHEAP_CHARGE', inverter_policy='NEG_FEED_IN_ZERO_EXPORT',
        ))
        await self.step(15, 0)

        current = await control_loop.get_control_mode()
        self.assertEqual(current.battery_mode, BatteryMode(command=BatteryCommand.FORCE_CHARGE))
        self.assertEqual(current.inverter_mode, SimpleInverterMode(command=InverterCommand.ZERO_EXPORT))
        self.controller.force_charge.assert_awaited_once()
        self.controller.enable_battery.assert_not_awaited()
        self.controller.enable_inverter.assert_not_awaited()
        self.assertEqual(self.controller.zero_export.await_count, 2)

    async def test_failed_one_shot_requests_remain_policy_inputs_when_idle(self) -> None:
        # Retain failed one-shot requests and dispatch them when the believed modes are unknown.
        await self.state.control.update(ControlUpdate(inverter_policy='MANUAL(DISABLE)'))
        await self.step(15, 0)
        battery_request = BatteryMode(command=BatteryCommand.DISABLE)
        inverter_request = SimpleInverterMode(command=InverterCommand.ENABLE)
        selection = ControlUpdate(battery_policy='MANUAL(DISABLE)', inverter_policy='MANUAL(ENABLE)')
        self.controller.disable_battery.side_effect = [RuntimeError('command failed'), None]
        self.controller.enable_inverter.side_effect = [RuntimeError('command failed'), None]
        await self.state.control.update(selection)
        with self.assertLogs('solala', level='ERROR'):
            await self.step(15, 0)
        self.assertEqual(self.state.prev_control.control_mode.battery_mode, battery_request)
        self.assertEqual(self.state.prev_control.control_mode.inverter_mode, inverter_request)
        _, completed = await control_loop.completed_control_mode()
        self.assertIsNone(completed.battery_mode)
        self.assertIsNone(completed.inverter_mode)
        await self.state.control.update(ControlUpdate(battery_policy='IDLE', inverter_policy='IDLE'))
        settings: ControlStepSettings = await self.state.control.take_for_step()

        with (
            patch.object(settings.battery_policy, 'execute', wraps=settings.battery_policy.execute) as battery,
            patch.object(settings.inverter_policy, 'execute', wraps=settings.inverter_policy.execute) as inverter,
        ):
            await self.step(15, 0)

        battery.assert_called_once_with({}, previous=battery_request)
        inverter.assert_called_once_with({}, previous=inverter_request)
        await self.step(15, 0)
        self.assertEqual(self.controller.disable_battery.await_count, 2)
        self.assertEqual(self.controller.enable_inverter.await_count, 2)
        _, completed = await control_loop.completed_control_mode()
        self.assertEqual(completed.battery_mode, battery_request)
        self.assertEqual(completed.inverter_mode, inverter_request)

    async def test_both_policies_evaluate_before_commands_and_publish_together(self) -> None:
        # Evaluate both policies before dispatch and hold completed modes until both commands finish.
        await self.state.control.update(ControlUpdate(
            battery_policy='CHEAP_CHARGE', inverter_policy='NEG_FEED_IN_ZERO_EXPORT',
        ))
        settings: ControlStepSettings = await self.state.control.take_for_step()
        order: list[str] = []
        previous = self.state.prev_control.control_mode.copy()
        run_battery = settings.battery_policy.execute
        run_inverter = settings.inverter_policy.execute

        def evaluate_battery(
                register_values: Mapping[str, RegisterValue],
                previous: BatteryMode | None,
        ) -> BatteryMode | NoChange:
            order.append('evaluate battery')
            return run_battery(register_values, previous)

        def evaluate_inverter(
                register_values: Mapping[str, RegisterValue],
                previous: InverterMode | None,
        ) -> InverterMode | NoChange:
            order.append('evaluate inverter')
            return run_inverter(register_values, previous)

        async def send_battery() -> None:
            order.append('send battery')

        async def send_inverter(*, change_duration: int) -> None:
            """
            Check that neither command outcome is published while the second command is running.
            """
            order.append('send inverter')
            self.assertEqual(change_duration, CONTROL_DURATION_SECONDS)
            self.assertEqual(self.state.prev_control.control_mode, previous)
            self.assertEqual(self.state.prev_control.battery_commanded_mode, previous.battery_mode)

        self.controller.force_charge.side_effect = send_battery
        self.controller.zero_export.side_effect = send_inverter
        with (
            patch.object(settings.battery_policy, 'execute', side_effect=evaluate_battery),
            patch.object(settings.inverter_policy, 'execute', side_effect=evaluate_inverter),
        ):
            await self.step(9, -6)

        self.assertEqual(order, ['evaluate battery', 'evaluate inverter', 'send battery', 'send inverter'])
        self.price_mock.assert_awaited_once()
        requested = self.state.prev_control.control_mode
        _, completed = await control_loop.completed_control_mode()
        self.assertEqual(completed.battery_mode, requested.battery_mode)
        self.assertEqual(completed.inverter_mode, requested.inverter_mode)

    async def test_manual_one_shot_retry_clears_the_reported_failure(self) -> None:
        # Retry a manual request with unknown belief and clear its failure on success.
        requested = BatteryMode(command=BatteryCommand.DISABLE)
        await self.state.control.update(ControlUpdate(battery_policy='MANUAL(DISABLE)'))
        self.controller.disable_battery.side_effect = [RuntimeError('command failed'), None]
        with self.assertLogs('solala', level='ERROR'):
            await self.step(15, 0)
        self.assertEqual(self.state.prev_control.control_mode.battery_mode, requested)
        self.assertIsNone((await self.state.control.status_snapshot()).battery_mode)

        await self.step(15, 0)
        self.assertEqual((await self.state.control.status_snapshot()).battery_mode, requested)
        await self.step(15, 0)
        self.assertEqual(self.controller.disable_battery.await_count, 2)

    async def test_queued_command_timeout_preserves_new_request_and_prior_belief(self) -> None:
        # Keep the old belief if a new request expires before reaching the device.
        requested = BatteryMode(command=BatteryCommand.DISABLE)
        await self.state.control.update(ControlUpdate(battery_policy='MANUAL(DISABLE)'))
        with patch.object(control_loop, '_run_controller_command', side_effect=RequestTimeout(queued=True)):
            await self.step(15, 0)

        self.assertEqual(self.state.prev_control.control_mode.battery_mode, requested)
        _, completed = await control_loop.completed_control_mode()
        self.assertEqual(completed.battery_mode, BatteryMode(command=BatteryCommand.ENABLE))
        self.controller.disable_battery.assert_not_awaited()
        await self.step(15, 0)
        self.controller.disable_battery.assert_awaited_once()

    async def test_missing_pricer_does_not_change_automatic_modes(self) -> None:
        # Verify automatic modes stay in place when no pricer is connected.
        await self.state.control.update(ControlUpdate(battery_policy='CHEAP_CHARGE'))
        await self.state.control.update(ControlUpdate(inverter_policy='NEG_FEED_IN_ZERO_EXPORT'))
        self.state.connections.pricer_slot.set_occupant(None)
        with patch('solala.control.control_loop.LOGGER'):
            await self.step(-100, -100)
        self.assertEqual((await self.state.control.snapshot()).battery_mode, BatteryMode(command=BatteryCommand.ENABLE))
        self.assertEqual((await self.state.control.snapshot()).inverter_mode, SimpleInverterMode(command=InverterCommand.ENABLE))
        self.price_mock.assert_not_awaited()
        self.controller.force_charge.assert_not_awaited()
        self.controller.zero_export.assert_not_awaited()

    async def test_both_automatic_policies_fetch_cached_price(self) -> None:
        # Verify both automatic policies share one fetched price.
        await self.state.control.update(ControlUpdate(battery_policy='CHEAP_CHARGE'))
        await self.state.control.update(ControlUpdate(inverter_policy='NEG_FEED_IN_ZERO_EXPORT'))
        await self.step(9, -6)
        self.price_mock.assert_awaited_once()
        self.controller.force_charge.assert_awaited_once()
        self.controller.zero_export.assert_awaited_once_with(change_duration=CONTROL_DURATION_SECONDS)

    async def test_both_automatic_policies_share_a_failed_price_read(self) -> None:
        # Read price once even when both policies need values and that read fails.
        await self.state.control.update(ControlUpdate(
            battery_policy='CHEAP_CHARGE', inverter_policy='NEG_FEED_IN_ZERO_EXPORT',
        ))
        self.price_mock.side_effect = OSError('price read failed')

        with self.assertLogs('solala', level='ERROR'):
            await self.step(9, -6)

        self.price_mock.assert_awaited_once()
        self.assertEqual({issue.key for issue in self.state.health.get_issues()}, {'battery_policy', 'inverter_policy'})
        self.controller.force_charge.assert_not_awaited()
        self.controller.zero_export.assert_not_awaited()

    async def test_step_executes_the_configured_policy_objects(self) -> None:
        # Evaluate the battery and inverter policy objects captured from control settings.
        await self.state.control.update(ControlUpdate(
            battery_policy='CHEAP_CHARGE', inverter_policy='NEG_FEED_IN_ZERO_EXPORT',
        ))
        settings: ControlStepSettings = await self.state.control.take_for_step()

        with (
            patch.object(settings.battery_policy, 'execute', wraps=settings.battery_policy.execute) as battery,
            patch.object(settings.inverter_policy, 'execute', wraps=settings.inverter_policy.execute) as inverter,
        ):
            await self.step(9, -6)

        battery.assert_called_once_with(
            {BUY_PRICE: 9, IS_ESTIMATE: False}, previous=BatteryMode(command=BatteryCommand.ENABLE),
        )
        inverter.assert_called_once_with(
            {FEED_IN_PRICE: -6, IS_ESTIMATE: False}, previous=SimpleInverterMode(command=InverterCommand.ENABLE),
        )
        self.controller.force_charge.assert_awaited_once()
        self.controller.zero_export.assert_awaited_once_with(change_duration=CONTROL_DURATION_SECONDS)

    async def test_automatic_policies_reject_old_or_estimated_price(self) -> None:
        # Verify automatic policies reject stale or estimated price samples.
        await self.state.control.update(ControlUpdate(
            battery_policy='CHEAP_CHARGE', inverter_policy='NEG_FEED_IN_ZERO_EXPORT',
        ))
        with patch('solala.control.control_loop.LOGGER'):
            await self.step(9, -6, is_estimate=True)
            await self.step(9, -6, expired=True)
        self.controller.force_charge.assert_not_awaited()
        self.controller.zero_export.assert_not_awaited()

    async def test_invalid_buy_price_does_not_block_valid_feed_in_price(self) -> None:
        # Verify inverter evaluation can use a valid feed-in price despite an invalid buy price.
        await self.state.control.update(ControlUpdate(
            battery_policy='CHEAP_CHARGE', inverter_policy='NEG_FEED_IN_ZERO_EXPORT',
        ))
        with patch('solala.control.control_loop.LOGGER'):
            await self.step(float('nan'), -6)
        self.controller.force_charge.assert_not_awaited()
        self.controller.zero_export.assert_awaited_once_with(change_duration=CONTROL_DURATION_SECONDS)

    async def test_battery_price_failure_preserves_mode_and_inverter_keep_alive(self) -> None:
        # Battery price failure must preserve the effective battery mode and allow inverter safety commands.
        await self.state.control.update(ControlUpdate(battery_policy='CHEAP_CHARGE'))
        await self.state.control.update(ControlUpdate(battery_mode=BatteryMode(command=BatteryCommand.ENABLE)))
        self.state.prev_control.control_mode.battery_policy = 'CHEAP_CHARGE'
        self.state.prev_control.control_mode.battery_mode = BatteryMode(command=BatteryCommand.FORCE_CHARGE)
        self.state.prev_control.battery_commanded_mode = self.state.prev_control.control_mode.battery_mode
        await self.state.control.update(ControlUpdate(inverter_mode=SimpleInverterMode(command=InverterCommand.ZERO_EXPORT)))
        self.state.prev_control.control_mode.inverter_mode = SimpleInverterMode(command=InverterCommand.ZERO_EXPORT)
        self.price_mock.side_effect = RuntimeError('battery price lookup failed')

        with patch('solala.control.control_loop.LOGGER') as logger:
            async with control_loop._connections_state():
                await control_loop._control_step(self.state)
        logger.exception.assert_called_once()

        self.controller.enable_battery.assert_not_awaited()
        self.controller.force_charge.assert_not_awaited()
        self.controller.zero_export.assert_awaited_once_with(
            change_duration=CONTROL_DURATION_SECONDS
        )
        self.assertEqual(
            self.state.prev_control.control_mode.battery_mode,
            BatteryMode(command=BatteryCommand.FORCE_CHARGE),
        )
        self.assertEqual(
            self.state.prev_control.control_mode.inverter_mode,
            SimpleInverterMode(command=InverterCommand.ZERO_EXPORT),
        )

    async def test_inverter_price_failure_preserves_zero_export_keep_alive(self) -> None:
        # A failed price lookup must not suppress the active zero-export keep-alive.
        await self.state.control.update(ControlUpdate(inverter_policy='NEG_FEED_IN_ZERO_EXPORT'))
        await self.state.control.update(ControlUpdate(inverter_mode=SimpleInverterMode(command=InverterCommand.ENABLE)))
        self.state.prev_control.control_mode.inverter_policy = 'NEG_FEED_IN_ZERO_EXPORT'
        self.state.prev_control.control_mode.inverter_mode = SimpleInverterMode(command=InverterCommand.ZERO_EXPORT)
        self.price_mock.side_effect = RuntimeError('price lookup failed')

        with patch('solala.control.control_loop.LOGGER') as logger:
            async with control_loop._connections_state():
                await control_loop._control_step(self.state)
        logger.exception.assert_called_once()

        self.controller.zero_export.assert_awaited_once_with(
            change_duration=CONTROL_DURATION_SECONDS
        )
        self.controller.enable_inverter.assert_not_awaited()
        self.assertEqual(
            self.state.prev_control.control_mode.inverter_mode,
            SimpleInverterMode(command=InverterCommand.ZERO_EXPORT),
        )

    async def test_failed_zero_export_is_logged_and_retried(self) -> None:
        # Verify the loop logs and retries a failed zero-export command.
        await self.state.control.update(ControlUpdate(inverter_mode=SimpleInverterMode(command=InverterCommand.ZERO_EXPORT)))
        self.controller.zero_export.side_effect = [RuntimeError('command failed'), None]

        with patch('solala.control.control_loop.LOGGER') as logger:
            await self.step(100, 100)
            self.assertEqual(self.state.prev_control.control_mode.inverter_mode, SimpleInverterMode(command=InverterCommand.ZERO_EXPORT))
            self.assertEqual(self.state.prev_control.inverter_commanded_mode, None)
            self.assertEqual(self.state.health.severity, control_loop.Severity.WARNING)
            await self.step(100, 100)

        self.assertEqual(self.controller.zero_export.await_count, 2)
        self.controller.zero_export.assert_awaited_with(change_duration=CONTROL_DURATION_SECONDS)
        logger.exception.assert_called_once()
        self.assertEqual(self.state.health.severity, control_loop.Severity.LIVE)
        self.assertEqual(self.state.prev_control.inverter_commanded_mode, SimpleInverterMode(command=InverterCommand.ZERO_EXPORT))

    async def test_fixed_limit_retries_on_failure_and_stops_after_enable(self) -> None:
        # Verify fixed-limit retries stop after the inverter is enabled.
        await self.state.control.update(ControlUpdate(inverter_policy='MANUAL(FIXED_LIMIT)', fixed_limit_pct=37.125))
        self.controller.fixed_limit.side_effect = [RuntimeError('command failed'), None, None]

        with patch('solala.control.control_loop.LOGGER') as logger:
            await self.step(100, 100)
            effective = await control_loop.get_control_mode()
            self.assertEqual(effective.inverter_mode, FixedLimitInverterMode(limit_pct=37.125))
            self.assertEqual(effective.fixed_limit_pct, 37.125)
            self.assertEqual(self.state.prev_control.inverter_commanded_mode, None)
            self.assertEqual(self.state.health.severity, control_loop.Severity.WARNING)
            self.assertIn('37.125%', logger.exception.call_args.args[0])
            await self.step(100, 100)

        self.assertEqual(self.state.health.severity, control_loop.Severity.LIVE)
        self.assertEqual(self.state.prev_control.inverter_commanded_mode, FixedLimitInverterMode(limit_pct=37.125))
        await self.state.control.update(ControlUpdate(fixed_limit_pct=20.5))
        await self.step(100, 100)
        await self.state.control.update(ControlUpdate(inverter_mode=SimpleInverterMode(command=InverterCommand.ENABLE)))
        await self.step(100, 100)
        self.controller.enable_inverter.assert_awaited_once()
        duration = CONTROL_DURATION_SECONDS
        self.assertEqual(self.controller.fixed_limit.await_args_list, [
            call(37.125, change_duration=duration),
            call(37.125, change_duration=duration),
            call(20.5, change_duration=duration),
        ])

    async def test_status_and_registers_show_believed_modes_with_their_parameters(self) -> None:
        # Report the applied fixed limit until its replacement completes, and report UNKNOWN after failure.
        self.controller.get_status.return_value = control_loop._NO_POWER
        bank = control_loop.get_register_bank()

        async def check_modes(battery: str, inverter: str, configured_limit: float) -> None:
            """
            Compare both views of the believed modes and check the configured limit separately.
            """
            control = json_dict((await control_loop.get_status())['control'])
            self.assertEqual(json_dict(control['battery'])['mode'], battery)
            self.assertEqual(json_dict(control['inverter'])['mode'], inverter)
            self.assertEqual(json_dict(control['parameter'])['fixed_limit_pct'], configured_limit)
            self.assertEqual(await bank['status/control/battery/mode'].get(), battery)
            self.assertEqual(await bank['status/control/inverter/mode'].get(), inverter)

        await self.state.control.update(ControlUpdate(inverter_policy='MANUAL(FIXED_LIMIT)', fixed_limit_pct=37.125))
        await self.step(100, 100)
        await check_modes('ENABLE', 'FIXED_LIMIT(37.125)', 37.125)

        await self.state.control.update(ControlUpdate(battery_policy='MANUAL(DISABLE)', fixed_limit_pct=45))
        await check_modes('ENABLE', 'FIXED_LIMIT(37.125)', 45)

        self.controller.fixed_limit.side_effect = [RuntimeError('command failed'), None]
        with self.assertLogs('solala', level='ERROR'):
            await self.step(100, 100)
        await check_modes('DISABLE', 'UNKNOWN', 45)

        await self.step(100, 100)
        await check_modes('DISABLE', 'FIXED_LIMIT(45)', 45)

        self.state.connections.controller_slot.set_occupant(None)
        self.assertEqual(await bank['status/control/battery/mode'].get(), 'UNKNOWN')
        self.assertEqual(await bank['status/control/inverter/mode'].get(), 'UNKNOWN')

    async def test_failed_keep_alive_supersedes_failed_manual_enable(self) -> None:
        # Verify a failing keep-alive supersedes a previous failed manual enable.
        await self.state.control.update(ControlUpdate(inverter_mode=SimpleInverterMode(command=InverterCommand.DISABLE)))
        await self.step(100, 100)
        duration = CONTROL_DURATION_SECONDS
        self.controller.enable_inverter.side_effect = RuntimeError('enable failed')

        for mode, command, args in (
                (SimpleInverterMode(command=InverterCommand.DISABLE), self.controller.disable_inverter, ()),
                (SimpleInverterMode(command=InverterCommand.ZERO_EXPORT), self.controller.zero_export, ()),
                (FixedLimitInverterMode(limit_pct=37.125), self.controller.fixed_limit, (37.125,)),
        ):
            with self.subTest(mode=mode), self.assertLogs('solala', level='ERROR') as logs:
                await self.state.control.update(ControlUpdate(inverter_mode=SimpleInverterMode(command=InverterCommand.ENABLE)))
                await self.step(100, 100)
                current = await control_loop.get_control_mode()
                self.assertEqual(current.inverter_mode, None)
                self.assertEqual(current.inverter_policy, 'MANUAL(ENABLE)')

                command.reset_mock()
                command.side_effect = [RuntimeError('keep-alive failed'), None]
                await self.state.control.update(ControlUpdate(inverter_mode=mode, fixed_limit_pct=37.125))
                await self.step(100, 100)
                current = await control_loop.get_control_mode()
                self.assertEqual(current.inverter_mode, mode)
                self.assertEqual(current.fixed_limit_pct, 37.125)
                self.assertEqual(self.state.prev_control.inverter_commanded_mode, None)
                self.assertEqual(self.state.health.severity, control_loop.Severity.WARNING)

                await self.step(100, 100)
                self.assertEqual(command.await_args_list, [call(*args, change_duration=duration)] * 2)
                self.assertEqual(self.state.prev_control.inverter_commanded_mode, mode)
                self.assertEqual(self.state.health.severity, control_loop.Severity.LIVE)
                self.assertTrue(any('Inverter command failed' in record.getMessage() for record in logs.records))

    async def test_failed_disable_inverter_is_logged_and_retried(self) -> None:
        # Verify the loop logs and retries a failed inverter disable.
        await self.state.control.update(ControlUpdate(inverter_mode=SimpleInverterMode(command=InverterCommand.DISABLE)))
        self.controller.disable_inverter.side_effect = [RuntimeError('command failed'), None]

        with patch('solala.control.control_loop.LOGGER') as logger:
            await self.step(100, 100)
            self.assertEqual(self.state.prev_control.control_mode.inverter_mode, SimpleInverterMode(command=InverterCommand.DISABLE))
            self.assertEqual(self.state.prev_control.inverter_commanded_mode, None)
            self.assertEqual(self.state.health.severity, control_loop.Severity.WARNING)
            await self.step(100, 100)

        self.assertEqual(self.controller.disable_inverter.await_count, 2)
        self.controller.disable_inverter.assert_awaited_with(change_duration=CONTROL_DURATION_SECONDS)
        logger.exception.assert_called_once()
        self.assertEqual(self.state.health.severity, control_loop.Severity.LIVE)
        self.assertEqual(self.state.prev_control.inverter_commanded_mode, SimpleInverterMode(command=InverterCommand.DISABLE))


if __name__ == '__main__':
    unittest.main()
