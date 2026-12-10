"""
Test controller replacement, cancellation, and preservation of configuration.
"""

import asyncio
import unittest
from collections.abc import AsyncIterator
from contextlib import aclosing, asynccontextmanager
from unittest.mock import AsyncMock, patch

from solala.control import control_loop
from solala.control.control_loop_error import ControlLoopError
from solala.modes.modes import BatteryCommand, BatteryMode, InverterCommand, SimpleInverterMode
from solala.policies.persistence import PortfolioSettings
from solala.control.control_settings import ControlUpdate
from solala.delegates.power_controller.dummy_power_controller.dummy_power_controller import DummyPowerController
from solala.delegates.power_controller.power_controller import PowerController
from solala.registers.bank_manager import BankManager
from solala.registers.register import CallRegister
from solala.registers.register_bank import EMPTY_REGISTER_BANK, RegisterBank
from solala.settings import DummyControllerConnection, ModbusControllerConnection, Settings
from solala.settings.persistence import SettingsWriter
from tests.unittest_fixture import temporary_fixture_directory


class ControllerReplacementTestCase(unittest.IsolatedAsyncioTestCase):
    """
    Verify replacement hardware does not inherit previous control intentions.
    """

    async def test_cutoff_cancels_replacement_caller_before_retirement_finishes(self) -> None:
        # Verify the cut-off cancels the request while the old controller still drains.
        state = self._isolated_state()
        state.configuration_cutoff = asyncio.get_running_loop().create_future()
        settings_path = self.enterContext(temporary_fixture_directory()) / 'settings.json'
        state.settings_writer = SettingsWriter(settings_path)
        state.settings_writer.enable_persistence()
        old_settings = DummyControllerConnection()
        read_started = asyncio.Event()
        release_read = asyncio.Event()

        async def read() -> int:
            """
            Finish a controller register read only after the test releases it.
            """
            read_started.set()
            try:
                await release_read.wait()
            except asyncio.CancelledError:
                await release_read.wait()
            return 10

        self.enterContext(patch.object(
            DummyPowerController, 'get_registers', return_value=RegisterBank({'slow': CallRegister(read, int)}),
        ))
        await control_loop.connect_controller(old_settings)
        await control_loop.drain_shutdown_settings()
        old_controller = state.connections.controller
        assert old_controller is not None
        close_old = self.enterContext(patch.object(old_controller, 'close', new_callable=AsyncMock))
        access = control_loop.get_register_bank_access()
        reference = next(entry.reference for entry in access.catalog() if entry.reference.name == 'controller/slow')
        async with aclosing(access.read_many((reference,))) as reads:
            pending_read = asyncio.create_task(anext(reads))
            try:
                await asyncio.wait_for(read_started.wait(), 2)
                replacement = asyncio.create_task(
                    control_loop.connect_controller(DummyControllerConnection(inverter_limit=9000)),
                )
                async with asyncio.timeout(2):
                    while state.connections.controller_slot.occupant is not None:
                        await asyncio.sleep(0)
                self.assertNotIn('controller/slow', control_loop.get_register_bank())
                control_loop.reach_configuration_cutoff()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(replacement, 2)
                self.assertIsNone(state.connections.controller)
                self.assertNotIn(reference, {entry.reference for entry in access.catalog()})
                self.assertIs(control_loop.get_register_bank_access(), access)
                with self.assertRaisesRegex(RuntimeError, 'Register catalogue rebuilds are closed'):
                    control_loop.get_register_bank()
                with self.assertRaises(StopAsyncIteration):
                    await asyncio.wait_for(pending_read, 2)
                close_old.assert_not_awaited()
            finally:
                release_read.set()
                control_loop.reach_configuration_cutoff()
                await asyncio.wait_for(control_loop.close_delegates(), 2)
        self.assertIsNone(state.connections.controller)
        close_old.assert_awaited_once()
        self.assertIsNone(Settings.model_validate_json(settings_path.read_bytes()).controller)

    async def test_replacement_defers_policy_selections_and_preserves_order(self) -> None:
        # Keep a mixed request atomic and let parameter-only edits pass during retirement.
        async with self._hold_controller_replacement() as (state, replacement, release):
            first = asyncio.create_task(state.control.update(ControlUpdate(
                battery_policy='CHEAP_CHARGE', fixed_limit_pct=55.0,
            )))
            second = asyncio.create_task(state.control.request_battery_mode(BatteryCommand.DISABLE))
            try:
                await asyncio.sleep(0)
                await asyncio.wait_for(state.control.update(ControlUpdate(fixed_limit_pct=70.0)), 2)
                self.assertFalse(first.done())
                self.assertFalse(second.done())
                waiting = await state.control.snapshot()
                self.assertEqual(waiting.battery_policy, 'IDLE')
                self.assertEqual(waiting.fixed_limit_pct, 70.0)

                applied: list[tuple[str, float, DummyControllerConnection | None]] = []
                with patch.object(state.control, '_on_update', lambda mode: applied.append(
                        (mode.battery_policy, mode.fixed_limit_pct, state.connections.controller_settings),
                )):
                    release.set()
                    await asyncio.wait_for(asyncio.gather(replacement, first, second), 2)

                installed = DummyControllerConnection(inverter_limit=9000)
                self.assertEqual(applied, [('CHEAP_CHARGE', 55.0, installed), ('MANUAL(DISABLE)', 55.0, installed)])
            finally:
                first.cancel()
                second.cancel()
                await asyncio.gather(first, second, return_exceptions=True)

    async def test_policy_waiting_for_settings_lock_rechecks_replacement_readiness(self) -> None:
        # Give the replacement priority when preparation completes before a policy can commit.
        state = self._isolated_state()
        await control_loop.connect_controller(DummyControllerConnection())
        self.addAsyncCleanup(control_loop.close_delegates)
        self.addCleanup(control_loop.reach_configuration_cutoff)
        settings = DummyControllerConnection(inverter_limit=9000)
        controller = await control_loop._prepare_dummy_controller(settings)
        get_registers = controller.get_registers
        prepared = asyncio.Event()

        async def finish_preparation() -> RegisterBank:
            """
            Signal that replacement register discovery has finished.
            """
            registers = await get_registers()
            prepared.set()
            return registers

        with (
            patch.object(control_loop, '_prepare_dummy_controller', return_value=controller),
            patch.object(controller, 'get_registers', side_effect=finish_preparation),
        ):
            async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
                async with state.control.lock:
                    policy = tasks.create_task(state.control.update(ControlUpdate(battery_policy='CHEAP_CHARGE')))
                    while policy not in state.configuration_changes:
                        await asyncio.sleep(0)
                    tasks.create_task(control_loop.connect_controller(settings))
                    await prepared.wait()
                    self.assertFalse(policy.done())

        self.assertEqual(state.connections.controller_settings, settings)
        self.assertEqual((await state.control.snapshot()).battery_policy, 'CHEAP_CHARGE')

    async def test_shutdown_cancels_deferred_policy_selection_before_replacement_settles(self) -> None:
        # Leave a deferred policy unchanged when shutdown closes configuration admission.
        async with self._hold_controller_replacement() as (state, replacement, release):
            policy = asyncio.create_task(state.control.update(ControlUpdate(inverter_policy='NEG_FEED_IN_ZERO_EXPORT')))
            try:
                await asyncio.sleep(0)
                self.assertFalse(policy.done())
                deadline = asyncio.get_running_loop().time() + 5
                control_loop.close_shutdown_admission(configuration_deadline=deadline)

                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(policy, 2)
                self.assertFalse(replacement.done())
                release.set()
                await asyncio.wait_for(replacement, 2)
                self.assertEqual((await state.control.snapshot()).inverter_policy, 'IDLE')
            finally:
                policy.cancel()
                await asyncio.gather(policy, return_exceptions=True)

    @asynccontextmanager
    async def _hold_controller_replacement(
            self,
    ) -> AsyncIterator[tuple[control_loop._ControlState, asyncio.Task[None], asyncio.Event]]:
        """
        Hold a replacement at the observable vacancy with retirement pending.
        """
        state = self._isolated_state()
        await control_loop.connect_controller(DummyControllerConnection())
        previous = state.connections.controller_slot.occupant
        assert previous is not None
        waiting = asyncio.Event()
        release = asyncio.Event()
        wait_drained = previous.wait_drained

        async def hold_drain() -> None:
            """
            Pause the retirement drain before allowing the replacement to settle.
            """
            waiting.set()
            await release.wait()
            await wait_drained()

        with patch.object(previous, 'wait_drained', side_effect=hold_drain):
            replacement = asyncio.create_task(
                control_loop.connect_controller(DummyControllerConnection(inverter_limit=9000)),
            )
            try:
                await asyncio.wait_for(waiting.wait(), 2)
                yield state, replacement, release
            finally:
                release.set()
                await asyncio.gather(replacement, return_exceptions=True)
                control_loop.reach_configuration_cutoff()
                await asyncio.wait_for(control_loop.close_delegates(), 2)

    async def test_replacement_reports_success_before_retired_controller_closes(self) -> None:
        # Keep a committed replacement available while background close is pending.
        state = self._isolated_state()
        state.configuration_cutoff = asyncio.get_running_loop().create_future()
        await control_loop.connect_controller(DummyControllerConnection())
        slot = state.connections.controller_slot
        old_manager = slot.occupant
        old_controller = state.connections.controller
        assert old_controller is not None
        replacement = DummyControllerConnection(inverter_limit=9000)
        closing = asyncio.Event()
        release_close = asyncio.Event()

        async def close() -> None:
            closing.set()
            await release_close.wait()

        with patch.object(old_controller, 'close', side_effect=close):
            async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
                request = tasks.create_task(control_loop.connect_controller(replacement))
                try:
                    await closing.wait()
                    await request
                    self.assertIs(state.connections.controller_slot, slot)
                    self.assertIsNot(slot.available_manager, old_manager)
                    self.assertIsNotNone(slot.available_manager)
                    self.assertEqual(state.connections.controller_settings, replacement)
                    control_loop.reach_configuration_cutoff()
                finally:
                    release_close.set()
            self.assertEqual(state.connections.controller_settings, replacement)
            control_loop.reach_configuration_cutoff()
            await control_loop.close_delegates()

    async def test_cancellation_during_installation_finishes_reset_and_save(self) -> None:
        # Verify installation finishes resetting and saving after caller cancellation.
        state = self._isolated_state()
        settings_path = self.enterContext(temporary_fixture_directory()) / 'settings.json'
        state.settings_writer = SettingsWriter(settings_path)
        state.settings_writer.enable_persistence()
        self.addAsyncCleanup(state.settings_writer.drain)
        self.addAsyncCleanup(control_loop.disconnect_controller)
        await control_loop.connect_controller(DummyControllerConnection())
        settings = DummyControllerConnection(inverter_limit=9000)
        await state.control.update(ControlUpdate(battery_mode=BatteryMode(command=BatteryCommand.FORCE_CHARGE)))
        state.cache.last_power_valid = True

        async with state.control._lock:
            installation = asyncio.create_task(control_loop.connect_controller(settings))
            try:
                async with asyncio.timeout(2):
                    while not state.configuration_changes:
                        await asyncio.sleep(0)
            finally:
                installation.cancel()
                await asyncio.sleep(0)

        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(installation, 2)
        installed = state.connections.controller
        assert installed is not None
        self.assertEqual((await state.control.snapshot()).battery_mode, None)
        self.assertFalse(state.cache.last_power_valid)
        await control_loop.drain_shutdown_settings()
        saved = Settings.model_validate_json(settings_path.read_bytes())
        self.assertEqual(saved.controller, settings)
        self.assertEqual(saved.battery_portfolio, PortfolioSettings(selected='IDLE'))
        with patch.object(installed, 'force_charge', new_callable=AsyncMock) as force_charge:
            async with control_loop._connections_state():
                await control_loop._control_step(state)
            force_charge.assert_not_awaited()

    async def test_cutoff_waiting_for_reset_lock_leaves_previous_configuration(self) -> None:
        # Keep the previous controller settings and snapshot if cut-off wins before reset.
        state = self._isolated_state()
        state.configuration_cutoff = asyncio.get_running_loop().create_future()
        path = self.enterContext(temporary_fixture_directory()) / 'settings.json'
        state.settings_writer = SettingsWriter(path)
        state.settings_writer.enable_persistence()
        previous_settings = DummyControllerConnection()
        await control_loop.connect_controller(previous_settings)
        await state.settings_writer.drain()
        previous_controller = state.connections.controller
        previous_revision = state.configuration_revision
        original = path.read_bytes()
        previous_manager = state.connections.controller_slot.available_manager
        self.assertIsNotNone(previous_manager)

        try:
            async with state.control._lock, asyncio.timeout(2):
                replacement = asyncio.create_task(
                    control_loop.connect_controller(DummyControllerConnection(inverter_limit=9000)),
                )
                try:
                    while not state.configuration_changes:
                        await asyncio.sleep(0)
                    self.assertIs(state.connections.controller_slot.available_manager, previous_manager)
                    control_loop._REGISTERS.invalidate_price_status()
                finally:
                    control_loop.reach_configuration_cutoff()
                    with self.assertRaises(asyncio.CancelledError):
                        await replacement

                self.assertIs(state.connections.controller, previous_controller)
                self.assertEqual(state.connections.controller_settings, previous_settings)
                self.assertEqual(state.configuration_revision, previous_revision)
        finally:
            control_loop.reach_configuration_cutoff()
            await control_loop.close_delegates()

        await state.settings_writer.drain()
        self.assertEqual(path.read_bytes(), original)

    async def test_failed_register_discovery_preserves_active_controller(self) -> None:
        # Keep the active controller, register access and snapshot if preparation fails.
        state = self._isolated_state()
        path = self.enterContext(temporary_fixture_directory()) / 'settings.json'
        state.settings_writer = SettingsWriter(path)
        state.settings_writer.enable_persistence()
        self.addAsyncCleanup(state.settings_writer.drain)
        self.addAsyncCleanup(control_loop.disconnect_controller)
        self.enterContext(patch.object(control_loop, 'log_error'))
        with patch.object(DummyPowerController, 'get_registers', return_value=RegisterBank({'sample': 10})):
            await control_loop.connect_controller(DummyControllerConnection())
        await state.settings_writer.drain()
        active = state.connections.controller
        assert active is not None
        revision = state.configuration_revision
        saved = path.read_bytes()
        access = control_loop.get_register_bank_access()
        reference = next(entry.reference for entry in access.catalog() if entry.reference.name == 'controller/sample')
        replacement_settings = DummyControllerConnection(inverter_limit=9000)
        prepared = await control_loop._prepare_dummy_controller(replacement_settings)

        with (
            patch.object(control_loop, '_prepare_dummy_controller', return_value=prepared),
            patch.object(prepared, 'get_registers', side_effect=TimeoutError('register discovery timed out')),
            patch.object(prepared, 'close', wraps=prepared.close) as close_prepared,
            patch.object(active, 'close', wraps=active.close) as close_active,
        ):
            with self.assertRaises(ControlLoopError) as error:
                await control_loop.connect_controller(replacement_settings)
            self.assertIsInstance(error.exception.__cause__, TimeoutError)
            close_prepared.assert_awaited_once()
            close_active.assert_not_awaited()

        await state.settings_writer.drain()
        self.assertIs(state.connections.controller, active)
        self.assertIn(reference, {entry.reference for entry in access.catalog()})
        self.assertEqual(state.configuration_revision, revision)
        self.assertEqual(path.read_bytes(), saved)

    async def test_cancelling_register_discovery_releases_prepared_controller(self) -> None:
        # Allow caller cancellation during register discovery, before retirement.
        state = self._isolated_state()
        await control_loop.connect_controller(DummyControllerConnection())
        self.addAsyncCleanup(control_loop.disconnect_controller)
        active = state.connections.controller
        discovery_started = asyncio.Event()
        finish_discovery = asyncio.Event()
        replacement_settings = DummyControllerConnection(inverter_limit=9000)
        prepared = await control_loop._prepare_dummy_controller(replacement_settings)

        async def discover() -> RegisterBank:
            """
            Hold required register discovery open until the test releases or cancels it.
            """
            discovery_started.set()
            await finish_discovery.wait()
            return EMPTY_REGISTER_BANK

        with (
            patch.object(control_loop, '_prepare_dummy_controller', return_value=prepared),
            patch.object(prepared, 'get_registers', side_effect=discover),
            patch.object(prepared, 'close', wraps=prepared.close) as close_prepared,
        ):
            async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
                replacement = tasks.create_task(control_loop.connect_controller(replacement_settings))
                try:
                    await discovery_started.wait()
                    self.assertIsNone(state.connections.retiring_controller)
                    replacement.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await asyncio.shield(replacement)
                finally:
                    finish_discovery.set()
            close_prepared.assert_awaited_once()
        self.assertIs(state.connections.controller, active)

    async def test_slow_controller_discovery_leaves_current_controller_running(self) -> None:
        # Verify the existing controller keeps running while discovery is pending.
        state, current, prepared, replacement, discovering, finish = await self._start_slow_replacement()
        try:
            await asyncio.wait_for(discovering.wait(), 2)
            with patch.object(current, 'enable_battery', new_callable=AsyncMock) as command:
                async with asyncio.timeout(2):
                    await state.control.update(ControlUpdate(battery_mode=BatteryMode(command=BatteryCommand.ENABLE)))
                    async with control_loop._connections_state():
                        await control_loop._control_step(state)
                command.assert_awaited_once()
            self.assertIs(state.connections.controller, current)
        finally:
            finish.set()
            await asyncio.wait_for(replacement, 2)
        self.assertIs(state.connections.controller, prepared)

    async def test_disconnect_during_discovery_waits_for_replacement(self) -> None:
        # Verify a queued disconnect retires the replacement after it commits.
        state, current, prepared, replacement, discovering, finish = await self._start_slow_replacement()
        revision = state.configuration_revision
        with (
            patch.object(prepared, 'close', wraps=prepared.close) as close,
            patch.object(current, 'close', wraps=current.close) as close_original,
        ):
            async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
                await discovering.wait()
                disconnect = tasks.create_task(control_loop.disconnect_controller())
                try:
                    done, _ = await asyncio.wait((disconnect,), timeout=0.05)
                    self.assertFalse(done)
                    self.assertIs(state.connections.controller, current)
                finally:
                    finish.set()
                    await replacement
            control_loop.reach_configuration_cutoff()
            await control_loop.close_delegates()
            close.assert_awaited_once()
            close_original.assert_awaited_once()
        self.assertIsNone(state.connections.controller)
        self.assertIsNone(state.connections.controller_settings)
        self.assertEqual(state.configuration_revision, revision + 3)

    async def test_newer_connect_during_discovery_prepares_in_request_order(self) -> None:
        # Verify a newer controller request prepares after the first replacement commits.
        state, _, prepared, replacement, discovering, finish = await self._start_slow_replacement()
        newer = DummyControllerConnection(inverter_limit=9500)
        factory = control_loop._prepare_dummy_controller

        async def prepare_newer(connection: DummyControllerConnection) -> PowerController:
            """
            Check that the earlier replacement owns the slot at preparation.
            """
            self.assertIs(state.connections.controller, prepared)
            return await factory(connection)

        with (
            patch.object(prepared, 'close', wraps=prepared.close) as close,
            patch.object(control_loop, '_prepare_dummy_controller', side_effect=prepare_newer),
        ):
            async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
                await discovering.wait()
                connect = tasks.create_task(control_loop.connect_controller(newer))
                try:
                    done, _ = await asyncio.wait((connect,), timeout=0.05)
                    self.assertFalse(done)
                finally:
                    finish.set()
                    await replacement
            cleanup = tuple(state.retired_service_closes)
            if cleanup:
                await asyncio.wait(cleanup)
            close.assert_awaited_once()
        self.assertEqual(state.connections.controller_settings, newer)

    async def _start_slow_replacement(self) -> tuple[
        control_loop._ControlState, DummyPowerController, PowerController,
        asyncio.Task[None], asyncio.Event, asyncio.Event,
    ]:
        state = self._isolated_state()
        await control_loop.connect_controller(DummyControllerConnection())

        async def close_delegates() -> None:
            """
            Apply the configuration cut-off and join retirement on the control event loop.
            """
            control_loop.reach_configuration_cutoff()
            await control_loop.close_delegates()

        self.addAsyncCleanup(close_delegates)
        current = state.connections.controller
        assert isinstance(current, DummyPowerController)
        prepared = await control_loop._prepare_dummy_controller(DummyControllerConnection(inverter_limit=9000))
        discovering = asyncio.Event()
        finish = asyncio.Event()

        async def discover(_: ModbusControllerConnection) -> PowerController:
            discovering.set()
            await finish.wait()
            return prepared

        self.enterContext(patch.object(control_loop, '_prepare_modbus', side_effect=discover))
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

    async def test_slot_connect_preserves_policies_selected_while_vacant(self) -> None:
        # Preserve current policies in live configuration and the slot-connect snapshot.
        state = self._isolated_state()
        settings_path = self.enterContext(temporary_fixture_directory()) / 'settings.json'
        state.settings_writer = SettingsWriter(settings_path)
        state.settings_writer.enable_persistence()
        await state.control.update(ControlUpdate(
            battery_policy='CHEAP_CHARGE',
            inverter_policy='NEG_FEED_IN_ZERO_EXPORT',
        ))
        controller_settings = DummyControllerConnection()
        try:
            await control_loop.connect_controller(controller_settings)
            await control_loop.drain_shutdown_settings()

            mode = await state.control.snapshot()
            self.assertEqual(mode.battery_policy, 'CHEAP_CHARGE')
            self.assertEqual(mode.inverter_policy, 'NEG_FEED_IN_ZERO_EXPORT')
            self.assertIsNone(mode.battery_mode)
            self.assertIsNone(mode.inverter_mode)
            saved = Settings.model_validate_json(settings_path.read_bytes())
            self.assertEqual(saved.controller, controller_settings)
            self.assertEqual(saved.battery_portfolio, PortfolioSettings(selected='CHEAP_CHARGE'))
            self.assertEqual(saved.inverter_portfolio, PortfolioSettings(selected='NEG_FEED_IN_ZERO_EXPORT'))
        finally:
            control_loop.reach_configuration_cutoff()
            await control_loop.close_delegates()

    async def test_replacement_resets_modes_and_policies(self) -> None:
        # Verify replacement hardware starts with default mode and policy state.
        state = control_loop._ControlState()
        old_controller = AsyncMock()
        new_controller = AsyncMock()
        old_settings = DummyControllerConnection()
        new_settings = DummyControllerConnection(inverter_limit=9000)
        state.connections.controller_slot.set_occupant(state.manage_controller(old_controller, None))
        state.connections.controller_settings = old_settings
        await state.control.update(ControlUpdate(
            battery_mode=BatteryMode(command=BatteryCommand.FORCE_CHARGE),
            inverter_mode=SimpleInverterMode(command=InverterCommand.ZERO_EXPORT),
            battery_policy='CHEAP_CHARGE',
            inverter_policy='NEG_FEED_IN_ZERO_EXPORT',
        ))
        state.prev_control.controller = old_controller
        state.prev_control.control_mode.battery_mode = BatteryMode(command=BatteryCommand.FORCE_CHARGE)
        state.prev_control.control_mode.inverter_mode = SimpleInverterMode(command=InverterCommand.ZERO_EXPORT)
        state.prev_control.control_mode.battery_policy = 'CHEAP_CHARGE'
        state.prev_control.control_mode.inverter_policy = 'NEG_FEED_IN_ZERO_EXPORT'
        state.prev_control.battery_commanded_mode = state.prev_control.control_mode.battery_mode
        state.prev_control.inverter_commanded_mode = state.prev_control.control_mode.inverter_mode

        with patch.object(control_loop, '_CONTROL_STATE', state):
            async with state.connections.lock, state.control.lock, state.cache.lock:
                state.set_controller_slot(state.manage_controller(new_controller, None), new_settings)
            generation, completed = await control_loop.completed_control_mode()
            self.assertIs(generation, new_controller)
            self.assertIsNone(completed.battery_mode)
            self.assertIsNone(completed.inverter_mode)
            self.assertEqual(completed.battery_policy, 'IDLE')
            self.assertEqual(completed.inverter_policy, 'IDLE')
            async with control_loop._connections_state():
                await control_loop._control_step(state)

        self.assertIs(state.connections.controller, new_controller)
        self.assertEqual((await state.control.snapshot()).battery_mode, None)
        self.assertEqual((await state.control.snapshot()).inverter_mode, None)
        self.assertEqual((await state.control.snapshot()).battery_policy, 'IDLE')
        self.assertEqual((await state.control.snapshot()).inverter_policy, 'IDLE')
        self.assertEqual(state.prev_control.control_mode.battery_mode, None)
        self.assertEqual(state.prev_control.control_mode.inverter_mode, None)
        self.assertEqual(state.prev_control.control_mode.battery_policy, 'IDLE')
        self.assertEqual(state.prev_control.control_mode.inverter_policy, 'IDLE')
        self.assertEqual(state.prev_control.battery_commanded_mode, None)
        self.assertEqual(state.prev_control.inverter_commanded_mode, None)
        new_controller.zero_export.assert_not_awaited()
        new_controller.enable_inverter.assert_not_awaited()
        new_controller.disable_inverter.assert_not_awaited()
        new_controller.enable_battery.assert_not_awaited()
        new_controller.force_charge.assert_not_awaited()

    async def test_reset_requires_cache_lock_before_changing_the_controller(self) -> None:
        # Reject a reset before changing the slot when the caller omits the cache lock.
        state = self._isolated_state()
        controller = AsyncMock(spec=PowerController)
        settings = DummyControllerConnection()
        async with state.connections.lock, state.control.lock:
            with self.assertRaisesRegex(RuntimeError, 'Lock 3 is not held by the current task'):
                state.set_controller_slot(state.manage_controller(controller, None), settings)
        self.assertIsNone(state.connections.controller)
        self.assertIsNone(state.connections.controller_settings)


if __name__ == '__main__':
    unittest.main()
