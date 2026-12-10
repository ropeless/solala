"""
Manage database reservations and connection pool lifetime.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from types import TracebackType
from typing import Self
from urllib.parse import quote_plus

from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from solala.constants import DEFAULT_DB_HOST, DEFAULT_DB_NAME, DEFAULT_DB_PORT
from solala.database.solala_database import SolalaDatabase
from solala.utils.json_extras import JSONDict


def make_connection_string(
        role: str,
        password: str,
        host: str,
        port: int,
        database_name: str | None = None,
) -> str:
    """
    Build a PostgreSQL connection URI with encoded credentials.

    Args:
        role: Database username.
        password: Database user password.
        host: Database server hostname or IP address.
        port: Database server port.
        database_name: Database name, or None to omit it from the URI.

    Returns:
        PostgreSQL connection URI.
    """
    safe_role = quote_plus(role)
    safe_password = quote_plus(password)
    db_path = f'/{database_name}' if database_name else ''
    return f'postgresql://{safe_role}:{safe_password}@{host}:{port}{db_path}'


class _DatabaseReservation:
    """
    Own a single-use database reservation and its connection context.
    """

    def __init__(
            self,
            pool: SolalaDatabaseConnections,
            commit_on_close: bool,
            timeout: float | None,
    ) -> None:
        """
        Set up a reservation for one checkout and its eventual return.
        """
        self._pool = pool
        # noinspection PyProtectedMember
        self._context = pool._borrow_database(commit_on_close, timeout, self.release)
        self._entered = False
        self._released = False

    def release(self) -> None:
        """
        Release this reservation exactly once, including when unused.

        Callers must not release an entered reservation before its context
        manager confirms return: doing so would allow pool shutdown while
        a connection is still in use. A confirmed return releases it automatically.

        Use this method to abandon an unused reservation. For an entered
        reservation, let the connection context handle release.
        """
        if not self._released:
            self._released = True
            # noinspection PyProtectedMember
            self._pool._release_request()

    async def __aenter__(self) -> SolalaDatabase:
        """
        Check out the database connection for this single-use reservation.
        """
        if self._entered or self._released:
            raise RuntimeError('Database reservation cannot be reused')
        self._entered = True
        return await self._context.__aenter__()

    async def __aexit__(
            self,
            exc_type: type[BaseException] | None,
            exc_value: BaseException | None,
            traceback: TracebackType | None,
    ) -> bool | None:
        """
        Finalize the transaction and attempt to return the reserved connection.
        """
        return await self._context.__aexit__(exc_type, exc_value, traceback)


class SolalaDatabaseConnections:
    """
    Manage a pool of asynchronous connections to the Solala database.

    Use the pool as an asynchronous context manager to open and close it.
    Individual database wrappers are borrowed through `reserve_database()`.

    Example:
        async with SolalaDatabaseConnections(...) as pool:
            async with pool.reserve_database() as db:
                # Use the database.
    """

    def __init__(
            self,
            role: str,
            password: str,
            host: str = DEFAULT_DB_HOST,
            port: int = DEFAULT_DB_PORT,
            database_name: str = DEFAULT_DB_NAME,
            min_pool_size: int = 2,
            max_pool_size: int = 8,
    ) -> None:
        """
        Configure the connection pool without opening it.

        Args:
            role: Database username.
            password: Database password.
            host: Database server host.
            port: Database server port.
            database_name: Database name.
            min_pool_size: Minimum number of pooled connections.
            max_pool_size: Maximum number of pooled connections.
        """
        connection_string = make_connection_string(
            role=role,
            password=password,
            host=host,
            port=port,
            database_name=database_name,
        )
        self._pool = AsyncConnectionPool(
            conninfo=connection_string,
            min_size=min_pool_size,
            max_size=max_pool_size,
            open=False,
        )
        self._active_requests = 0
        self._return_failure: BaseException | None = None
        self._closing = False
        self._closed = False
        self._drained = asyncio.Event()
        self._drained.set()
        self._close_lock = asyncio.Lock()
        self._connection_info: JSONDict = {
            'role': role,
            'host': host,
            'port': port,
            'database_name': database_name,
            'min_pool_size': min_pool_size,
            'max_pool_size': max_pool_size,
        }

    def get_connection_info(self) -> JSONDict:
        """
        Report the database connection and pool configuration.

        Returns:
            Connection role, host, port, database name, and pool size limits.
        """
        return self._connection_info

    def reserve_database(
            self,
            commit_on_close: bool = True,
            timeout: float | None = None,
    ) -> _DatabaseReservation:
        """
        Register a request synchronously and return its owning context manager.

        The caller must enter the reservation or call release() if unused.
        """
        if self._closing:
            raise ConnectionError('Database pool is closing')
        self._active_requests += 1
        self._drained.clear()
        return _DatabaseReservation(self, commit_on_close, timeout)

    def _release_request(self) -> None:
        """
        Finish a reservation after connection clean-up.
        """
        self._active_requests -= 1
        if self._active_requests == 0:
            self._drained.set()

    @asynccontextmanager
    async def _borrow_database(
            self,
            commit_on_close: bool,
            timeout: float | None,
            release: Callable[[], None],
    ) -> AsyncIterator[SolalaDatabase]:
        """
        Borrow and return a connection, confirming release after the pool accepts it.

        If checkout fails, release the reservation without a connection.
        If return is interrupted, keep the reservation and prevent pool
        close because the connection's ownership is unconfirmed.
        """
        try:
            await self.open(wait=False)
            connection = self._pool.connection(timeout=timeout)
            conn = await connection.__aenter__()
        except BaseException:
            release()
            raise

        try:
            db = SolalaDatabase(conn)
            try:
                yield db
                if commit_on_close:
                    await conn.commit()
                else:
                    await conn.rollback()
            finally:
                # noinspection PyProtectedMember
                db._take_connection()
        except BaseException as error:
            if not await self._return_connection(connection, release, error):
                raise
        else:
            await self._return_connection(connection, release, None)

    async def _return_connection(
            self,
            connection: AbstractAsyncContextManager[AsyncConnection],
            release: Callable[[], None],
            error: BaseException | None,
    ) -> bool | None:
        """
        Complete the pool handback before clearing its reservation.

        Pass the execution error through the pool's normal rollback path.
        A returned context exit confirms the handback even if it leaves the
        execution error to propagate. An interrupted exit leaves it unconfirmed.
        """
        try:
            suppressed = await connection.__aexit__(
                type(error) if error is not None else None,
                error,
                error.__traceback__ if error is not None else None,
            )
        except BaseException as return_error:
            self._closing = True
            if self._return_failure is None:
                self._return_failure = return_error
            self._drained.set()
            raise
        release()
        return suppressed

    def get_stats(self) -> dict[str, int]:
        """
        Return the underlying connection pool's statistics.

        Returns:
            Pool statistics keyed by metric name.
        """
        return self._pool.get_stats()

    async def open(self, wait: bool = False, timeout: float = 30.0) -> None:
        """
        Open the connection pool.

        Args:
            wait: Whether to wait for the minimum pool size to be ready.
            timeout: Maximum wait time in seconds when `wait` is True.
        """
        await self._pool.open(wait=wait, timeout=timeout)

    def begin_close(self) -> None:
        """
        Reject new reservations before the pool is detached from shared state.
        """
        self._closing = True

    async def wait_drained(self) -> None:
        """
        Wait for accepted reservations to return their connections.

        Call begin_close() before waiting. An unconfirmed return prevents
        close and reports the error to the pool owner.
        """
        await self._drained.wait()
        if self._return_failure is not None:
            raise RuntimeError('Database connection return was not confirmed') from self._return_failure

    async def close(self) -> None:
        """
        Close the connection pool and release its connections.
        """
        async with self._close_lock:
            if self._closed:
                return
            self._closing = True
            await self.wait_drained()
            await self._pool.close()
            self._closed = True

    async def __aenter__(self) -> Self:
        await self.open(wait=True)
        return self

    async def __aexit__(
            self,
            exc_type: type[BaseException] | None,
            exc_value: BaseException | None,
            traceback: TracebackType | None,
    ) -> None:
        await self.close()
