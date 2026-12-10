"""
Verify database health reporting during success, failure, and recovery.
"""

import asyncio
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock, create_autospec, patch

from solala.database.config import DatabaseConnection
from solala.database.database_service import DatabaseService
from solala.database.solala_database_connections import SolalaDatabaseConnections


class DatabaseHealthTestCase(unittest.IsolatedAsyncioTestCase):

    async def test_failed_recordings_report_health_and_success_clears_it(self) -> None:
        completed = asyncio.Event()
        outcomes: list[str | None] = []

        def report(message: str | None) -> None:
            outcomes.append(message)
            if message is None:
                completed.set()

        source = AsyncMock()
        database_service = DatabaseService(source, report_failure=report)
        self.addAsyncCleanup(database_service.close)
        pool = create_autospec(SolalaDatabaseConnections, instance=True)
        database = pool.reserve_database.return_value.__aenter__.return_value
        database.insert_measurement = AsyncMock(side_effect=[ConnectionError('offline'), ConnectionError('offline'), None])
        start = datetime(2026, 12, 2, tzinfo=UTC)
        timestamps = iter(start + timedelta(minutes=10 * index) for index in range(20))
        with (
            patch('solala.database.database_service.SolalaDatabaseConnections', return_value=pool),
            patch('solala.database.database_service.LOGGER'),
            patch('solala.database.database_service.now', side_effect=lambda: next(timestamps)),
        ):
            await database_service.start(DatabaseConnection(role='test', password='test'), recording=True)
            await asyncio.wait_for(completed.wait(), 2)
            await database_service.close()
        self.assertEqual(outcomes, ['Database measurement could not be saved'] * 2 + [None])

    async def test_read_only_start_does_not_report_recording_recovery(self) -> None:
        report = Mock()
        database_service = DatabaseService(AsyncMock(), report_failure=report)
        self.addAsyncCleanup(database_service.close)
        pool = create_autospec(SolalaDatabaseConnections, instance=True)
        with patch('solala.database.database_service.SolalaDatabaseConnections', return_value=pool):
            await database_service.start(DatabaseConnection(role='test', password='test'), recording=False)
            await database_service.close()
        report.assert_not_called()
