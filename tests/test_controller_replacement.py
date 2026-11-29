import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from solala.control import control_loop
from solala.control.control_loop_error import ControlLoopError
from solala.control.control_mode import BatteryMode, BatteryPolicy, InverterMode, InverterPolicy
from solala.control.control_settings import ControlUpdate
from solala.delegates.power_controller.dummy_power_controller.dummy_power_controller import DummyPowerController
from solala.delegates.power_controller.power_controller import PowerController
from solala.registers.bank_manager import BankManager
from solala.registers.register_bank import EMPTY_REGISTER_BANK
from solala.settings import DummyControllerConnection, ModbusControllerConnection, Settings
from tests.unittest_fixture import temporary_fixture_directory


class ControllerReplacementTestCase(unittest.IsolatedAsyncioTestCase):
    """
    Verify replacement hardware does not inherit previous control intentions.
    """

    async def test_cancellation_during_installation_finishes_reset_and_save(self) -> None:
        state = self._isolated_state()
        self.addAsyncCleanup(control_loop.disconnect_controller)
        settings_path = self.enterContext(temporary_fixture_directory()) / 'settings.json'
        state.settings_persistence.path = settings_path
        settings = DummyControllerConnection()
        await state.control.update(ControlUpdate(battery_mode=BatteryMode.FORCE_CHARGE))
        state.cache.last_power_valid = True

        async with state.control._lock:
            installation = asyncio.create_task(control_loop.connect_controller(settings))
            try:
                async with asyncio.timeout(2):
                    while state.connections.controller is None:
                        await asyncio.sleep(0)
            finally:
                installation.cancel()
                await asyncio.sleep(0)

        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(installation, 2)
        installed = state.connections.controller
        assert installed is not None
        self.assertEqual((await state.control.snapshot()).battery_mode, BatteryMode.UNKNOWN)
        self.assertFalse(state.cache.last_power_valid)
        saved = Settings.model_validate_json(settings_path.read_bytes())
        self.assertEqual(saved.controller, settings)
        self.assertEqual(saved.battery_mode, BatteryMode.UNKNOWN)
        with patch.object(installed, 'force_charge', new_callable=AsyncMock) as force_charge:
            async with control_loop._connections_state():
                await control_loop._control_step(state)
            force_charge.assert_not_awaited()

    async def test_slow_controller_discovery_leaves_current_controller_running(self) -> None:
        state, current, prepared, replacement, discovering, finish = await self._start_slow_replacement()
        try:
            await asyncio.wait_for(discovering.wait(), 2)
            with patch.object(current, 'enable_battery', new_callable=AsyncMock) as command:
                async with asyncio.timeout(2):
                    await state.control.update(ControlUpdate(battery_mode=BatteryMode.ENABLE))
                    async with control_loop._connections_state():
                        await control_loop._control_step(state)
                command.assert_awaited_once()
            self.assertIs(state.connections.controller, current)
        finally:
            finish.set()
            await asyncio.wait_for(replacement, 2)
        self.assertIs(state.connections.controller, prepared)

    async def test_disconnect_during_discovery_rejects_prepared_controller(self) -> None:
        state, current, prepared, replacement, discovering, finish = await self._start_slow_replacement()
        try:
            await asyncio.wait_for(discovering.wait(), 2)
            await asyncio.wait_for(control_loop.disconnect_controller(), 2)
            self.assertIsNone(state.connections.controller)
        except BaseException:
            finish.set()
            await asyncio.gather(replacement, return_exceptions=True)
            raise
        with (patch.object(prepared, 'close', wraps=prepared.close) as close,
              patch.object(control_loop, 'log_error')):
            finish.set()
            with self.assertRaisesRegex(ControlLoopError, 'superseded'):
                await asyncio.wait_for(replacement, 2)
            close.assert_awaited_once()
        self.assertIsNone(state.connections.controller)
        self.assertIsNone(state.connections.controller_settings)
        self.assertNotIn(current, state.connections.register_connections)

    async def test_newer_connect_during_discovery_supersedes_earlier_attempt(self) -> None:
        state, _, prepared, replacement, discovering, finish = await self._start_slow_replacement()
        newer = DummyControllerConnection(inverter_limit=9500)
        try:
            await asyncio.wait_for(discovering.wait(), 2)
            await asyncio.wait_for(control_loop.connect_controller(newer), 2)
            installed = state.connections.controller
        except BaseException:
            finish.set()
            await asyncio.gather(replacement, return_exceptions=True)
            raise
        with (patch.object(prepared, 'close', wraps=prepared.close) as close,
              patch.object(control_loop, 'log_error')):
            finish.set()
            with self.assertRaisesRegex(ControlLoopError, 'superseded'):
                await asyncio.wait_for(replacement, 2)
            close.assert_awaited_once()
        self.assertIs(state.connections.controller, installed)
        self.assertEqual(state.connections.controller_settings, newer)

    async def _start_slow_replacement(self) -> tuple[
        control_loop._ControlState, DummyPowerController, PowerController,
        asyncio.Task[None], asyncio.Event, asyncio.Event,
    ]:
        state = self._isolated_state()
        await control_loop.connect_controller(DummyControllerConnection())
        self.addAsyncCleanup(control_loop.disconnect_controller)
        current = state.connections.controller
        assert isinstance(current, DummyPowerController)
        prepared = control_loop._connect_dummy_controller(DummyControllerConnection(inverter_limit=9000))
        discovering = asyncio.Event()
        finish = asyncio.Event()

        async def discover(_: ModbusControllerConnection) -> PowerController:
            discovering.set()
            await finish.wait()
            return prepared

        self.enterContext(patch.object(control_loop, '_connect_modbus', side_effect=discover))
        task = asyncio.create_task(control_loop.connect_controller(ModbusControllerConnection(address='192.0.2.1')))
        return state, current, prepared, task, discovering, finish

    def _isolated_state(self) -> control_loop._ControlState:
        state = control_loop._ControlState()
        register_manager = control_loop.RegisterManager(
            control_registers=EMPTY_REGISTER_BANK,
            get_power_status=control_loop.get_power_status,
            get_price_now=control_loop.get_price_now,
            publish=control_loop._publish_register_bank,
        )
        self.enterContext(patch.object(control_loop, '_CONTROL_STATE', state))
        self.enterContext(patch.object(control_loop, '_REGISTERS', register_manager))
        self.enterContext(patch.object(control_loop, '_BANK_MANAGER', new_callable=BankManager))
        return state

    async def test_replacement_resets_modes_and_policies(self) -> None:
        state = control_loop._ControlState()
        old_controller = AsyncMock()
        new_controller = AsyncMock()
        old_settings = DummyControllerConnection()
        new_settings = DummyControllerConnection(inverter_limit=9000)
        state.connections.controller = old_controller
        state.connections.controller_settings = old_settings
        await state.control.update(ControlUpdate(
            battery_mode=BatteryMode.FORCE_CHARGE,
            inverter_mode=InverterMode.ZERO_EXPORT,
            battery_policy=BatteryPolicy.CHEAP_CHARGE,
            inverter_policy=InverterPolicy.NEG_FEED_IN_ZERO_EXPORT,
        ))
        state.prev_control.controller = old_controller
        state.prev_control.control_mode.battery_mode = BatteryMode.FORCE_CHARGE
        state.prev_control.control_mode.inverter_mode = InverterMode.ZERO_EXPORT
        state.prev_control.control_mode.battery_policy = BatteryPolicy.CHEAP_CHARGE
        state.prev_control.control_mode.inverter_policy = InverterPolicy.NEG_FEED_IN_ZERO_EXPORT

        with patch.object(control_loop, '_CONTROL_STATE', state):
            await state.reset_controller(new_controller, new_settings)
            async with control_loop._connections_state():
                await control_loop._control_step(state)

        self.assertIs(state.connections.controller, new_controller)
        self.assertEqual((await state.control.snapshot()).battery_mode, BatteryMode.UNKNOWN)
        self.assertEqual((await state.control.snapshot()).inverter_mode, InverterMode.UNKNOWN)
        self.assertEqual((await state.control.snapshot()).battery_policy, BatteryPolicy.MANUAL)
        self.assertEqual((await state.control.snapshot()).inverter_policy, InverterPolicy.MANUAL)
        self.assertEqual(state.prev_control.control_mode.battery_mode, BatteryMode.UNKNOWN)
        self.assertEqual(state.prev_control.control_mode.inverter_mode, InverterMode.UNKNOWN)
        self.assertEqual(state.prev_control.control_mode.battery_policy, BatteryPolicy.MANUAL)
        self.assertEqual(state.prev_control.control_mode.inverter_policy, InverterPolicy.MANUAL)
        self.assertEqual(state.prev_control.battery_commanded_mode, BatteryMode.UNKNOWN)
        self.assertEqual(state.prev_control.inverter_commanded_mode, InverterMode.UNKNOWN)
        new_controller.zero_export.assert_not_awaited()
        new_controller.enable_inverter.assert_not_awaited()
        new_controller.disable_inverter.assert_not_awaited()
        new_controller.enable_battery.assert_not_awaited()
        new_controller.force_charge.assert_not_awaited()


if __name__ == '__main__':
    unittest.main()
