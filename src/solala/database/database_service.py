"""
Own the database connection, database loop, and measurement queries.
"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import AbstractContextManager, asynccontextmanager
from datetime import date, datetime
from functools import partial

from psycopg import DatabaseError
from psycopg_pool import PoolTimeout

from solala.constants import Constants
from solala.database.config import DatabaseConnection
from solala.database.measurement import Measurement
from solala.database.solala_database import SolalaDatabase
from solala.database.solala_database_connections import SolalaDatabaseConnections
from solala.logger import Log
from solala.runtime.resource_lifecycle import (
    CancellationReason, CloseScope, DrainScope, LifecyclePhase, PreparationScope, ReleaseObligationId, ReleaseStatus,
    ResourceLifecycle,
)
from solala.utils.change_listener import ChangeListener, dispatch_change, schedule_change_listener
from solala.utils.json_extras import JSONDict
from solala.utils.time_extras import now

_POOL = ReleaseObligationId(0)

log = Log('[database] ')  # prefix for log messages


class DatabaseService:
    """
    Own one optional database pool on the application's event loop.
    """

    def __init__(
            self,
            collect: Callable[[datetime], Awaitable[Measurement]],
            *,
            report_failure: Callable[[str | None], None],
    ) -> None:
        """
        Initialise a service with no database connection or recording task.

        Args:
            collect: Collect a measurement for the supplied timestamp.
            report_failure: Report an operator-facing database error or clear it with None.
        """
        self._collect = collect
        self._report_failure = report_failure
        self._pool: SolalaDatabaseConnections | None = None
        self._configuration_deadline: float | None = None
        self._lifecycle = ResourceLifecycle('database pool', requests_allowed=self._before_configuration_cutoff)
        self._measurement_database_listeners: list[ChangeListener] = []
        self._database_availability_listeners: list[ChangeListener] = []
        self._published_availability = False

    @property
    def available(self) -> bool:
        """
        Report whether the service currently admits database reads.
        """
        return self._pool is not None and self._lifecycle.can_admit_requests()

    def connection_info(self) -> JSONDict:
        """
        Return the effective pool configuration without credentials.
        """
        pool = self._pool
        return pool.get_connection_info() if pool is not None and self.available else {'connection': 'disconnected'}

    async def start(self, settings: DatabaseConnection, *, recording: bool) -> None:
        """
        Open an optional database pool independently of live control.
        """
        if self._lifecycle.status().phase is LifecyclePhase.RELEASED and not self._lifecycle.shutdown_requested:
            self._lifecycle = ResourceLifecycle('database pool', requests_allowed=self._before_configuration_cutoff)
        await self._lifecycle.open_resource(
            partial(self._prepare_pool, settings, recording),
            self._close_pool,
            revoke_admission=self._revoke_pool_admission,
            drain=self._drain_pool,
            on_accept=self._publish_database_availability,
            on_failure=self._report_startup_failure,
        )

    def _report_startup_failure(self, error: BaseException) -> None:
        """
        Degrade history independently of control startup.
        """
        log.error('Database startup failed', exc_info=error)
        self._report_failure('History is unavailable')

    async def _prepare_pool(
            self,
            settings: DatabaseConnection,
            recording: bool,
            context: AbstractContextManager[PreparationScope],
    ) -> None:
        """
        Register the pool before opening it and gate recording on acceptance.
        """
        with context as scope:
            pool = SolalaDatabaseConnections(
                role=settings.role,
                password=settings.password,
                host=settings.host,
                port=settings.port,
                database_name=settings.database_name,
                min_pool_size=settings.min_pool_size,
                max_pool_size=settings.max_pool_size,
            )
            self._pool = pool
            scope.add_close_obligation(_POOL)
            if self._lifecycle.shutdown_requested:
                pool.begin_close()
                scope.withdraw(CancellationReason.SHUTDOWN)
            await pool.open(wait=True)
            if recording:
                scope.start_worker(self._database_loop, name='Database recording')

    def _revoke_pool_admission(self) -> None:
        """
        Seal reservations while leaving admitted work with the pool.
        """
        try:
            if self._pool is not None:
                self._pool.begin_close()
        finally:
            self._publish_database_availability()

    async def _drain_pool(self, context: DrainScope) -> None:
        """
        Leave an admitted insert and read reservations to drain before close.
        """
        with context as scope:
            pool = self._pool
            assert pool is not None
            await pool.wait_drained()
            scope.confirm()

    async def _close_pool(self, context: CloseScope) -> None:
        """
        Close a drained pool once and retain any unresolved close obligation.
        """
        with context as scope:
            pool = self._pool
            assert pool is not None
            scope.record_release(_POOL, ReleaseStatus.UNCONFIRMED)
            await pool.close()
            scope.record_release(_POOL, ReleaseStatus.CONFIRMED)
            self._pool = None

    async def measurements(self, day: date) -> Sequence[Measurement]:
        """
        Return a day's measurements or an empty sequence when the database is unavailable.
        """
        pool = self._pool
        if pool is None or not self.available:
            return ()
        try:
            return await self._run_database_request(pool, lambda database: database.get_measurements(day))
        except (DatabaseError, ConnectionError, PoolTimeout, OSError):
            log.exception('Could not query measurements')
            return ()

    async def add_measurement_database_listener(self, listener: ChangeListener) -> None:
        """
        Register a measurement database listener on the owning event loop.
        """
        self._add_listener(listener, self._measurement_database_listeners)

    async def remove_measurement_database_listener(self, listener: ChangeListener) -> None:
        """
        Remove a measurement database listener if registered.
        """
        if listener in self._measurement_database_listeners:
            self._measurement_database_listeners.remove(listener)

    async def add_database_availability_listener(self, listener: ChangeListener) -> None:
        """
        Register a database availability listener on the owning event loop.
        """
        self._add_listener(listener, self._database_availability_listeners)

    async def remove_database_availability_listener(self, listener: ChangeListener) -> None:
        """
        Remove a database availability listener if registered.
        """
        if listener in self._database_availability_listeners:
            self._database_availability_listeners.remove(listener)

    def _add_listener(self, listener: ChangeListener, listeners: list[ChangeListener]) -> None:
        """
        Register once while the database service still accepts listeners.
        """
        if listener not in listeners and not self._lifecycle.shutdown_requested:
            listeners.append(listener)

    async def _run_database_request[T](
            self,
            pool: SolalaDatabaseConnections,
            operation: Callable[[SolalaDatabase], Awaitable[T]],
    ) -> T:
        """
        Run one owned database request with its own reservation.

        The pool limits connection use. End the caller's wait independently
        of connection return, and let a transaction that reaches the cut-off
        before finalization roll back.
        """

        async def execute() -> T:
            """
            Hold the reservation until the database operation and return end.
            """
            async with self._reserve(pool) as database:
                self._require_before_configuration_cutoff()
                result = await operation(database)
                self._require_before_configuration_cutoff()
                return result

        return await self._lifecycle.run_concurrent_request(execute)

    @asynccontextmanager
    async def _reserve(self, pool: SolalaDatabaseConnections) -> AsyncIterator[SolalaDatabase]:
        """
        Mark the reservation and the start of transaction finalization.

        The provider context receives the original execution exception and
        owns commit or rollback and connection return.
        """
        with self._lifecycle.reserving() as use:
            async with pool.reserve_database() as database:
                try:
                    yield database
                finally:
                    use.begin_return()

    def _publish_database_availability(self) -> None:
        """
        Notify database availability listeners after read admission changes.

        Use the database lifecycle while reads are admitted. Queue a withdrawal
        notification outside that admission path once the lifecycle seals reads.
        """
        available = self.available
        if available == self._published_availability:
            return
        self._published_availability = available
        name = 'Database availability listener'
        if available:
            self._notify_listeners(self._database_availability_listeners, name)
        elif self._database_availability_listeners:
            asyncio.get_running_loop().call_soon(
                dispatch_change,
                tuple(self._database_availability_listeners),
                partial(schedule_change_listener, name=name),
            )

    def _notify_listeners(self, listeners: list[ChangeListener], name: str) -> None:
        """
        Schedule each registered change listener through the database lifecycle.
        """
        dispatch_change(
            listeners,
            partial(self._notify_listener, name=name),
        )

    def _notify_listener(self, listener: ChangeListener, name: str) -> None:
        """
        Schedule one change notification through the database lifecycle.

        Args:
            listener: Listener whose `update()` method will be called.
            name: Label used in log messages.
        """
        self._lifecycle.start_background(listener.update, name=name)

    async def _database_loop(self) -> None:
        """
        Collect and persist measurements until the stop signal is set.
        """
        interval = Constants.DATABASE_LOG_LOOP_TIME.total_seconds()
        while self.available:
            started = now()
            try:
                log.info('Database collecting measurement')
                measurement = await self._collect(started)
                pool = self._pool
                if pool is None or not self.available:
                    return
                await self._run_database_request(pool, lambda database: database.insert_measurement(measurement))
            except Exception:
                log.exception('Database measurement failed')
                self._report_failure('Database measurement could not be saved')
            else:
                self._report_failure(None)
                self._notify_listeners(self._measurement_database_listeners, 'Measurement database listener')

            if not self.available:
                return
            boundary = (started.timestamp() // interval + 1) * interval
            await asyncio.sleep(max(0.0, boundary - now().timestamp()))

    def quiesce(self, *, configuration_deadline: float | None = None) -> None:
        """
        Stop admitting reads and inserts while accepted requests can finish.
        """
        if self._configuration_deadline is None:
            self._configuration_deadline = configuration_deadline
        with self._lifecycle.quiescing():
            pass

    def reach_configuration_cutoff(self) -> None:
        """
        End ordinary database requests while retaining their reservations through return.
        """
        self._configuration_deadline = asyncio.get_running_loop().time()
        self._lifecycle.cancel_requests(CancellationReason.SHUTDOWN)
        self._publish_database_availability()

    def _before_configuration_cutoff(self) -> bool:
        """
        Check whether an accepted database request can still deliver its result.
        """
        deadline = self._configuration_deadline
        return deadline is None or asyncio.get_running_loop().time() < deadline

    def _require_before_configuration_cutoff(self) -> None:
        """
        Reject execution or success when a connection has outlasted the cut-off.
        """
        if not self._before_configuration_cutoff():
            raise asyncio.CancelledError('Configuration cut-off reached')

    async def close(self) -> None:
        """
        Close database access and wait for lifecycle-owned clean-up.
        """
        try:
            await self._lifecycle.close_resource()
        finally:
            self._measurement_database_listeners.clear()
            self._database_availability_listeners.clear()

    def cancel_cleanup(self) -> None:
        """
        Apply the runtime supervisor's shared clean-up deadline.
        """
        self._lifecycle.expire_cleanup()
