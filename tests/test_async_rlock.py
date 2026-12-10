"""
Verify reentrant lock ownership, exclusion, and cancellation.
"""

import asyncio
import unittest

from solala.utils.async_rlock import AsyncRLock, require_locks_held
from solala.utils.ordered_async_rlock import OrderedAsyncRLock


class AsyncRLockTestCase(unittest.IsolatedAsyncioTestCase):

    @staticmethod
    async def test_require_locks_held_accepts_current_task_ownership() -> None:
        # Accept multiple locks, including an ordered reentrant lock.
        lock = AsyncRLock()
        ordered = OrderedAsyncRLock(10)
        async with lock, ordered:
            require_locks_held(lock, ordered)

    async def test_require_locks_held_rejects_free_lock(self) -> None:
        # Reject a free lock even when the current task holds another lock.
        lock = AsyncRLock()
        async with lock:
            with self.assertRaisesRegex(RuntimeError, 'Lock 2 is not held by the current task'):
                require_locks_held(lock, AsyncRLock())

    async def test_require_locks_held_rejects_another_tasks_lock(self) -> None:
        # Reject a parent's lock when the child task checks ownership.
        lock = AsyncRLock()

        async def check_from_child() -> None:
            """
            Verify that the child cannot rely on the parent's ownership.
            """
            with self.assertRaisesRegex(RuntimeError, 'Lock 1 is not held by the current task'):
                require_locks_held(lock)

        async with lock:
            await asyncio.create_task(check_from_child())

    async def test_reentrant_acquire_requires_matching_releases(self) -> None:
        lock = AsyncRLock()

        self.assertTrue(await lock.acquire())
        self.assertTrue(await lock.acquire())

        lock.release()
        # The first release must not let another task enter.
        acquired = asyncio.Event()

        async def waiter():
            async with lock:
                acquired.set()

        task = asyncio.create_task(waiter())
        await asyncio.sleep(0)
        self.assertFalse(acquired.is_set())

        lock.release()
        await asyncio.wait_for(task, timeout=1)
        self.assertTrue(acquired.is_set())

    async def test_competing_tasks_are_excluded(self) -> None:
        lock = AsyncRLock()
        entered = asyncio.Event()
        order = []

        async def worker():
            entered.set()
            async with lock:
                order.append('worker')

        async with lock:
            task = asyncio.create_task(worker())
            await entered.wait()
            await asyncio.sleep(0)
            self.assertEqual(order, [])

        await asyncio.wait_for(task, timeout=1)
        self.assertEqual(order, ['worker'])

    async def test_non_owner_cannot_release_lock(self) -> None:
        lock = AsyncRLock()
        acquired = asyncio.Event()
        release_attempted = asyncio.Event()

        async def owner():
            async with lock:
                acquired.set()
                await release_attempted.wait()

        task = asyncio.create_task(owner())
        await acquired.wait()

        with self.assertRaisesRegex(RuntimeError, 'not owned'):
            lock.release()

        release_attempted.set()
        await asyncio.wait_for(task, timeout=1)

    def test_release_outside_asyncio_task_raises(self) -> None:
        lock = AsyncRLock()

        with self.assertRaises(RuntimeError):
            lock.release()

    async def test_cancelled_waiter_does_not_corrupt_lock(self) -> None:
        lock = AsyncRLock()
        waiting = asyncio.Event()

        async def waiter():
            waiting.set()
            await lock.acquire()

        await lock.acquire()
        task = asyncio.create_task(waiter())
        await waiting.wait()
        await asyncio.sleep(0)

        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

        lock.release()

        # A subsequent task must still be able to acquire the lock.
        async with lock:
            pass

    async def test_context_manager_releases_after_exception(self) -> None:
        lock = AsyncRLock()

        with self.assertRaisesRegex(ValueError, 'test exception'):
            async with lock:
                raise ValueError('test exception')

        async with asyncio.timeout(1):
            async with lock:
                pass


if __name__ == '__main__':
    unittest.main()
