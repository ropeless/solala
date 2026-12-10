"""
Exercise lifecycle boundaries shared by the Solala launchers.
"""

import asyncio
import signal
import unittest
from datetime import date, timedelta
from threading import Event, Thread
from unittest.mock import AsyncMock, Mock, create_autospec, patch

from solala.control import control_loop
from solala.control.control_settings import ControlUpdate
from solala.control.power_controller_manager import PowerControllerManager
from solala.control.register_manager import RegisterManager
from solala.database.config import DatabaseConnection
from solala.database.database_service import DatabaseService
from solala.database.solala_database_connections import SolalaDatabaseConnections
from solala.delegates.power_controller.dummy_power_controller.dummy_power_controller import DummyPowerController
from solala.delegates.solar_forecaster.dummy_solar_forecaster.dummy_solar_forecaster import DummySolarForecaster
from solala.policies.persistence import PortfolioSettings
from solala.registers.bank_manager import BankManager
from solala.registers.register_bank import EMPTY_REGISTER_BANK
from solala.runtime.supervisor import RuntimeSupervisor
from solala.runtime.watchdog import ProcessShutdownWatchdog
from solala.runtime.request_deadline import RequestTimeout
from solala.settings import (
    ConsumerConnection, DummyConsumerConnection, DummyControllerConnection, DummySolarForecasterConnection, Settings,
)
from tests.unittest_fixture import temporary_fixture_directory


class RuntimeSupervisorTests(unittest.IsolatedAsyncioTestCase):
    """
    Verify that the supervisor owns the checkpoint and shutdown deadlines.
    """

    def setUp(self) -> None:
        """
        Isolate control state and catalogue operations from other runs.
        """
        self.state = control_loop._ControlState()
        self.enterContext(patch.object(control_loop, '_CONTROL_STATE', self.state))
        self.registers = self.enterContext(patch.object(control_loop, '_REGISTERS'))

    async def test_settings_update_wakes_the_running_control_loop(self) -> None:
        # Wake a sleeping control loop promptly after applying a settings update.
        completed = asyncio.Event()

        async def step(state: control_loop._ControlState) -> None:
            """
            Collect the updated settings and acknowledge the wakeup.

            Args:
                state: Control state for the active run.
            """
            await state.control.take_for_step()
            completed.set()

        with (
            patch.object(control_loop, '_get_sleep_time', return_value=4.0),
            patch.object(control_loop, '_control_step', side_effect=step),
        ):
            for limit in (25, 35):
                with self.subTest(limit=limit):
                    completed.clear()
                    runtime = RuntimeSupervisor()
                    runtime.start()
                    try:
                        await runtime.wait_started()
                        await self.state.control.update(ControlUpdate(fixed_limit_pct=limit))
                        await asyncio.wait_for(completed.wait(), 1)
                        self.assertFalse(self.state.control_changed.is_set())
                    finally:
                        await asyncio.wait_for(runtime.close(), 2)

    async def test_simultaneous_run_claims_on_separate_threads_admit_one_owner(self) -> None:
        # Keep a competing run from entering while the first is claiming control.
        loop = asyncio.get_running_loop()
        self.state.configuration_cutoff = loop.create_future()
        building_registers = asyncio.Event()
        second_attempting = asyncio.Event()
        allow_claim = Event()

        def make_register_manager(_state: control_loop._ControlState) -> RegisterManager:
            """
            Pause the first run while it prepares its register catalogue.
            """
            loop.call_soon_threadsafe(building_registers.set)
            if not allow_claim.wait(3):
                raise TimeoutError('Test did not allow the first run to finish claiming ownership')
            return self.registers

        def claim(*, second: bool) -> bool:
            """
            Try to claim process ownership from an independent event loop.
            """
            async def start() -> bool:
                """
                Report whether this event loop acquired runtime ownership.
                """
                if second:
                    loop.call_soon_threadsafe(second_attempting.set)
                try:
                    control_loop.prepare_run(Mock())
                except RuntimeError as error:
                    self.assertEqual(str(error), 'Solala control already has a runtime supervisor')
                    return False
                return True

            return asyncio.run(start())

        with (
            patch.object(control_loop, '_BANK_MANAGER', new_callable=BankManager),
            patch.object(control_loop, '_make_register_manager', side_effect=make_register_manager),
        ):
            first = asyncio.create_task(asyncio.to_thread(claim, second=False))
            second = None
            try:
                await asyncio.wait_for(building_registers.wait(), 1)
                second = asyncio.create_task(asyncio.to_thread(claim, second=True))
                await asyncio.wait_for(second_attempting.wait(), 1)
                finished, _ = await asyncio.wait((second,), timeout=0.1)
                self.assertFalse(finished)
            finally:
                allow_claim.set()
                try:
                    results = await asyncio.gather(first, *(() if second is None else (second,)))
                finally:
                    control_loop.release_run()
        self.assertEqual(results, [True, False])

    def test_next_run_accepts_contended_settings_reads_on_a_new_event_loop(self) -> None:
        # Finish a run and take a settings snapshot on a different event loop.
        async def run() -> None:
            """
            Make a settings read wait for the connections lock during each run.
            """
            runtime = RuntimeSupervisor()
            runtime.start()
            try:
                await runtime.wait_started()
                async with control_loop._connections_state():
                    reader = asyncio.create_task(control_loop.get_settings())
                    await asyncio.sleep(0)
                self.assertIsInstance(await asyncio.wait_for(reader, 1), Settings)
            finally:
                await runtime.close()

        with patch.object(control_loop, '_BANK_MANAGER', new_callable=BankManager):
            asyncio.run(run())
            asyncio.run(run())

    async def test_next_run_starts_with_idle_policy_after_a_run_without_a_controller(self) -> None:
        # Reset the previous policy even if shutdown had no controller to retire.
        first = RuntimeSupervisor()
        first.start(settings=Settings(inverter_portfolio=PortfolioSettings(selected='MANUAL(ENABLE)')))
        await first.wait_started()
        self.assertEqual((await self.state.control.snapshot()).inverter_policy, 'MANUAL(ENABLE)')
        await first.close()

        second = RuntimeSupervisor()
        second.start()
        try:
            await second.wait_started()
            mode = await self.state.control.snapshot()
            self.assertEqual(mode.inverter_policy, 'IDLE')
            self.assertIsNone(mode.inverter_mode)
        finally:
            await second.close()

    async def test_shutdown_during_startup_skips_database_and_reaches_checkpoint(self) -> None:
        # Finish eligible startup settings and checkpoint without opening the database.
        applying = asyncio.Event()
        finish = asyncio.Event()
        service = create_autospec(DatabaseService, instance=True)
        watchdog = create_autospec(ProcessShutdownWatchdog, instance=True)
        watchdog.signal_started_at = None
        runtime = RuntimeSupervisor(database_service=service, watchdog=watchdog)

        async def apply(_settings: Settings) -> None:
            """
            Pause the startup settings attempt until shutdown begins.

            Args:
                _settings: Startup settings supplied by the test.
            """
            applying.set()
            await finish.wait()

        self.enterContext(patch.object(control_loop, 'configure_from_settings', side_effect=apply))
        async with asyncio.timeout(2):
            runtime.start(settings=Settings(), database=DatabaseConnection(role='test', password='test'))
            await applying.wait()
            runtime.request_shutdown()
            runtime.request_shutdown()
            self.assertTrue(self.state.shutdown_requested)
            self.assertTrue(self.state.startup_pending)
            service.quiesce.assert_called_once_with(configuration_deadline=self.state.configuration_deadline)
            finish.set()
            await runtime.close()
            await runtime.wait_started()

        watchdog.arm.assert_called_once()
        self.assertGreater(watchdog.arm.call_args.args[0], 0.0)
        self.assertLessEqual(watchdog.arm.call_args.args[0], 60.0)
        service.start.assert_not_awaited()
        service.close.assert_awaited_once_with()
        self.assertFalse(self.state.startup_pending)
        self.assertFalse(control_loop._accept_register_writes())
        self.registers.stop_catalogue_rebuilds.assert_called_once_with()

    async def test_startup_failure_runs_shutdown_and_releases_waiters(self) -> None:
        # Propagate unexpected control startup failure and close supplied services.
        service = create_autospec(DatabaseService, instance=True)
        runtime = RuntimeSupervisor(database_service=service)
        self.enterContext(patch.object(
            control_loop, 'configure_from_settings', side_effect=RuntimeError('startup failed'),
        ))
        async with asyncio.timeout(2):
            runtime.start(settings=Settings())
            with self.assertRaisesRegex(RuntimeError, 'startup failed'):
                await runtime.wait_started()
            with self.assertRaisesRegex(RuntimeError, 'startup failed'):
                await runtime.wait()

        service.start.assert_not_awaited()
        service.close.assert_awaited_once_with()
        self.assertTrue(self.state.configuration_closed)
        self.assertTrue(self.state.startup_pending)

    async def test_eager_control_loop_failure_survives_startup(self) -> None:
        # Preserve an immediate control loop failure when the loop starts tasks eagerly.
        loop = asyncio.get_running_loop()
        factory = loop.get_task_factory()
        failure = ValueError('control loop failed immediately')
        runtime = RuntimeSupervisor()
        with patch.object(control_loop, 'run_control_loop', side_effect=failure):
            loop.set_task_factory(asyncio.eager_task_factory)
            try:
                runtime.start()
                with self.assertRaises(ValueError) as raised:
                    await asyncio.wait_for(runtime.wait(), 2)
            finally:
                loop.set_task_factory(factory)
        self.assertIs(raised.exception, failure)

    @staticmethod
    def test_watchdog_keeps_the_deadline_when_its_worker_starts_late() -> None:
        # Keep a watchdog's deadline anchored to arming even when the worker starts late.
        watchdog = ProcessShutdownWatchdog()
        with (
            patch('solala.runtime.watchdog.monotonic', return_value=100.0) as clock,
            patch.object(Thread, 'start', autospec=True) as start,
            patch.object(Event, 'wait', return_value=False) as wait,
            patch('solala.runtime.watchdog.os._exit') as exit_process,
        ):
            watchdog.arm(5.0)
            start.assert_called_once()
            call = start.call_args
            assert call is not None
            worker, = call.args
            clock.return_value = 106.0
            worker.run()

        wait.assert_called_once_with(0.0)
        exit_process.assert_called_once_with(1)

    async def test_watchdog_thread_failure_does_not_prevent_runtime_shutdown(self) -> None:
        # Complete runtime shutdown even if the process watchdog's thread cannot start.
        for signalled in (False, True):
            with self.subTest(signalled=signalled):
                state = control_loop._ControlState()
                service = create_autospec(DatabaseService, instance=True)
                worker = create_autospec(Thread, instance=True)
                worker.start.side_effect = RuntimeError('thread creation failed')
                watchdog = ProcessShutdownWatchdog()
                runtime = RuntimeSupervisor(database_service=service, watchdog=watchdog)
                with (
                    patch.object(control_loop, '_CONTROL_STATE', state),
                    patch('solala.runtime.watchdog.Thread', return_value=worker),
                    self.assertLogs('solala', level='ERROR') as logs,
                ):
                    runtime.start()
                    await runtime.wait_started()
                    try:
                        if signalled:
                            watchdog.attach_signal_handler(lambda _sig, _frame: runtime.request_shutdown())
                            watchdog._receive_signal(signal.SIGTERM, None)
                        else:
                            runtime.request_shutdown()
                        await asyncio.wait_for(runtime.wait(), 2)
                    finally:
                        if not state.configuration_closed:
                            control_loop.reach_configuration_cutoff()
                            await control_loop.close_delegates()

                self.assertTrue(state.configuration_closed)
                service.quiesce.assert_called_once_with(configuration_deadline=state.configuration_deadline)
                service.reach_configuration_cutoff.assert_called_once_with()
                service.close.assert_awaited_once_with()
                worker.start.assert_called_once_with()
                self.assertIn('Could not start the process shutdown watchdog', logs.output[0])

    async def test_shutdown_deadlines_include_time_before_the_event_loop_handles_the_signal(self) -> None:
        # Use the first process stop signal as the start of both runtime deadlines.
        watchdog = create_autospec(ProcessShutdownWatchdog, instance=True)
        watchdog.signal_started_at = 100.0
        runtime = RuntimeSupervisor(watchdog=watchdog)
        with (
            patch.object(runtime, '_clock', return_value=200.0),
            patch('solala.runtime.supervisor.monotonic', return_value=107.0),
        ):
            runtime.start()
            try:
                runtime.request_shutdown()
                runtime.request_shutdown()
                self.assertEqual(self.state.configuration_deadline, 223.0)
                self.assertEqual(runtime.cleanup_time_remaining(), 38.0)
                watchdog.arm.assert_not_called()
            finally:
                await runtime.close()

    async def test_admitted_update_cannot_commit_after_configuration_deadline(self) -> None:
        # Reject an update that gets the settings lock after the deadline expires.
        acquired = asyncio.Event()
        release = asyncio.Event()
        loop = asyncio.get_running_loop()
        monotonic = loop.time
        clock_offset = 0.0

        async def hold_settings_lock() -> None:
            """
            Hold the settings lock while an admitted update waits to commit.
            """
            async with self.state.control.lock:
                acquired.set()
                await release.wait()

        with (
            temporary_fixture_directory() as directory,
            patch.object(loop, 'time', side_effect=lambda: monotonic() + clock_offset),
            patch.object(control_loop.Constants, 'SHUTDOWN_CONFIGURATION_TIMEOUT', timedelta(milliseconds=30)),
        ):
            path = directory / 'settings.json'
            runtime = RuntimeSupervisor()
            runtime.start(path, Settings(fixed_limit_pct=35), force_settings=True)
            await runtime.wait_started()
            writer = self.state.settings_writer
            await writer.drain()
            saved = path.read_bytes()
            revision = self.state.configuration_revision
            holder = asyncio.create_task(hold_settings_lock())
            with patch.object(writer, 'offer', wraps=writer.offer) as offer:
                try:
                    async with asyncio.timeout(2):
                        await acquired.wait()
                        update = asyncio.create_task(self.state.control.update(ControlUpdate(fixed_limit_pct=25)))
                        while not self.state.configuration_changes:
                            await asyncio.sleep(0)
                        runtime.request_shutdown()
                        await asyncio.sleep(0)
                        release.set()
                        clock_offset = 0.06
                        with self.assertRaises(asyncio.CancelledError):
                            await update
                finally:
                    release.set()
                    await holder
                    await asyncio.wait_for(runtime.close(), 2)
            offer.assert_not_called()
            self.assertEqual(self.state.configuration_revision, revision)
            self.assertEqual((await self.state.control.snapshot()).fixed_limit_pct, 35)
            self.assertEqual(path.read_bytes(), saved)

    async def test_startup_cannot_enable_persistence_after_configuration_deadline(self) -> None:
        # Discard a startup snapshot when the checkpoint resumes after the deadline.
        opening = asyncio.Event()
        release = asyncio.Event()
        loop = asyncio.get_running_loop()
        monotonic = loop.time
        clock_offset = 0.0

        async def start_database(_settings: DatabaseConnection, *, recording: bool) -> None:
            """
            Hold the database startup attempt before the startup checkpoint.
            """
            self.assertFalse(recording)
            opening.set()
            await release.wait()

        service = create_autospec(DatabaseService, instance=True)
        service.start.side_effect = start_database
        with (
            temporary_fixture_directory() as directory,
            patch.object(loop, 'time', side_effect=lambda: monotonic() + clock_offset),
            patch.object(control_loop.Constants, 'SHUTDOWN_CONFIGURATION_TIMEOUT', timedelta(milliseconds=30)),
        ):
            path = directory / 'settings.json'
            runtime = RuntimeSupervisor(database_service=service)
            runtime.start(
                path, Settings(fixed_limit_pct=35), force_settings=True,
                database=DatabaseConnection(role='test', password='test'), recording=False,
            )
            try:
                async with asyncio.timeout(2):
                    await opening.wait()
                    runtime.request_shutdown()
                    await asyncio.sleep(0)
                    release.set()
                    clock_offset = 0.06
                    with self.assertRaises(asyncio.CancelledError):
                        await runtime.wait_started()
            finally:
                release.set()
                await asyncio.wait_for(runtime.close(), 2)
            runtime.check_result()
            self.assertTrue(self.state.startup_pending)
            self.assertFalse(path.exists())

    async def test_catalogue_does_not_publish_after_configuration_deadline(self) -> None:
        # Keep existing managed entries readable until retirement withdraws them.
        opening = asyncio.Event()
        loop = asyncio.get_running_loop()
        monotonic = loop.time
        clock_offset = 0.0
        bank = BankManager()
        publish = Mock(wraps=control_loop._publish_register_bank)
        registers = RegisterManager(
            control_registers=EMPTY_REGISTER_BANK,
            get_power_status=control_loop.get_power_status,
            get_price_now=control_loop.get_price_now,
            publish=publish,
        )
        consumer_entry = 'status/power/consumer/meter/on'

        async def start_database(_settings: DatabaseConnection, *, recording: bool) -> None:
            """
            Keep the startup checkpoint pending until the configuration deadline.
            """
            self.assertFalse(recording)
            opening.set()
            await asyncio.Future()

        def lookup_after_expiry() -> None:
            """
            Read the managed catalogue before the supervisor can seal it.
            """
            self.assertFalse(self.state.configuration_closed)
            access = control_loop.get_register_bank_access()
            self.assertIn(consumer_entry, {entry.reference.name for entry in access.catalog()})
            publish.assert_not_called()
            with self.assertRaisesRegex(RuntimeError, 'Register catalogue rebuilds are closed'):
                control_loop.get_register_bank()
            with self.assertRaisesRegex(RuntimeError, 'Register catalogue rebuilds are closed'):
                registers.invalidate_price_status()

        service = create_autospec(DatabaseService, instance=True)
        service.start.side_effect = start_database
        consumers: dict[str, ConsumerConnection] = {'meter': DummyConsumerConnection()}
        with (
            patch.object(control_loop, '_BANK_MANAGER', bank),
            patch.object(control_loop, '_REGISTERS', registers),
            patch.object(loop, 'time', side_effect=lambda: monotonic() + clock_offset),
            patch.object(control_loop.Constants, 'SHUTDOWN_CONFIGURATION_TIMEOUT', timedelta(milliseconds=30)),
        ):
            runtime = RuntimeSupervisor(database_service=service)
            runtime.start(
                settings=Settings(consumers=consumers),
                database=DatabaseConnection(role='test', password='test'), recording=False,
            )
            try:
                async with asyncio.timeout(2):
                    await opening.wait()
                    self.assertIn(consumer_entry, {entry.reference.name for entry in bank.catalog()})
                    registers.discard_price_status()
                    publish.reset_mock()
                    runtime.request_shutdown()
                    deadline = self.state.configuration_deadline
                    assert deadline is not None
                    clock_offset = max(0.0, deadline - monotonic() + 0.001)
                    lookup_after_expiry()
            finally:
                await asyncio.wait_for(runtime.close(), 2)
        publish.assert_not_called()
        self.assertNotIn(consumer_entry, {entry.reference.name for entry in bank.catalog()})

    async def test_configuration_cutoff_cancels_accepted_database_read(self) -> None:
        # Cancel an external history request at the cut-off and close after its release.
        reading = asyncio.Event()
        cancelled = asyncio.Event()
        release = asyncio.Event()
        pool = create_autospec(SolalaDatabaseConnections, instance=True)

        async def read(_day: date) -> tuple[object, ...]:
            """
            Hold a borrowed connection until the test lets cancellation unwind.
            """
            reading.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled.set()
                await release.wait()
            return (object(),)

        pool.reserve_database.return_value.__aenter__.return_value.get_measurements.side_effect = read
        service = DatabaseService(AsyncMock(), report_failure=Mock())
        runtime = RuntimeSupervisor(database_service=service)
        with patch('solala.database.database_service.SolalaDatabaseConnections', return_value=pool):
            runtime.start(database=DatabaseConnection(role='test', password='test'), recording=False)
            try:
                async with asyncio.timeout(2):
                    await runtime.wait_started()
                    caller = asyncio.create_task(service.measurements(date.today()))
                    await reading.wait()
                    runtime.request_shutdown()
                    with self.assertRaises(asyncio.CancelledError):
                        await caller
                    await cancelled.wait()
                    self.assertTrue(self.state.configuration_closed)
                    pool.close.assert_not_awaited()
            finally:
                release.set()
                await asyncio.wait_for(runtime.close(), 2)
        pool.close.assert_awaited_once_with()

    async def test_partial_pool_close_survives_configuration_cutoff(self) -> None:
        # Keep partial-pool closure alive after cancellation of database startup.
        await self._check_partial_pool_close(at_deadline=False)

    async def test_shared_deadline_cancels_partial_pool_close(self) -> None:
        # Request cancellation of partial-pool closure at the shared clean-up deadline.
        await self._check_partial_pool_close(at_deadline=True)

    async def _check_partial_pool_close(self, *, at_deadline: bool) -> None:
        """
        Hold a partial pool close until after the configuration cut-off or the clean-up deadline.
        """
        closing = asyncio.Event()
        release = asyncio.Event()
        finished = asyncio.Event()
        cancelled = asyncio.Event()

        async def close_pool() -> None:
            """
            Hold the partial pool close across the configuration cut-off.
            """
            closing.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise
            finished.set()

        pool = create_autospec(SolalaDatabaseConnections, instance=True)
        pool.open.side_effect = OSError('startup failed')
        pool.close.side_effect = close_pool
        service = DatabaseService(AsyncMock(), report_failure=Mock())
        with (
            patch('solala.database.database_service.SolalaDatabaseConnections', return_value=pool),
            patch('solala.database.database_service.LOGGER'),
            patch.object(control_loop.Constants, 'SHUTDOWN_CONFIGURATION_TIMEOUT', timedelta(milliseconds=10)),
            patch.object(control_loop.Constants, 'MAX_SHUTDOWN_TIMEOUT', timedelta(milliseconds=250)),
        ):
            runtime = RuntimeSupervisor(database_service=service)
            runtime.start(database=DatabaseConnection(role='test', password='test'))
            await asyncio.wait_for(closing.wait(), 2)
            shutdown = asyncio.create_task(runtime.close())
            try:
                async with asyncio.timeout(2):
                    with self.assertRaises(asyncio.CancelledError):
                        await runtime.wait_started()
                self.assertTrue(self.state.configuration_closed)
                self.assertFalse(cancelled.is_set())
                self.assertFalse(shutdown.done())
                if at_deadline:
                    await asyncio.wait_for(cancelled.wait(), 2)
            finally:
                release.set()
                await asyncio.wait_for(shutdown, 2)
        self.assertEqual(cancelled.is_set(), at_deadline)
        self.assertEqual(finished.is_set(), not at_deadline)
        pool.close.assert_awaited_once()

    async def test_cutoff_seals_configuration_while_control_delays_cancellation(self) -> None:
        # Apply the cut-off and shared clean-up deadline while a control step still owns its lock.
        started = asyncio.Event()
        cancelling = asyncio.Event()
        release = asyncio.Event()
        finished = asyncio.Event()
        closed = asyncio.Event()
        self.enterContext(patch.object(control_loop.Constants, 'SHUTDOWN_CONFIGURATION_TIMEOUT', timedelta(seconds=0.01)))
        self.enterContext(patch.object(control_loop.Constants, 'MAX_SHUTDOWN_TIMEOUT', timedelta(seconds=0.05)))
        runtime = RuntimeSupervisor()

        async def step(state: control_loop._ControlState) -> None:
            """
            Keep a control step open after cancellation is requested.

            Args:
                state: Control state for this step.
            """
            if state.startup_pending:
                return

            async def active_command() -> None:
                """
                Keep a controller transaction open until the test releases it.
                """
                started.set()
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    cancelling.set()
                    await release.wait()
                finally:
                    finished.set()

            controller = state.connections.controller_slot.available_manager
            assert controller is not None
            await controller.run_command(active_command)

        async def close_forecaster(_forecaster: DummySolarForecaster) -> None:
            """
            Signal that clean-up has reached the forecaster.

            Args:
                _forecaster: Delegate being closed.
            """
            closed.set()

        self.enterContext(patch.object(DummySolarForecaster, 'close', autospec=True, side_effect=close_forecaster))
        close_controller = self.enterContext(patch.object(DummyPowerController, 'close', autospec=True))
        self.enterContext(patch.object(control_loop, '_get_sleep_time', return_value=0))
        self.enterContext(patch.object(control_loop, '_control_step', side_effect=step))
        logs = self.enterContext(self.assertLogs('solala', level='ERROR'))
        async with asyncio.timeout(2):
            runtime.start(settings=Settings(
                controller=DummyControllerConnection(), forecaster=DummySolarForecasterConnection(),
            ))
            try:
                await started.wait()
                heartbeat = self.state.last_control_step
                runtime.request_shutdown()
                await cancelling.wait()
                self.assertTrue(self.state.configuration_closed)
                self.assertIsNone(self.state.connections.forecaster_slot.available_manager)
                self.registers.stop_catalogue_rebuilds.assert_called_once_with()
                await runtime.close()
                self.assertFalse(finished.is_set())
                self.assertTrue(closed.is_set())
                close_controller.assert_not_awaited()
            finally:
                release.set()
                await finished.wait()
            await closed.wait()
            await control_loop.close_delegates()
            close_controller.assert_awaited_once()
            self.assertIsNone(self.state.connections.forecaster_slot.occupant)

        self.assertEqual(self.state.last_control_step, heartbeat)
        self.assertTrue(any('Control step exceeded the configuration cut-off' in message for message in logs.output))
        self.assertTrue(any('Delegate clean-up exceeded the shared clean-up deadline' in message for message in logs.output))

    async def test_shutdown_reports_both_cleanup_failures(self) -> None:
        # Preserve both failures when database and delegate clean-up fail.
        service = create_autospec(DatabaseService, instance=True)
        service.close.side_effect = OSError('database close failed')
        self.enterContext(patch.object(control_loop, 'close_delegates', side_effect=RuntimeError('delegate close failed')))
        runtime = RuntimeSupervisor(database_service=service)
        runtime.start()
        with self.assertRaises(ExceptionGroup) as raised:
            await asyncio.wait_for(runtime.close(), 2)
        self.assertEqual(
            [str(error) for error in raised.exception.exceptions],
            ['database close failed', 'delegate close failed'],
        )

    async def test_wait_preserves_runtime_failure_when_cleanup_also_fails(self) -> None:
        # Preserve a startup or control loop failure and report the secondary failure.
        for operation in ('configure_from_settings', 'run_control_loop'):
            with self.subTest(operation=operation):
                primary_error = RuntimeError(f'{operation} failed')
                cleanup_error = OSError('database close failed')
                service = create_autospec(DatabaseService, instance=True)
                service.close.side_effect = cleanup_error
                runtime = RuntimeSupervisor(database_service=service)
                with (
                    patch.object(control_loop, operation, side_effect=primary_error),
                    patch('solala.runtime.supervisor.LOGGER') as log,
                ):
                    runtime.start(settings=Settings())
                    with self.assertRaises(RuntimeError) as raised:
                        await asyncio.wait_for(runtime.wait(), 2)
                self.assertIs(raised.exception, primary_error)
                log.error.assert_called_once_with(
                    'Runtime clean-up failed while handling an earlier failure', exc_info=cleanup_error,
                )

    async def test_wait_propagates_a_cleanup_failure_on_its_own(self) -> None:
        # Propagate the clean-up failure when startup and control did not fail.
        service = create_autospec(DatabaseService, instance=True)
        cleanup_error = OSError('database close failed')
        service.close.side_effect = cleanup_error
        runtime = RuntimeSupervisor(database_service=service)
        runtime.start()
        runtime.request_shutdown()
        with self.assertRaises(OSError) as raised:
            await asyncio.wait_for(runtime.wait(), 2)
        self.assertIs(raised.exception, cleanup_error)

    async def test_abandoned_step_does_not_report_late_policy_failure(self) -> None:
        # Discard late battery and inverter policy failures after the configuration cut-off.
        for device in ('battery', 'inverter'):
            with self.subTest(device=device):
                await self._check_late_policy_failure(device)

    async def test_step_resuming_after_configuration_deadline_does_not_report_completion(self) -> None:
        # Discard policy failures and the heartbeat of a step that resumes after expiry.
        evaluating = asyncio.Event()
        release = asyncio.Event()
        loop = asyncio.get_running_loop()
        monotonic = loop.time
        clock_offset = 0.0

        async def read_inputs(*_args: object) -> None:
            """
            Fail a policy evaluation after the deadline and before the supervisor seals configuration.

            Args:
                *_args: Policy evaluation arguments supplied by the control step.
            """
            evaluating.set()
            await release.wait()
            self.assertFalse(self.state.configuration_closed)
            raise OSError('late policy input failure')

        with (
            patch.object(loop, 'time', side_effect=lambda: monotonic() + clock_offset),
            patch.object(control_loop, '_get_sleep_time', return_value=0),
            patch.object(control_loop, '_get_register_values', side_effect=read_inputs),
            patch.object(control_loop.Constants, 'SHUTDOWN_CONFIGURATION_TIMEOUT', timedelta(milliseconds=30)),
            self.assertLogs('solala', level='WARNING') as logs,
        ):
            runtime = RuntimeSupervisor()
            runtime.start(settings=Settings(
                controller=DummyControllerConnection(), battery_portfolio=PortfolioSettings(selected='CHEAP_CHARGE'),
            ))
            try:
                await asyncio.wait_for(evaluating.wait(), 2)
                heartbeat = self.state.last_control_step
                runtime.request_shutdown()
                await asyncio.sleep(0)
                release.set()
                clock_offset = 0.06
            finally:
                release.set()
                await asyncio.wait_for(runtime.close(), 2)
            runtime.check_result()

        self.assertEqual(self.state.last_control_step, heartbeat)
        self.assertFalse(self.state.health.get_issues())
        self.assertTrue(any('Control step exceeded the configuration cut-off' in message for message in logs.output))

    async def test_late_command_failure_is_reported_as_interruption(self) -> None:
        # Preserve command uncertainty when a delegate raises after cut-off cancellation.
        dispatched = asyncio.Event()
        cancelled = asyncio.Event()
        finish = asyncio.Event()

        async def command(_controller: DummyPowerController) -> None:
            """
            Delay cancellation and raise a device error after the cut-off.
            """
            dispatched.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancelled.set()
                await finish.wait()
                raise OSError('late command failure') from None

        with (
            patch.object(DummyPowerController, 'enable_battery', autospec=True, side_effect=command),
            patch.object(control_loop, '_get_sleep_time', return_value=0),
            patch.object(control_loop.Constants, 'SHUTDOWN_CONFIGURATION_TIMEOUT', timedelta(milliseconds=20)),
            self.assertLogs('solala', level='WARNING') as logs,
        ):
            runtime = RuntimeSupervisor()
            runtime.start(settings=Settings(
                controller=DummyControllerConnection(), battery_portfolio=PortfolioSettings(selected='MANUAL(ENABLE)'),
            ))
            try:
                await asyncio.wait_for(dispatched.wait(), 2)
                heartbeat = self.state.last_control_step
                runtime.request_shutdown()
                await asyncio.wait_for(cancelled.wait(), 2)
                self.assertTrue(self.state.configuration_closed)
            finally:
                finish.set()
                await asyncio.wait_for(runtime.close(), 2)
            runtime.check_result()

        self.assertEqual(self.state.last_control_step, heartbeat)
        self.assertTrue(any('Battery command interrupted: ENABLE' in message for message in logs.output))
        self.assertFalse(any('Battery command failed' in message for message in logs.output))

    async def test_request_timeout_reports_uncertainty_only_for_dispatched_commands(self) -> None:
        # Keep the prior command belief on queue expiry and retain execution on active expiry.
        for queued in (True, False):
            for in_step in (False, True):
                with self.subTest(queued=queued, in_step=in_step):
                    await self._check_timed_out_command(queued=queued, in_step=in_step)

    async def _check_timed_out_command(self, *, queued: bool, in_step: bool) -> None:
        """
        Check that only a dispatched command timeout makes its outcome uncertain.
        """
        state = control_loop._ControlState()
        controller = AsyncMock(spec=DummyPowerController)
        connection = BankManager().open_connection('power controller', health=state.health)
        manager = PowerControllerManager(controller, connection, controller.close, health=state.health)
        state.connections.controller_slot.set_occupant(manager)
        prior = control_loop.BatteryMode(command=control_loop.BatteryCommand.DISABLE)
        mode = control_loop.BatteryMode(command=control_loop.BatteryCommand.ENABLE)
        state.prev_control.battery_commanded_mode = prior
        pending = control_loop._PrevControl(battery_commanded_mode=prior) if in_step else None
        outcome = state.prev_control if pending is None else pending
        started = asyncio.Event()
        release = asyncio.Event()
        loop = asyncio.get_running_loop()
        real_time = loop.time
        offset = 0.0

        async def hold_transaction() -> None:
            """
            Hold a transaction until the test advances the clock and releases it.
            """
            started.set()
            await release.wait()

        controller.enable_battery.side_effect = hold_transaction
        holder = None
        try:
            # The simulated clock advance also affects asyncio's callback timing.
            with (
                patch.object(loop, 'time', lambda: real_time() + offset),
                patch.object(loop, 'slow_callback_duration', float('inf')),
            ):
                if queued:
                    holder = asyncio.create_task(manager.run_command(hold_transaction))
                    await asyncio.wait_for(started.wait(), 1)
                command = asyncio.create_task(control_loop._run_controller_command(
                    state, controller, mode, pending=pending,
                ))
                if queued:
                    await asyncio.sleep(0)
                else:
                    await asyncio.wait_for(started.wait(), 1)
                offset = 6.0

                with self.assertRaises(RequestTimeout) as failure:
                    await asyncio.wait_for(command, 1)
                self.assertIs(failure.exception.queued, queued)
                if queued:
                    controller.enable_battery.assert_not_awaited()
                    self.assertIs(outcome.battery_commanded_mode, prior)
                else:
                    controller.enable_battery.assert_awaited_once()
                    self.assertIsNone(outcome.battery_commanded_mode)
                    self.assertIs(outcome.failed_battery_mode, mode)
                if in_step:
                    self.assertIs(state.prev_control.battery_commanded_mode, prior)
                    self.assertIsNone(state.prev_control.failed_battery_mode)
                issues = state.health.get_issues()
                self.assertTrue(any('battery command: Request timed out' in issue.message for issue in issues))
                controller.close.assert_not_awaited()
                release.set()
                if holder is not None:
                    await holder
                await asyncio.wait_for(connection.wait_drained(), 1)
        finally:
            release.set()
            await manager.close()

    async def test_shutdown_reports_uncertainty_only_for_dispatched_commands(self) -> None:
        # Distinguish interrupted commands from commands waiting for a transaction turn.
        for device, queued in (('battery', True), ('battery', False), ('inverter', False)):
            with self.subTest(device=device, queued=queued):
                await self._check_cancelled_command(device, queued=queued, release_after_deadline=False)

    async def test_command_returning_after_configuration_deadline_is_reported_as_interrupted(self) -> None:
        # Classify a dispatched command still returning at the deadline as uncertain.
        dispatched = asyncio.Event()
        finish = asyncio.Event()
        loop = asyncio.get_running_loop()
        monotonic = loop.time
        clock_offset = 0.0

        async def command(_controller: DummyPowerController) -> None:
            """
            Return after the absolute deadline and before the supervisor seals configuration.
            """
            dispatched.set()
            await finish.wait()
            self.assertFalse(self.state.configuration_closed)

        with (
            patch.object(loop, 'time', side_effect=lambda: monotonic() + clock_offset),
            patch.object(DummyPowerController, 'enable_battery', autospec=True, side_effect=command),
            patch.object(control_loop, '_get_sleep_time', return_value=0),
            patch.object(control_loop.Constants, 'SHUTDOWN_CONFIGURATION_TIMEOUT', timedelta(milliseconds=30)),
            self.assertLogs('solala', level='WARNING') as logs,
        ):
            runtime = RuntimeSupervisor()
            runtime.start(settings=Settings(
                controller=DummyControllerConnection(), battery_portfolio=PortfolioSettings(selected='MANUAL(ENABLE)'),
            ))
            try:
                await asyncio.wait_for(dispatched.wait(), 2)
                heartbeat = self.state.last_control_step
                runtime.request_shutdown()
                await asyncio.sleep(0)
                finish.set()
                clock_offset = 0.06
            finally:
                finish.set()
                await asyncio.wait_for(runtime.close(), 2)
            runtime.check_result()

        self.assertEqual(self.state.last_control_step, heartbeat)
        self.assertTrue(any('Battery command interrupted: ENABLE' in message for message in logs.output))

    async def test_queued_command_cannot_dispatch_after_configuration_deadline(self) -> None:
        # Prevent dispatch when a queued command gets its transaction turn after expiry.
        await self._check_cancelled_command('battery', queued=True, release_after_deadline=True)

    async def _check_cancelled_command(self, device: str, *, queued: bool, release_after_deadline: bool) -> None:
        """
        Cancel a step with a queued or dispatched command at the configuration cut-off.
        """
        state = control_loop._ControlState()
        preparing_step = asyncio.Event()
        run_step = asyncio.Event()
        transaction_started = asyncio.Event()
        release_transaction = asyncio.Event()
        dispatched = asyncio.Event()
        control_step = control_loop._control_step
        loop = asyncio.get_running_loop()
        monotonic = loop.time
        clock_offset = 0.0

        async def step(control_state: control_loop._ControlState) -> None:
            """
            Allow the test to occupy the controller transaction before dispatch begins.
            """
            if control_state.startup_pending:
                return
            preparing_step.set()
            await run_step.wait()
            await control_step(control_state)

        async def command(_controller: DummyPowerController) -> None:
            """
            Simulate a dispatched command whose outcome is still pending.
            """
            dispatched.set()
            await asyncio.Future()

        async def hold_transaction() -> None:
            """
            Keep a separate transaction active until the configuration cut-off.
            """
            transaction_started.set()
            try:
                await release_transaction.wait()
            except asyncio.CancelledError:
                await release_transaction.wait()

        command_patch = (
            patch.object(DummyPowerController, 'enable_battery', autospec=True, side_effect=command)
            if device == 'battery'
            else patch.object(DummyPowerController, 'enable_inverter', autospec=True, side_effect=command)
        )
        portfolio = PortfolioSettings(selected='MANUAL(ENABLE)')
        settings = Settings(
            controller=DummyControllerConnection(),
            battery_portfolio=portfolio if device == 'battery' else None,
            inverter_portfolio=portfolio if device == 'inverter' else None,
        )
        with (
            patch.object(control_loop, '_CONTROL_STATE', state),
            patch.object(loop, 'time', side_effect=lambda: monotonic() + clock_offset),
            patch.object(control_loop, '_control_step', side_effect=step),
            patch.object(
                control_loop, '_run_controller_command', wraps=control_loop._run_controller_command,
            ) as dispatch,
            patch.object(control_loop, '_get_sleep_time', return_value=0),
            patch.object(control_loop.Constants, 'SHUTDOWN_CONFIGURATION_TIMEOUT', timedelta(milliseconds=10)),
            command_patch,
            self.assertLogs('solala', level='WARNING') as logs,
        ):
            runtime = RuntimeSupervisor()
            runtime.start(settings=settings)
            holder = None
            try:
                async with asyncio.timeout(2):
                    await preparing_step.wait()
                    if queued:
                        manager = state.connections.controller_slot.available_manager
                        assert manager is not None
                        holder = asyncio.create_task(manager.run_command(hold_transaction))
                        await transaction_started.wait()
                    run_step.set()
                    if queued:
                        await asyncio.sleep(0)
                        dispatch.assert_awaited_once()
                        self.assertFalse(dispatched.is_set())
                    else:
                        await dispatched.wait()
                    runtime.request_shutdown()
                    if release_after_deadline:
                        await asyncio.sleep(0)
                        release_transaction.set()
                        clock_offset = 0.06
                    cutoff = state.configuration_cutoff
                    assert cutoff is not None
                    await asyncio.shield(cutoff)
            finally:
                release_transaction.set()
                await asyncio.wait_for(runtime.close(), 2)
                if holder is not None:
                    with self.assertRaises(asyncio.CancelledError):
                        await holder
            runtime.check_result()

        self.assertEqual(dispatched.is_set(), not queued)
        self.assertEqual(
            [issue.key for issue in state.health.get_issues()],
            [] if queued else [f'{device}_command'],
        )
        if release_after_deadline:
            self.assertTrue(any('Control step exceeded the configuration cut-off' in message for message in logs.output))

    async def _check_late_policy_failure(self, device: str) -> None:
        """
        Make a policy evaluation raise after cancellation and inspect its diagnostics.
        """
        started = asyncio.Event()

        async def read_inputs(*_args: object) -> None:
            """
            Raise a policy failure after the configuration cut-off cancels the step.
            """
            started.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                raise RuntimeError('late policy failure') from None

        settings = Settings(
            controller=DummyControllerConnection(),
            battery_portfolio=PortfolioSettings(selected='CHEAP_CHARGE') if device == 'battery' else None,
            inverter_portfolio=PortfolioSettings(selected='NEG_FEED_IN_ZERO_EXPORT') if device == 'inverter' else None,
        )
        with (
            patch.object(control_loop, '_get_register_values', side_effect=read_inputs),
            patch.object(control_loop, '_get_sleep_time', return_value=0),
            patch.object(control_loop.Constants, 'SHUTDOWN_CONFIGURATION_TIMEOUT', timedelta(milliseconds=10)),
            self.assertLogs('solala', level='WARNING') as logs,
        ):
            runtime = RuntimeSupervisor()
            runtime.start(settings=settings)
            try:
                await asyncio.wait_for(started.wait(), 2)
            finally:
                await asyncio.wait_for(runtime.close(), 2)
        self.assertTrue(any('Control step exceeded the configuration cut-off' in message for message in logs.output))
        self.assertFalse(any('price policy failed' in message for message in logs.output))
