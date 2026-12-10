"""
Exercise database pool opening, reservations, and shutdown.
"""

import asyncio
import unittest
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from unittest.mock import AsyncMock, Mock, patch

from solala.database.config import DatabaseConnection
from solala.database.database_service import DatabaseService
from solala.database.solala_database import SolalaDatabase
from solala.database.solala_database_connections import SolalaDatabaseConnections


class DatabaseConnectionLifecycleTests(unittest.IsolatedAsyncioTestCase):
    """
    Verify graceful database pool shutdown without a PostgreSQL server.
    """

    def setUp(self) -> None:
        """
        Create a pool with a controllable checkout and an observable return.
        """
        self.pool = SolalaDatabaseConnections(role='test', password='test')
        self.pool.open = AsyncMock()
        self.pool._pool.close = AsyncMock()
        self.acquiring = asyncio.Event()
        self.allow_acquisition = asyncio.Event()
        self.returned = asyncio.Event()

        @asynccontextmanager
        async def connection(*, timeout: float | None = None) -> AsyncIterator[AsyncMock]:
            """
            Signal when checkout starts and wait until the test permits acquisition.
            """
            self.acquiring.set()
            await self.allow_acquisition.wait()
            conn = AsyncMock()
            try:
                yield conn
            finally:
                self.returned.set()

        self.pool._pool.connection = connection

    @asynccontextmanager
    async def _borrow(self):
        async with self.pool.reserve_database() as db:
            yield db

    async def _start_borrower(self):
        entered = asyncio.Event()
        release = asyncio.Event()

        async def borrower():
            async with self._borrow():
                entered.set()
                await release.wait()

        task = asyncio.create_task(borrower())
        await self.acquiring.wait()
        return task, entered, release

    async def test_reservation_releases_itself(self) -> None:
        self.allow_acquisition.set()
        async with self.pool.reserve_database():
            self.assertEqual(self.pool._active_requests, 1)
        self.assertEqual(self.pool._active_requests, 0)
        await asyncio.wait_for(self.pool.close(), 2)

    async def test_unused_reservation_can_be_released(self) -> None:
        reservation = self.pool.reserve_database()
        reservation.release()
        reservation.release()
        self.assertEqual(self.pool._active_requests, 0)
        await asyncio.wait_for(self.pool.close(), 2)

    async def test_reservation_cannot_be_reentered(self) -> None:
        self.allow_acquisition.set()
        reservation = self.pool.reserve_database()
        async with reservation:
            pass
        with self.assertRaises(RuntimeError):
            async with reservation:
                pass

    async def test_close_waits_for_active_request(self) -> None:
        task, entered, release = await self._start_borrower()
        self.allow_acquisition.set()
        await entered.wait()
        closing = asyncio.create_task(self.pool.close())
        await asyncio.sleep(0)
        self.pool._pool.close.assert_not_awaited()
        release.set()
        await task
        await closing
        self.pool._pool.close.assert_awaited_once()

    async def test_close_rejects_new_borrowers(self) -> None:
        task, entered, release = await self._start_borrower()
        self.allow_acquisition.set()
        await entered.wait()
        closing = asyncio.create_task(self.pool.close())
        await asyncio.sleep(0)
        with self.assertRaises(ConnectionError):
            async with self._borrow():
                pass
        release.set()
        await task
        await closing

    async def test_cancelled_request_allows_close(self) -> None:
        task, _, _ = await self._start_borrower()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await self.pool.close()
        self.pool._pool.close.assert_awaited_once()

    async def test_service_deadline_preserves_pool_close_after_accepted_read(self) -> None:
        # Keep the reservation drain and close waiter alive across the clean-up deadline.
        stopping = asyncio.Event()
        reading_started = asyncio.Event()
        cancelled = asyncio.Event()
        release_read = asyncio.Event()
        begin_close = self.pool.begin_close

        def stop_admission() -> None:
            """
            Signal that the database service has stopped accepting reservations.
            """
            begin_close()
            stopping.set()

        async def close_pool() -> None:
            """
            Check that the pool releases its connections after the reservation returns.
            """
            self.assertTrue(self.returned.is_set())

        async def read(_day: date) -> tuple[()]:
            """
            Retain an acquired connection while handling deadline cancellation.
            """
            reading_started.set()
            try:
                await release_read.wait()
            except asyncio.CancelledError:
                cancelled.set()
                await release_read.wait()
                raise
            return ()

        self.allow_acquisition.set()
        self.pool._pool.close.side_effect = close_pool
        service = DatabaseService(AsyncMock(), report_failure=Mock())
        with (
            patch('solala.database.database_service.SolalaDatabaseConnections', return_value=self.pool),
            patch.object(self.pool, 'begin_close', side_effect=stop_admission),
            patch.object(SolalaDatabase, 'get_measurements', side_effect=read),
        ):
            await service.start(DatabaseConnection(role='test', password='test'), recording=False)
            reading = asyncio.create_task(service.measurements(date.today()))
            await asyncio.wait_for(reading_started.wait(), 2)
            closing = asyncio.create_task(service.close())
            try:
                await asyncio.wait_for(stopping.wait(), 2)
                service.cancel_cleanup()
                await asyncio.wait_for(cancelled.wait(), 2)
                self.pool._pool.close.assert_not_awaited()
            finally:
                release_read.set()
                with self.assertRaises(asyncio.CancelledError):
                    await reading
                await asyncio.wait_for(closing, 2)
        self.pool._pool.close.assert_awaited_once_with()

    async def test_close_waits_during_acquisition(self) -> None:
        task, entered, release = await self._start_borrower()
        closing = asyncio.create_task(self.pool.close())
        await asyncio.sleep(0)
        self.pool._pool.close.assert_not_awaited()
        self.allow_acquisition.set()
        await entered.wait()
        release.set()
        await task
        await closing
        self.assertTrue(self.returned.is_set())
        self.pool._pool.close.assert_awaited_once()

    async def test_close_waits_for_cancelled_connection_cleanup(self) -> None:
        # Closing must wait until connection cleanup completes after cancellation.
        cleanup_started = asyncio.Event()
        allow_cleanup = asyncio.Event()
        cleanup_finished = asyncio.Event()

        @asynccontextmanager
        async def connection(*, timeout: float | None = None) -> AsyncIterator[AsyncMock]:
            """
            Hold the database connection return until the test releases it.
            """
            conn = AsyncMock()
            try:
                yield conn
            finally:
                cleanup_started.set()
                try:
                    await allow_cleanup.wait()
                except asyncio.CancelledError:
                    # Model a pool return that handles cancellation and completes.
                    await allow_cleanup.wait()
                finally:
                    cleanup_finished.set()

        self.pool._pool.connection = connection

        async def borrower():
            async with self.pool.reserve_database():
                pass

        task = asyncio.create_task(borrower())
        await asyncio.wait_for(cleanup_started.wait(), 2)
        closing = asyncio.create_task(self.pool.close())
        await asyncio.sleep(0)
        task.cancel()
        try:
            await asyncio.sleep(0)
            self.pool._pool.close.assert_not_awaited()
            self.assertFalse(cleanup_finished.is_set())
        finally:
            allow_cleanup.set()
            await asyncio.gather(task, return_exceptions=True)
            await asyncio.wait_for(closing, 2)
        self.assertTrue(cleanup_finished.is_set())
        self.pool._pool.close.assert_awaited_once()

    async def test_interrupted_return_leaves_pool_close_unconfirmed(self) -> None:
        # Retain a reservation when cancellation interrupts the pool handback.
        returning = asyncio.Event()

        @asynccontextmanager
        async def connection(*, timeout: float | None = None) -> AsyncIterator[AsyncMock]:
            """
            Suspend during handback without confirming return.
            """
            yield AsyncMock()
            returning.set()
            await asyncio.Future()

        self.pool._pool.connection = connection

        async def borrower() -> None:
            """
            Acquire a connection and start returning it.
            """
            async with self.pool.reserve_database():
                pass

        async with asyncio.timeout(2):
            task = asyncio.create_task(borrower())
            await returning.wait()
            closing = asyncio.create_task(self.pool.close())
            self.pool._pool.close.assert_not_awaited()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            with self.assertRaisesRegex(RuntimeError, 'Database connection return was not confirmed') as raised:
                await closing
        self.assertIsInstance(raised.exception.__cause__, asyncio.CancelledError)
        self.assertEqual(self.pool._active_requests, 1)
        self.pool._pool.close.assert_not_awaited()

    async def test_concurrent_closes_close_pool_once(self) -> None:
        await asyncio.gather(self.pool.close(), self.pool.close())
        self.pool._pool.close.assert_awaited_once()
