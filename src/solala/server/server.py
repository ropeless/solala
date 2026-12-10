"""
Start the Solala web server and control loop on a configured event loop.
"""

from __future__ import annotations

import asyncio
import selectors
import signal
import socket
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from types import FrameType
from typing import Any

import uvicorn
from fastapi import FastAPI
from nicegui import app as nicegui_app

from solala.constants import Constants
from solala.database.config import DatabaseConnection
from solala.logger import LOGGER
from solala.resources import IMAGE_FILES
from solala.runtime.supervisor import RuntimeSupervisor
from solala.runtime.watchdog import ProcessShutdownWatchdog, ShutdownSignalHandler
from solala.server.database import build_database_service
from solala.server.server_gui import ui
from solala.settings import Settings


def run_server(
        host: str,
        port: int,
        *,
        solala_storage_secret: str,
        settings_path: Path | str | None = None,
        settings: Settings | None = None,
        force_settings: bool = False,
        database: DatabaseConnection | None = None,
        database_write: bool = True,
) -> ProcessShutdownWatchdog:
    """
    Run server starts the main Solala async tasks in the current thread.
    The tasks are "GUI server", "control loop" and optional "database loop".

    All tasks run concurrently on the same asyncio event loop, created
    using a selector-based loop factory.

    These tasks will run forever until a shutdown is initiated. A shutdown can
    be initiated via:

    - The server entry point receives a stop signal such as SIGINT (Ctrl+C), SIGTERM, or
      SIGBREAK (Ctrl+Break on Windows).
    - The control loop exits after a call to exit_control_loop(), an
      unhandled error, or cancellation.
    - HTTP serving ends. The application lifespan starts clean-up on normal
      shutdown. If serving returns or raises before lifespan clean-up runs,
      such as on an HTTP startup failure, the server starts clean-up in its
      finally block.

    When shutdown begins, Solala starts a watchdog timer on a separate thread.
    If the watchdog thread is still running at the final deadline, the watchdog
    terminates the process by calling os._exit(1).

    If the server shuts down normally before the final deadline, run_server()
    returns the watchdog to the caller. The deadline still applies unless the
    caller calls cancel() on the watchdog. If run_server() raises, it cancels
    the watchdog before propagating the exception.

    Args:
        host: Host address to bind the server to.
        port: Port to bind the server to.
        settings_path: Optional settings file path used by the control loop.
        settings: Optional settings supplied to the control loop.
        force_settings: Whether to force the supplied settings rather than
            using values loaded from the settings file.
        database: Database connection settings. The database startup task waits
            for control-loop readiness before opening the connection. With
            None, Solala skips opening a connection and starting the database loop.
        database_write: Start the database loop to record measurements if the
            database connection opens successfully. When False, a successfully
            opened connection can still serve historical reads.
        solala_storage_secret: A long random string specific to the server.
    """
    watchdog = ProcessShutdownWatchdog()

    try:
        try:
            with watchdog.capture_signals(), asyncio.Runner(loop_factory=_loop_factory) as runner:
                runner.run(_async_run_server(
                    host=host,
                    port=port,
                    solala_storage_secret=solala_storage_secret,
                    settings_path=settings_path,
                    settings=settings,
                    force_settings=force_settings,
                    database=database,
                    database_write=database_write,
                    watchdog=watchdog,
                    attach_signal_handler=watchdog.attach_signal_handler,
                ))
        except KeyboardInterrupt:
            LOGGER.info('killed by keyboard interrupt')
    except BaseException:
        watchdog.cancel()
        raise
    return watchdog


async def _async_run_server(
        *,
        host: str,
        port: int,
        solala_storage_secret: str,
        attach_signal_handler: Callable[[ShutdownSignalHandler], None] | None,
        settings_path: Path | str | None = None,
        settings: Settings | None = None,
        force_settings: bool = False,
        database: DatabaseConnection | None = None,
        database_write: bool = True,
        watchdog: ProcessShutdownWatchdog | None = None,
) -> None:
    """
    Initialise NiceGUI and run the HTTP server alongside the control loop and database loop.

    Args:
        host: Network interface or address to bind.
        port: HTTP listening port.
        settings_path: Optional settings file path for the control loop.
        settings: Optional control-loop settings.
        force_settings: Whether supplied settings override loaded settings.
        database: Optional database connection supplied by local configuration.
        database_write: Whether to persist measurements to the database.
        solala_storage_secret: A long random string specific to the server.
        watchdog: Optional process watchdog armed at shutdown start.
        attach_signal_handler: Connects the server to the entry point's signal handler.
            With None, the caller retains process signal handling.
    """
    def stop_http() -> None:
        """
        Ask Uvicorn to stop serving.
        """
        server.should_exit = True

    database_service = build_database_service()
    runtime = RuntimeSupervisor(database_service=database_service, watchdog=watchdog, on_shutdown=stop_http)
    app = FastAPI()
    favicon: str = Path(str(IMAGE_FILES / 'solala-32x32.png')).absolute().as_posix()
    ui.run_with(
        app,
        title=Constants.APP_NAME,
        favicon=favicon,
        storage_secret=solala_storage_secret,
    )
    gui_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[Any]:
        """
        Bound GUI teardown and join the runtime separately so settings saves can finish.

        Args:
            application: FastAPI application whose lifespan NiceGUI has wrapped.

        Yields:
            The GUI's lifespan state for incoming connections.
        """
        budget = asyncio.timeout(None)
        report_deadline = None
        try:
            async with budget:
                async with gui_lifespan(application) as state:
                    try:
                        yield state
                    finally:
                        runtime.request_shutdown()
                        loop = asyncio.get_running_loop()
                        deadline = loop.time() + runtime.cleanup_time_remaining()
                        budget.reschedule(deadline)
                        report_deadline = loop.call_at(
                            deadline, LOGGER.error, 'GUI clean-up exceeded the shared clean-up deadline',
                        )
        except TimeoutError:
            if not budget.expired():
                raise
        finally:
            if report_deadline is not None:
                report_deadline.cancel()
        await runtime.close()

    app.router.lifespan_context = lifespan

    server_config = uvicorn.Config(
        app,
        host=host,
        port=port,
        workers=1,
        log_level='info',
    )
    listening = asyncio.Event()
    server = _Server(server_config, runtime, listening)

    runtime.start(
        settings_path, settings, force_settings, database=database, recording=database_write, start_after=listening,
    )
    nicegui_app.state.solala_database_service = database_service
    try:
        if attach_signal_handler is not None:
            attach_signal_handler(server.handle_exit)
        # Start serving the NiceGUI application through Uvicorn.
        await server.serve()
    finally:
        # Startup failure and forced exit can bypass the lifespan shutdown.
        try:
            await runtime.close()
        except Exception:
            LOGGER.exception('Server cleanup failed after HTTP serving stopped')
        finally:
            if getattr(nicegui_app.state, 'solala_database_service', None) is database_service:
                del nicegui_app.state.solala_database_service
    runtime.check_result()


class _Server(uvicorn.Server):
    """
    Start application shutdown before Uvicorn drains HTTP activity.
    """

    def __init__(self, config: uvicorn.Config, runtime: RuntimeSupervisor, listening: asyncio.Event) -> None:
        """
        Connect Uvicorn readiness and shutdown to the runtime supervisor.

        Args:
            config: Uvicorn configuration for the application.
            runtime: Supervisor responsible for startup and shutdown boundaries.
            listening: Event to set once Uvicorn has bound the HTTP listener.
        """
        super().__init__(config)
        self._runtime = runtime
        self._listening = listening
        self._loop = asyncio.get_running_loop()

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        """
        Admit startup settings once Uvicorn can serve read-only information.
        """
        if not await self._runtime.wait_control_started():
            self.should_exit = True
            return
        await super().startup(sockets)
        if self.started:
            self._listening.set()

    @contextmanager
    def capture_signals(self) -> Iterator[None]:
        """
        Leave process signal ownership with the Solala server entry point.
        """
        yield

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        """
        Schedule admission closing outside the signal handler's execution context.
        """
        if not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._runtime.request_shutdown)
        if self.should_exit and sig == signal.SIGINT:
            self.force_exit = True
        self.should_exit = True

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        """
        Stop Solala work admission before draining HTTP connections.
        """
        self._runtime.request_shutdown()
        await super().shutdown(sockets)

    async def _wait_tasks_to_complete(self) -> None:
        """
        Use the shared clean-up deadline for Uvicorn's HTTP task drain.
        """
        async with asyncio.timeout(self._runtime.cleanup_time_remaining()):
            await super()._wait_tasks_to_complete()


def _loop_factory() -> asyncio.AbstractEventLoop:
    """
    Create a selector-based asyncio event loop for the server.

    Returns:
        A new selector event loop.
    """
    return asyncio.SelectorEventLoop(selectors.SelectSelector())
