"""
Test standalone control-loop shutdown and delegate clean-up.
"""

import asyncio
import unittest
from collections.abc import Iterable
from datetime import timedelta
from unittest.mock import AsyncMock, Mock, patch

from solala.control import control_loop
from solala.control.control_settings import ControlUpdate
from solala.policies.persistence import PortfolioSettings
from solala.control.power_consumer_manager import PowerConsumerManager
from solala.delegates.power_consumer.dummy_power_consumer.dummy_power_consumer import DummyPowerConsumer
from solala.delegates.power_controller.dummy_power_controller.dummy_power_controller import DummyPowerController
from solala.delegates.power_controller.modbus_power_controller.modbus import Modbus, WritableModbusRegister
from solala.delegates.power_controller.modbus_power_controller.modbus_power_controller import ModbusPowerController
from solala.delegates.power_controller.modbus_power_controller.modbus_register_access import (
    ModbusConnection, RegisterContext, uint16,
)
from solala.delegates.power_pricer.dummy_power_pricer.dummy_power_pricer import DummyPowerPricer
from solala.delegates.solar_forecaster.dummy_solar_forecaster.dummy_solar_forecaster import DummySolarForecaster
from solala.registers.bank_manager import BankManager
from solala.registers.errors import RegisterValueUnavailable
from solala.registers.register_bank import EMPTY_REGISTER_BANK
from solala.registers.register_constraint import PERCENTAGE
from solala.runtime.supervisor import RuntimeSupervisor
from solala.settings import (
    ConsumerConnection, DummyConsumerConnection, DummyControllerConnection,
    DummyPricerConnection, DummySolarForecasterConnection, ModbusControllerConnection, Settings,
)
from tests.unittest_fixture import temporary_fixture_directory


class ControlLoopShutdownTestCase(unittest.IsolatedAsyncioTestCase):
    """
    Ensure background tasks finish before control_loop returns or raises.
    """

    async def test_control_listener_can_read_slots_without_blocking_next_step(self) -> None:
        # Start a second control step while a listener remains suspended after a slot read.
        state = control_loop._ControlState()
        reading = asyncio.Event()
        release = asyncio.Event()
        finished = asyncio.Event()
        steps = 0
        refresh_pending_at_next_step = False

        class Listener:
            @staticmethod
            async def update() -> None:
                if not reading.is_set():
                    await control_loop.get_delegate_slot_snapshot()
                    reading.set()
                    try:
                        await release.wait()
                    finally:
                        finished.set()

        async def wait_for_change(_state: control_loop._ControlState, _timeout: float) -> None:
            await asyncio.sleep(0)

        async def step(_state: control_loop._ControlState) -> None:
            """
            Record whether the slot listener is still refreshing when the next control step begins.
            """
            nonlocal steps, refresh_pending_at_next_step
            steps += 1
            if steps == 2:
                refresh_pending_at_next_step = reading.is_set() and not finished.is_set()
                state.control_loop_running = False

        listener = Listener()
        with (
            patch.object(control_loop, '_CONTROL_STATE', state),
            patch.object(control_loop, '_control_step', side_effect=step),
            patch.object(control_loop, '_wait_for_control_change', side_effect=wait_for_change),
        ):
            await control_loop.add_control_listener(listener)
            try:
                await asyncio.wait_for(control_loop._control_loop(), 1)
                await asyncio.wait_for(reading.wait(), 1)
                self.assertEqual(steps, 2)
                self.assertTrue(refresh_pending_at_next_step)
                self.assertFalse(finished.is_set())
            finally:
                release.set()
                await control_loop.remove_control_listener(listener)
            await asyncio.wait_for(finished.wait(), 1)

    async def test_standalone_start_after_server_shutdown(self) -> None:
        # Verify a prior server cut-off does not block a standalone control run.
        state = control_loop._ControlState()
        ready = asyncio.Event()

        async def run_standalone_step() -> None:
            """
            Check that the subsequent standalone run starts with its own open configuration admission.
            """
            await ready.wait()
            self.assertIn('plug', state.connections.consumers)
            cutoff = state.configuration_cutoff
            assert cutoff is not None
            self.assertFalse(cutoff.done())

        with (
            patch.object(control_loop, '_CONTROL_STATE', state),
            patch.object(control_loop, '_BANK_MANAGER', new_callable=BankManager),
            patch.object(control_loop, '_REGISTERS'),
            patch.object(control_loop, '_control_loop', side_effect=run_standalone_step) as step,
        ):
            runtime = RuntimeSupervisor()
            runtime.start()
            await runtime.close()
            consumers: dict[str, ConsumerConnection] = {'plug': DummyConsumerConnection()}
            await control_loop.control_loop(settings=Settings(consumers=consumers), ready=ready)
        step.assert_awaited_once()

    async def test_normal_exit_closes_consumer_workers(self) -> None:
        # Verify a normal control-loop exit closes consumer workers.
        await self._check_shutdown(None)

    async def test_control_loop_failure_closes_consumer_workers(self) -> None:
        # Verify consumer workers close when the control loop fails.
        with self.assertRaisesRegex(RuntimeError, 'control failed'):
            await self._check_shutdown(RuntimeError('control failed'))

    async def test_control_loop_cancellation_closes_consumer_workers(self) -> None:
        # Verify consumer workers close when the control loop is cancelled.
        with self.assertRaises(asyncio.CancelledError):
            await self._check_shutdown(asyncio.CancelledError())

    async def test_shutdown_cancels_controller_discovery_and_closes_prepared_client(self) -> None:
        # Verify shutdown cancels discovery and closes its prepared client.
        await self._check_shutdown_during_controller_discovery(cancel_caller=False)

    async def test_shutdown_and_caller_cancellation_close_prepared_client_once(self) -> None:
        # Verify concurrent cancellation requests close the prepared client exactly once.
        await self._check_shutdown_during_controller_discovery(cancel_caller=True)

    async def _check_shutdown_during_controller_discovery(self, *, cancel_caller: bool) -> None:
        state = control_loop._ControlState()
        discovering = asyncio.Event()
        discovery_finished = asyncio.Event()
        client = Mock(connected=False, connect=AsyncMock(return_value=True))
        connect_transport = ModbusConnection.connect

        async def connect(connection: ModbusConnection) -> bool:
            connection.client = client
            return await connect_transport(connection)

        async def discover(*_args) -> None:
            discovering.set()
            try:
                await asyncio.Future()
            finally:
                async with control_loop._connections_state():
                    discovery_finished.set()
                if cancel_caller:
                    asyncio.get_running_loop().call_soon(request.cancel, None)

        with (
            patch.object(control_loop, '_CONTROL_STATE', state),
            patch.object(ModbusConnection, 'connect', autospec=True, side_effect=connect),
            patch.object(control_loop, '_discover_modbus_controller', side_effect=discover),
        ):
            runtime = RuntimeSupervisor()
            runtime.start()
            await runtime.wait_started()
            request = asyncio.create_task(
                control_loop.connect_controller(ModbusControllerConnection(address='192.0.2.1')),
            )
            try:
                await asyncio.wait_for(discovering.wait(), 2)
                client.connect.assert_awaited_once()
                await asyncio.wait_for(runtime.close(), 2)
                self.assertTrue(discovery_finished.is_set())
                client.close.assert_called_once()
                self.assertIsNone(state.connections.controller)
                self.assertFalse(state.slot_requests)
            finally:
                if not request.done():
                    request.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(request, 2)

    async def test_cancellation_waits_for_modbus_command_readback_before_close(self) -> None:
        # Verify cancellation allows Modbus verification before closing the transport.
        await self._check_cancelled_modbus_command(readback_fails=False)

    async def test_modbus_failure_after_cancellation_is_logged_and_skips_next_command(self) -> None:
        # Verify failed Modbus verification is logged and suppresses the next command.
        await self._check_cancelled_modbus_command(readback_fails=True)

    async def _check_cancelled_modbus_command(self, *, readback_fails: bool) -> None:
        """
        Check shutdown while Modbus command readback is pending.
        """
        state = control_loop._ControlState()
        events: list[str] = []
        readback_started = asyncio.Event()
        release_readback = asyncio.Event()
        ready = asyncio.Event()
        register_values = {1: 3, 2: 0, 3: 0, 4: 0, 5: 0}

        async def wait_for_checkpoint(_state: control_loop._ControlState, _timeout: float) -> None:
            """
            Skip the periodic wait once both startup policy requests have taken effect.
            """
            await ready.wait()
            await asyncio.sleep(0)

        async def read(address: int, *, count: int, device_id: int) -> Mock:
            """
            Hold command readback until release and optionally fail it.
            """
            self.assertEqual((count, device_id), (1, 1))
            if address == 1 and register_values[1] == 0:
                readback_started.set()
                try:
                    await release_readback.wait()
                except asyncio.CancelledError:
                    await release_readback.wait()
                    events.append('readback stopped')
                    if readback_fails:
                        raise TimeoutError('verification timed out') from None
                    raise
            return Mock(registers=[register_values[address]], isError=Mock(return_value=False))

        async def write(address: int, *, values: list[int], device_id: int) -> Mock:
            self.assertEqual(device_id, 1)
            register_values[address] = values[0]
            events.append(f'write {address}')
            return Mock(isError=Mock(return_value=False))

        client = Mock(read_holding_registers=read, write_registers=write, close=lambda: events.append('close'))
        connection = ModbusConnection(client)
        context = RegisterContext(connection, 1, 124, 0)
        names = ('mode', 'input', 'output', 'grid', 'reserve')
        registers = {
            name: WritableModbusRegister(uint16(address, writable=(PERCENTAGE,)), context)
            for address, name in enumerate(names, 1)
        }
        controller = object.__new__(ModbusPowerController)
        controller._modbus = Modbus({}, registers, (connection,))
        controller._registers = controller._modbus
        controller._connection_info = {}
        controller._StorCtl_Mod, controller._InWRte, controller._OutWRte, controller._ChaGriSet, controller._MinRsvPct = names
        controller._default_MinRsvPct = 7
        settings = Settings(
            controller=ModbusControllerConnection(address='192.0.2.1'),
            battery_portfolio=PortfolioSettings(selected='MANUAL(ENABLE)'),
            inverter_portfolio=PortfolioSettings(selected='MANUAL(ENABLE)'),
        )
        register_manager = control_loop.RegisterManager(
            control_registers=EMPTY_REGISTER_BANK,
            get_power_status=control_loop.get_power_status,
            get_price_now=control_loop.get_price_now,
            publish=control_loop._publish_register_bank,
        )
        with (
            patch.object(control_loop, '_CONTROL_STATE', state),
            patch.object(control_loop, '_REGISTERS', register_manager),
            patch.object(control_loop, '_BANK_MANAGER', new_callable=BankManager),
            patch.object(control_loop, '_prepare_modbus', return_value=controller),
            patch.object(control_loop, '_wait_for_control_change', side_effect=wait_for_checkpoint),
            patch.object(control_loop.Constants, 'SHUTDOWN_CONFIGURATION_TIMEOUT', timedelta(milliseconds=20)),
            patch.object(control_loop.log, 'error') as log_error,
            patch.object(controller, 'enable_inverter', new_callable=AsyncMock) as enable_inverter,
        ):
            task = asyncio.create_task(control_loop.control_loop(settings=settings, ready=ready))
            try:
                await asyncio.wait_for(readback_started.wait(), 2)
                task.cancel()
                while not state.configuration_closed:
                    await asyncio.sleep(0)
                self.assertEqual(events, ['write 1'])
            finally:
                release_readback.set()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 2)

        enable_inverter.assert_not_awaited()
        if readback_fails:
            self.assertEqual(events, ['write 1', 'readback stopped', 'close'])
            self.assertTrue(any('verification timed out' in entry.args[0] for entry in log_error.call_args_list))
        else:
            self.assertEqual(events, ['write 1', 'readback stopped', 'close'])
            log_error.assert_called_once_with('Battery command interrupted: ENABLE')

    async def test_shutdown_budget_reports_stalled_consumer_and_closes_other_delegates(self) -> None:
        # Verify a stalled consumer is reported without delaying other delegate closes.
        state = control_loop._ControlState()
        reading = asyncio.Event()
        release = asyncio.Event()
        ready = asyncio.Event()
        forecaster_closed = asyncio.Event()
        consumers: dict[str, ConsumerConnection] = {'slow': DummyConsumerConnection()}
        wait = asyncio.wait

        def record_close(message: str) -> None:
            """
            Signal when the forecaster's lifecycle has recorded successful close.
            """
            if message == 'solar forecaster closed':
                forecaster_closed.set()

        async def wait_at_shutdown_deadline(
                tasks: Iterable[asyncio.Future[None]],
                *,
                timeout: float | None = None,
                return_when: str = asyncio.ALL_COMPLETED,
        ) -> tuple[set[asyncio.Future[None]], set[asyncio.Future[None]]]:
            """
            Expire the supervisor's clean-up wait after the independent close settles.
            """
            if timeout is not None and state.configuration_closed:
                await forecaster_closed.wait()
                timeout = 0
            return await wait(tasks, timeout=timeout, return_when=return_when)

        async def stalled_read(_: DummyPowerConsumer) -> None:
            """
            Raise a consumer read failure after shutdown cancellation.
            """
            reading.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()
            raise ConnectionError('read failed')

        async def main_loop() -> None:
            await ready.wait()
            state.connections.consumers['slow'].try_get_status()
            await reading.wait()
            control_loop.exit_control_loop()

        with (
            patch.object(asyncio, wait.__name__, new=wait_at_shutdown_deadline),
            self.assertLogs('solala', level='ERROR'),
            patch.object(control_loop, '_CONTROL_STATE', state),
            patch.object(control_loop, '_REGISTERS'),
            patch.object(control_loop, '_control_loop', side_effect=main_loop),
            patch.object(DummyPowerConsumer, 'get_status', autospec=True, side_effect=stalled_read),
            patch.object(DummySolarForecaster, 'close', autospec=True) as close_forecaster,
            patch.object(control_loop.log, 'info'),
            patch('solala.runtime.resource_lifecycle.LOGGER') as lifecycle_logger,
        ):
            task = asyncio.create_task(control_loop.control_loop(
                settings=Settings(consumers=consumers, forecaster=DummySolarForecasterConnection()),
                ready=ready,
            ))
            lifecycle_logger.info.side_effect = record_close
            try:
                await asyncio.wait_for(asyncio.shield(task), 3)
                close_forecaster.assert_awaited_once()
                deadline_messages = [call.args[0] for call in lifecycle_logger.warning.call_args_list]
                self.assertEqual(sum("power consumer 'slow'" in message for message in deadline_messages), 1)
                lifecycle_logger.info.assert_any_call('solar forecaster closed')
            finally:
                release.set()
                forecaster_closed.set()
                await task
                await asyncio.gather(*state.retired_service_closes, return_exceptions=True)

    async def test_shutdown_closes_connections_and_restarts_from_saved_settings(self) -> None:
        # Verify shutdown releases connections and restart restores saved delegates.
        consumers: dict[str, ConsumerConnection] = {
            'charger': DummyConsumerConnection(),
            'outlet': DummyConsumerConnection(),
        }
        settings = Settings(
            consumers=consumers,
            controller=DummyControllerConnection(),
            pricer=DummyPricerConnection(),
            forecaster=DummySolarForecasterConnection(),
        )
        state = control_loop._ControlState()
        publish = Mock(wraps=control_loop._publish_register_bank)
        registers = control_loop.RegisterManager(
            control_registers=EMPTY_REGISTER_BANK,
            get_power_status=control_loop.get_power_status,
            get_price_now=control_loop.get_price_now,
            publish=publish,
        )
        runs: list[dict[str, PowerConsumerManager]] = []
        saved_settings: list[bytes] = []
        publish_counts: list[int] = []
        ready = asyncio.Event()

        async def main_loop() -> None:
            await ready.wait()
            runs.append(state.connections.consumers.copy())
            saved_settings.append(settings_path.read_bytes())
            self.assertIn('status/power/consumer/charger/on', registers.get_register_bank())
            publish_counts.append(publish.call_count)
            control_loop.exit_control_loop()

        with (
            temporary_fixture_directory() as directory,
            patch.object(control_loop, '_CONTROL_STATE', state),
            patch.object(control_loop, '_REGISTERS', registers),
            patch.object(control_loop, '_BANK_MANAGER', new_callable=BankManager),
            patch.object(control_loop, '_control_loop', side_effect=main_loop),
            patch.object(DummyPowerController, 'close', autospec=True) as close_controller,
            patch.object(DummyPowerPricer, 'close', autospec=True, side_effect=[OSError('close failed'), None])
            as close_pricer,
            patch.object(DummySolarForecaster, 'close', autospec=True) as close_forecaster,
            patch.object(control_loop.log, 'info'),
            patch('solala.runtime.resource_lifecycle.LOGGER') as lifecycle_logger,
        ):
            settings_path = directory / 'settings.json'
            settings_path.write_text(settings.model_dump_json(), encoding='utf-8')
            original = settings_path.read_bytes()

            for run in (1, 2):
                ready.clear()
                tasks_before = asyncio.all_tasks()
                await control_loop.control_loop(settings_path=settings_path, ready=ready)
                self.assertEqual(settings_path.read_bytes(), original)
                self.assertEqual(saved_settings[-1], original)
                restored = Settings.model_validate_json(saved_settings[-1])
                self.assertEqual(restored.consumers, settings.consumers)
                self.assertEqual(set(runs[-1]), {'charger', 'outlet'})
                self.assertEqual(asyncio.all_tasks() - tasks_before, set())
                self.assertFalse(state.connections.consumers)
                self.assertFalse(state.slot_requests)
                with self.assertRaisesRegex(RuntimeError, 'Register catalogue rebuilds are closed'):
                    registers.get_register_bank()
                self.assertEqual(publish.call_count, publish_counts[-1])
                catalogue = control_loop.get_register_bank_access().catalog()
                self.assertNotIn('status/power/consumer/charger/on', {entry.reference.name for entry in catalogue})
                self.assertIsNone(state.connections.controller)
                self.assertIsNone(state.connections.pricer)
                self.assertIsNone(state.connections.forecaster)

                self.assertEqual(close_controller.await_count, run)
                self.assertEqual(close_pricer.await_count, run)
                self.assertEqual(close_forecaster.await_count, run)

            for resource in ('power controller', 'power pricer', 'solar forecaster',
                             "power consumer 'charger'", "power consumer 'outlet'"):
                lifecycle_logger.info.assert_any_call(f'{resource} closed')
            lifecycle_logger.error.assert_called_once()
            self.assertEqual(lifecycle_logger.error.call_args.args, ('power pricer clean-up failed',))
            self.assertIsInstance(lifecycle_logger.error.call_args.kwargs['exc_info'], OSError)

        self.assertIsNot(runs[0]['charger'], runs[1]['charger'])
        self.assertIsNot(runs[0]['outlet'], runs[1]['outlet'])

    async def test_shutdown_rejects_new_writes_before_withdrawing_register_entries(self) -> None:
        # Reject new writes at shutdown and cancel an active transaction at retirement.
        state = control_loop._ControlState()
        bank_manager = BankManager(accept_writes=control_loop._accept_register_writes)
        registers = control_loop.RegisterManager(
            control_registers=EMPTY_REGISTER_BANK,
            get_power_status=control_loop.get_power_status,
            get_price_now=control_loop.get_price_now,
            publish=control_loop._publish_register_bank,
        )
        with (
            patch.object(control_loop, '_CONTROL_STATE', state),
            patch.object(control_loop, '_BANK_MANAGER', bank_manager),
            patch.object(control_loop, '_REGISTERS', registers),
            patch.object(DummyPowerConsumer, '_set_switch', autospec=True) as set_switch,
        ):
            await control_loop.connect_consumer('outlet', DummyConsumerConnection())
            reference = next(entry.reference for entry in bank_manager.catalog()
                             if entry.reference.name == 'status/power/consumer/outlet/on')
            started = asyncio.Event()
            finish = asyncio.Event()

            async def active_write() -> None:
                """
                Hold a transaction open until retirement revokes access.
                """
                async with bank_manager.transaction(reference):
                    started.set()
                    await finish.wait()
                    await bank_manager.write(reference, True)

            transaction = asyncio.create_task(active_write())
            try:
                await asyncio.wait_for(started.wait(), 2)
                control_loop.close_shutdown_admission(configuration_deadline=asyncio.get_running_loop().time() + 2)
                self.assertIn(reference, {entry.reference for entry in bank_manager.catalog()})
                with self.assertRaisesRegex(RegisterValueUnavailable, 'unavailable during startup or shutdown'):
                    await bank_manager.write(reference, True)
                control_loop.reach_configuration_cutoff()
                with self.assertRaises(RegisterValueUnavailable):
                    await bank_manager.write(reference, True)
            finally:
                finish.set()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(transaction, 2)
                control_loop.reach_configuration_cutoff()
                await asyncio.wait_for(control_loop.close_delegates(), 2)

            set_switch.assert_not_awaited()

    async def test_standalone_shutdown_cancels_a_step_at_the_configuration_cutoff(self) -> None:
        # Bound an active standalone control step by the configuration cut-off.
        state = control_loop._ControlState()
        started = asyncio.Event()
        step_cancelled = asyncio.Event()

        async def step(_: control_loop._ControlState) -> None:
            """
            Wait for the cut-off to cancel the active step.
            """
            started.set()
            try:
                await asyncio.Future()
            finally:
                step_cancelled.set()

        with (
            patch.object(control_loop, '_CONTROL_STATE', state),
            patch.object(control_loop, '_REGISTERS'),
            patch.object(control_loop, '_wait_for_control_change', new_callable=AsyncMock),
            patch.object(control_loop, '_control_step', side_effect=step),
            patch.object(control_loop.Constants, 'SHUTDOWN_CONFIGURATION_TIMEOUT', timedelta(milliseconds=20)),
            self.assertLogs('solala', level='CRITICAL') as logs,
        ):
            run = asyncio.create_task(control_loop.control_loop())
            try:
                await asyncio.wait_for(started.wait(), 2)
                control_loop.exit_control_loop()
                await asyncio.wait_for(run, 2)
            finally:
                if not run.done():
                    run.cancel()
                    await asyncio.gather(run, return_exceptions=True)

        self.assertTrue(step_cancelled.is_set())
        self.assertTrue(state.configuration_closed)
        self.assertTrue(any('Control step exceeded the configuration cut-off' in message for message in logs.output))

    async def test_standalone_shutdown_waits_for_admitted_configuration(self) -> None:
        # Allow an in-progress configuration update to finish before the cut-off.
        state = control_loop._ControlState()
        with patch.object(control_loop, '_CONTROL_STATE', state), patch.object(control_loop, '_REGISTERS'):
            runtime = RuntimeSupervisor()
            runtime.start()
            await runtime.wait_started()
            async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
                async with state.control.lock:
                    change = tasks.create_task(state.control.update(ControlUpdate(fixed_limit_pct=35)))
                    while not state.configuration_changes:
                        await asyncio.sleep(0)

                    tasks.create_task(runtime.close())
                    while not state.shutdown_requested:
                        await asyncio.sleep(0)
                    self.assertFalse(state.configuration_closed)
                    self.assertFalse(change.done())

            self.assertTrue(state.configuration_closed)
            self.assertEqual((await state.control.snapshot()).fixed_limit_pct, 35)

    async def test_standalone_cutoff_cancels_configuration_during_delegate_cleanup(self) -> None:
        # Reject configuration changes while standalone shutdown closes a delegate.
        state = control_loop._ControlState()
        close_started = asyncio.Event()
        finish_close = asyncio.Event()
        ready = asyncio.Event()

        async def finish_control_after_startup() -> None:
            """
            End the control loop after the controller has been configured.
            """
            await ready.wait()

        async def close_controller(_: DummyPowerController) -> None:
            """
            Hold delegate clean-up open while a configuration request arrives.
            """
            close_started.set()
            await finish_close.wait()

        with (
            patch.object(control_loop, '_CONTROL_STATE', state),
            patch.object(control_loop, '_BANK_MANAGER', new_callable=BankManager),
            patch.object(control_loop, '_REGISTERS'),
            patch.object(control_loop, '_control_loop', side_effect=finish_control_after_startup),
            patch.object(DummyPowerController, 'close', autospec=True, side_effect=close_controller),
        ):
            run = asyncio.create_task(control_loop.control_loop(
                settings=Settings(controller=DummyControllerConnection()),
                ready=ready,
            ))
            try:
                await asyncio.wait_for(close_started.wait(), 2)
                with self.assertRaisesRegex(asyncio.CancelledError, 'configuration cut-off reached'):
                    await state.control.update(ControlUpdate(fixed_limit_pct=35))
            finally:
                finish_close.set()
                await asyncio.wait_for(run, 2)

    async def test_transport_close_failure_is_reported_while_slot_detachment_waits(self) -> None:
        # Report transport failure before detachment and log the wait outcome separately.
        state = control_loop._ControlState()
        forecaster = AsyncMock(spec=DummySolarForecaster)
        failure = OSError('transport close failed')
        forecaster.close.side_effect = failure
        state.connections.forecaster_slot.set_occupant(state.manage_forecaster(forecaster))
        reported = asyncio.Event()

        def report(_message: str, *, exc_info: object = None) -> None:
            """
            Signal when the lifecycle logger receives the transport exception.
            """
            if exc_info is failure:
                reported.set()

        with (
            patch.object(control_loop, '_CONTROL_STATE', state),
            patch.object(control_loop, '_REGISTERS'),
            patch('solala.runtime.resource_lifecycle.LOGGER.error', side_effect=report) as log_error,
            patch.object(control_loop.log, 'info') as log_info,
        ):
            try:
                async with state.connections.lock:
                    control_loop.reach_configuration_cutoff()
                    await asyncio.wait_for(reported.wait(), 2)
                    self.assertIsNotNone(state.connections.forecaster_slot.occupant)
            finally:
                await asyncio.wait_for(control_loop.close_delegates(), 2)
            self.assertIsNone(state.connections.forecaster_slot.occupant)
            self.assertEqual(
                sum(call.kwargs.get('exc_info') is failure for call in log_error.call_args_list), 1,
            )
            forecaster.close.assert_awaited_once()
            log_info.assert_any_call('Finished waiting for retired delegate clean-up tasks.')

    async def test_standalone_shutdown_expires_while_waiting_for_connections_lock(self) -> None:
        # Verify the standalone deadline applies while delegate detachment waits for the lock.
        state = control_loop._ControlState()

        with (
            patch.object(control_loop, '_CONTROL_STATE', state),
            patch.object(control_loop, '_REGISTERS'),
            patch.object(control_loop.log, 'info'),
            self.assertLogs('solala', level='ERROR') as logs,
            patch.object(DummySolarForecaster, 'close', autospec=True) as close_forecaster,
        ):
            self.enterContext(patch.object(control_loop.Constants, 'SHUTDOWN_CONFIGURATION_TIMEOUT', timedelta(seconds=0.01)))
            self.enterContext(patch.object(control_loop.Constants, 'MAX_SHUTDOWN_TIMEOUT', timedelta(seconds=0.05)))
            runtime = RuntimeSupervisor()
            runtime.start(settings=Settings(forecaster=DummySolarForecasterConnection()))
            await runtime.wait_started()
            async with state.connections.lock:
                await asyncio.wait_for(runtime.close(), 2)
                close_forecaster.assert_awaited_once()
                self.assertIsNotNone(state.connections.forecaster_slot.occupant)
            self.assertTrue(any('Delegate clean-up exceeded the shared clean-up deadline' in msg for msg in logs.output))
            await asyncio.wait_for(control_loop.close_delegates(), 2)
            close_forecaster.assert_awaited_once()
            self.assertIsNone(state.connections.forecaster_slot.occupant)

    async def test_failed_startup_delegate_preserves_other_restored_settings(self) -> None:
        # Retain earlier connections and apply later elements from the chosen source.
        state = control_loop._ControlState()
        consumers: dict[str, ConsumerConnection] = {'charger': DummyConsumerConnection()}
        requested_consumers: dict[str, ConsumerConnection] = {'failed': DummyConsumerConnection(current=9), **consumers}
        saved = Settings(
            controller=DummyControllerConnection(), pricer=DummyPricerConnection(),
            consumers=requested_consumers,
            forecaster=DummySolarForecasterConnection(), fixed_limit_pct=35,
            inverter_portfolio=PortfolioSettings(selected='MANUAL(FIXED_LIMIT)'),
        )
        original = saved.model_dump_json().encode('utf-8')
        fallback = Settings(controller=DummyControllerConnection(inverter_limit=9000), fixed_limit_pct=95)
        ready = asyncio.Event()

        def prepare_consumer(connection: DummyConsumerConnection) -> DummyPowerConsumer:
            """
            Fail the first named consumer and prepare the following consumer normally.
            """
            if connection.current == 9:
                raise OSError('consumer unavailable')
            return DummyPowerConsumer(current=connection.current)

        async def main_loop() -> None:
            """
            Observe the configuration after the startup checkpoint.
            """
            await ready.wait()
            current = await control_loop.get_settings()
            self.assertEqual(current.controller, saved.controller)
            self.assertIsNone(current.pricer)
            self.assertEqual(current.consumers, consumers)
            self.assertEqual(current.forecaster, saved.forecaster)
            self.assertEqual(current.fixed_limit_pct, 35)
            self.assertEqual(current.inverter_portfolio, saved.inverter_portfolio)
            control_loop.exit_control_loop()

        with (
            temporary_fixture_directory() as directory,
            patch.object(control_loop, '_CONTROL_STATE', state),
            patch.object(control_loop, '_REGISTERS'),
            patch.object(control_loop, '_control_loop', side_effect=main_loop) as step_loop,
            patch.object(control_loop, '_prepare_dummy_pricer', side_effect=OSError('pricer unavailable')),
            patch.object(control_loop, '_prepare_dummy_consumer', side_effect=prepare_consumer),
            patch.object(control_loop.log, 'error'),
        ):
            settings_path = directory / 'settings.json'
            settings_path.write_bytes(original)
            await control_loop.control_loop(settings_path, fallback, ready=ready)
            step_loop.assert_awaited_once()
            self.assertEqual(settings_path.read_bytes(), original)

    async def _check_shutdown(self, failure: BaseException | None) -> None:
        """
        Exercise standalone shutdown after normal or exceptional control loop exit.
        """
        state = control_loop._ControlState()

        async def main_loop() -> None:
            if failure is not None:
                raise failure

        with (
            patch.object(control_loop, '_CONTROL_STATE', state),
            patch.object(control_loop, '_REGISTERS'),
            patch.object(control_loop, '_control_loop', side_effect=main_loop),
            patch.object(control_loop.log, 'info'),
        ):
            tasks_before = asyncio.all_tasks()
            await control_loop.connect_consumer('charger', DummyConsumerConnection())
            try:
                await control_loop.control_loop()
            finally:
                self.assertEqual(asyncio.all_tasks() - tasks_before, set())
                self.assertFalse(state.connections.consumers)


if __name__ == '__main__':
    unittest.main()
