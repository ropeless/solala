"""
Verify deadline cancellation across the drain and resource-close phases.
"""

import asyncio
import unittest
from collections.abc import Awaitable, Callable
from unittest.mock import AsyncMock, Mock

from solala.control.drain import Drain
from solala.control.drainable import Drainable


async def _run_cleanup(job: Callable[[], Awaitable[None]]) -> None:
    """
    Run the job accepted by the test scheduler.
    """
    await job()


class DrainTestCase(unittest.IsolatedAsyncioTestCase):
    """
    Verify the ownership of cancellation and close after handoff.
    """

    async def test_refused_worker_leaves_retirement_pending_and_unavailable(self) -> None:
        # Keep the same revoked retirement until worker scheduling can be retried.
        jobs: list[Callable[[], Awaitable[None]]] = []
        drainable = Mock(spec=Drainable)
        drainable.stage_close.side_effect = [RuntimeError('worker refused'), None]
        drain = Drain(lambda job, _: jobs.append(job))

        handle = drain.drain(drainable)
        drainable.begin_drain.assert_called_once_with()
        drainable.stage_close.assert_not_called()
        with self.assertRaisesRegex(RuntimeError, 'worker refused'):
            handle.schedule_close()

        self.assertTrue(drain.has_pending)
        self.assertIs(drain.drain(drainable), handle)
        drainable.begin_drain.assert_called_once_with()
        self.assertEqual(jobs, [])

        handle.schedule_close()
        self.assertFalse(drain.has_pending)
        await jobs[0]()
        drainable.close.assert_awaited_once_with()

    async def test_eager_scheduler_cannot_authorize_close_before_handoff(self) -> None:
        # Keep an eager job behind the acceptance point.
        loop = asyncio.get_running_loop()
        drainable = Mock(spec=Drainable)
        jobs: list[asyncio.Task[None]] = []

        def schedule(job: Callable[[], Awaitable[None]], owner: Drainable) -> None:
            """
            Check the registered retirement before accepting its job.
            """
            self.assertIs(owner, drainable)
            jobs.append(asyncio.create_task(_run_cleanup(job)))
            self.assertTrue(drain.has_pending)
            drainable.close.assert_not_awaited()

        drain = Drain(schedule)
        handle = drain.drain(drainable)
        factory = loop.get_task_factory()
        try:
            loop.set_task_factory(asyncio.eager_task_factory)
            handle.schedule_close()
        finally:
            loop.set_task_factory(factory)

        self.assertFalse(drain.has_pending)
        await asyncio.wait_for(jobs[0], 2)
        drainable.close.assert_awaited_once_with()

    async def test_deadline_cancels_active_work_without_abandoning_accepted_close(self) -> None:
        # Wait for active cancellation clean-up before starting resource close.
        closing = asyncio.Event()
        drained = asyncio.Event()
        provider_close = AsyncMock()

        async def close() -> None:
            """
            Wait for drain inside the resource owner before closing the provider.
            """
            closing.set()
            await drained.wait()
            await provider_close()

        jobs: list[Callable[[], Awaitable[None]]] = []
        drainable = Mock(spec=Drainable, close=AsyncMock(side_effect=close))
        drain = Drain(lambda job, _: jobs.append(job))
        handle = drain.drain(drainable)
        self.assertEqual(jobs, [])
        handle.schedule_close()

        async with asyncio.timeout(2):
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(_run_cleanup(jobs[0]))
                await closing.wait()
                drain.cancel_cleanup()
                drain.cancel_cleanup()
                drainable.cancel_cleanup.assert_called_once()
                drainable.wait_drained.assert_not_awaited()
                provider_close.assert_not_awaited()
                drained.set()

        drainable.close.assert_awaited_once()
        provider_close.assert_awaited_once()

    async def test_deadline_reaches_a_close_already_in_progress(self) -> None:
        # Forward deadline cancellation without cancelling the clean-up waiter.
        closing = asyncio.Event()
        cancelled = asyncio.Event()

        async def close() -> None:
            """
            Observe the provider close settling after the owner requests cancellation.
            """
            closing.set()
            await cancelled.wait()

        jobs: list[Callable[[], Awaitable[None]]] = []
        drainable = Mock(spec=Drainable, close=AsyncMock(side_effect=close))
        drain = Drain(lambda job, _: jobs.append(job))
        drain.drain(drainable).schedule_close()
        async with asyncio.timeout(2):
            async with asyncio.TaskGroup() as tasks:
                job = tasks.create_task(_run_cleanup(jobs[0]))
                await closing.wait()
                drain.cancel_cleanup()
                self.assertFalse(job.cancelling())
                drainable.cancel_cleanup.assert_called_once_with()
                cancelled.set()
                await job
        drain.cancel_cleanup()
        drainable.cancel_cleanup.assert_called_once_with()
        drainable.wait_drained.assert_not_awaited()
