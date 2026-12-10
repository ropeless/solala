"""
Coordinate the runtime boundaries while services retain ownership of their work.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING

from solala.constants import Constants
from solala.control import control_loop as control
from solala.control.control_loop_error import ConfigurationDeadlineExpired
from solala.logger import LOGGER
from solala.runtime.watchdog import ProcessShutdownWatchdog
from solala.settings import Settings

if TYPE_CHECKING:
    from solala.database.config import DatabaseConnection
    from solala.database.database_service import DatabaseService

_CONTROL_STEP_OVERRUN = 'Control step exceeded the configuration cut-off. Device state may be unknown.'


@dataclass(frozen=True)
class _ShutdownDeadlines:
    """
    Specify strictly increasing time limits in seconds from the first shutdown request.

    Args:
        configuration: Time allowed before the configuration cut-off.
        cleanup: Time allowed before the shared clean-up deadline.
        final: Time allowed before the final process deadline.
    """

    configuration: float
    cleanup: float
    final: float

    def __post_init__(self) -> None:
        """
        Reject policies that cannot provide three distinct, finite deadlines.
        """
        if not 0 < self.configuration < self.cleanup < self.final or not math.isfinite(self.final):
            raise ValueError('Shutdown deadlines must be positive, finite and strictly ordered')


class RuntimeSupervisor:
    """
    A RuntimeSupervisor coordinates one Solala run from startup through shutdown.

    In particular a RuntimeSupervisor ensures certain checkpoints and milestones
    are reached and recorded in the required sequence for startup and shutdown.

    Startup: RuntimeSupervisor starts the control loop, applies control settings
    through the control package, starts any supplied database service, and reaches
    a startup checkpoint. That checkpoint enables settings persistence and opens
    operator writes if shutdown has yet to begin.

    Shutdown: RuntimeSupervisor acts on the first shutdown request and lets later
    callers join the same shutdown task. It closes admission to new work and gives
    work already in progress time to finish. At the configuration cut-off, it seals
    configuration and stops register catalogue publication. Delegate retirement can
    still withdraw entries, and active register transactions can finish.

    Deadlines: RuntimeSupervisor coordinates a shared clean-up deadline and arms a
    process watchdog when the launcher supplies one. Accepted settings saves can
    continue beyond the clean-up deadline.

    The code that launches a Solala run owns its RuntimeSupervisor.

    Example:
    ```
    async def main() -> None:
        runtime = RuntimeSupervisor()
        runtime.start()
        try:
            await runtime.wait_started()
        finally:
            await runtime.close()
        runtime.check_result()

    asyncio.run(main())
    ```
    """

    def __init__(
            self,
            *,
            database_service: DatabaseService | None = None,
            watchdog: ProcessShutdownWatchdog | None = None,
            on_shutdown: Callable[[], None] | None = None,
    ) -> None:
        """
        Create a supervisor for one Solala run.

        The shutdown callback lets the launcher stop serving when runtime
        shutdown starts. The launcher retains ownership of the watchdog
        after runner teardown.

        Args:
            database_service: Optional database service for this run.
            watchdog: Optional watchdog for enforcing the final process deadline.
            on_shutdown: Callback invoked when shutdown begins.
        """
        self._database_service = database_service
        self._watchdog = watchdog
        self._deadlines = _ShutdownDeadlines(
            Constants.SHUTDOWN_CONFIGURATION_TIMEOUT.total_seconds(),
            Constants.MAX_SHUTDOWN_TIMEOUT.total_seconds(),
            Constants.SHUTDOWN_FINAL_TIMEOUT.total_seconds(),
        )
        self._clock = asyncio.get_running_loop().time
        self._on_shutdown = on_shutdown
        self._startup_task: asyncio.Task[None] | None = None
        self._control_task: asyncio.Task[None] | None = None
        self._shutdown_task: asyncio.Task[None] | None = None
        self._control_started = asyncio.Event()
        self._stopping = asyncio.Event()
        self._cancelled_for_shutdown: set[asyncio.Task[None]] = set()
        self._opening_database = False
        self._cutoff_reached = False
        self._start_after: asyncio.Event | None = None
        self._cleanup_deadline: float | None = None

    def start(
            self,
            settings_path: Path | str | None = None,
            settings: Settings | None = None,
            force_settings: bool = False,
            *,
            database: DatabaseConnection | None = None,
            recording: bool = True,
            ready: asyncio.Event | None = None,
            start_after: asyncio.Event | None = None,
    ) -> None:
        """
        This is called as the first action in a Solala run.

        Keeps operator changes disabled until the startup checkpoint is reached.
        Schedules the startup configuration attempt (from `settings_path` and `settings`).

        Call once on the owning event loop. The database service starts
        only after the control settings attempt and while startup still
        admits resource opening. A launcher can defer startup settings until
        a listener is bound by supplying a start_after event.

        Args:
            settings_path: Path to the saved control settings file.
            settings: Supplied control settings used when saved settings are unavailable or overridden.
            force_settings: Whether supplied settings override saved settings.
            database: Connection settings for an optional database startup attempt.
            recording: Whether the database service records measurements.
            ready: Event to set after the startup checkpoint.
            start_after: Event that must be set before startup settings are applied.
        """
        if self._startup_task is not None:
            raise RuntimeError('A runtime supervisor can only start one run')
        if database is not None and self._database_service is None:
            raise ValueError('Database settings require a database service')
        path = Path(settings_path) if settings_path is not None else None
        control.prepare_run(self.request_shutdown)
        self._start_after = start_after
        startup = asyncio.create_task(self._startup(path, settings, force_settings, database, recording, ready))
        self._startup_task = startup
        startup.add_done_callback(self._startup_finished)

    async def wait_control_started(self) -> bool:
        """
        Wait for the control loop to start before opening a read-only listener.

        Call after start(). The launcher releases its startup settings barrier after binding.

        Returns:
            Whether the control loop started and shutdown has yet to begin.
        """
        assert self._startup_task is not None
        await self._control_started.wait()
        running = self._control_task
        return running is not None and not running.done() and not self._stopping.is_set()

    async def wait_started(self) -> None:
        """
        Wait for startup and the startup checkpoint, without cancelling the startup task.
        """
        task = self._startup_task
        assert task is not None
        await asyncio.shield(task)

    @property
    def shutdown_requested(self) -> bool:
        """
        Report whether the supervisor has accepted a shutdown request.
        """
        return self._stopping.is_set()

    def request_shutdown(self) -> None:
        """
        Close new work admission and establish all deadlines once, without awaiting.
        """
        if self._stopping.is_set():
            return
        startup = self._startup_task
        assert startup is not None
        started = self._clock()
        signal_started = None if self._watchdog is None else self._watchdog.signal_started_at
        if signal_started is not None:
            started -= monotonic() - signal_started
        self._stopping.set()
        cutoff = started + self._deadlines.configuration
        cleanup_deadline = started + self._deadlines.cleanup
        self._cleanup_deadline = cleanup_deadline
        if self._watchdog is not None and signal_started is None:
            self._watchdog.arm(max(0.0, started + self._deadlines.final - self._clock()))
        configuration = control.close_shutdown_admission(configuration_deadline=cutoff)
        if self._start_after is not None and not self._start_after.is_set() and not startup.cancelling():
            if startup.cancel():
                self._cancelled_for_shutdown.add(startup)
        if self._database_service is not None:
            self._database_service.quiesce(configuration_deadline=cutoff)
        self._shutdown_task = asyncio.create_task(self._shutdown(
            cutoff, cleanup_deadline, configuration,
        ))
        LOGGER.info('Shutdown accepted')
        if self._on_shutdown is not None:
            self._on_shutdown()

    def cleanup_time_remaining(self) -> float:
        """
        Return the remaining shared clean-up time after shutdown has started.
        """
        deadline = self._cleanup_deadline
        assert deadline is not None
        return max(0.0, deadline - self._clock())

    async def close(self) -> None:
        """
        Request shutdown and join the same task even if this waiter is cancelled.
        """
        self.request_shutdown()
        task = self._shutdown_task
        assert task is not None
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
        task.result()
        if cancelled:
            raise asyncio.CancelledError

    async def wait(self) -> None:
        """
        Wait for shutdown, or initiate it on caller cancellation, then report runtime failure.
        """
        try:
            await self._stopping.wait()
        finally:
            try:
                await self.close()
            except BaseException as cleanup_error:
                try:
                    self.check_result()
                except BaseException:
                    LOGGER.error('Runtime clean-up failed while handling an earlier failure', exc_info=cleanup_error)
                    raise
                raise
        self.check_result()

    def check_result(self) -> None:
        """
        Propagate a completed startup or control failure after the launcher closes the run.
        """
        for task in (self._startup_task, self._control_task):
            if task is not None and task.done() and not (task.cancelled() and task in self._cancelled_for_shutdown):
                task.result()

    async def _startup(
            self,
            path: Path | None,
            settings: Settings | None,
            force_settings: bool,
            database: DatabaseConnection | None,
            recording: bool,
            ready: asyncio.Event | None,
    ) -> None:
        """
        Apply control settings, start the supplied services, and reach the checkpoint.

        Args:
            path: Saved control settings path, if configured.
            settings: Supplied control settings, if any.
            force_settings: Whether supplied settings override saved settings.
            database: Connection settings for the database startup attempt, if any.
            recording: Whether to record measurements.
            ready: Event to set after the startup checkpoint, if supplied.
        """
        try:
            if self._startup_task is None:
                # An eager task must let start() register it before it can request shutdown.
                await asyncio.sleep(0)
            await control.initialize_control()
            if not self._stopping.is_set():
                running = asyncio.create_task(self._run_control_loop())
                self._control_task = running
                running.add_done_callback(self._control_finished)
                await self._control_started.wait()
                if running.done():
                    self.request_shutdown()
            if self._start_after is not None:
                await self._start_after.wait()
            await control.apply_startup_settings(path, settings, force_settings)
            service = self._database_service
            if not self._stopping.is_set() and service is not None and database is not None:
                self._opening_database = True
                try:
                    await service.start(database, recording=recording)
                finally:
                    self._opening_database = False
            if self._cutoff_reached:
                raise asyncio.CancelledError('Startup missed the configuration cut-off')
            await control.complete_startup_checkpoint()
        except ConfigurationDeadlineExpired:
            task = asyncio.current_task()
            assert task is not None
            self._cancelled_for_shutdown.add(task)
            raise
        if ready is not None:
            ready.set()

    async def _run_control_loop(self) -> None:
        """
        Enter the control loop and release its startup barrier on the owning loop.

        Treat a configuration deadline as expected shutdown.
        """
        self._control_started.set()
        try:
            await control.run_control_loop()
        except ConfigurationDeadlineExpired:
            task = asyncio.current_task()
            assert task is not None
            self._cancelled_for_shutdown.add(task)
            if not self._cutoff_reached:
                LOGGER.critical(_CONTROL_STEP_OVERRUN)
            raise

    def _startup_finished(self, task: asyncio.Task[None]) -> None:
        """
        Initiate shutdown when startup itself fails or is cancelled.

        Args:
            task: Completed startup task.
        """
        if task.cancelled() or task.exception() is not None:
            self.request_shutdown()
        self._control_started.set()

    def _control_finished(self, task: asyncio.Task[None]) -> None:
        """
        Initiate shutdown on control loop exit and observe any failure.

        Args:
            task: Completed control loop task.
        """
        if not task.cancelled():
            task.exception()
        self.request_shutdown()

    async def _shutdown(
            self,
            cutoff: float,
            cleanup_deadline: float,
            configuration: tuple[asyncio.Future[None], ...],
    ) -> None:
        """
        Seal configuration before cancelling overdue tasks and drain services to one deadline.

        Args:
            cutoff: Absolute time for the configuration cut-off.
            cleanup_deadline: Absolute time for the shared clean-up deadline.
            configuration: Completion signals for configuration work eligible to finish.
        """
        startup = self._startup_task
        assert startup is not None
        owned_tasks = (startup,) if self._control_task is None else (startup, self._control_task)
        cleanup: dict[asyncio.Task[None], tuple[str, Callable[[], None]]] = {}
        service = self._database_service
        database_cleanup = None
        if service is not None and not self._opening_database:
            database_cleanup = asyncio.create_task(service.close())

        step = control.active_control_step()
        remaining = cutoff - self._clock()
        if remaining > 0:
            eligible = (*configuration, startup) if step is None else (*configuration, startup, step)
            await asyncio.wait(eligible, timeout=remaining)
        self._cutoff_reached = True
        pending = tuple(task for task in owned_tasks if not task.done() and not task.cancelling())
        self._cancelled_for_shutdown.update(pending)
        control.reach_configuration_cutoff()
        if service is not None:
            service.reach_configuration_cutoff()
        if step is not None and not step.done():
            LOGGER.critical(_CONTROL_STEP_OVERRUN)
        for task in pending:
            if not task.cancelling():
                task.cancel()

        if service is not None:
            if database_cleanup is None:
                database_cleanup = asyncio.create_task(service.close())
            cleanup[database_cleanup] = ('Database', service.cancel_cleanup)
        cleanup[asyncio.create_task(control.close_delegates())] = ('Delegate', control.cancel_delegate_cleanup)
        persistence = asyncio.create_task(control.drain_shutdown_settings())
        try:
            _, unfinished = await asyncio.wait(
                (*cleanup, *owned_tasks), timeout=max(0.0, cleanup_deadline - self._clock()),
            )
            for task in unfinished:
                task.add_done_callback(self._report_late_cleanup)
                if task in cleanup:
                    name, cancel_cleanup = cleanup[task]
                    LOGGER.error(f'{name} clean-up exceeded the shared clean-up deadline')
                    cancel_cleanup()
                    task.cancel()
                else:
                    name = 'Control loop' if task is self._control_task else 'Startup'
                    LOGGER.error(f'{name} exceeded the shared clean-up deadline')
            results = await asyncio.gather(
                *(task for task in cleanup if task not in unfinished), return_exceptions=True,
            )
            failures = [result for result in results if isinstance(result, BaseException)]
            if len(failures) == 1:
                raise failures[0]
            if failures:
                raise BaseExceptionGroup('Runtime clean-up failed', failures)
        finally:
            try:
                await persistence
            finally:
                self._release_when_finished(owned_tasks)

    @staticmethod
    def _release_when_finished(tasks: tuple[asyncio.Task[None], ...]) -> None:
        """
        Keep the run attached until late startup and control work exits.

        Args:
            tasks: Startup and control loop tasks owned by this run.
        """
        pending = {task for task in tasks if not task.done()}
        if not pending:
            control.release_run()
            return

        def remove_finished(task: asyncio.Task[None]) -> None:
            """
            Release the control state once the last owned task has finished.

            Args:
                task: Owned task that just finished.
            """
            pending.remove(task)
            if not pending:
                control.release_run()

        for task in pending:
            task.add_done_callback(remove_finished)

    @staticmethod
    def _report_late_cleanup(task: asyncio.Task[None]) -> None:
        """
        Observe a failure after the shared deadline releases the shutdown waiter.

        Args:
            task: Clean-up task that finished after the shared deadline.
        """
        if not task.cancelled() and (error := task.exception()) is not None:
            LOGGER.error('Clean-up failed after its deadline', exc_info=error)
