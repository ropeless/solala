"""
Exercise the managed resource lifecycle with controllable dummy operations.
"""

import asyncio
import unittest
from collections.abc import Coroutine
from inspect import CORO_CLOSED, getcoroutinestate
from types import CoroutineType
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

from solala.runtime.dummy_managed_resource import DummyManagedResource
from solala.runtime.resource_lifecycle import (
    CancellationReason,
    Cancelled,
    ExecutionExit,
    Failed,
    Succeeded,
    DispatchStatus,
    LifecyclePhase,
    Outcome,
    OutcomeKind,
    ReleaseStatus,
    RequestId,
    RequestPhase,
    ResourceLifecycle,
)


class DummyManagedResourceTests(unittest.IsolatedAsyncioTestCase):
    """
    Verify request and resource ownership across cancellation boundaries.
    """

    async def test_provider_drain_crosses_deadline_without_cancelling_close(self) -> None:
        # Keep the first safe close eligible when provider drain crosses expiry.
        entered = asyncio.Event()
        release = asyncio.Event()
        close = AsyncMock()
        revoke = Mock()

        async def drain() -> None:
            entered.set()
            await release.wait()

        resource = DummyManagedResource(drain=drain, close=close, revoke_admission=revoke)
        self.addAsyncCleanup(resource.close)
        self.addCleanup(release.set)
        await resource.connect()
        resource.quiesce()
        revoke.assert_called_once_with()
        with self.assertRaises(RuntimeError):
            resource.submit(AsyncMock())
        resource.begin_cleanup()
        async with asyncio.timeout(2):
            await entered.wait()
            resource.request_deadline_cancellation()
            resource.request_deadline_cancellation()
            self.assertIs(resource.lifecycle_status().phase, LifecyclePhase.DRAINING)
            close.assert_not_awaited()
            release.set()
            self.assertIs((await resource.close()).phase, LifecyclePhase.RELEASED)
        close.assert_awaited_once_with()

    async def test_provider_drain_failure_prevents_close(self) -> None:
        # Retain the outstanding pool obligation when drain fails.
        failure = OSError('reservation drain failed')
        close = AsyncMock()
        resource = DummyManagedResource(drain=AsyncMock(side_effect=failure), close=close)
        await resource.connect()
        status = await asyncio.wait_for(resource.close(), 2)
        self.assertIs(status.phase, LifecyclePhase.RELEASE_OUTSTANDING)
        assert status.pre_close_outcome is not None
        self.assertIs(status.pre_close_outcome.failure, failure)
        close.assert_not_awaited()

    async def test_quiesce_blocks_acceptance_without_cancelling_open(self) -> None:
        # Leave open running to its safe boundary and keep its staged work gated.
        entered = asyncio.Event()
        resume = asyncio.Event()
        acceptance = asyncio.Event()
        close = AsyncMock()

        async def prepare() -> None:
            entered.set()
            await resume.wait()

        resource = DummyManagedResource(prepare=prepare, close=close, acceptance_gate=acceptance)
        self.addAsyncCleanup(resource.close)
        self.addCleanup(resume.set)
        opening = asyncio.create_task(resource.connect())
        async with asyncio.timeout(2):
            await entered.wait()
            resource.quiesce()
            self.assertIs(resource.lifecycle_status().phase, LifecyclePhase.PREPARING)
            resume.set()
            self.assertIs((await opening).cancellation_reason, CancellationReason.SHUTDOWN)
            await resource.close()
        self.assertFalse(acceptance.is_set())
        close.assert_awaited_once_with()

    async def test_typed_result_waits_for_finalization_and_can_be_withdrawn(self) -> None:
        # Deliver a typed value only after release, with independent callback interest.
        entered = asyncio.Event()
        resume = asyncio.Event()
        received = Mock()
        gate = asyncio.Event()

        async def finalize(execution_exit: ExecutionExit) -> None:
            """
            Pause finalization after confirming the execution succeeded.
            """
            self.assertIsNone(execution_exit.error)
            entered.set()
            await resume.wait()

        resource = DummyManagedResource(acceptance_gate=gate)
        self.addAsyncCleanup(resource.close)
        self.addCleanup(resume.set)
        await resource.connect()
        self.assertTrue(gate.is_set())
        handle = resource.submit_typed(AsyncMock(return_value=(1, 2)), finalize=finalize, on_result=received)
        async with asyncio.timeout(2):
            await entered.wait()
            self.assertTrue(handle.withdraw_result())
            resource.begin_cleanup()
            resume.set()
            self.assertEqual(await handle.wait(), Succeeded((1, 2)))
        received.assert_not_called()

    async def test_typed_failure_preserves_original_exit_and_finalizer_failure(self) -> None:
        # Pass the original exception to rollback and preserve both failures.
        operation_error = ValueError('query failed')
        finalizer_error = OSError('rollback failed')
        finalize = AsyncMock(side_effect=finalizer_error)
        resource = DummyManagedResource()
        self.addAsyncCleanup(resource.close)
        await resource.connect()
        handle = resource.submit_typed(AsyncMock(side_effect=operation_error), finalize=finalize)
        self.assertEqual(await asyncio.wait_for(handle.wait(), 2), Failed(operation_error))
        finalize.assert_awaited_once_with(ExecutionExit(operation_error))
        status = resource.request_status(handle.request_id)
        assert status.return_outcome is not None
        self.assertIs(status.return_outcome.failure, finalizer_error)

    async def test_typed_cancellation_passes_the_actual_exception_to_finalization(self) -> None:
        # Preserve the cancellation exception for the provider's rollback.
        entered = asyncio.Event()
        cancelled: list[asyncio.CancelledError] = []
        finalize = AsyncMock()

        async def operation() -> None:
            entered.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError as error:
                cancelled.append(error)
                raise

        resource = DummyManagedResource()
        self.addAsyncCleanup(resource.close)
        await resource.connect()
        handle = resource.submit_typed(operation, finalize=finalize)
        async with asyncio.timeout(2):
            await entered.wait()
            self.assertTrue(resource.cancel_request(handle.request_id))
            self.assertEqual(await handle.wait(), Cancelled(CancellationReason.CALLER))
        finalize.assert_awaited_once_with(ExecutionExit(cancelled[0]))

    async def test_typed_scheduling_failure_never_finalizes_unstarted_work(self) -> None:
        # Report scheduling refusal as a reply without acquiring a reservation.
        resource = DummyManagedResource()
        self.addAsyncCleanup(resource.close)
        await resource.connect()
        failure = RuntimeError('worker scheduling refused')
        operation = AsyncMock()
        finalize = AsyncMock()
        with patch.object(asyncio.get_running_loop(), 'create_task', side_effect=failure):
            handle = resource.submit_typed(operation, finalize=finalize)
        self.assertEqual(await asyncio.wait_for(handle.wait(), 2), Failed(failure))
        operation.assert_not_awaited()
        finalize.assert_not_awaited()

    async def test_worker_scheduling_cancellation_settles_queued_request(self) -> None:
        # Deliver cancellation if scheduling stops before an admitted worker exists.
        resource = DummyManagedResource()
        self.addAsyncCleanup(resource.close)
        await resource.connect()
        operation = AsyncMock()
        finalize = AsyncMock()
        rejected: list[Coroutine[Any, Any, Any]] = []

        def reject(work: Coroutine[Any, Any, Any], **_options: Any) -> asyncio.Task[Any]:
            """
            Retain the unscheduled coroutine to check its release.
            """
            rejected.append(work)
            raise asyncio.CancelledError

        try:
            with patch.object(asyncio.get_running_loop(), 'create_task', side_effect=reject):
                handle = resource.submit_typed(operation, finalize=finalize)
            self.assertEqual(await asyncio.wait_for(handle.wait(), 2), Cancelled(None))
            self.assertEqual(getcoroutinestate(rejected[0]), CORO_CLOSED)
            operation.assert_not_awaited()
            finalize.assert_not_awaited()
        finally:
            for rejected_worker in rejected:
                rejected_worker.close()

    async def test_failed_revocation_cannot_authorize_close(self) -> None:
        # Retain the failure when provider admission could not be sealed.
        failure = OSError('could not revoke reservations')
        drain = AsyncMock()
        close = AsyncMock()
        resource = DummyManagedResource(
            revoke_admission=Mock(side_effect=failure), drain=drain, close=close,
        )
        await resource.connect()
        status = await asyncio.wait_for(resource.close(), 2)
        self.assertIs(status.phase, LifecyclePhase.RELEASE_OUTSTANDING)
        assert status.pre_close_outcome is not None
        self.assertIs(status.pre_close_outcome.failure, failure)
        drain.assert_not_awaited()
        close.assert_not_awaited()

    async def test_result_callbacks_follow_request_eligibility_during_drain(self) -> None:
        # Deliver replies for admitted work and withdrawn queued work after admission closes.
        started = asyncio.Event()
        finish = asyncio.Event()
        replies: asyncio.Queue[Outcome] = asyncio.Queue()

        async def active_operation() -> None:
            started.set()
            await finish.wait()

        resource = DummyManagedResource()
        self.addAsyncCleanup(resource.close)
        self.addCleanup(finish.set)
        await resource.connect()
        active = resource.submit(active_operation, on_result=replies.put_nowait)
        async with asyncio.timeout(2):
            await started.wait()
            queued = resource.submit(AsyncMock(), on_result=replies.put_nowait)
            resource.begin_cleanup()
            with self.assertRaises(RuntimeError):
                resource.submit(AsyncMock(), on_result=replies.put_nowait)
            withdrawn = await replies.get()
            self.assertIs(withdrawn.cancellation_reason, CancellationReason.SHUTDOWN)
            self.assertIs(withdrawn, await resource.wait_request(queued))
            self.assertIs(resource.lifecycle_status().phase, LifecyclePhase.DRAINING)
            finish.set()
            completed = await replies.get()
            self.assertIs(completed.kind, OutcomeKind.SUCCEEDED)
            self.assertIs(completed, await resource.wait_request(active))
            await resource.close()
        self.assertTrue(replies.empty())

    async def test_withdrawn_result_callback_does_not_cancel_owned_work(self) -> None:
        # Keep failure observable after its callback recipient withdraws interest.
        running = asyncio.Event()
        finish = asyncio.Event()
        failure = OSError('provider rejected the request')
        on_result = Mock()

        async def operation() -> None:
            """
            Fail the operation after the test withdraws its result waiter.
            """
            running.set()
            await finish.wait()
            raise failure

        resource = DummyManagedResource()
        self.addAsyncCleanup(resource.close)
        self.addCleanup(finish.set)
        await resource.connect()
        request = resource.submit(operation, on_result=on_result)
        async with asyncio.timeout(2):
            await running.wait()
            self.assertTrue(resource.withdraw_result(request))
            self.assertFalse(resource.withdraw_result(request))
            resource.begin_cleanup()
            finish.set()
            result = await resource.wait_request(request)
            await resource.close()
        self.assertIs(result.failure, failure)
        on_result.assert_not_called()

    async def test_result_callback_failure_keeps_outcome_and_queue_progress(self) -> None:
        # Isolate a result recipient failure from recorded work and the next request.
        failure = OSError('result recipient failed')
        notified = Mock(side_effect=failure)
        resource = DummyManagedResource()
        self.addAsyncCleanup(resource.close)
        await resource.connect()
        with self.assertLogs('solala', level='ERROR') as logs:
            request = resource.submit(AsyncMock(), on_result=notified)
            following = resource.submit(AsyncMock())
            async with asyncio.timeout(2):
                result = await resource.wait_request(request)
                self.assertIs((await resource.wait_request(following)).kind, OutcomeKind.SUCCEEDED)
        self.assertIs(result.kind, OutcomeKind.SUCCEEDED)
        notified.assert_called_once_with(result)
        exc_info = logs.records[0].exc_info
        assert exc_info is not None
        self.assertIs(exc_info[1], failure)

    async def test_withdrawal_after_completion_prevents_scheduled_reply(self) -> None:
        # Keep a queued cancellation outcome when the caller withdraws before callback delivery.
        started = asyncio.Event()
        finish = asyncio.Event()
        notified = Mock()

        async def active_operation() -> None:
            started.set()
            await finish.wait()

        resource = DummyManagedResource()
        self.addAsyncCleanup(resource.close)
        self.addCleanup(finish.set)
        await resource.connect()
        resource.submit(active_operation)
        async with asyncio.timeout(2):
            await started.wait()
            request = resource.submit(AsyncMock(), on_result=notified)
            self.assertTrue(resource.cancel_request(request))
            self.assertIs((await resource.wait_request(request)).kind, OutcomeKind.CANCELLED)
            self.assertTrue(resource.withdraw_result(request))
            finish.set()
            await resource.close()
        notified.assert_not_called()

    async def test_eager_reentrant_submission_respects_active_position(self) -> None:
        # Reserve the first worker before an eager provider can submit another request.
        resource = DummyManagedResource()
        started = asyncio.Event()
        finish = asyncio.Event()
        nested: list[RequestId] = []
        second_operation = AsyncMock()

        async def first_operation() -> None:
            """
            Submit the next request before the first transaction releases its turn.
            """
            nested.append(resource.submit(second_operation))
            started.set()
            await finish.wait()

        self.addAsyncCleanup(resource.close)
        self.addCleanup(finish.set)
        loop = asyncio.get_running_loop()
        previous = loop.get_task_factory()
        loop.set_task_factory(asyncio.eager_task_factory)
        try:
            async with asyncio.timeout(2):
                await resource.connect()
                resource.submit(first_operation)
                await started.wait()
                following, = nested
                self.assertIs(resource.request_status(following).phase, RequestPhase.QUEUED)
                second_operation.assert_not_awaited()
                finish.set()
                self.assertIs((await resource.wait_request(following)).kind, OutcomeKind.SUCCEEDED)
        finally:
            loop.set_task_factory(previous)

    async def test_scope_recorder_failure_is_preserved(self) -> None:
        # Retain the first error if a lifecycle scope fails while recording execution.
        failure = OSError('execution recorder failed')
        resource = DummyManagedResource()
        self.addAsyncCleanup(resource.close)
        await resource.connect()
        with patch.object(ResourceLifecycle, '_record_execution', side_effect=failure):
            request = resource.submit(AsyncMock())
            async with asyncio.timeout(2):
                outcome = await resource.wait_request(request)
                status = await resource.close()
        self.assertIs(outcome.failure, failure)
        self.assertIs(status.phase, LifecyclePhase.RELEASE_OUTSTANDING)
        self.assertIsNone(status.close_outcome)

    async def test_single_active_request_keeps_fifo_order_through_release(self) -> None:
        # Hold the second request queued until the first request releases the resource.
        resource = DummyManagedResource()
        releasing = asyncio.Event()
        release = asyncio.Event()
        second_started = asyncio.Event()

        async def return_resource() -> None:
            releasing.set()
            await release.wait()

        async def second_operation() -> None:
            second_started.set()

        async def first_operation() -> None:
            pass

        self.addAsyncCleanup(resource.close)
        self.addCleanup(release.set)
        self.assertIs((await resource.connect()).kind, OutcomeKind.SUCCEEDED)
        first = resource.submit(first_operation, release=return_resource)
        second = resource.submit(second_operation)
        async with asyncio.timeout(2):
            await releasing.wait()
            self.assertIs(resource.request_status(first).phase, RequestPhase.RELEASING)
            self.assertIs(resource.request_status(second).phase, RequestPhase.QUEUED)
            self.assertFalse(second_started.is_set())
            release.set()
            self.assertIs((await resource.wait_request(second)).kind, OutcomeKind.SUCCEEDED)
        self.assertTrue(second_started.is_set())

    async def test_deadline_cancels_active_request_and_preserves_late_close(self) -> None:
        # Cancel active work once and keep close pending through resource return.
        started = asyncio.Event()
        releasing = asyncio.Event()
        release = asyncio.Event()
        closed = asyncio.Event()

        async def operation() -> None:
            started.set()
            await asyncio.Future()

        async def return_resource() -> None:
            releasing.set()
            await release.wait()

        async def close_resource() -> None:
            closed.set()

        resource = DummyManagedResource(close=close_resource)
        self.addAsyncCleanup(resource.close)
        self.addCleanup(release.set)
        await resource.connect()
        active = resource.submit(operation, release=return_resource, track_dispatch=True)
        queued = resource.submit(operation, track_dispatch=True)

        async with asyncio.timeout(2):
            await started.wait()
            resource.begin_cleanup()
            resource.request_deadline_cancellation()
            await releasing.wait()
            resource.request_deadline_cancellation()
            self.assertFalse(resource.cancel_request(active))
            self.assertIs(resource.lifecycle_status().phase, LifecyclePhase.DRAINING)
            self.assertFalse(closed.is_set())
            self.assertIs(resource.request_status(queued).dispatch, DispatchStatus.PENDING)
            self.assertIs((await resource.wait_request(queued)).kind, OutcomeKind.CANCELLED)
            release.set()
            result = await resource.wait_request(active)
            self.assertIs(result.cancellation_reason, CancellationReason.CLEANUP_DEADLINE)
            self.assertIs(resource.request_status(active).dispatch, DispatchStatus.DISPATCHED)
            self.assertIs((await resource.close()).phase, LifecyclePhase.RELEASED)
        self.assertTrue(closed.is_set())

    async def test_cancelled_connect_closes_the_partially_prepared_resource(self) -> None:
        # Keep the close obligation while cancelled preparation finishes unwinding.
        preparing = asyncio.Event()
        unwinding = asyncio.Event()
        release = asyncio.Event()
        closed = asyncio.Event()

        async def prepare() -> None:
            preparing.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                unwinding.set()
                await release.wait()

        async def close_resource() -> None:
            closed.set()

        resource = DummyManagedResource(prepare=prepare, close=close_resource)
        self.addAsyncCleanup(resource.close)
        self.addCleanup(release.set)
        connecting = asyncio.create_task(resource.connect())
        async with asyncio.timeout(2):
            await preparing.wait()
            connecting.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await connecting
            await unwinding.wait()
            self.assertFalse(resource.cancel_connection())
            self.assertFalse(closed.is_set())
            release.set()
            self.assertIs((await resource.close()).phase, LifecyclePhase.RELEASED)
        self.assertTrue(closed.is_set())
        outcome = resource.lifecycle_status().preparation_outcome
        assert outcome is not None
        self.assertIs(outcome.kind, OutcomeKind.CANCELLED)

    async def test_failed_preparation_releases_acquired_resource(self) -> None:
        # Return a preparation failure and still close the acquired resource.
        failure = ValueError('preparation failed')
        closed = asyncio.Event()

        async def prepare() -> None:
            raise failure

        async def close_resource() -> None:
            closed.set()

        resource = DummyManagedResource(prepare=prepare, close=close_resource)
        self.addAsyncCleanup(resource.close)
        async with asyncio.timeout(2):
            self.assertIs((await resource.connect()).failure, failure)
            self.assertIs((await resource.close()).phase, LifecyclePhase.RELEASED)
        self.assertTrue(closed.is_set())

    async def test_interrupted_close_is_retained_without_retry(self) -> None:
        # Retain the interrupted close result across repeated shutdown requests.
        entered = asyncio.Event()
        attempts = 0

        async def close_resource() -> None:
            """
            Record the close attempt and keep it pending until cancellation.
            """
            nonlocal attempts
            attempts += 1
            entered.set()
            await asyncio.Future()

        resource = DummyManagedResource(close=close_resource)
        self.addAsyncCleanup(resource.close)
        await resource.connect()
        resource.begin_cleanup()
        async with asyncio.timeout(2):
            await entered.wait()
            resource.request_deadline_cancellation()
            resource.request_deadline_cancellation()
            status = await resource.close()
            self.assertEqual(status, await resource.close())
        self.assertEqual(attempts, 1)
        self.assertIs(status.phase, LifecyclePhase.RELEASE_UNCONFIRMED)
        self.assertIs(status.release_obligations[0][1], ReleaseStatus.UNCONFIRMED)
        assert status.close_outcome is not None
        self.assertIs(status.close_outcome.cancellation_reason, CancellationReason.CLEANUP_DEADLINE)

    async def test_failed_release_keeps_resource_outstanding(self) -> None:
        # Keep the resource out of provider close when request release fails.
        failure = ValueError('release failed')
        operation_failure = ValueError('request failed')
        closed = asyncio.Event()

        async def operation() -> None:
            raise operation_failure

        async def release() -> None:
            raise failure

        async def close_resource() -> None:
            closed.set()

        resource = DummyManagedResource(close=close_resource)
        self.addAsyncCleanup(resource.close)
        await resource.connect()
        request = resource.submit(operation, release=release)
        async with asyncio.timeout(2):
            self.assertIs((await resource.wait_request(request)).failure, operation_failure)
            status = await resource.close()
        self.assertFalse(closed.is_set())
        self.assertIs(status.phase, LifecyclePhase.RELEASE_OUTSTANDING)
        assert status.pre_close_outcome is not None
        self.assertIs(status.pre_close_outcome.failure, failure)

    async def test_eager_execution_and_cancelled_waiter(self) -> None:
        # Keep a request active after its waiter leaves under eager execution.
        entered = asyncio.Event()
        release = asyncio.Event()

        async def operation() -> None:
            entered.set()
            await release.wait()

        resource = DummyManagedResource()
        self.addAsyncCleanup(resource.close)
        self.addCleanup(release.set)
        loop = asyncio.get_running_loop()
        previous = loop.get_task_factory()
        loop.set_task_factory(asyncio.eager_task_factory)
        try:
            async with asyncio.timeout(2):
                await resource.connect()
                request = resource.submit(operation)
                await entered.wait()
                waiter = asyncio.create_task(resource.wait_request(request))
                waiter.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await waiter
                self.assertIs(resource.request_status(request).phase, RequestPhase.ACTIVE)
                release.set()
                self.assertIs((await resource.wait_request(request)).kind, OutcomeKind.SUCCEEDED)
                self.assertIs((await resource.close()).phase, LifecyclePhase.RELEASED)
        finally:
            loop.set_task_factory(previous)

    async def test_cancellation_precedes_publication_even_when_preparation_resumes_first(self) -> None:
        # Prevent publication if cancellation was requested before the waiter resumed.
        entered = asyncio.Event()
        finish = asyncio.Event()

        async def prepare() -> None:
            entered.set()
            await finish.wait()

        resource = DummyManagedResource(prepare=prepare)
        self.addAsyncCleanup(resource.close)
        self.addCleanup(finish.set)
        connecting = asyncio.create_task(resource.connect())
        async with asyncio.timeout(2):
            await entered.wait()
            finish.set()
            connecting.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await connecting
            outcome = await resource.connect()
            self.assertIs(outcome.kind, OutcomeKind.CANCELLED)
            self.assertIs(outcome.cancellation_reason, CancellationReason.CALLER)
            self.assertIs((await resource.close()).phase, LifecyclePhase.RELEASED)

    async def test_failed_scheduling_does_not_open_resource(self) -> None:
        # Keep a rejected preparation worker from acquiring a close obligation.
        started = asyncio.Event()

        async def prepare() -> None:
            started.set()

        resource = DummyManagedResource(prepare=prepare)
        loop = asyncio.get_running_loop()
        create_task = loop.create_task

        def schedule(work: Coroutine[Any, Any, Any], **options: Any) -> asyncio.Task[Any]:
            """
            Refuse scheduling the preparation worker while allowing other tasks.
            """
            if isinstance(work, CoroutineType) and work.cr_code.co_name == '_prepare':
                raise RuntimeError('scheduler rejected preparation')
            return create_task(work, **options)

        with patch.object(loop, 'create_task', side_effect=schedule):
            with self.assertRaisesRegex(RuntimeError, 'scheduler rejected preparation'):
                await resource.connect()
        status = await resource.close()
        self.assertIs(status.phase, LifecyclePhase.RELEASED)
        self.assertEqual(status.release_obligations, ())
        self.assertFalse(started.is_set())
