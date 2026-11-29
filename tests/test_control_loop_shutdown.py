import asyncio
import unittest
from datetime import timedelta
from unittest.mock import AsyncMock, Mock, create_autospec, patch

from solala.control import control_loop
from solala.control.control_mode import BatteryMode, InverterMode
from solala.control.power_consumer_manager import PowerConsumerManager
from solala.database.solala_database_connections import SolalaDatabaseConnections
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
from solala.registers.register_bank import EMPTY_REGISTER_BANK
from solala.registers.register_constraint import PERCENTAGE
from solala.settings import (
    ConsumerConnection, DatabaseConnection, DummyConsumerConnection, DummyControllerConnection,
    DummyPricerConnection, DummySolarForecasterConnection, ModbusControllerConnection, Settings,
)
from tests.unittest_fixture import temporary_fixture_directory


class ControlLoopShutdownTestCase(unittest.IsolatedAsyncioTestCase):
    """
    Ensure background tasks finish before control_loop returns or raises.
    """

    async def test_normal_exit_cancels_and_awaits_database_task(self) -> None:
        await self._check_shutdown(None)

    async def test_control_loop_failure_cancels_and_awaits_database_task(self) -> None:
        with self.assertRaisesRegex(RuntimeError, 'control failed'):
            await self._check_shutdown(RuntimeError('control failed'))

    async def test_control_loop_cancellation_cancels_and_awaits_database_task(self) -> None:
        with self.assertRaises(asyncio.CancelledError):
            await self._check_shutdown(asyncio.CancelledError())

    async def test_shutdown_cancels_controller_discovery_and_closes_prepared_client(self) -> None:
        await self._check_shutdown_during_controller_discovery(cancel_caller=False)

    async def test_shutdown_and_caller_cancellation_close_prepared_client_once(self) -> None:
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
            request = asyncio.create_task(
                control_loop.connect_controller(ModbusControllerConnection(address='192.0.2.1')),
            )
            try:
                await asyncio.wait_for(discovering.wait(), 2)
                client.connect.assert_awaited_once()
                await asyncio.wait_for(control_loop._shutdown_control_loop(None), 2)
                self.assertTrue(discovery_finished.is_set())
                client.close.assert_called_once()
                self.assertIsNone(state.connections.controller)
                self.assertFalse(state.connections.preparing_controllers)
            finally:
                if not request.done():
                    request.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(request, 2)

    async def test_cancellation_waits_for_modbus_command_readback_before_close(self) -> None:
        await self._check_cancelled_modbus_command(readback_fails=False)

    async def test_modbus_failure_after_cancellation_is_logged_and_skips_next_command(self) -> None:
        await self._check_cancelled_modbus_command(readback_fails=True)

    async def _check_cancelled_modbus_command(self, *, readback_fails: bool) -> None:
        state = control_loop._ControlState()
        events: list[str] = []
        readback_started = asyncio.Event()
        release_readback = asyncio.Event()
        register_values = {1: 3, 2: 0, 3: 0, 4: 0, 5: 0}

        async def read(address: int, *, count: int, device_id: int) -> Mock:
            self.assertEqual((count, device_id), (1, 1))
            if address == 1 and register_values[1] == 0:
                readback_started.set()
                await release_readback.wait()
                events.append('readback')
                if readback_fails:
                    raise TimeoutError('verification timed out')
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
            battery_mode=BatteryMode.ENABLE,
            inverter_mode=InverterMode.ENABLE,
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
            patch.object(control_loop, '_connect_modbus', return_value=controller),
            patch.object(control_loop, '_wait_for_control_change'),
            patch.object(control_loop, 'log_error') as log_error,
            patch.object(controller, 'enable_inverter', new_callable=AsyncMock) as enable_inverter,
        ):
            task = asyncio.create_task(control_loop.control_loop(settings=settings, database_write=False))
            try:
                await asyncio.wait_for(readback_started.wait(), 2)
                task.cancel()
                await asyncio.sleep(0)
                self.assertEqual(events, ['write 1'])
            finally:
                release_readback.set()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 2)

        enable_inverter.assert_not_awaited()
        if readback_fails:
            self.assertEqual(events, ['write 1', 'readback', 'close'])
            self.assertTrue(any('verification timed out' in entry.args[0] for entry in log_error.call_args_list))
        else:
            self.assertEqual(events, ['write 1', 'readback', 'write 2', 'write 3', 'write 5', 'close'])
            log_error.assert_not_called()

    async def test_shutdown_budget_reports_stalled_consumer_and_closes_other_delegates(self) -> None:
        state = control_loop._ControlState()
        reading = asyncio.Event()
        release = asyncio.Event()
        consumers: dict[str, ConsumerConnection] = {'slow': DummyConsumerConnection()}

        async def stalled_read(_: DummyPowerConsumer) -> None:
            reading.set()
            await release.wait()
            raise ConnectionError('read failed')

        async def main_loop() -> None:
            state.connections.consumers['slow'].try_get_status()
            await reading.wait()
            control_loop.exit_control_loop()

        with (
            patch.object(control_loop.Constants, 'MAX_SHUTDOWN_TIMEOUT', timedelta(milliseconds=50), create=True),
            patch.object(control_loop, '_CONTROL_STATE', state),
            patch.object(control_loop, '_REGISTERS'),
            patch.object(control_loop, '_control_loop', side_effect=main_loop),
            patch.object(DummyPowerConsumer, 'get_status', autospec=True, side_effect=stalled_read),
            patch.object(DummySolarForecaster, 'close', autospec=True) as close_forecaster,
            patch.object(control_loop, 'log_info') as log_info,
            patch.object(control_loop, 'log_error') as log_error,
        ):
            task = asyncio.create_task(control_loop.control_loop(
                settings=Settings(consumers=consumers, forecaster=DummySolarForecasterConnection()),
                database_write=False,
            ))
            try:
                await asyncio.wait_for(asyncio.shield(task), 1)
                close_forecaster.assert_awaited_once()
                self.assertTrue(any("'slow'" in call.args[0] for call in log_error.call_args_list))
                log_info.assert_any_call('Closed solar forecaster during control-loop shutdown')
            finally:
                release.set()
                await task
                await asyncio.gather(*state.connections.closing_consumers.values(), return_exceptions=True)

    async def test_shutdown_closes_connections_and_restarts_from_saved_settings(self) -> None:
        consumers: dict[str, ConsumerConnection] = {
            'charger': DummyConsumerConnection(),
            'outlet': DummyConsumerConnection(),
        }
        settings = Settings(
            consumers=consumers,
            controller=DummyControllerConnection(),
            pricer=DummyPricerConnection(),
            forecaster=DummySolarForecasterConnection(),
            database=DatabaseConnection(role='test', password='test'),
        )
        state = control_loop._ControlState()
        registers = control_loop.RegisterManager(
            control_registers=EMPTY_REGISTER_BANK,
            get_power_status=control_loop.get_power_status,
            get_price_now=control_loop.get_price_now,
        )
        runs: list[dict[str, PowerConsumerManager]] = []
        saved_settings: list[bytes] = []
        pools = [create_autospec(SolalaDatabaseConnections, instance=True) for _ in range(2)]
        for pool in pools:
            pool.get_connection_info.return_value = {}

        async def main_loop() -> None:
            runs.append(state.connections.consumers.copy())
            saved_settings.append(settings_path.read_bytes())
            self.assertIn('status/power/consumer/charger/on', registers.get_register_bank())
            control_loop.exit_control_loop()

        with (
            temporary_fixture_directory() as directory,
            patch.object(control_loop, '_CONTROL_STATE', state),
            patch.object(control_loop, '_REGISTERS', registers),
            patch.object(control_loop, '_control_loop', side_effect=main_loop),
            patch('solala.control.control_loop.SolalaDatabaseConnections', side_effect=pools),
            patch.object(DummyPowerController, 'close', autospec=True) as close_controller,
            patch.object(DummyPowerPricer, 'close', autospec=True, side_effect=[OSError('close failed'), None])
            as close_pricer,
            patch.object(DummySolarForecaster, 'close', autospec=True) as close_forecaster,
            patch.object(control_loop, 'log_info') as log_info,
            patch.object(control_loop, 'log_error') as log_error,
        ):
            settings_path = directory / 'settings.json'
            settings_path.write_text(settings.model_dump_json(), encoding='utf-8')

            for run, pool in enumerate(pools, start=1):
                await control_loop.control_loop(settings_path=settings_path, database_write=False)
                self.assertEqual(settings_path.read_bytes(), saved_settings[-1])
                restored = Settings.model_validate_json(saved_settings[-1])
                self.assertEqual(restored.consumers, settings.consumers)
                self.assertEqual(set(runs[-1]), {'charger', 'outlet'})
                self.assertTrue(all(manager._worker.done() for manager in runs[-1].values()))
                self.assertFalse(state.connections.consumers)
                self.assertFalse(state.connections.closing_consumers)
                self.assertNotIn('status/power/consumer/charger/on', registers.get_register_bank())
                self.assertIsNone(state.connections.controller)
                self.assertIsNone(state.connections.pricer)
                self.assertIsNone(state.connections.forecaster)
                self.assertIsNone(state.connections.database_connections)
                self.assertEqual(close_controller.await_count, run)
                self.assertEqual(close_pricer.await_count, run)
                self.assertEqual(close_forecaster.await_count, run)
                pool.begin_close.assert_called_once_with()
                pool.close.assert_awaited_once_with()

            for resource in ('power controller', 'power pricer', 'solar forecaster', 'database pool',
                             "power consumer 'charger'", "power consumer 'outlet'"):
                log_info.assert_any_call(f'Closed {resource} during control-loop shutdown')
            log_error.assert_any_call("Failed to close power pricer during control-loop shutdown: OSError('close failed')")

        self.assertIsNot(runs[0]['charger'], runs[1]['charger'])
        self.assertIsNot(runs[0]['outlet'], runs[1]['outlet'])

    async def test_shutdown_housekeeping_does_not_consume_delegate_budget(self) -> None:
        state = control_loop._ControlState()
        started = asyncio.Event()
        loop = asyncio.get_running_loop()
        original_time = loop.time
        elapsed_housekeeping = 0.0

        def record_info(message: str) -> None:
            if message == 'Starting control-loop shutdown':
                started.set()

        with (
            patch.object(loop, 'time', side_effect=lambda: original_time() + elapsed_housekeeping),
            patch.object(loop, 'slow_callback_duration', 2),
            patch.object(control_loop.Constants, 'MAX_SHUTDOWN_TIMEOUT', timedelta(milliseconds=250)),
            patch.object(control_loop, '_CONTROL_STATE', state),
            patch.object(control_loop, 'log_info', side_effect=record_info),
            patch.object(control_loop, 'log_error') as error,
            patch.object(DummySolarForecaster, 'close', autospec=True) as close_forecaster,
        ):
            await control_loop.connect_forecaster(DummySolarForecasterConnection())
            async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
                async with state.connections.lock:
                    tasks.create_task(control_loop._shutdown_control_loop(None))
                    await started.wait()
                    elapsed_housekeeping = 1.0

            close_forecaster.assert_awaited_once()
            self.assertIsNone(state.connections.forecaster)
            error.assert_not_called()

    async def test_shutdown_closes_forecaster_while_database_lifecycle_lock_is_held(self) -> None:
        state = control_loop._ControlState()
        pool = create_autospec(SolalaDatabaseConnections, instance=True)
        state.connections.database_connections = pool
        with (
            patch.object(control_loop.Constants, 'MAX_SHUTDOWN_TIMEOUT', timedelta(milliseconds=50)),
            patch.object(control_loop, '_CONTROL_STATE', state),
            patch.object(control_loop, 'log_info') as info,
            patch.object(control_loop, 'log_error') as error,
            patch.object(DummySolarForecaster, 'close', autospec=True) as close_forecaster,
        ):
            await control_loop.connect_forecaster(DummySolarForecasterConnection())
            async with state.database_lifecycle_lock:
                await asyncio.wait_for(control_loop._shutdown_control_loop(None), 1)
            close_forecaster.assert_awaited_once()
            self.assertIsNone(state.connections.forecaster)
            pool.close.assert_not_awaited()
            info.assert_any_call('Closed solar forecaster during control-loop shutdown')
            error.assert_any_call('Still waiting for database pool when control-loop shutdown was interrupted')

    async def test_failed_startup_preserves_saved_settings_until_fallback_succeeds(self) -> None:
        consumers: dict[str, ConsumerConnection] = {'charger': DummyConsumerConnection()}
        saved = Settings(consumers=consumers, forecaster=DummySolarForecasterConnection())
        original = saved.model_dump_json().encode('utf-8')

        for fallback_fails in (False, True):
            with self.subTest(fallback_fails=fallback_fails):
                state = control_loop._ControlState()
                fallback = saved if fallback_fails else Settings(consumers=consumers)
                failed_attempts: list[PowerConsumerManager] = []
                active_attempts: list[PowerConsumerManager] = []
                file_during_failure: list[bytes] = []

                def fail_forecaster(_: DummySolarForecasterConnection) -> DummySolarForecaster:
                    failed_attempts.append(state.connections.consumers['charger'])
                    file_during_failure.append(settings_path.read_bytes())
                    raise OSError('forecaster unavailable')

                async def main_loop() -> None:
                    active_attempts.append(state.connections.consumers['charger'])
                    self.assertTrue(failed_attempts[0]._worker.done())
                    control_loop.exit_control_loop()

                with (
                    temporary_fixture_directory() as directory,
                    patch.object(control_loop, '_CONTROL_STATE', state),
                    patch.object(control_loop, '_REGISTERS'),
                    patch.object(control_loop, '_control_loop', side_effect=main_loop),
                    patch.object(control_loop, '_connect_dummy_solar_forecaster', side_effect=fail_forecaster),
                    patch.object(control_loop, 'log_info'),
                    patch.object(control_loop, 'log_error'),
                ):
                    settings_path = directory / 'settings.json'
                    settings_path.write_bytes(original)
                    if fallback_fails:
                        with self.assertRaisesRegex(control_loop.ControlLoopError, 'forecaster'):
                            await control_loop.control_loop(settings_path, fallback, database_write=False)
                        self.assertEqual(settings_path.read_bytes(), original)
                        self.assertFalse(active_attempts)
                        self.assertEqual(len(failed_attempts), 2)
                        self.assertIsNot(failed_attempts[0], failed_attempts[1])
                    else:
                        await control_loop.control_loop(settings_path, fallback, database_write=False)
                        self.assertEqual(len(failed_attempts), 1)
                        self.assertEqual(len(active_attempts), 1)
                        self.assertIsNot(active_attempts[0], failed_attempts[0])
                        persisted = Settings.model_validate_json(settings_path.read_bytes())
                        self.assertEqual(persisted.consumers, consumers)
                        self.assertIsNone(persisted.forecaster)

                self.assertEqual(file_during_failure, [original] * len(failed_attempts))
                self.assertFalse(state.connections.consumers)
                self.assertTrue(all(manager._worker.done() for manager in failed_attempts))

    async def _check_shutdown(self, failure: BaseException | None) -> None:
        state = control_loop._ControlState()
        database_started = asyncio.Event()
        database_finished = asyncio.Event()
        observed = []

        async def database_loop() -> None:
            try:
                database_started.set()
                await asyncio.Event().wait()
            finally:
                observed.append('database cleanup')
                database_finished.set()

        async def main_loop() -> None:
            await database_started.wait()
            if failure is not None:
                raise failure

        with (
            patch.object(control_loop, '_CONTROL_STATE', state),
            patch.object(control_loop, '_REGISTERS'),
            patch.object(control_loop, '_database_loop', side_effect=database_loop),
            patch.object(control_loop, '_control_loop', side_effect=main_loop),
            patch.object(control_loop, 'log_info'),
        ):
            await control_loop.connect_consumer('charger', DummyConsumerConnection())
            worker = state.connections.consumers['charger']._worker
            try:
                await control_loop.control_loop(database_write=False)
            finally:
                self.assertTrue(database_finished.is_set())
                self.assertEqual(observed, ['database cleanup'])
                self.assertTrue(worker.done())
                self.assertFalse(state.connections.consumers)


if __name__ == '__main__':
    unittest.main()
