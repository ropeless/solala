"""
Exercise refresh coalescing and cancellation for page listeners.
"""

import asyncio
import unittest
import weakref
from collections.abc import Awaitable, Callable
from unittest.mock import patch

from solala.server.page_session import PageSession
from solala.utils.change_listener import ChangeListener

# Exercise the adapter directly to control the order of listener notifications.
# noinspection PyProtectedMember
from solala.server.page_session import _SessionListener


class _TestListener:
    def __init__(self, refresh: Callable[[int], Awaitable[None]]) -> None:
        """
        Set up a listener that passes its update count to the test callback.
        """
        self._refresh = refresh
        self.calls = 0

    async def update(self) -> None:
        """
        Count the update before invoking the scripted refresh.
        """
        self.calls += 1
        await self._refresh(self.calls)


class _BlockingListener:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.cancelled = False
        self.calls = 0

    async def update(self) -> None:
        self.calls += 1
        self.started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            self.cancelled = True
            raise


class SessionListenerTestCase(unittest.IsolatedAsyncioTestCase):

    async def test_close_cancels_and_awaits_running_update(self) -> None:
        listener = _BlockingListener()
        wrapped = _SessionListener(listener)
        task = wrapped.request_refresh()
        assert task is not None
        await listener.started.wait()

        await wrapped.close()

        self.assertTrue(task.done())
        self.assertTrue(task.cancelled())
        self.assertTrue(listener.cancelled)

    async def test_snapshot_update_after_close_is_ignored(self) -> None:
        listener = _BlockingListener()
        wrapped = _SessionListener(listener)
        await wrapped.close()

        # Simulate a control-loop snapshot taken before unregistration.
        await wrapped.update()
        self.assertEqual(listener.calls, 0)

    async def test_close_cancels_active_update_and_discards_pending_updates(self) -> None:
        # Verify closure cancels the active update and skips the queued rerun.
        listener = _BlockingListener()
        wrapped = _SessionListener(listener)
        task = wrapped.request_refresh()
        assert task is not None
        await listener.started.wait()
        await wrapped.update()
        await wrapped.update()

        await wrapped.close()

        self.assertEqual(listener.calls, 1)
        self.assertTrue(task.cancelled())

    async def test_overlapping_notifications_coalesce(self) -> None:
        # Verify overlapping notifications produce just one rerun.
        started = asyncio.Event()
        release = asyncio.Event()

        async def refresh(_call: int) -> None:
            """
            Hold updates until the test releases them.
            """
            started.set()
            await release.wait()

        listener = _TestListener(refresh)
        wrapped = _SessionListener(listener)
        first = wrapped.request_refresh()
        assert first is not None
        await started.wait()
        pending = [asyncio.create_task(wrapped.update()) for _ in range(2)]
        try:
            await asyncio.sleep(0)
            self.assertEqual(listener.calls, 1)
        finally:
            release.set()
            await asyncio.gather(first, *pending)
        self.assertEqual(listener.calls, 2)

    async def test_failure_is_logged_and_later_notification_retries(self) -> None:
        # Verify a later notification retries after a logged refresh failure.
        async def refresh(call: int) -> None:
            """
            Fail only the first invocation.
            """
            if call == 1:
                raise ValueError('refresh failed')

        listener = _TestListener(refresh)
        wrapped = _SessionListener(listener)
        with patch('solala.server.page_session.LOGGER') as logger:
            first = wrapped.request_refresh()
            assert first is not None
            await first
            second = wrapped.request_refresh()
            assert second is not None
            await second
        logger.exception.assert_called_once()
        self.assertEqual(listener.calls, 2)

    async def test_cancelling_one_source_preserves_refresh_requested_by_another(self) -> None:
        # Let a page-owned refresh finish and repeat after the first notifying task is cancelled.
        started = asyncio.Event()
        release = asyncio.Event()
        reran = asyncio.Event()
        active = 0
        current = 1
        displayed: list[int] = []

        async def refresh(call: int) -> None:
            """
            Hold the first refresh open and verify that the requested rerun stays serial.
            """
            nonlocal active
            active += 1
            try:
                self.assertEqual(active, 1)
                captured = current
                if call == 1:
                    started.set()
                    await release.wait()
                displayed.append(captured)
                if call == 2:
                    reran.set()
            finally:
                active -= 1

        wrapped = _SessionListener(_TestListener(refresh))
        self.addAsyncCleanup(wrapped.close)

        async def first_notification() -> None:
            await wrapped.update()
            await asyncio.Future()

        delivery = asyncio.create_task(first_notification())
        try:
            await asyncio.wait_for(started.wait(), 1)
            current = 2
            await wrapped.update()
            delivery.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await delivery
            release.set()
            await asyncio.wait_for(reran.wait(), 1)
            self.assertEqual(displayed, [1, 2])
        finally:
            release.set()
            delivery.cancel()
            await asyncio.gather(delivery, return_exceptions=True)

    async def test_cancelled_read_preserves_pending_refresh(self) -> None:
        # Retry after a resource cancels a read while a fresher view is pending.
        started = asyncio.Event()
        withdraw = asyncio.Event()

        async def refresh(call: int) -> None:
            if call == 1:
                started.set()
                await withdraw.wait()
                raise asyncio.CancelledError

        listener = _TestListener(refresh)
        wrapped = _SessionListener(listener)
        self.addAsyncCleanup(wrapped.close)
        first = wrapped.request_refresh()
        assert first is not None
        await asyncio.wait_for(started.wait(), 1)
        await wrapped.update()
        withdraw.set()
        await asyncio.wait_for(first, 1)
        self.assertEqual(listener.calls, 2)

    async def test_close_removes_both_registrations_before_late_callback_can_refresh(self) -> None:
        # Close during a refresh and deliver a callback captured before unregistration.
        session = PageSession(None, self._select_no_tab)  # type: ignore[arg-type]
        self.addAsyncCleanup(session.close)
        listener = _BlockingListener()
        registered: list[ChangeListener] = []

        async def register(adapter: ChangeListener) -> None:
            registered.append(adapter)

        async def unregister(adapter: ChangeListener) -> None:
            registered.remove(adapter)

        await session._add_listener(listener, register, unregister)
        await session._add_listener(listener, register, unregister)
        first, second = registered
        self.assertIs(first, second)
        release = asyncio.Event()

        async def late_notification() -> None:
            await release.wait()
            await second.update()

        queued = asyncio.create_task(late_notification())
        try:
            await first.update()
            await asyncio.wait_for(listener.started.wait(), 1)
            await session.close()
            self.assertTrue(listener.cancelled)
            self.assertEqual(registered, [])
        finally:
            release.set()
            await queued
        self.assertEqual(listener.calls, 1)

    async def test_registration_completing_after_session_close_is_cleaned_up(self) -> None:
        registration_started = asyncio.Event()
        allow_registration = asyncio.Event()
        registered: list[object] = []

        async def register(adapter: object) -> None:
            """
            Pause registration so the session can close first.
            """
            registration_started.set()
            await allow_registration.wait()
            registered.append(adapter)

        async def unregister(adapter: object) -> None:
            """
            Record removal of the adapter registered after session closure.
            """
            registered.remove(adapter)

        async def select_tab(_name: str) -> None:
            pass

        session = PageSession(None, select_tab)  # type: ignore[arg-type]
        listener = _BlockingListener()
        registration_task = asyncio.create_task(
            session._add_listener(listener, register, unregister)
        )
        await registration_started.wait()
        await session.close()
        allow_registration.set()

        with self.assertRaisesRegex(RuntimeError, 'closed page session'):
            await registration_task
        self.assertEqual(registered, [])

    async def test_cancelled_close_caller_does_not_abandon_remaining_cleanup(self) -> None:
        session = PageSession(None, self._select_no_tab)  # type: ignore[arg-type]
        started = asyncio.Event()
        release = asyncio.Event()
        remaining = asyncio.Event()

        async def wait_for_cleanup() -> None:
            started.set()
            await release.wait()

        session.add_cleanup(remaining.set)
        session.add_cleanup(wait_for_cleanup)
        first = asyncio.create_task(session.close())
        second = asyncio.create_task(session.close())
        try:
            await asyncio.wait_for(started.wait(), timeout=1)
            first.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await first
            self.assertFalse(second.done())
        finally:
            release.set()
            await second

        self.assertTrue(remaining.is_set())

    @staticmethod
    async def _select_no_tab(_name: str) -> None:
        pass

    async def test_session_releases_completed_background_tasks(self) -> None:
        session = PageSession(None, self._select_no_tab)  # type: ignore[arg-type]
        self.addAsyncCleanup(session.close)
        task = asyncio.create_task(asyncio.sleep(0))
        session.add_task(task)
        task_ref = weakref.ref(task)
        await task
        del task
        await asyncio.sleep(0)

        self.assertIsNone(task_ref())

    async def test_stop_cancels_background_work_before_it_starts(self) -> None:
        session = PageSession(None, self._select_no_tab)  # type: ignore[arg-type]
        self.addAsyncCleanup(session.close)
        ran = asyncio.Event()

        async def background() -> None:
            ran.set()

        task = asyncio.create_task(background())
        session.add_task(task)
        session.stop()
        await asyncio.sleep(0)

        self.assertFalse(ran.is_set())
        self.assertTrue(task.cancelled())

    async def test_background_failure_is_reported_while_session_is_open(self) -> None:
        session = PageSession(None, self._select_no_tab)  # type: ignore[arg-type]
        self.addAsyncCleanup(session.close)
        error = RuntimeError('register read failed')
        started = asyncio.Event()

        async def background() -> None:
            started.set()
            raise error

        task = asyncio.create_task(background())
        session.add_task(task)
        try:
            with self.assertLogs('solala', level='ERROR') as logs:
                await asyncio.wait_for(started.wait(), timeout=1)
                await asyncio.sleep(0)
            details = logs.records[0].exc_info
            assert details is not None
            self.assertIs(details[1], error)
        finally:
            task.exception()

    async def test_task_added_after_close_is_cancelled(self) -> None:
        async def select_tab(_name: str) -> None:
            pass

        session = PageSession(None, select_tab)  # type: ignore[arg-type]
        await session.close()

        task = asyncio.create_task(asyncio.sleep(60))
        session.add_task(task)
        await asyncio.sleep(0)

        self.assertTrue(task.cancelled())

    async def test_late_register_filter_event_is_ignored(self) -> None:
        from solala.server.page_updaters import RegistersUpdater

        async def select_tab(_name: str) -> None:
            pass

        session = PageSession(None, select_tab)  # type: ignore[arg-type]
        await session.close()

        updater = object.__new__(RegistersUpdater)
        updater._session = session
        with patch('solala.server.page_updaters.compile_register_filter') as compile_filter:
            updater.set_filter('valid*')
            await updater.update()
        self.assertFalse(compile_filter.called)
