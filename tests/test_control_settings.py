"""
Verify updates and snapshots of requested control settings.
"""

import asyncio
import unittest
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from solala.control.control_loop_error import ControlLoopError
from solala.control.control_settings import ControlSettings, ControlUpdate
from solala.modes.modes import BatteryCommand, BatteryMode, FixedLimitInverterMode, InverterCommand, SimpleInverterMode


class ControlSettingsTestCase(unittest.IsolatedAsyncioTestCase):

    """
    Exercise control settings validation and update behaviour.
    """
    async def test_boolean_parameters_have_no_update_side_effects(self) -> None:
        # Reject boolean parameter values before committing a control update.
        changed = asyncio.Event()
        saves = 0

        @asynccontextmanager
        async def persist_change(_selects_policy: bool) -> AsyncIterator[None]:
            """
            Count completed configuration updates.
            """
            nonlocal saves
            yield
            saves += 1

        controls = ControlSettings(changed=changed, persist_change=persist_change)
        before = await controls.snapshot()
        for field_name in (
                'fixed_limit_pct',
                'disable_export_price_threshold',
                'enable_export_price_threshold',
                'start_charge_price_threshold',
                'stop_charge_price_threshold',
        ):
            for value in (True, False):
                with self.subTest(field=field_name, value=value):
                    with self.assertRaisesRegex(ControlLoopError, f'{field_name} must be numeric'):
                        await controls.update(ControlUpdate(**{field_name: value}, battery_mode=BatteryMode(command=BatteryCommand.ENABLE)))
                    self.assertEqual(await controls.snapshot(), before)
                    self.assertFalse(changed.is_set())
                    self.assertEqual(saves, 0)

        await controls.update(ControlUpdate(fixed_limit_pct=25, start_charge_price_threshold=10.5))
        after = await controls.snapshot()
        self.assertEqual(after.fixed_limit_pct, 25)
        self.assertEqual(after.start_charge_price_threshold, 10.5)
        self.assertTrue(changed.is_set())
        self.assertEqual(saves, 1)

    async def test_threshold_pairs_are_validated_and_updated_atomically(self) -> None:
        changed = asyncio.Event()
        controls = ControlSettings(changed=changed)
        original = await controls.snapshot()
        with self.assertRaisesRegex(ControlLoopError, 'start must be less than stop'):
            await controls.update(ControlUpdate(start_charge_price_threshold=20, fixed_limit_pct=50))
        self.assertEqual(await controls.snapshot(), original)
        self.assertFalse(changed.is_set())

        await controls.update(ControlUpdate(start_charge_price_threshold=20, stop_charge_price_threshold=21))
        snapshot = await controls.snapshot()
        self.assertEqual((snapshot.start_charge_price_threshold, snapshot.stop_charge_price_threshold), (20, 21))
        self.assertTrue(changed.is_set())

    async def test_update_after_step_snapshot_leaves_a_wakeup_pending(self) -> None:
        # Apply a new parameter to the next snapshot while preserving the captured policy.
        changed = asyncio.Event()
        controls = ControlSettings(changed=changed)
        await controls.update(ControlUpdate(inverter_policy='MANUAL(FIXED_LIMIT)', fixed_limit_pct=25))
        first = await controls.take_for_step()
        self.assertFalse(changed.is_set())

        await controls.update(ControlUpdate(fixed_limit_pct=35))
        self.assertEqual(first.mode.fixed_limit_pct, 25)
        self.assertTrue(changed.is_set())
        self.assertEqual((await controls.snapshot()).fixed_limit_pct, 35)
        self.assertTrue(changed.is_set())
        second = await controls.take_for_step()
        self.assertEqual(second.mode.fixed_limit_pct, 35)
        self.assertFalse(changed.is_set())
        self.assertEqual(first.inverter_policy.execute({}, previous=None), FixedLimitInverterMode(limit_pct=25))
        self.assertEqual(second.inverter_policy.execute({}, previous=None), FixedLimitInverterMode(limit_pct=35))

    async def test_late_failure_cannot_overwrite_a_newer_same_mode_request(self) -> None:
        controls = ControlSettings()
        await controls.request_battery_mode(BatteryCommand.DISABLE)
        await controls.request_inverter_mode(InverterCommand.ENABLE)
        first = await controls.take_for_step()
        await controls.request_battery_mode(BatteryCommand.DISABLE)

        await controls.report_failed_modes(first, battery=True, inverter=True)
        status = await controls.status_snapshot()
        self.assertEqual(status.battery_mode, BatteryMode(command=BatteryCommand.DISABLE))
        self.assertEqual(status.inverter_mode, None)
        self.assertEqual((await controls.snapshot()).inverter_mode, SimpleInverterMode(command=InverterCommand.ENABLE))

        await controls.update(ControlUpdate(fixed_limit_pct=50))
        self.assertEqual((await controls.take_for_step()).mode.inverter_mode, None)
        await controls.request_inverter_mode(InverterCommand.ENABLE)
        self.assertEqual((await controls.take_for_step()).mode.inverter_mode, SimpleInverterMode(command=InverterCommand.ENABLE))

    async def test_restore_allows_unknown_modes_and_manual_requests_select_manual_policy(self) -> None:
        controls = ControlSettings()
        await controls.update(ControlUpdate(
            battery_policy='CHEAP_CHARGE',
            inverter_policy='NEG_FEED_IN_ZERO_EXPORT',
        ))
        with self.assertRaisesRegex(ControlLoopError, 'Unknown portfolio policy'):
            await controls.update(ControlUpdate(inverter_policy='MANUAL(UNKNOWN)'))
        await controls.restore(ControlUpdate(inverter_policy='NEG_FEED_IN_ZERO_EXPORT'))
        self.assertEqual((await controls.snapshot()).inverter_policy, 'NEG_FEED_IN_ZERO_EXPORT')

        await controls.request_battery_mode(BatteryCommand.ENABLE)
        await controls.request_inverter_mode(InverterCommand.FIXED_LIMIT)
        requested = await controls.snapshot()
        self.assertEqual(requested.battery_policy, 'MANUAL(ENABLE)')
        self.assertEqual(requested.inverter_policy, 'MANUAL(FIXED_LIMIT)')
