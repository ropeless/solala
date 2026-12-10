"""
Exercise database service requests and measurement collection.
"""

import asyncio
import math
import unittest
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from types import CoroutineType
from typing import Any
from unittest.mock import AsyncMock, Mock, create_autospec, patch

from psycopg import AsyncConnection, AsyncCursor
from pydantic import ValidationError

from solala.database.config import DatabaseConnection
from solala.database.measurement import Measurement
from solala.database.measurement_source import collect_measurement
from solala.database.database_service import DatabaseService
from solala.database.solala_database import SolalaDatabase
from solala.database.solala_database_connections import SolalaDatabaseConnections
from solala.delegates.power_controller.dummy_power_controller.dummy_power_controller import DummyPowerController
from solala.delegates.power_pricer.price import Price
from solala.delegates.solar_forecaster.solar_forecast import DailySolarForecast, SolarForecast
from solala.delegates.solar_forecaster.weather_code import WeatherCode
from solala.registers.errors import RegisterValueUnavailable
from solala.runtime.resource_lifecycle import ResourceLifecycle
from solala.server.graph_interpolator import GraphingInterpolator
from solala.settings import Settings
from solala.utils.change_listener import ChangeListener
from solala.utils.time_extras import local_time_zone


class DatabaseServiceTestCase(unittest.IsolatedAsyncioTestCase):

    """
    Exercise database service admission, requests, and shutdown.
    """
    async def asyncSetUp(self) -> None:
        self.collect = AsyncMock()
        self.report = Mock()
        self.database_service = DatabaseService(self.collect, report_failure=self.report)
        self.pool = create_autospec(SolalaDatabaseConnections, instance=True)
        self.settings = DatabaseConnection(role='database-user', password='test-password')
        factory = patch('solala.database.database_service.SolalaDatabaseConnections', return_value=self.pool)
        self.factory = factory.start()
        self.addCleanup(factory.stop)
        self.addAsyncCleanup(self.database_service.close)

    async def test_startup_failure_closes_partial_pool(self) -> None:
        self.pool.open.side_effect = OSError('offline')
        with patch('solala.database.database_service.LOGGER'):
            await self.database_service.start(self.settings, recording=True)
        self.assertFalse(self.database_service.available)
        self.assertEqual(await self.database_service.measurements(date.today()), ())
        self.pool.close.assert_awaited_once()
        self.report.assert_called_once_with('History is unavailable')
        self.collect.assert_not_awaited()

    async def test_startup_close_failure_is_reported_once(self) -> None:
        # Report failed partial-pool close during startup and consume the claim once.
        failure = OSError('partial pool close failed')
        self.pool.open.side_effect = OSError('offline')
        self.pool.close.side_effect = failure
        with (
            patch('solala.database.database_service.LOGGER'),
            patch('solala.runtime.resource_lifecycle.LOGGER') as lifecycle_logger,
        ):
            await self.database_service.start(self.settings, recording=False)
            await self.database_service.close()
            await self.database_service.close()
        lifecycle_logger.error.assert_called_once_with('Could not close the startup database pool', exc_info=failure)
        self.pool.close.assert_awaited_once_with()

    async def test_recording_start_failure_closes_partial_pool(self) -> None:
        # Keep history unavailable if the recording task cannot be started.
        loop = asyncio.get_running_loop()
        create_task = loop.create_task
        rejected_work: list[CoroutineType] = []

        def schedule(work: CoroutineType, **options: Any) -> asyncio.Task[None]:
            """
            Reject scheduling the recording loop while allowing database clean-up to run.
            """
            if work.cr_code is ResourceLifecycle._run_background_worker.__code__:
                rejected_work.append(work)
                self.addCleanup(work.close)
                raise RuntimeError('recording task could not be scheduled')
            return create_task(work, **options)

        with patch.object(loop, 'create_task', side_effect=schedule), patch('solala.database.database_service.LOGGER'):
            await self.database_service.start(self.settings, recording=True)

        self.assertFalse(self.database_service.available)
        self.assertEqual(await self.database_service.measurements(date.today()), ())
        self.pool.open.assert_awaited_once_with(wait=True)
        self.pool.close.assert_awaited_once()
        self.report.assert_called_once_with('History is unavailable')
        self.collect.assert_not_awaited()
        recording_work, = rejected_work
        self.assertIsNone(recording_work.cr_frame)

    async def test_shutdown_prevents_a_queued_database_open(self) -> None:
        # Close database startup admission before a scheduled pool open begins.
        starting = asyncio.create_task(self.database_service.start(self.settings, recording=True))
        asyncio.get_running_loop().call_soon(self.database_service.quiesce)
        await starting
        self.factory.assert_not_called()

    async def test_read_only_database_uses_local_pool_settings(self) -> None:
        database = self.pool.reserve_database.return_value.__aenter__.return_value
        database.get_measurements = AsyncMock(return_value=())
        notified = asyncio.Event()

        class Listener:
            @staticmethod
            async def update() -> None:
                notified.set()

        measurement_listener = create_autospec(ChangeListener, instance=True)
        await self.database_service.add_measurement_database_listener(measurement_listener)
        await self.database_service.add_database_availability_listener(Listener())
        await self.database_service.start(self.settings, recording=False)
        await asyncio.wait_for(notified.wait(), 2)
        self.assertTrue(self.database_service.available)
        today = date.today()
        self.assertEqual(await self.database_service.measurements(today), ())
        database.get_measurements.assert_awaited_once_with(today)
        self.pool.open.assert_awaited_once_with(wait=True)
        self.factory.assert_called_once_with(
            role='database-user', password='test-password', host=self.settings.host, port=self.settings.port,
            database_name=self.settings.database_name, min_pool_size=2, max_pool_size=8,
        )
        self.collect.assert_not_awaited()
        measurement_listener.update.assert_not_awaited()

    async def test_read_admission_changes_notify_without_a_measurement(self) -> None:
        # Notify a database availability listener when a read-only pool opens and is quiesced.
        service = self.database_service
        available: asyncio.Queue[bool] = asyncio.Queue()

        class Listener:
            @staticmethod
            async def update() -> None:
                available.put_nowait(service.available)

        await service.add_database_availability_listener(Listener())
        await service.start(self.settings, recording=False)
        self.assertTrue(await asyncio.wait_for(available.get(), 1))
        service.quiesce()
        service.quiesce()
        self.assertFalse(await asyncio.wait_for(available.get(), 1))
        await service.close()
        self.assertTrue(available.empty())
        self.collect.assert_not_awaited()

    async def test_measurement_listener_can_query_the_only_pool_connection(self) -> None:
        # Release the insert reservation before a measurement database listener reads history.
        service = self.database_service
        connection = self.pool.reserve_database.return_value.__aenter__.return_value
        only_connection = asyncio.Lock()
        history_read = asyncio.Event()
        day = date.today()
        insert_returned = asyncio.Event()

        @asynccontextmanager
        async def reserve() -> AsyncIterator[Any]:
            async with only_connection:
                yield connection
            insert_returned.set()

        self.pool.reserve_database.side_effect = reserve
        connection.get_measurements.return_value = ()

        class Listener:
            @staticmethod
            async def update() -> None:
                if insert_returned.is_set():
                    await service.measurements(day)
                    history_read.set()

        await service.add_measurement_database_listener(Listener())
        await service.start(self.settings, recording=True)
        await asyncio.wait_for(history_read.wait(), 1)
        connection.insert_measurement.assert_awaited_once()
        connection.get_measurements.assert_awaited_once_with(day)

    async def test_startup_notifies_other_listeners_when_an_eager_listener_unregisters(self) -> None:
        # Notify each database availability listener even if one unregisters immediately.
        leaving = create_autospec(ChangeListener, instance=True)
        staying = create_autospec(ChangeListener, instance=True)

        async def unregister() -> None:
            """
            Unregister before the service schedules the next listener.
            """
            await self.database_service.remove_database_availability_listener(leaving)

        leaving.update.side_effect = unregister
        await self.database_service.add_database_availability_listener(leaving)
        await self.database_service.add_database_availability_listener(staying)
        loop = asyncio.get_running_loop()
        factory = loop.get_task_factory()
        try:
            loop.set_task_factory(asyncio.eager_task_factory)
            await self.database_service.start(self.settings, recording=False)
        finally:
            loop.set_task_factory(factory)

        leaving.update.assert_awaited_once_with()
        staying.update.assert_awaited_once_with()

    async def test_shutdown_cancels_collection_without_borrowing_connection(self) -> None:
        started = asyncio.Event()
        available_during_collection: list[bool] = []

        async def collect(_timestamp: datetime) -> None:
            """
            Leave measurement collection pending until shutdown cancels the collector.
            """
            available_during_collection.append(self.database_service.available)
            started.set()
            await asyncio.Event().wait()

        self.collect.side_effect = collect
        loop = asyncio.get_running_loop()
        factory = loop.get_task_factory()
        try:
            loop.set_task_factory(asyncio.eager_task_factory)
            await self.database_service.start(self.settings, recording=True)
        finally:
            loop.set_task_factory(factory)
        await asyncio.wait_for(started.wait(), 2)
        self.assertEqual(available_during_collection, [True])
        await asyncio.wait_for(self.database_service.close(), 2)
        self.pool.reserve_database.assert_not_called()
        self.pool.close.assert_awaited_once()

    async def test_shutdown_drains_accepted_insert_before_closing_pool(self) -> None:
        entered = asyncio.Event()
        release = asyncio.Event()
        database = self.pool.reserve_database.return_value.__aenter__.return_value

        async def insert(_measurement: Measurement) -> None:
            """
            Hold the accepted insert open while the service stops accepting new reads.
            """
            entered.set()
            await release.wait()

        database.insert_measurement = AsyncMock(side_effect=insert)
        await self.database_service.start(self.settings, recording=True)
        try:
            await asyncio.wait_for(entered.wait(), 2)
            self.database_service.quiesce()
            closing = asyncio.create_task(self.database_service.close())
            await asyncio.sleep(0)
            self.pool.close.assert_not_awaited()
            self.assertEqual(await self.database_service.measurements(date.today()), ())
        finally:
            release.set()
        await asyncio.wait_for(closing, 2)
        database.insert_measurement.assert_awaited_once()
        self.pool.close.assert_awaited_once()

    async def test_cutoff_cancels_concurrent_database_requests_before_pool_close(self) -> None:
        # End two read waits and cancel an insert without closing a pool still in use.
        started: asyncio.Queue[str] = asyncio.Queue()
        cancelled: asyncio.Queue[str] = asyncio.Queue()
        release = asyncio.Event()
        database = self.pool.reserve_database.return_value.__aenter__.return_value
        today = date.today()
        previous_day = today - timedelta(days=1)

        async def use_connection(name: str) -> None:
            """
            Simulate database work that keeps its connection after cancellation.
            """
            started.put_nowait(name)
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled.put_nowait(name)
                await release.wait()

        async def read(day: date) -> tuple[object, ...]:
            """
            Attempt to return rows after cancellation.
            """
            await use_connection(day.isoformat())
            return (object(),)

        async def insert(_measurement: object) -> None:
            """
            Keep an insert concurrent with both history reads.
            """
            await use_connection('insert')

        database.get_measurements.side_effect = read
        database.insert_measurement.side_effect = insert
        self.addCleanup(release.set)
        await self.database_service.start(self.settings, recording=True)
        async with asyncio.timeout(2):
            readers = (
                asyncio.create_task(self.database_service.measurements(today)),
                asyncio.create_task(self.database_service.measurements(previous_day)),
            )
            try:
                requests = {'insert', today.isoformat(), previous_day.isoformat()}
                self.assertEqual({await started.get() for _ in requests}, requests)
                self.database_service.quiesce()
                self.assertEqual(await self.database_service.measurements(today), ())
                self.database_service.reach_configuration_cutoff()
                closing = asyncio.create_task(self.database_service.close())
                for reader in readers:
                    with self.assertRaises(asyncio.CancelledError):
                        await reader
                self.assertEqual({await cancelled.get() for _ in requests}, requests)
                self.pool.close.assert_not_awaited()
            finally:
                release.set()
            await closing
        exits = self.pool.reserve_database.return_value.__aexit__.await_args_list
        self.assertEqual(len(exits), 3)
        self.assertTrue(all(call.args[0] is asyncio.CancelledError for call in exits))
        self.pool.close.assert_awaited_once_with()

    async def test_read_can_finish_after_shutdown_starts_but_before_cutoff(self) -> None:
        # Preserve an accepted read during the grace period for ordinary work.
        reading = asyncio.Event()
        release = asyncio.Event()
        rows = (object(),)
        database = self.pool.reserve_database.return_value.__aenter__.return_value

        async def read(_day: date) -> tuple[object, ...]:
            """
            Finish a read admitted before shutdown.
            """
            reading.set()
            await release.wait()
            return rows

        database.get_measurements.side_effect = read
        await self.database_service.start(self.settings, recording=False)
        async with asyncio.timeout(2):
            pending = asyncio.create_task(self.database_service.measurements(date.today()))
            try:
                await reading.wait()
                self.database_service.quiesce(configuration_deadline=asyncio.get_running_loop().time() + 10)
            finally:
                release.set()
            self.assertIs(await pending, rows)

    async def test_database_result_is_discarded_before_supervisor_processes_cutoff(self) -> None:
        # Use the absolute deadline even before the supervisor requests cancellation.
        reading = asyncio.Event()
        release = asyncio.Event()
        database = self.pool.reserve_database.return_value.__aenter__.return_value

        async def read(_day: date) -> tuple[object, ...]:
            """
            Return rows after the caller's configuration deadline.
            """
            reading.set()
            await release.wait()
            return (object(),)

        database.get_measurements.side_effect = read
        self.addCleanup(release.set)
        await self.database_service.start(self.settings, recording=False)
        async with asyncio.timeout(2):
            pending = asyncio.create_task(self.database_service.measurements(date.today()))
            await reading.wait()
            self.database_service.quiesce(configuration_deadline=asyncio.get_running_loop().time())
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await pending
        self.assertIs(self.pool.reserve_database.return_value.__aexit__.await_args.args[0], asyncio.CancelledError)

    async def test_connection_acquired_after_cutoff_is_returned_without_querying(self) -> None:
        # A checkout that handles cancellation must not start a late query.
        acquiring = asyncio.Event()
        cancelled = asyncio.Event()
        release = asyncio.Event()
        reservation = self.pool.reserve_database.return_value
        database = reservation.__aenter__.return_value

        async def acquire() -> object:
            """
            Simulate a checkout handing back a connection after cancellation.
            """
            acquiring.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled.set()
                await release.wait()
            return database

        reservation.__aenter__.side_effect = acquire
        self.addCleanup(release.set)
        await self.database_service.start(self.settings, recording=False)
        async with asyncio.timeout(2):
            pending = asyncio.create_task(self.database_service.measurements(date.today()))
            await acquiring.wait()
            self.database_service.quiesce()
            self.database_service.reach_configuration_cutoff()
            try:
                with self.assertRaises(asyncio.CancelledError):
                    await pending
                await cancelled.wait()
                self.pool.close.assert_not_awaited()
            finally:
                release.set()
            await self.database_service.close()
        database.get_measurements.assert_not_awaited()
        self.assertIs(reservation.__aexit__.await_args.args[0], asyncio.CancelledError)
        self.pool.close.assert_awaited_once_with()

    async def test_cleanup_deadline_closes_pool_after_cancelling_an_insert(self) -> None:
        # Close the pool once cancellation releases an accepted insert.
        inserting = asyncio.Event()
        stopping = asyncio.Event()
        finish = asyncio.Event()
        released = asyncio.Event()

        async def insert(_measurement: object) -> None:
            """
            Hold a database reservation until cancellation reaches the insert.
            """
            inserting.set()
            try:
                await finish.wait()
            finally:
                released.set()

        async def close_pool() -> None:
            """
            Check that the insert released its reservation before pool closure.
            """
            self.assertTrue(released.is_set())

        database = self.pool.reserve_database.return_value.__aenter__.return_value
        database.insert_measurement.side_effect = insert
        self.pool.begin_close.side_effect = stopping.set
        self.pool.close.side_effect = close_pool
        service = DatabaseService(self.collect, report_failure=self.report)
        try:
            await service.start(self.settings, recording=True)
            await asyncio.wait_for(inserting.wait(), 2)
            closing = asyncio.create_task(service.close())
            await asyncio.wait_for(stopping.wait(), 2)
            await asyncio.sleep(0)
            service.cancel_cleanup()
            await asyncio.wait_for(closing, 2)
        finally:
            finish.set()
            await asyncio.gather(service.close(), return_exceptions=True)
        self.assertTrue(released.is_set())
        self.pool.close.assert_awaited_once_with()

    async def test_cleanup_deadline_cancels_return_after_cutoff_cancels_insert(self) -> None:
        # Cancel execution and return at their respective deadlines while retaining the pool.
        inserting = asyncio.Event()
        returning = asyncio.Event()
        release = asyncio.Event()
        returned = asyncio.Event()
        cancelled = asyncio.Event()

        async def return_connection(*_exit: object) -> None:
            """
            Block inside the return triggered by cancelling the insert.
            """
            returning.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled.set()
                await release.wait()
            returned.set()

        async def close_pool() -> None:
            """
            Check that the connection was returned before the pool closed.
            """
            self.assertTrue(returned.is_set())

        async def insert(_measurement: object) -> None:
            """
            Hold the insert open until ordinary work is cancelled.
            """
            inserting.set()
            await asyncio.Future()

        reservation = self.pool.reserve_database.return_value
        reservation.__aenter__.return_value.insert_measurement.side_effect = insert
        reservation.__aexit__.side_effect = return_connection
        self.pool.close.side_effect = close_pool
        self.addCleanup(release.set)
        await self.database_service.start(self.settings, recording=True)
        async with asyncio.timeout(2):
            await inserting.wait()
            self.database_service.quiesce()
            self.database_service.reach_configuration_cutoff()
            await returning.wait()
            self.assertFalse(cancelled.is_set())
            closing = asyncio.create_task(self.database_service.close())
            try:
                self.database_service.cancel_cleanup()
                await cancelled.wait()
                self.database_service.cancel_cleanup()
                self.pool.close.assert_not_awaited()
            finally:
                release.set()
            await closing
        self.pool.close.assert_awaited_once_with()

    async def test_close_reuses_existing_pool_worker(self) -> None:
        # Close using the staged worker without scheduling a service observer.
        closed = asyncio.Event()

        async def close_pool() -> None:
            """
            Signal completion from the existing pool close worker.
            """
            closed.set()

        self.pool.close.side_effect = close_pool
        await self.database_service.start(self.settings, recording=False)
        with patch.object(asyncio.get_running_loop(), 'create_task', side_effect=RuntimeError('observer refused')):
            await self.database_service.close()
        await asyncio.wait_for(closed.wait(), 2)
        await self.database_service.close()
        self.pool.close.assert_awaited_once_with()

    async def test_late_close_failure_is_reported_after_waiter_leaves(self) -> None:
        # Report a provider failure once after it outlives the shutdown waiter.
        entered = asyncio.Event()
        cancelled = asyncio.Event()
        finish = asyncio.Event()
        failure = OSError('pool close failed during cancellation')
        reported = asyncio.Event()

        async def fail_close() -> None:
            """
            Delay the provider failure until after deadline cancellation.
            """
            entered.set()
            try:
                await finish.wait()
            except asyncio.CancelledError:
                cancelled.set()
                await finish.wait()
                raise failure

        service = DatabaseService(self.collect, report_failure=self.report)
        self.pool.close.side_effect = fail_close
        await service.start(self.settings, recording=False)
        closing = asyncio.create_task(service.close())
        with patch('solala.runtime.resource_lifecycle.LOGGER') as logger:
            logger.error.side_effect = lambda *args, **kwargs: reported.set()
            async with asyncio.timeout(2):
                try:
                    await entered.wait()
                    service.cancel_cleanup()
                    service.cancel_cleanup()
                    await cancelled.wait()
                finally:
                    closing.cancel()
                    finish.set()
                    await asyncio.gather(closing, return_exceptions=True)
                await reported.wait()
                await service.close()
            logger.error.assert_called_once_with(
                'database pool clean-up failed after its deadline', exc_info=failure,
            )
        self.pool.close.assert_awaited_once_with()

    async def test_cleanup_deadline_cancels_listener_while_insert_drains(self) -> None:
        # Request cancellation of notifications even while a database insert unwinds.
        listening = asyncio.Event()
        listener_cancelled = asyncio.Event()
        inserting = asyncio.Event()
        insert_cancelled = asyncio.Event()
        stopping = asyncio.Event()
        release = asyncio.Event()

        async def listen() -> None:
            """
            Keep a startup notification active past the start of recording.
            """
            listening.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                listener_cancelled.set()
                raise

        async def insert(_measurement: object) -> None:
            """
            Delay releasing an accepted insert after cancellation.
            """
            inserting.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                insert_cancelled.set()
                await release.wait()
                raise

        listener = create_autospec(ChangeListener, instance=True)
        listener.update.side_effect = listen
        database = self.pool.reserve_database.return_value.__aenter__.return_value
        database.insert_measurement.side_effect = insert
        self.pool.begin_close.side_effect = stopping.set
        service = DatabaseService(self.collect, report_failure=self.report)
        await service.add_database_availability_listener(listener)
        await service.start(self.settings, recording=True)
        closing = None
        try:
            async with asyncio.timeout(2):
                await listening.wait()
                await inserting.wait()
                closing = asyncio.create_task(service.close())
                await stopping.wait()
                await asyncio.sleep(0)
                service.cancel_cleanup()
                await insert_cancelled.wait()
                await asyncio.sleep(0)
                self.assertTrue(listener_cancelled.is_set())
                self.pool.close.assert_not_awaited()
        finally:
            release.set()
            await asyncio.gather(service.close(), return_exceptions=True)
            if closing is not None:
                await asyncio.gather(closing, return_exceptions=True)
        self.pool.close.assert_awaited_once_with()

    def test_database_settings_are_rejected_in_control_snapshots(self) -> None:
        # Keep local database configuration outside the saved control schema.
        with self.assertRaises(ValidationError) as failure:
            Settings.model_validate({'database': self.settings.model_dump(mode='json')})
        self.assertEqual(failure.exception.errors(include_url=False)[0]['loc'], ('database',))


class MeasurementSourceTestCase(unittest.IsolatedAsyncioTestCase):
    """
    Verify which telemetry and control outcomes become stored measurements.
    """
    def _controller(self) -> DummyPowerController:
        """
        Build a simulated power controller and register its cleanup.
        """
        controller = DummyPowerController(
            inverter_limit=8000, house_power=1000, max_charge_param=3000, max_discharge_param=3000,
        )
        self.addAsyncCleanup(controller.close)
        return controller

    async def test_measurement_keeps_command_labels_and_missing_forecast_values(self) -> None:
        # Missing forecast values are nullable and do not affect a valid price or control state.
        at = datetime.now(UTC) - timedelta(seconds=1)
        price = Price(at - timedelta(minutes=1), at + timedelta(minutes=10), 23, 5, 45, False)
        controller = self._controller()
        state = (controller, 'FORCE_CHARGE', 'CHEAP_CHARGE', 'UNKNOWN', 'IDLE')
        for forecast_source in (
                AsyncMock(return_value=DailySolarForecast([])),
                AsyncMock(side_effect=asyncio.CancelledError),
        ):
            with self.subTest(forecast_source=forecast_source):
                row = await collect_measurement(
                    at, read_power=controller.get_status, read_price=AsyncMock(return_value=price),
                    read_forecast=forecast_source, read_control=AsyncMock(return_value=state),
                )
                self.assertEqual(row.timestamp, at)
                self.assertEqual((row.buy_price, row.feed_in_price, row.renewables), (23, 5, 45))
                self.assertEqual((row.battery_mode, row.battery_policy), ('FORCE_CHARGE', 'CHEAP_CHARGE'))
                self.assertEqual((row.inverter_mode, row.inverter_policy), ('UNKNOWN', 'IDLE'))
                self.assertEqual(
                    (row.forecast_irradiance, row.forecast_temperature, row.forecast_power, row.forecast_weather),
                    (None, None, None, None),
                )

    async def test_measurement_keeps_the_forecast_when_the_price_is_unavailable(self) -> None:
        # Estimated, out-of-interval and unavailable prices produce the same NULL fields.
        at = datetime.now(UTC) - timedelta(seconds=1)
        controller = self._controller()
        state = (controller, 'UNKNOWN', 'IDLE', 'UNKNOWN', 'IDLE')
        forecast = SolarForecast(at, at + timedelta(hours=1), WeatherCode.NIGHT, 0, 14, 0)
        for price_source in (
                AsyncMock(return_value=Price(at, at + timedelta(minutes=5), 23, 5, 45, True)),
                AsyncMock(return_value=Price(at - timedelta(minutes=5), at, 23, 5, 45, False)),
                AsyncMock(side_effect=RegisterValueUnavailable('No current price')),
        ):
            with self.subTest(price_source=price_source):
                row = await collect_measurement(
                    at, read_power=controller.get_status, read_price=price_source,
                    read_forecast=AsyncMock(return_value=DailySolarForecast([forecast])),
                    read_control=AsyncMock(return_value=state),
                )
                self.assertEqual((row.buy_price, row.feed_in_price, row.renewables), (None, None, None))
                self.assertEqual(
                    (row.forecast_irradiance, row.forecast_temperature, row.forecast_power, row.forecast_weather),
                    (0, 14, 0, WeatherCode.NIGHT),
                )

    async def test_measurement_rejects_a_changed_controller(self) -> None:
        # The measurement still requires readings from one controller generation.
        at = datetime.now(UTC) - timedelta(seconds=1)
        controller = self._controller()
        state = (controller, 'UNKNOWN', 'IDLE', 'UNKNOWN', 'IDLE')
        with self.assertRaisesRegex(ValueError, 'controller changed'):
            await collect_measurement(
                at, read_power=controller.get_status,
                read_price=AsyncMock(return_value=Price(at, at + timedelta(minutes=10), 23, 5, 45, False)),
                read_forecast=AsyncMock(return_value=DailySolarForecast([])),
                read_control=AsyncMock(side_effect=[state, (object(), *state[1:])]),
            )

    async def test_measurement_propagates_cancellation_of_an_optional_reading_task(self) -> None:
        # Cancelling the reading task must end collection even when the reading is optional.
        controller = self._controller()

        async def read_forecast(_day: date) -> DailySolarForecast:
            """
            Request cancellation on the forecast reading task while collection is active.
            """
            task = asyncio.current_task()
            assert task is not None
            task.cancel()
            await asyncio.sleep(0)
            return DailySolarForecast([])

        with self.assertRaises(asyncio.CancelledError):
            await collect_measurement(
                datetime.now(UTC), read_power=controller.get_status,
                read_price=AsyncMock(side_effect=RegisterValueUnavailable('No current price')),
                read_forecast=read_forecast,
                read_control=AsyncMock(return_value=(controller, 'UNKNOWN', 'IDLE', 'UNKNOWN', 'IDLE')),
            )

    async def test_measurement_history_preserves_null_fields_and_graphs_the_rest(self) -> None:
        # Exercise SQL parameters and history deserialization with both nullable and legacy rows.
        day = date(2026, 12, 11)
        at = datetime(2026, 12, 11, 1, 20, tzinfo=local_time_zone())
        controller = self._controller()
        row = await collect_measurement(
            at, read_power=controller.get_status,
            read_price=AsyncMock(side_effect=RegisterValueUnavailable('No current price')),
            read_forecast=AsyncMock(return_value=DailySolarForecast([])),
            read_control=AsyncMock(return_value=(controller, 'UNKNOWN', 'IDLE', 'UNKNOWN', 'IDLE')),
        )
        connection = create_autospec(AsyncConnection, instance=True)
        cursor = create_autospec(AsyncCursor, instance=True)
        cursor.__aenter__.return_value = cursor
        connection.cursor.return_value = cursor
        database = SolalaDatabase(connection)
        await database.insert_measurement(row)
        insert_call = cursor.execute.await_args
        assert insert_call is not None
        stored = dict(zip(row.model_dump(), insert_call.args[1], strict=True))
        for field in (
                'buy_price', 'feed_in_price', 'renewables', 'forecast_irradiance',
                'forecast_temperature', 'forecast_power', 'forecast_weather',
        ):
            self.assertIsNone(stored[field])

        legacy = {
            **stored,
            'timestamp': at - timedelta(minutes=5),
            'buy_price': 25,
            'feed_in_price': 6,
            'forecast_power': 0,
            'forecast_weather': 'UNKNOWN',
        }
        cursor.fetchall.return_value = [legacy, stored]
        cursor.fetchone.return_value = stored
        daily_rows = await database.get_measurements(day)
        previous, latest = daily_rows
        self.assertEqual(previous.forecast_weather, WeatherCode.UNKNOWN)
        self.assertEqual(previous.forecast_power, 0)
        self.assertEqual(latest, row)
        self.assertEqual(await database.get_latest_measurement(), row)

        graphs = GraphingInterpolator(day, daily_rows, [], DailySolarForecast([]), None)
        slot = graphs.timestamps.index(at)
        self.assertTrue(math.isnan(graphs.buy_price[slot]))
        self.assertTrue(math.isnan(graphs.feed_in_price[slot]))
        self.assertEqual(graphs.buy_price[slot - 1], 25)
        self.assertEqual(graphs.instantaneous_solar_power[slot], row.solar_power / 1000)
