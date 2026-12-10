"""
Test server startup and shutdown coordination across the runtime deadlines.
"""

import asyncio
import signal
import subprocess
import sys
import unittest
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, create_autospec, patch

from fastapi import FastAPI
from nicegui import app as nicegui_app
from uvicorn import Config, Server

from solala.control import control_loop
from solala.database.config import DatabaseConnection
from solala.database.database_service import DatabaseService
from solala.database.solala_database_connections import SolalaDatabaseConnections
from solala.delegates.power_consumer.consumer_status import ConsumerStatus
from solala.delegates.power_consumer.dummy_power_consumer.dummy_power_consumer import DummyPowerConsumer
from solala.delegates.solar_forecaster.dummy_solar_forecaster.dummy_solar_forecaster import DummySolarForecaster
from solala.runtime.supervisor import RuntimeSupervisor
from solala.runtime.watchdog import ProcessShutdownWatchdog
from solala.server import server
from solala.settings import ConsumerConnection, DummyConsumerConnection, DummySolarForecasterConnection, Settings
from solala_demo import demo_database_control_loop


class ServerShutdownTestCase(unittest.IsolatedAsyncioTestCase):
    """
    Verify server shutdown joins control-loop resources before leaving the event loop.
    """

    def setUp(self) -> None:
        """
        Simulate a successful HTTP bind without opening a socket.
        """
        async def bind(instance: Server, _sockets: object) -> None:
            instance.started = True

        self.enterContext(patch.object(Server, 'startup', autospec=True, side_effect=bind))

    async def test_server_and_demo_share_startup_and_shutdown_order(self) -> None:
        # Measure the lifecycle on both launchers with the real runtime supervisor.
        for launch in (self._launch_server, demo_database_control_loop.main):
            with self.subTest(launcher=launch.__name__):
                await self._check_launcher_sequence(launch)

    async def test_demo_preserves_primary_failure_when_cleanup_also_fails(self) -> None:
        # Propagate the original failure and log any secondary clean-up failure.
        config = SimpleNamespace(
            DATABASE_APP_ROLE='test', DATABASE_APP_PASSWORD='test', DATABASE_HOST='localhost',
            DATABASE_PORT=5432, DATABASE_NAME='test', DATABASE_WRITE=True,
        )
        service = Mock(spec_set=DatabaseService)
        service.measurements.return_value = ()
        for primary_error in (None, RuntimeError('startup failed')):
            runtime = Mock(spec_set=RuntimeSupervisor)
            with (
                self.subTest(primary_error=primary_error),
                patch('solala_demo.demo_database_control_loop.config', config),
                patch('solala_demo.demo_database_control_loop.build_database_service', return_value=service),
                patch('solala_demo.demo_database_control_loop.RuntimeSupervisor', return_value=runtime),
                patch('solala_demo.demo_database_control_loop.LOGGER') as log,
                patch('builtins.print'),
            ):
                runtime.wait_started.side_effect = primary_error
                close_error = OSError('database close failed')
                runtime.close.side_effect = close_error
                runtime.wait.side_effect = close_error
                expected = close_error if primary_error is None else primary_error
                with self.assertRaises(type(expected)) as raised:
                    await demo_database_control_loop.main()
                self.assertIs(raised.exception, expected)
                if primary_error is None:
                    log.error.assert_not_called()
                else:
                    log.error.assert_called_once_with(
                        'Database demo clean-up failed while handling an earlier failure', exc_info=close_error,
                    )

    async def test_demo_propagates_caller_cancellation_during_startup(self) -> None:
        # Join clean-up and propagate cancellation of the caller waiting for startup.
        waiting = asyncio.Event()
        runtime = create_autospec(RuntimeSupervisor, instance=True)
        service = create_autospec(DatabaseService, instance=True)
        config = SimpleNamespace(
            DATABASE_APP_ROLE='test', DATABASE_APP_PASSWORD='test', DATABASE_HOST='localhost',
            DATABASE_PORT=5432, DATABASE_NAME='test', DATABASE_WRITE=True,
        )

        async def wait_started() -> None:
            """
            Keep the caller waiting for the startup checkpoint until it is cancelled.
            """
            waiting.set()
            await asyncio.Future()

        runtime.wait_started.side_effect = wait_started
        with (
            patch.multiple(demo_database_control_loop, config=config, build_database_service=lambda: service),
            patch('solala_demo.demo_database_control_loop.RuntimeSupervisor', return_value=runtime),
        ):
            demo = asyncio.create_task(demo_database_control_loop.main())
            try:
                await asyncio.wait_for(waiting.wait(), 2)
            finally:
                demo.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(demo, 2)

        runtime.close.assert_awaited_once_with()
        runtime.wait.assert_not_awaited()
        service.measurements.assert_not_awaited()

    async def test_demo_preserves_control_loop_failure_when_cleanup_also_fails(self) -> None:
        # Report a control loop failure when shutdown cancels the read and clean-up fails.
        reading = asyncio.Event()
        stopping = asyncio.Event()
        primary_error = RuntimeError('control loop failed during measurement read')
        cleanup_error = OSError('database close failed')
        service = create_autospec(DatabaseService, instance=True)
        service.close.side_effect = cleanup_error
        service.reach_configuration_cutoff.side_effect = stopping.set
        config = SimpleNamespace(
            DATABASE_APP_ROLE='test', DATABASE_APP_PASSWORD='test', DATABASE_HOST='localhost',
            DATABASE_PORT=5432, DATABASE_NAME='test', DATABASE_WRITE=True,
        )

        async def control() -> None:
            """
            Fail the control loop after the demo begins reading measurements.
            """
            await reading.wait()
            raise primary_error

        async def read(_day: date) -> tuple[()]:
            """
            Observe database request cancellation at the configuration cut-off.
            """
            reading.set()
            await stopping.wait()
            raise asyncio.CancelledError

        service.measurements.side_effect = read
        with (
            patch.multiple(demo_database_control_loop, config=config, build_database_service=lambda: service),
            patch.object(control_loop, '_CONTROL_STATE', control_loop._ControlState()),
            patch.object(control_loop, '_REGISTERS'),
            patch.object(control_loop, 'run_control_loop', side_effect=control),
            patch('builtins.print'),
            patch('solala.runtime.supervisor.LOGGER') as log,
            self.assertRaises(RuntimeError) as raised,
        ):
            await asyncio.wait_for(demo_database_control_loop.main(), 2)

        self.assertIs(raised.exception, primary_error)
        log.error.assert_called_once_with(
            'Runtime clean-up failed while handling an earlier failure', exc_info=cleanup_error,
        )

    async def _check_launcher_sequence(self, launch: Callable[[], Awaitable[None]]) -> None:
        """
        Verify database opening follows settings and the checkpoint follows database opening.
        """
        state = control_loop._ControlState()
        service = create_autospec(DatabaseService, instance=True)
        sequence: list[str] = []
        ready = asyncio.Event()
        checkpoint = control_loop.complete_startup_checkpoint

        async def run_control() -> None:
            sequence.append('control loop')
            await asyncio.Event().wait()

        async def apply(_: Settings) -> None:
            self.assertFalse(control_loop._accept_register_writes())
            sequence.append('settings')

        async def open_database(_: DatabaseConnection, *, recording: bool) -> None:
            """
            Record database startup after confirming that operator writes are still blocked.
            """
            self.assertTrue(recording)
            self.assertFalse(control_loop._accept_register_writes())
            sequence.append('database startup')

        async def complete_checkpoint() -> None:
            """
            Verify that the checkpoint opens operator write admission.
            """
            await checkpoint()
            self.assertTrue(control_loop._accept_register_writes())
            sequence.append('checkpoint')
            ready.set()

        def quiesce(*, configuration_deadline: float) -> None:
            """
            Check that server stop closes configuration admission before quiescing the database.
            """
            self.assertEqual(configuration_deadline, state.configuration_deadline)
            self.assertFalse(control_loop._accept_register_writes())
            sequence.append('shutdown admission')

        async def bind(bound: Server, _sockets: object) -> None:
            self.assertEqual(sequence, ['control loop'])
            bound.started = True

        async def serve(instance: Server) -> None:
            """
            Bind HTTP before applying settings and wait for the startup checkpoint.
            """
            self.assertNotIn('settings', sequence)
            with patch.object(Server, 'startup', new=bind):
                await instance.startup()
            await ready.wait()

        service.start.side_effect = open_database
        service.quiesce.side_effect = quiesce
        service.measurements.return_value = ()
        config = SimpleNamespace(
            DATABASE_APP_ROLE='test', DATABASE_APP_PASSWORD='test', DATABASE_HOST='localhost',
            DATABASE_PORT=5432, DATABASE_NAME='test', DATABASE_WRITE=True,
        )
        with (
            patch('nicegui.ui.run_with'),
            patch.object(Server, 'serve', autospec=True, side_effect=serve),
            patch('solala.server.server.build_database_service', return_value=service),
            patch('solala_demo.demo_database_control_loop.build_database_service', return_value=service),
            patch('solala_demo.demo_database_control_loop.config', config),
            patch('builtins.print'),
            patch.object(control_loop, '_REGISTERS'),
            patch.object(control_loop, '_CONTROL_STATE', state),
            patch.object(control_loop, 'run_control_loop', side_effect=run_control),
            patch.object(control_loop, 'configure_from_settings', side_effect=apply),
            patch.object(control_loop, 'complete_startup_checkpoint', side_effect=complete_checkpoint),
        ):
            await asyncio.wait_for(launch(), 2)

        self.assertEqual(sequence, ['control loop', 'settings', 'database startup', 'checkpoint', 'shutdown admission'])
        self.assertTrue(state.configuration_closed)
        service.close.assert_awaited_once_with()

    @staticmethod
    async def _launch_server() -> None:
        """
        Launch the server with the same database configuration as the demo.
        """
        await server._async_run_server(
            attach_signal_handler=None, host='localhost', port=0, solala_storage_secret='test', settings=Settings(),
            database=DatabaseConnection(role='test', password='test'),
        )

    async def test_control_stops_starting_steps_before_http_drain(self) -> None:
        # Verify shutdown stops admitting control steps before HTTP draining begins.
        state = control_loop._ControlState()
        step_started = asyncio.Event()
        release_step = asyncio.Event()
        step_finished = asyncio.Event()

        async def control_step(_: control_loop._ControlState) -> None:
            """
            Keep a control step active until HTTP shutdown releases it.
            """
            step_started.set()
            await release_step.wait()
            step_finished.set()

        async def drain_http(_instance: Server, _sockets: object) -> None:
            """
            Check that new control steps are blocked while the active step is still finishing.
            """
            self.assertFalse(state.control_loop_running)
            self.assertFalse(step_finished.is_set())
            release_step.set()
            await step_finished.wait()

        async def serve(instance: Server) -> None:
            """
            Exercise server shutdown through the application lifespan while a control step is active.
            """
            await instance.startup()
            app = instance.config.app
            assert isinstance(app, FastAPI)
            async with app.router.lifespan_context(app):
                await step_started.wait()
                await instance.shutdown()

        with (
            patch('nicegui.ui.run_with'),
            patch.object(Server, 'serve', autospec=True, side_effect=serve),
            patch.object(Server, 'shutdown', autospec=True, side_effect=drain_http),
            patch.object(control_loop, '_CONTROL_STATE', state),
            patch.object(control_loop, '_get_sleep_time', return_value=0),
            patch.object(control_loop, '_control_step', side_effect=control_step) as step,
        ):
            await asyncio.wait_for(server._async_run_server(
                attach_signal_handler=None, host='localhost', port=0, settings=Settings(), solala_storage_secret='test', database_write=False,
            ), 2)
        step.assert_awaited_once()

    async def test_signal_closes_admission_using_the_shared_http_deadline(self) -> None:
        # Make an HTTP task drain use the remaining time from the first signal.
        state = control_loop._ControlState()
        self.enterContext(patch.object(server.Constants, 'SHUTDOWN_CONFIGURATION_TIMEOUT', timedelta(milliseconds=10)))
        self.enterContext(patch.object(server.Constants, 'MAX_SHUTDOWN_TIMEOUT', timedelta(milliseconds=50)))
        runtime = RuntimeSupervisor()
        adapter = server._Server(Config(FastAPI()), runtime, asyncio.Event())
        draining = asyncio.Event()

        async def drain_http(_: Server) -> None:
            draining.set()
            await asyncio.Future()

        with (
            patch.object(control_loop, '_CONTROL_STATE', state),
            patch.object(control_loop, '_REGISTERS'),
            patch.object(Server, '_wait_tasks_to_complete', autospec=True, side_effect=drain_http),
        ):
            runtime.start()
            await runtime.wait_started()
            try:
                adapter.handle_exit(signal.SIGINT, None)
                await asyncio.sleep(0)
                self.assertTrue(state.shutdown_requested)
            finally:
                await runtime.close()
            await asyncio.sleep(runtime.cleanup_time_remaining() + 0.01)
            self.assertEqual(runtime.cleanup_time_remaining(), 0.0)
            with self.assertRaises(TimeoutError):
                await adapter._wait_tasks_to_complete()
            self.assertTrue(draining.is_set())

    async def test_database_cleanup_deadline_cancels_stalled_close(self) -> None:
        # Verify the shared deadline cancels a stalled database close.
        service = create_autospec(DatabaseService, instance=True)
        cancelled = asyncio.Event()

        async def close_database() -> None:
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        service.close.side_effect = close_database
        self.enterContext(patch.object(server.Constants, 'SHUTDOWN_CONFIGURATION_TIMEOUT', timedelta(seconds=0.01)))
        self.enterContext(patch.object(server.Constants, 'MAX_SHUTDOWN_TIMEOUT', timedelta(seconds=0.05)))
        runtime = RuntimeSupervisor(database_service=service)
        with (
            patch.object(control_loop, '_CONTROL_STATE', control_loop._ControlState()),
            patch.object(control_loop, '_REGISTERS'),
            patch('solala.runtime.supervisor.LOGGER') as log,
        ):
            runtime.start()
            await runtime.wait_started()
            runtime.request_shutdown()
            await asyncio.wait_for(runtime.close(), 1)
            await asyncio.wait_for(cancelled.wait(), 1)
        service.cancel_cleanup.assert_called_once_with()
        self.assertEqual(service.close.await_count, 1)
        log.error.assert_called_once_with('Database clean-up exceeded the shared clean-up deadline')

    @staticmethod
    async def test_clean_up_deadline_cancels_delegate_retirement_waiting_for_lock() -> None:
        # Verify the shared deadline applies while delegate retirement waits for the lock.
        state = control_loop._ControlState()
        retirement_started = asyncio.Event()
        retirement_cancelled = asyncio.Event()
        close_delegates = control_loop.close_delegates

        async def retire() -> None:
            retirement_started.set()
            try:
                await close_delegates()
            finally:
                retirement_cancelled.set()

        async def serve(instance: server._Server) -> None:
            """
            Hold the connections lock through the delegate retirement deadline.
            """
            await instance.startup()
            await instance._runtime.wait_started()
            async with state.connections.lock:
                await instance.shutdown()
                await retirement_started.wait()
                await retirement_cancelled.wait()
            await close_delegates()

        with (
            patch('nicegui.ui.run_with'),
            patch.object(Server, 'serve', autospec=True, side_effect=serve),
            patch.object(Server, 'shutdown', autospec=True),
            patch.object(control_loop, '_CONTROL_STATE', state),
            patch.object(control_loop, 'close_delegates', side_effect=retire),
            patch.object(server.Constants, 'SHUTDOWN_CONFIGURATION_TIMEOUT', timedelta(milliseconds=10)),
            patch.object(server.Constants, 'MAX_SHUTDOWN_TIMEOUT', timedelta(milliseconds=50)),
            patch('solala.runtime.supervisor.LOGGER') as log,
        ):
            await asyncio.wait_for(server._async_run_server(
                attach_signal_handler=None, host='localhost', port=0, solala_storage_secret='test', database_write=False,
                settings=Settings(forecaster=DummySolarForecasterConnection()),
            ), 2)
        log.error.assert_called_once_with('Delegate clean-up exceeded the shared clean-up deadline')

    def test_final_deadline_exits_even_with_blocked_event_loop(self) -> None:
        # Verify the final watchdog can exit a process with a blocked event loop.
        script = """
import asyncio
from threading import Event
from solala.runtime.supervisor import RuntimeSupervisor
from solala.runtime.watchdog import ProcessShutdownWatchdog

async def block_loop():
    from datetime import timedelta
    from solala.constants import Constants
    Constants.SHUTDOWN_CONFIGURATION_TIMEOUT = timedelta(seconds=0.02)
    Constants.MAX_SHUTDOWN_TIMEOUT = timedelta(seconds=0.05)
    Constants.SHUTDOWN_FINAL_TIMEOUT = timedelta(seconds=0.1)
    runtime = RuntimeSupervisor(watchdog=ProcessShutdownWatchdog())
    runtime.start()
    runtime.request_shutdown()
    Event().wait()

asyncio.run(block_loop())
"""
        result = subprocess.run([sys.executable, '-c', script], capture_output=True, timeout=15, check=False)
        self.assertEqual(result.returncode, 1, result.stderr.decode(errors='replace'))
        self.assertEqual(result.stderr, b'')

    def test_stop_signal_arms_watchdog_before_blocked_server_loop_can_resume(self) -> None:
        # Enforce a final deadline even if the event loop cannot process the stop signal.
        script = """
import os
import signal
from datetime import timedelta
from threading import Event
from unittest.mock import patch
from uvicorn import Server
from solala.constants import Constants
from solala.server import server

Constants.SHUTDOWN_CONFIGURATION_TIMEOUT = timedelta(seconds=0.02)
Constants.MAX_SHUTDOWN_TIMEOUT = timedelta(seconds=0.05)
Constants.SHUTDOWN_FINAL_TIMEOUT = timedelta(seconds=0.1)

async def serve(_server, _sockets):
    signal.raise_signal(signal.SIGTERM)
    Event().wait(0.75)
    os._exit(7)

with patch('nicegui.ui.run_with'), patch.object(Server, '_serve', autospec=True, side_effect=serve):
    server.run_server('localhost', 0, solala_storage_secret='test')
"""
        result = subprocess.run([sys.executable, '-c', script], capture_output=True, timeout=15, check=False)
        self.assertEqual(result.returncode, 1, result.stderr.decode(errors='replace'))
        self.assertEqual(result.stdout, b'')
        self.assertEqual(result.stderr, b'')

    def test_database_demo_joins_runtime_cleanup_on_termination_signal(self) -> None:
        # Verify a termination signal closes the database demo during startup or a read.
        script = """
import asyncio
import runpy
import signal
import sys
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import create_autospec, patch

# Isolate terminal setup by dependencies while retaining the child's output pipes.
with patch('colorama.init'):
    from solala.constants import Constants
    from solala.database.database_service import DatabaseService
    from solala.control import control_loop

Constants.SHUTDOWN_CONFIGURATION_TIMEOUT = timedelta(milliseconds=30)
service = create_autospec(DatabaseService, instance=True)
during_startup = sys.argv[1] == 'startup'

async def start(_settings, *, recording):
    signal.raise_signal(signal.SIGTERM)
    await asyncio.Future()

async def read(_day):
    signal.raise_signal(signal.SIGTERM)
    return ()

if during_startup:
    service.start.side_effect = start
else:
    service.measurements.side_effect = read
config = SimpleNamespace(
    DATABASE_APP_ROLE='test', DATABASE_APP_PASSWORD='test', DATABASE_HOST='localhost',
    DATABASE_PORT=5432, DATABASE_NAME='test', DATABASE_WRITE=True,
)
with (
    patch('solala.utils.local_config_help.config', config),
    patch('solala.server.database.build_database_service', return_value=service),
    patch.object(control_loop, 'apply_startup_settings'),
    patch.object(control_loop, '_REGISTERS'),
    patch('builtins.print'),
):
    runpy.run_module('solala_demo.demo_database_control_loop', run_name='__main__')
service.quiesce.assert_called_once_with(configuration_deadline=control_loop._CONTROL_STATE.configuration_deadline)
service.reach_configuration_cutoff.assert_called_once_with()
service.close.assert_awaited_once_with()
if during_startup:
    service.measurements.assert_not_awaited()
"""
        for phase in ('startup', 'read'):
            with self.subTest(phase=phase):
                result = subprocess.run([sys.executable, '-c', script, phase], capture_output=True, timeout=15, check=False)
                self.assertEqual(result.returncode, 0, result.stderr.decode(errors='replace'))
                self.assertEqual(result.stdout, b'')
                self.assertEqual(result.stderr, b'')

    def test_run_server_returns_the_watchdog_without_cancelling_it(self) -> None:
        # Transfer the server watchdog to the caller after normal shutdown.
        watchdog = create_autospec(ProcessShutdownWatchdog, instance=True)
        with (
            patch('solala.server.server.ProcessShutdownWatchdog', return_value=watchdog),
            patch.object(server, '_async_run_server') as serve,
        ):
            returned = server.run_server('localhost', 0, solala_storage_secret='test')

        await_args = serve.await_args
        assert await_args is not None
        self.assertIs(await_args.kwargs['watchdog'], watchdog)
        self.assertIs(returned, watchdog)
        watchdog.cancel.assert_not_called()

    def test_run_server_cancels_watchdog_before_propagating_failure(self) -> None:
        # Cancel the watchdog when a caller receives an exception instead of the watchdog.
        watchdog = create_autospec(ProcessShutdownWatchdog, instance=True)
        failure = RuntimeError('server failed')
        with (
            patch('solala.server.server.ProcessShutdownWatchdog', return_value=watchdog),
            patch.object(server, '_async_run_server', side_effect=failure),
            self.assertRaises(RuntimeError) as raised,
        ):
            server.run_server('localhost', 0, solala_storage_secret='test')

        self.assertIs(raised.exception, failure)
        watchdog.cancel.assert_called_once_with()

    def test_termination_signal_allows_runtime_and_executor_teardown(self) -> None:
        # Finish fallback shutdown and executor work before restoring the signal handler.
        script = """
import asyncio
import signal
from threading import Event
from unittest.mock import patch
from uvicorn import Server

# Isolate terminal setup by dependencies while retaining the child's output pipes.
with patch('colorama.init'):
    from solala.database.database_service import DatabaseService
    from solala.server import server

closed = Event()
executor_finished = Event()
replayed = []

def previous_handler(sig, frame):
    replayed.append(sig)

def finish_executor_work():
    if closed.wait(5) and signal.getsignal(signal.SIGTERM) is not previous_handler:
        executor_finished.set()

async def serve(_server, _sockets):
    asyncio.get_running_loop().run_in_executor(None, finish_executor_work)
    signal.raise_signal(signal.SIGTERM)
    # Bypass lifespan shutdown to exercise the server's fallback.

async def close(_service):
    closed.set()

signal.signal(signal.SIGTERM, previous_handler)
previous_interrupt_handler = signal.getsignal(signal.SIGINT)
with (
    patch('nicegui.ui.run_with'),
    patch.object(Server, '_serve', autospec=True, side_effect=serve),
    patch.object(DatabaseService, 'close', autospec=True, side_effect=close),
):
    watchdog = server.run_server('localhost', 0, solala_storage_secret='test')
watchdog.cancel()
assert closed.is_set()
assert executor_finished.is_set()
assert not replayed
assert signal.getsignal(signal.SIGTERM) is previous_handler
assert signal.getsignal(signal.SIGINT) is previous_interrupt_handler
"""
        result = subprocess.run([sys.executable, '-c', script], capture_output=True, timeout=15, check=False)
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors='replace'))
        self.assertEqual(result.stdout, b'')
        self.assertEqual(result.stderr, b'')

    def test_final_deadline_remains_armed_during_interpreter_exit(self) -> None:
        # Verify a standalone run returns with the watchdog armed while Python waits for a thread.
        script = """
from threading import Event, Thread
from unittest.mock import patch
from solala.server import server

async def serve(**options):
    Thread(target=Event().wait, args=(3,)).start()
    options['watchdog'].arm(0.5)

with patch('solala.server.server._async_run_server', side_effect=serve):
    server.run_server('localhost', 0, solala_storage_secret='test')
print('server returned', flush=True)
"""
        result = subprocess.run([sys.executable, '-c', script], capture_output=True, timeout=15, check=False)
        self.assertEqual(result.returncode, 1, result.stderr.decode(errors='replace'))
        self.assertEqual(result.stdout.splitlines(), [b'server returned'])
        self.assertEqual(result.stderr, b'')

    @staticmethod
    async def test_clean_up_deadline_cancels_consumer_worker_read() -> None:
        # Verify retirement cancels an active consumer read before the clean-up deadline.
        state = control_loop._ControlState()
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def read(_: DummyPowerConsumer) -> ConsumerStatus:
            """
            Hold the consumer read open until shutdown cancels it.
            """
            started.set()
            try:
                return await asyncio.Future[ConsumerStatus]()
            finally:
                cancelled.set()

        async def serve(instance: server._Server) -> None:
            """
            Trigger shutdown while a consumer read is active and observe its cancellation.
            """
            await instance.startup()
            await instance._runtime.wait_started()
            app = instance.config.app
            assert isinstance(app, FastAPI)
            async with app.router.lifespan_context(app):
                state.connections.consumers['plug'].try_get_status()
                await started.wait()
                await instance.shutdown()
            await asyncio.wait_for(cancelled.wait(), 1)

        with (
            patch('nicegui.ui.run_with'),
            patch.object(Server, 'serve', autospec=True, side_effect=serve),
            patch.object(Server, 'shutdown', autospec=True),
            patch.object(control_loop, '_CONTROL_STATE', state),
            patch.object(DummyPowerConsumer, 'get_status', autospec=True, side_effect=read),
            patch.object(DummyPowerConsumer, 'close', autospec=True) as close,
            patch.object(server.Constants, 'SHUTDOWN_CONFIGURATION_TIMEOUT', timedelta(milliseconds=10)),
            patch.object(server.Constants, 'MAX_SHUTDOWN_TIMEOUT', timedelta(milliseconds=50)),
            patch('solala.runtime.supervisor.LOGGER') as log,
        ):
            consumers: dict[str, ConsumerConnection] = {'plug': DummyConsumerConnection()}
            await asyncio.wait_for(server._async_run_server(
                attach_signal_handler=None, host='localhost', port=0, solala_storage_secret='test',
                settings=Settings(consumers=consumers), database_write=False,
            ), 3)
            cleanup = tuple(state.retired_service_closes)
            if cleanup:
                async with asyncio.timeout(1):
                    await asyncio.wait(cleanup)
        close.assert_awaited_once()
        assert 'plug' not in state.connections.consumers
        log.error.assert_not_called()

    async def test_configuration_cutoff_discards_snapshot_if_startup_is_pending(self) -> None:
        # Verify the cut-off discards a snapshot when startup remains pending.
        state = control_loop._ControlState()
        database_started = asyncio.Event()
        database_cancelled = asyncio.Event()
        service = create_autospec(DatabaseService, instance=True)

        async def start_database(*_: object, **_options: object) -> None:
            database_started.set()
            try:
                await asyncio.Future()
            finally:
                database_cancelled.set()

        async def serve(instance: Server) -> None:
            """
            Trigger shutdown before database startup can finish.
            """
            await instance.startup()
            app = instance.config.app
            assert isinstance(app, FastAPI)
            async with app.router.lifespan_context(app):
                await database_started.wait()
                self.assertIsNotNone(state.startup_restored)
                await instance.shutdown()
            self.assertTrue(database_cancelled.is_set())
            self.assertIsNone(state.startup_restored)
            self.assertFalse(state.settings_writer.accepting)

        service.start.side_effect = start_database
        with (
            patch('nicegui.ui.run_with'),
            patch.object(Server, 'serve', autospec=True, side_effect=serve),
            patch.object(Server, 'shutdown', autospec=True),
            patch('solala.server.server.build_database_service', return_value=service),
            patch.object(control_loop, '_CONTROL_STATE', state),
            patch('solala.settings.persistence._save_settings') as write,
            patch.object(server.Constants, 'SHUTDOWN_CONFIGURATION_TIMEOUT', timedelta(milliseconds=20)),
        ):
            await asyncio.wait_for(server._async_run_server(
                attach_signal_handler=None, host='localhost', port=0, solala_storage_secret='test',
                database=DatabaseConnection(role='test', password='test'),
                settings=Settings(), settings_path='unused.json', force_settings=True,
            ), 2)
        write.assert_not_awaited()

    @staticmethod
    async def test_clean_up_deadline_applies_to_delegate_connected_during_startup() -> None:
        # Verify delegates connected before startup cut-off share the clean-up deadline.
        state = control_loop._ControlState()
        connected = asyncio.Event()
        cancelled = asyncio.Event()

        async def configure(_: Settings) -> None:
            """
            Connect one delegate while leaving startup in progress.
            """
            await control_loop.connect_forecaster(DummySolarForecasterConnection())
            connected.set()
            await asyncio.Future()

        async def close(_: DummySolarForecaster) -> None:
            """
            Stall the connected delegate's close until the clean-up deadline.
            """
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        async def serve(instance: Server) -> None:
            """
            Trigger shutdown while startup is still applying settings.
            """
            await instance.startup()
            app = instance.config.app
            assert isinstance(app, FastAPI)
            async with app.router.lifespan_context(app):
                await connected.wait()
                await instance.shutdown()
            await cancelled.wait()

        with (
            patch('nicegui.ui.run_with'),
            patch.object(Server, 'serve', autospec=True, side_effect=serve),
            patch.object(Server, 'shutdown', autospec=True),
            patch.object(control_loop, '_CONTROL_STATE', state),
            patch.object(control_loop, 'configure_from_settings', side_effect=configure),
            patch.object(DummySolarForecaster, 'close', autospec=True, side_effect=close) as close_forecaster,
            patch.object(server.Constants, 'SHUTDOWN_CONFIGURATION_TIMEOUT', timedelta(milliseconds=10)),
            patch.object(server.Constants, 'MAX_SHUTDOWN_TIMEOUT', timedelta(milliseconds=50)),
            patch('solala.runtime.supervisor.LOGGER') as log,
        ):
            await asyncio.wait_for(server._async_run_server(
                attach_signal_handler=None, host='localhost', port=0, solala_storage_secret='test',
                settings=Settings(), database_write=False,
            ), 2)
        close_forecaster.assert_awaited_once()
        log.error.assert_called_once_with('Delegate clean-up exceeded the shared clean-up deadline')

    async def test_shutdown_cancels_queued_change_and_waits_for_admitted_change(self) -> None:
        # Verify shutdown cancels queued changes and gives admitted work time to finish.
        state = control_loop._ControlState()
        admitted = asyncio.Event()
        release_change = asyncio.Event()
        queued = asyncio.Event()

        async def admitted_change() -> None:
            """
            Hold an admitted configuration turn until the test releases it.
            """
            async with control_loop._configuration_turn(state, admitted=False):
                admitted.set()
                await release_change.wait()

        async def queued_change() -> None:
            """
            Queue a configuration request that shutdown must cancel.
            """
            queued.set()
            async with control_loop._configuration_turn(state, admitted=False):
                self.fail('Queued change entered its transaction during shutdown')

        async def serve(instance: Server) -> None:
            """
            Start shutdown with one admitted configuration change and one queued request.
            """
            await instance.startup()
            app = instance.config.app
            assert isinstance(app, FastAPI)
            async with app.router.lifespan_context(app):
                await checkpoint.wait()
                async with asyncio.TaskGroup() as tasks:
                    active = tasks.create_task(admitted_change())
                    await admitted.wait()
                    pending = tasks.create_task(queued_change())
                    await queued.wait()
                    await instance.shutdown()
                    with self.assertRaises(asyncio.CancelledError):
                        await pending
                    self.assertFalse(state.configuration_closed)
                    self.assertFalse(active.done())
                    release_change.set()
            self.assertTrue(state.configuration_closed)

        checkpoint = asyncio.Event()
        complete_startup = control_loop.complete_startup_checkpoint

        async def complete_checkpoint() -> None:
            await complete_startup()
            checkpoint.set()

        with (
            patch('nicegui.ui.run_with'),
            patch.object(Server, 'serve', autospec=True, side_effect=serve),
            patch.object(Server, 'shutdown', autospec=True),
            patch.object(control_loop, '_CONTROL_STATE', state),
            patch.object(control_loop, 'complete_startup_checkpoint', side_effect=complete_checkpoint),
        ):
            await asyncio.wait_for(server._async_run_server(
                attach_signal_handler=None, host='localhost', port=0, solala_storage_secret='test', database_write=False,
            ), 2)

    async def test_early_exit_logs_cleanup_failure_and_preserves_server_error(self) -> None:
        # Verify clean-up errors are logged while the original server error propagates.
        service = create_autospec(DatabaseService, instance=True)
        service.close.side_effect = OSError('database close failed')

        with (
            patch('nicegui.ui.run_with'),
            patch('solala.server.server.build_database_service', return_value=service),
            patch.object(Server, 'serve', autospec=True, side_effect=RuntimeError('serve failed')),
            patch('solala.server.server.LOGGER') as log,
        ):
            with self.assertRaisesRegex(RuntimeError, 'serve failed'):
                await server._async_run_server(attach_signal_handler=None, host='localhost', port=0, solala_storage_secret='test')

        log.exception.assert_called_once_with('Server cleanup failed after HTTP serving stopped')
        self.assertFalse(hasattr(nicegui_app.state, 'solala_database_service'))

    async def test_database_startup_failure_preserves_live_control(self) -> None:
        # Verify control keeps running when database startup fails.
        state = control_loop._ControlState()
        failed = asyncio.Event()
        pool = create_autospec(SolalaDatabaseConnections, instance=True)

        async def open_pool(**_options: object) -> None:
            """
            Signal database startup and fail the pool connection.

            Raises:
                OSError: Simulates an unavailable database.
            """
            failed.set()
            raise OSError('database offline')

        async def serve(instance: Server) -> None:
            """
            Check that control stays available after database startup fails.
            """
            await instance.startup()
            app = instance.config.app
            assert isinstance(app, FastAPI)
            async with app.router.lifespan_context(app):
                await asyncio.wait_for(failed.wait(), 2)
                self.assertTrue(state.control_loop_running)
                self.assertFalse(nicegui_app.state.solala_database_service.available)
                self.assertFalse(state.settings_writer.accepting)

        pool.open.side_effect = open_pool
        with (
            patch('nicegui.ui.run_with'),
            patch.object(Server, 'serve', autospec=True, side_effect=serve),
            patch.object(control_loop, '_CONTROL_STATE', state),
            patch('solala.database.database_service.SolalaDatabaseConnections', return_value=pool),
            patch('solala.database.database_service.LOGGER'),
        ):
            await server._async_run_server(
                attach_signal_handler=None, host='localhost', port=0, settings=Settings(), solala_storage_secret='test',
                database=DatabaseConnection(role='test', password='test'),
            )
        pool.close.assert_awaited_once()
        self.assertFalse(hasattr(nicegui_app.state, 'solala_database_service'))

    async def test_gui_lifespan_teardown_uses_the_shared_cleanup_deadline(self) -> None:
        # Cancel overdue GUI clean-up while a settings save can still finish.
        persistence_started = asyncio.Event()
        release_persistence = asyncio.Event()
        gui_cancelled = asyncio.Event()

        async def drain_settings() -> None:
            """
            Keep an accepted settings save pending past the clean-up deadline.
            """
            persistence_started.set()
            await release_persistence.wait()

        def install_gui_lifespan(app: FastAPI, **_options: object) -> None:
            """
            Wrap an application lifespan as NiceGUI does and hold its teardown open.
            """
            application_lifespan = app.router.lifespan_context

            @asynccontextmanager
            async def gui(application: FastAPI) -> AsyncIterator[None]:
                """
                Keep GUI teardown pending until cancellation reaches it.
                """
                async with application_lifespan(application):
                    yield
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    gui_cancelled.set()
                    raise

            app.router.lifespan_context = gui

        async def serve(instance: server._Server) -> None:
            """
            Observe GUI cancellation while the application still awaits persistence.
            """
            await instance.startup()
            await instance._runtime.wait_started()
            app = instance.config.app
            assert isinstance(app, FastAPI)
            application_lifespan = app.router.lifespan_context

            async def close_lifespan() -> None:
                async with application_lifespan(app):
                    instance._runtime.request_shutdown()

            lifespan = asyncio.create_task(close_lifespan())
            try:
                async with asyncio.timeout(1):
                    await persistence_started.wait()
                    await gui_cancelled.wait()
                self.assertFalse(lifespan.done())
            finally:
                release_persistence.set()
                if not gui_cancelled.is_set():
                    lifespan.cancel()
                    await asyncio.gather(lifespan, return_exceptions=True)
                else:
                    await lifespan

        with (
            patch('nicegui.ui.run_with', side_effect=install_gui_lifespan),
            patch.object(Server, 'serve', autospec=True, side_effect=serve),
            patch.object(control_loop, '_CONTROL_STATE', control_loop._ControlState()),
            patch.object(control_loop, '_REGISTERS'),
            patch.object(control_loop, 'drain_shutdown_settings', side_effect=drain_settings),
            patch.object(server.Constants, 'SHUTDOWN_CONFIGURATION_TIMEOUT', timedelta(milliseconds=20)),
            patch.object(server.Constants, 'MAX_SHUTDOWN_TIMEOUT', timedelta(milliseconds=60)),
            patch.object(server.LOGGER, 'error') as log,
        ):
            await asyncio.wait_for(server._async_run_server(
                attach_signal_handler=None, host='localhost', port=0, solala_storage_secret='test',
            ), 2)
        log.assert_called_once_with('GUI clean-up exceeded the shared clean-up deadline')

    async def test_lifespan_shutdown_awaits_a_pending_consumer_read_and_close(self) -> None:
        # Verify lifespan shutdown drains a pending consumer read and closes its delegate.
        for close_error in (None, OSError('close failed')):
            with self.subTest(close_error=close_error):
                await self._check_lifespan_shutdown(close_error)

    async def _check_lifespan_shutdown(self, close_error: Exception | None) -> None:
        """
        Check that lifespan shutdown drains consumer work and reports close failures.
        """
        state = control_loop._ControlState()
        started = asyncio.Event()
        release = asyncio.Event()
        read_finished = asyncio.Event()
        closed_before_serve_returned: list[bool] = []
        consumers: dict[str, ConsumerConnection] = {'plug': DummyConsumerConnection()}

        async def get_status(_: DummyPowerConsumer) -> ConsumerStatus:
            started.set()
            await release.wait()
            read_finished.set()
            return ConsumerStatus(on=False, power=0, voltage=240, current=0, accumulated_energy=None)

        async def close(_: DummyPowerConsumer) -> None:
            self.assertTrue(read_finished.is_set())
            if close_error is not None:
                raise close_error

        async def serve(instance: server._Server) -> None:
            await instance.startup()
            await instance._runtime.wait_started()
            app = instance.config.app
            assert isinstance(app, FastAPI)
            async with app.router.lifespan_context(app):
                state.connections.consumers['plug'].try_get_status()
                await started.wait()
                asyncio.get_running_loop().call_soon(release.set)
            closed_before_serve_returned.append(bool(close_delegate.await_count))
            control_loop.exit_control_loop()

        with (
            patch('nicegui.ui.run_with'),
            patch.object(Server, 'serve', autospec=True, side_effect=serve),
            patch.object(control_loop, '_CONTROL_STATE', state),
            patch.object(control_loop, '_REGISTERS'),
            patch.object(control_loop, 'log_info'),
            patch('solala.runtime.resource_lifecycle.LOGGER') as lifecycle_logger,
            patch.object(DummyPowerConsumer, 'get_status', autospec=True, side_effect=get_status),
            patch.object(DummyPowerConsumer, 'close', autospec=True, side_effect=close) as close_delegate,
        ):
            await asyncio.wait_for(server._async_run_server(
                attach_signal_handler=None, host='localhost', port=0, settings=Settings(consumers=consumers),
                solala_storage_secret='test', database_write=False,
            ), 2)
            self.assertEqual(closed_before_serve_returned, [True])
            close_delegate.assert_awaited_once()
            if close_error is None:
                lifecycle_logger.info.assert_any_call("power consumer 'plug' closed")
                lifecycle_logger.error.assert_not_called()
            else:
                lifecycle_logger.error.assert_called_once_with(
                    "power consumer 'plug' clean-up failed", exc_info=close_error,
                )

    async def test_server_return_without_lifespan_joins_control_loop(self) -> None:
        # Verify server return joins the control loop even if lifespan shutdown was bypassed.
        await self._check_server_without_lifespan(None)

    async def test_server_failure_without_lifespan_joins_control_loop(self) -> None:
        # Verify server failure joins the control loop and propagates the failure.
        with self.assertRaisesRegex(RuntimeError, 'server failed'):
            await self._check_server_without_lifespan(RuntimeError('server failed'))

    async def test_server_cancellation_without_lifespan_joins_control_loop(self) -> None:
        # Verify server cancellation joins the control loop before it propagates.
        with self.assertRaises(asyncio.CancelledError):
            await self._check_server_without_lifespan(asyncio.CancelledError())

    async def _check_server_without_lifespan(self, failure: BaseException | None) -> None:
        """
        Check fallback clean-up when serving ends before lifespan shutdown.
        """
        started = asyncio.Event()
        finished = asyncio.Event()

        async def run_control() -> None:
            started.set()
            try:
                await control_loop._CONTROL_STATE.control_changed.wait()
            finally:
                finished.set()

        async def serve(instance: Server) -> None:
            """
            Simulate a server exit or failure without running application lifespan teardown.
            """
            await instance.startup()
            await started.wait()
            if failure is not None:
                raise failure

        with (
            patch('nicegui.ui.run_with'),
            patch.object(Server, 'serve', autospec=True, side_effect=serve),
            patch.object(control_loop, '_CONTROL_STATE', control_loop._ControlState()),
            patch.object(control_loop, 'run_control_loop', side_effect=run_control),
        ):
            try:
                await asyncio.wait_for(server._async_run_server(
                    attach_signal_handler=None, host='localhost', port=0, solala_storage_secret='test', database_write=False,
                ), 2)
            finally:
                self.assertTrue(finished.is_set())

    async def test_control_loop_failure_requests_server_exit(self) -> None:
        # Verify a control-loop failure requests HTTP server shutdown.
        serving = asyncio.Event()

        async def run_control() -> None:
            await serving.wait()
            raise RuntimeError('control failed')

        async def serve(instance: Server) -> None:
            await instance.startup()
            app = instance.config.app
            assert isinstance(app, FastAPI)
            async with app.router.lifespan_context(app):
                serving.set()
                while not instance.should_exit:
                    await asyncio.sleep(0)

        with (
            patch('nicegui.ui.run_with'),
            patch.object(Server, 'serve', autospec=True, side_effect=serve),
            patch.object(control_loop, 'run_control_loop', side_effect=run_control),
            self.assertRaisesRegex(RuntimeError, 'control failed'),
        ):
            await asyncio.wait_for(server._async_run_server(
                attach_signal_handler=None, host='localhost', port=0, solala_storage_secret='test', database_write=False,
            ), 2)

    async def test_configuration_cutoff_cancels_active_step_during_http_drain(self) -> None:
        # Verify the cut-off cancels an active control step while HTTP is draining.
        state = control_loop._ControlState()
        started = asyncio.Event()
        finished = asyncio.Event()

        async def control_step(_: control_loop._ControlState) -> None:
            started.set()
            try:
                await asyncio.Future()
            finally:
                finished.set()

        async def drain_http(_instance: Server, _sockets: object) -> None:
            await finished.wait()
            self.assertTrue(state.configuration_closed)

        async def serve(instance: Server) -> None:
            """
            Keep HTTP draining while the configuration cut-off cancels the active step.
            """
            await instance.startup()
            app = instance.config.app
            assert isinstance(app, FastAPI)
            async with app.router.lifespan_context(app):
                await started.wait()
                await instance.shutdown()
            self.assertTrue(finished.is_set())

        with (
            patch('nicegui.ui.run_with'),
            patch.object(Server, 'serve', autospec=True, side_effect=serve),
            patch.object(Server, 'shutdown', autospec=True, side_effect=drain_http),
            patch.object(control_loop, '_CONTROL_STATE', state),
            patch.object(control_loop, '_get_sleep_time', return_value=0),
            patch.object(control_loop, '_control_step', side_effect=control_step),
            patch.object(server.Constants, 'SHUTDOWN_CONFIGURATION_TIMEOUT', timedelta(milliseconds=20)),
            patch('solala.runtime.supervisor.LOGGER') as log,
        ):
            await asyncio.wait_for(server._async_run_server(
                attach_signal_handler=None, host='localhost', port=0, solala_storage_secret='test', database_write=False,
            ), 2)
        log.critical.assert_called_once()
