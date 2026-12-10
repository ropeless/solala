"""
Exercise managed resource boundaries and retain executable examples of design gaps.
"""

import asyncio
import unittest
from collections.abc import Coroutine
from types import CoroutineType
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

from solala.logger import LOGGER
from solala.runtime.dummy_managed_resource import DummyManagedResource
from solala.runtime.resource_lifecycle import (
    CancellationPhase,
    CancellationReason,
    Cancelled,
    CloseAuthorization,
    DispatchStatus,
    LifecyclePhase,
    OperationKind,
    Outcome,
    OutcomeKind,
    ReleaseObligationId,
    ReleaseStatus,
    RequestExecutionScope,
    RequestId,
    RequestPhase,
    ResourceLifecycle,
)


class _Hold:
    """
    Pause a provider operation until the test releases it.
    """

    def __init__(self, failure: Exception | None = None) -> None:
        """
        Set the optional failure to raise after the gate opens.
        """
        self.entered = asyncio.Event()
        self.resume = asyncio.Event()
        self.cancelled = asyncio.Event()
        self.calls = 0
        self.failure = failure

    async def run(self) -> None:
        """
        Record entry, wait for release and surface a configured failure.
        """
        self.calls += 1
        self.entered.set()
        await self.resume.wait()
        if self.failure is not None:
            raise self.failure

    async def run_through_cancellation(self) -> None:
        """
        Record cancellation and continue waiting for the test to release access.
        """
        try:
            await self.run()
        except asyncio.CancelledError:
            self.cancelled.set()
            await self.resume.wait()
            if self.failure is not None:
                raise self.failure

    async def wait_entered(self) -> None:
        """
        Fail a stuck test if the operation never enters.
        """
        await asyncio.wait_for(self.entered.wait(), 2)


class DummyManagedResourceBoundaryTests(unittest.IsolatedAsyncioTestCase):
    """
    Exercise startup, FIFO admission, provider work, release and shutdown.
    """

    async def test_shutdown_before_start_is_terminal_and_has_no_close_attempt(self) -> None:
        # Reject startup and requests when shutdown ended an unopened lifetime.
        prepare = AsyncMock()
        provider_close = AsyncMock()
        resource = DummyManagedResource(prepare=prepare, close=provider_close)
        resource.begin_cleanup()
        resource.request_deadline_cancellation()
        status = await asyncio.wait_for(resource.close(), 2)
        self.assertIs(status.phase, LifecyclePhase.RELEASED)
        self.assertEqual(status.release_obligations, ())
        self.assertIsNone(status.close_outcome)
        with self.assertRaises(RuntimeError):
            await resource.connect()
        with self.assertRaises(RuntimeError):
            resource.submit(AsyncMock())
        prepare.assert_not_awaited()
        provider_close.assert_not_awaited()

    async def test_requests_are_rejected_during_preparation_and_after_admission_closes(self) -> None:
        # Keep provider startup and shutdown from overlapping with new requests.
        preparation = _Hold()
        closing = _Hold()
        resource = DummyManagedResource(prepare=preparation.run, close=closing.run)
        self.addAsyncCleanup(resource.close)
        self.addCleanup(preparation.resume.set)
        self.addCleanup(closing.resume.set)
        starting = asyncio.create_task(resource.connect())
        await preparation.wait_entered()
        self.assertIs(resource.lifecycle_status().phase, LifecyclePhase.PREPARING)
        with self.assertRaises(RuntimeError):
            resource.submit(AsyncMock())
        preparation.resume.set()
        self.assertIs((await asyncio.wait_for(starting, 2)).kind, OutcomeKind.SUCCEEDED)
        resource.begin_cleanup()
        with self.assertRaises(RuntimeError):
            resource.submit(AsyncMock())
        await closing.wait_entered()
        self.assertIs(resource.lifecycle_status().phase, LifecyclePhase.CLOSING)
        with self.assertRaises(RuntimeError):
            resource.submit(AsyncMock())
        closing.resume.set()
        self.assertIs((await asyncio.wait_for(resource.close(), 2)).phase, LifecyclePhase.RELEASED)
        self.assertEqual(preparation.calls, 1)
        self.assertEqual(closing.calls, 1)

    async def test_cleanup_worker_scheduling_failure_acquires_nothing_and_can_retry(self) -> None:
        # Reject the initial close worker before starting any provider acquisition.
        prepare = AsyncMock()
        resource = DummyManagedResource(prepare=prepare)
        self.addAsyncCleanup(resource.close)
        with patch.object(asyncio.get_running_loop(), 'create_task', side_effect=RuntimeError('close worker refused')):
            with self.assertRaisesRegex(RuntimeError, 'close worker refused'):
                await resource.connect()
        prepare.assert_not_awaited()
        self.assertIs(resource.lifecycle_status().phase, LifecyclePhase.UNOPENED)
        self.assertEqual(resource.lifecycle_status().release_obligations, ())
        self.assertIs((await asyncio.wait_for(resource.connect(), 2)).kind, OutcomeKind.SUCCEEDED)
        prepare.assert_awaited_once_with()

    async def test_shutdown_before_preparation_worker_runs_acquires_nothing(self) -> None:
        # Withdraw registered preparation before a scheduled worker reaches the provider.
        prepare = AsyncMock()
        provider_close = AsyncMock()
        resource = DummyManagedResource(prepare=prepare, close=provider_close)
        starting = asyncio.create_task(resource.connect())
        asyncio.get_running_loop().call_soon(resource.begin_cleanup)
        outcome = await asyncio.wait_for(starting, 2)
        self.assertIs(outcome.cancellation_reason, CancellationReason.SHUTDOWN)
        self.assertIs((await asyncio.wait_for(resource.close(), 2)).phase, LifecyclePhase.RELEASED)
        prepare.assert_not_awaited()
        provider_close.assert_not_awaited()

    async def test_preparation_failure_during_cancellation_is_retained(self) -> None:
        # Separate an actual setup failure during unwind from expected cancellation.
        entered = asyncio.Event()
        unwinding = asyncio.Event()
        allow_failure = asyncio.Event()
        failure = OSError('provider failed during preparation unwind')
        provider_close = AsyncMock()

        async def prepare() -> None:
            entered.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                unwinding.set()
                await allow_failure.wait()
                raise failure

        resource = DummyManagedResource(prepare=prepare, close=provider_close)
        self.addAsyncCleanup(resource.close)
        self.addCleanup(allow_failure.set)
        async with asyncio.timeout(2):
            starting = asyncio.create_task(resource.connect())
            await entered.wait()
            resource.begin_cleanup()
            await unwinding.wait()
            resource.request_deadline_cancellation()
            self.assertFalse(resource.cancel_connection())
            provider_close.assert_not_awaited()
            allow_failure.set()
            self.assertIs((await starting).failure, failure)
            status = await resource.close()
        self.assertIs(status.phase, LifecyclePhase.RELEASED)
        self.assertIsNotNone(status.preparation_outcome)
        provider_close.assert_awaited_once_with()

    async def test_close_waiter_cancellation_during_drain_leaves_cleanup_running(self) -> None:
        # Leave release and eventual provider close with their owner when a waiter exits.
        active = _Hold()
        provider_close = AsyncMock()
        resource = DummyManagedResource(close=provider_close)
        self.addAsyncCleanup(resource.close)
        self.addCleanup(active.resume.set)
        await asyncio.wait_for(resource.connect(), 2)
        request = resource.submit(active.run)
        await active.wait_entered()
        entered = asyncio.Event()

        async def wait_for_close() -> None:
            entered.set()
            await resource.close()

        waiter = asyncio.create_task(wait_for_close())
        await asyncio.wait_for(entered.wait(), 2)
        waiter.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(waiter, 2)
        self.assertIs(resource.lifecycle_status().phase, LifecyclePhase.DRAINING)
        provider_close.assert_not_awaited()
        active.resume.set()
        self.assertIs((await asyncio.wait_for(resource.wait_request(request), 2)).kind, OutcomeKind.SUCCEEDED)
        self.assertIs((await asyncio.wait_for(resource.close(), 2)).phase, LifecyclePhase.RELEASED)
        provider_close.assert_awaited_once_with()

    async def test_only_queued_cancellation_withdraws_without_invoking_release(self) -> None:
        # Distinguish withdrawing the scheduled queue head from cancelling admitted work.
        work = AsyncMock()
        release = AsyncMock()
        resource = DummyManagedResource()
        self.addAsyncCleanup(resource.close)
        await asyncio.wait_for(resource.connect(), 2)
        withdrawn = resource.submit(work, release=release, track_dispatch=True)
        self.assertTrue(resource.cancel_request(withdrawn))
        self.assertFalse(resource.cancel_request(withdrawn))
        following = resource.submit(AsyncMock())
        self.assertIs((await asyncio.wait_for(resource.wait_request(following), 2)).kind, OutcomeKind.SUCCEEDED)
        outcome = await asyncio.wait_for(resource.wait_request(withdrawn), 2)
        self.assertIs(outcome.cancellation_reason, CancellationReason.CALLER)
        self.assertIs(resource.request_status(withdrawn).dispatch, DispatchStatus.PENDING)
        work.assert_not_awaited()
        release.assert_not_awaited()

    async def test_failed_request_worker_scheduling_does_not_stall_the_queue(self) -> None:
        # Record scheduler rejection without dispatching the request or running release.
        failure = RuntimeError('request worker refused')
        work = AsyncMock()
        release = AsyncMock()
        resource = DummyManagedResource()
        self.addAsyncCleanup(resource.close)
        await asyncio.wait_for(resource.connect(), 2)
        with patch.object(asyncio.get_running_loop(), 'create_task', side_effect=failure):
            rejected = resource.submit(work, release=release, track_dispatch=True)
        following = resource.submit(AsyncMock())
        self.assertIs((await asyncio.wait_for(resource.wait_request(rejected), 2)).failure, failure)
        self.assertIs((await asyncio.wait_for(resource.wait_request(following), 2)).kind, OutcomeKind.SUCCEEDED)
        self.assertIs(resource.request_status(rejected).dispatch, DispatchStatus.PENDING)
        work.assert_not_awaited()
        release.assert_not_awaited()

    async def test_waiter_can_leave_before_a_late_request_failure(self) -> None:
        # Retrieve a provider failure after its first observer stops waiting.
        failure = OSError('late request failure')
        provider = _Hold(failure)
        release = AsyncMock()
        resource = DummyManagedResource()
        self.addAsyncCleanup(resource.close)
        self.addCleanup(provider.resume.set)
        await asyncio.wait_for(resource.connect(), 2)
        request = resource.submit(provider.run, release=release, track_dispatch=True)
        await provider.wait_entered()
        entered = asyncio.Event()

        async def observe() -> None:
            entered.set()
            await resource.wait_request(request)

        waiter = asyncio.create_task(observe())
        await asyncio.wait_for(entered.wait(), 2)
        waiter.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(waiter, 2)
        provider.resume.set()
        outcome = await asyncio.wait_for(resource.wait_request(request), 2)
        self.assertIs(outcome.failure, failure)
        self.assertIs(resource.request_status(request).dispatch, DispatchStatus.DISPATCHED)
        release.assert_awaited_once_with()

    async def test_active_provider_can_finish_successfully_after_cancellation(self) -> None:
        # Preserve the actual result when an active operation absorbs cancellation.
        entered = asyncio.Event()
        cancelling = asyncio.Event()
        complete = asyncio.Event()
        release = AsyncMock()
        provider_close = AsyncMock()

        async def operation() -> None:
            entered.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancelling.set()
                await complete.wait()

        resource = DummyManagedResource(close=provider_close)
        self.addAsyncCleanup(resource.close)
        self.addCleanup(complete.set)
        await asyncio.wait_for(resource.connect(), 2)
        request = resource.submit(operation, release=release)
        async with asyncio.timeout(2):
            await entered.wait()
            self.assertTrue(resource.cancel_request(request))
            await cancelling.wait()
            resource.request_deadline_cancellation()
            provider_close.assert_not_awaited()
            self.assertFalse(resource.cancel_request(request))
            complete.set()
            self.assertIs((await resource.wait_request(request)).kind, OutcomeKind.SUCCEEDED)
            self.assertIs((await resource.close()).phase, LifecyclePhase.RELEASED)
        release.assert_awaited_once_with()

    async def test_retirement_reports_one_cancellation_and_discards_the_late_reply(self) -> None:
        # Deliver cancellation to both observers before the provider releases access.
        started = asyncio.Event()
        cancelled = asyncio.Event()
        release = asyncio.Event()
        close = AsyncMock()
        report = Mock()
        lifecycle = ResourceLifecycle('delegate')
        lifecycle.adopt_prepared_resource((ReleaseObligationId(0),), close)
        self.addAsyncCleanup(lifecycle.close_resource)
        self.addCleanup(release.set)

        async def execute(scope: RequestExecutionScope) -> int:
            """
            Keep access until released and then return a late value.
            """
            with scope:
                scope.activate()
                started.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    cancelled.set()
                    await release.wait()
                return 7
            raise AssertionError('The operation should handle retirement cancellation')

        request = lifecycle.queue_request(execute, None, track_dispatch=False, on_result=report)
        async with asyncio.timeout(2):
            await started.wait()
            lifecycle.start_draining()
            self.assertEqual(await request.wait(), Cancelled(CancellationReason.RETIREMENT))
            await cancelled.wait()
            close.assert_not_awaited()
            release.set()
            await lifecycle.close_resource()
        report.assert_called_once_with(Cancelled(CancellationReason.RETIREMENT))
        close.assert_awaited_once()

    async def test_deadline_requests_cancellation_of_active_return_once(self) -> None:
        # Request cancellation once and keep tracking release until the provider responds.
        release = _Hold()
        provider_close = AsyncMock()
        resource = DummyManagedResource(close=provider_close)
        self.addAsyncCleanup(resource.close)
        self.addCleanup(release.resume.set)
        await asyncio.wait_for(resource.connect(), 2)
        cancelled = asyncio.Event()

        async def return_access() -> None:
            """
            Handle deadline cancellation before confirming release.
            """
            try:
                await release.run()
            except asyncio.CancelledError:
                cancelled.set()
                await release.resume.wait()

        request = resource.submit(AsyncMock(), release=return_access)
        await release.wait_entered()
        self.assertIs(resource.request_status(request).phase, RequestPhase.RELEASING)
        resource.request_deadline_cancellation()
        await asyncio.wait_for(cancelled.wait(), 2)
        resource.request_deadline_cancellation()
        self.assertFalse(resource.cancel_request(request))
        self.assertIs(resource.lifecycle_status().phase, LifecyclePhase.DRAINING)
        provider_close.assert_not_awaited()
        release.resume.set()
        self.assertIs((await asyncio.wait_for(resource.wait_request(request), 2)).kind, OutcomeKind.SUCCEEDED)
        self.assertIs((await asyncio.wait_for(resource.close(), 2)).phase, LifecyclePhase.RELEASED)
        provider_close.assert_awaited_once_with()

    async def test_late_close_failure_survives_an_abandoned_shutdown_waiter(self) -> None:
        # Deliver a late close failure to a later observer while retaining the obligation.
        release = _Hold()
        failure = OSError('late close failure')
        closing = _Hold(failure)
        resource = DummyManagedResource(close=closing.run)
        self.addAsyncCleanup(resource.close)
        self.addCleanup(release.resume.set)
        self.addCleanup(closing.resume.set)
        await asyncio.wait_for(resource.connect(), 2)
        async def return_access() -> None:
            """
            Finish releasing access after the deadline requests cancellation.
            """
            try:
                await release.run()
            except asyncio.CancelledError:
                await release.resume.wait()

        resource.submit(AsyncMock(), release=return_access)
        await release.wait_entered()
        entered = asyncio.Event()

        async def wait_for_close() -> None:
            entered.set()
            await resource.close()

        waiter = asyncio.create_task(wait_for_close())
        async with asyncio.timeout(2):
            await entered.wait()
            resource.request_deadline_cancellation()
            waiter.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await waiter
            release.resume.set()
            await closing.wait_entered()
            resource.request_deadline_cancellation()
            closing.resume.set()
            status = await resource.close()
        self.assertIs(status.phase, LifecyclePhase.RELEASE_UNCONFIRMED)
        assert status.close_outcome is not None
        self.assertIs(status.close_outcome.failure, failure)
        self.assertEqual(closing.calls, 1)

    async def test_cleanup_failure_during_cancellation_remains_a_failure(self) -> None:
        # Preserve failure raised while an already running close handles cancellation.
        entered = asyncio.Event()
        unwinding = asyncio.Event()
        finish = asyncio.Event()
        failure = OSError('provider close failed while unwinding')

        async def close_provider() -> None:
            entered.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                unwinding.set()
                await finish.wait()
                raise failure

        resource = DummyManagedResource(close=close_provider)
        self.addAsyncCleanup(resource.close)
        self.addCleanup(finish.set)
        await asyncio.wait_for(resource.connect(), 2)
        resource.begin_cleanup()
        async with asyncio.timeout(2):
            await entered.wait()
            resource.request_deadline_cancellation()
            await unwinding.wait()
            resource.request_deadline_cancellation()
            finish.set()
            status = await resource.close()
        self.assertIs(status.phase, LifecyclePhase.RELEASE_UNCONFIRMED)
        assert status.close_outcome is not None
        self.assertIs(status.close_outcome.kind, OutcomeKind.FAILED)
        self.assertIs(status.close_outcome.failure, failure)

    async def test_independent_retirements_progress_when_a_peer_is_stuck(self) -> None:
        # Drain and close a different delegate while one active delegate cannot finish.
        held = _Hold()
        first_close = AsyncMock()
        other_close = AsyncMock()
        first = DummyManagedResource(close=first_close)
        other = DummyManagedResource(close=other_close)
        self.addAsyncCleanup(first.close)
        self.addAsyncCleanup(other.close)
        self.addCleanup(held.resume.set)
        await asyncio.wait_for(first.connect(), 2)
        await asyncio.wait_for(other.connect(), 2)
        first.submit(held.run)
        await held.wait_entered()
        first.begin_cleanup()
        self.assertIs((await asyncio.wait_for(other.close(), 2)).phase, LifecyclePhase.RELEASED)
        other_close.assert_awaited_once_with()
        first_close.assert_not_awaited()
        self.assertIs(first.lifecycle_status().phase, LifecyclePhase.DRAINING)

    async def test_request_failure_and_close_failure_are_independent(self) -> None:
        # Preserve both failure causes when shutdown follows a failed request.
        request_error = OSError('request failed')
        close_error = RuntimeError('close failed')
        release = AsyncMock()
        resource = DummyManagedResource(close=AsyncMock(side_effect=close_error))
        await asyncio.wait_for(resource.connect(), 2)
        request = resource.submit(AsyncMock(side_effect=request_error), release=release)
        outcome = await asyncio.wait_for(resource.wait_request(request), 2)
        status = await asyncio.wait_for(resource.close(), 2)
        self.assertIs(outcome.failure, request_error)
        release.assert_awaited_once_with()
        assert status.close_outcome is not None
        self.assertIs(status.close_outcome.failure, close_error)

    async def test_close_waiter_cancellation_during_close_preserves_the_provider_attempt(self) -> None:
        # Let another shutdown waiter join a provider close after the first waiter is cancelled.
        closing = _Hold()
        resource = DummyManagedResource(close=closing.run)
        self.addAsyncCleanup(resource.close)
        self.addCleanup(closing.resume.set)
        await asyncio.wait_for(resource.connect(), 2)
        waiter = asyncio.create_task(resource.close())
        await closing.wait_entered()
        waiter.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(waiter, 2)
        self.assertIs(resource.lifecycle_status().phase, LifecyclePhase.CLOSING)
        closing.resume.set()
        self.assertIs((await asyncio.wait_for(resource.close(), 2)).phase, LifecyclePhase.RELEASED)
        self.assertEqual(closing.calls, 1)

    async def test_active_provider_failure_during_cancellation_still_releases_before_close(self) -> None:
        # Keep the provider failure as the request outcome even when cancellation initiated unwind.
        entered = asyncio.Event()
        unwinding = asyncio.Event()
        fail = asyncio.Event()
        failure = OSError('provider failed after receiving cancellation')
        return_operation = _Hold()
        provider_close = AsyncMock()

        async def operation() -> None:
            """
            Delay the provider's unwind, then raise its failure.
            """
            entered.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                unwinding.set()
                await fail.wait()
                raise failure

        resource = DummyManagedResource(close=provider_close)
        self.addAsyncCleanup(resource.close)
        self.addCleanup(fail.set)
        self.addCleanup(return_operation.resume.set)
        await asyncio.wait_for(resource.connect(), 2)
        request = resource.submit(operation, release=return_operation.run, track_dispatch=True)
        async with asyncio.timeout(2):
            await entered.wait()
            resource.request_deadline_cancellation()
            await unwinding.wait()
            self.assertFalse(resource.cancel_request(request))
            fail.set()
            await return_operation.entered.wait()
            self.assertIs(resource.request_status(request).phase, RequestPhase.RELEASING)
            self.assertIs(resource.request_status(request).dispatch, DispatchStatus.DISPATCHED)
            provider_close.assert_not_awaited()
            return_operation.resume.set()
            self.assertIs((await resource.wait_request(request)).failure, failure)
            self.assertIs((await resource.close()).phase, LifecyclePhase.RELEASED)
        provider_close.assert_awaited_once_with()


class ResourceLifecycleTransitionTests(unittest.IsolatedAsyncioTestCase):
    """
    Exercise states that the serial dummy does not expose as separate barriers.
    """

    def _operation_outcome(
            self,
            kind: OutcomeKind,
            *,
            failure: BaseException | None = None,
    ) -> Outcome:
        """
        Record a synthetic operation result on the event-loop clock.
        """
        return Outcome(kind, asyncio.get_running_loop().time(), failure, None)

    async def test_prepared_replacement_and_retiring_delegate_have_independent_lifetimes(self) -> None:
        # Withdraw a prepared replacement at cut-off while an old transaction drains.
        old, replacement = ResourceLifecycle('outgoing delegate'), ResourceLifecycle('replacement delegate')
        transport = ReleaseObligationId(0)
        transaction = RequestId(0)
        for lifetime in (old, replacement):
            lifetime.begin_preparation(Mock())
            lifetime.record_close_obligation(transport)
            lifetime.finish_preparation(self._operation_outcome(OutcomeKind.SUCCEEDED))
            self.assertIs(lifetime.status().phase, LifecyclePhase.PREPARED)
            self.assertFalse(lifetime.can_admit_requests())
        old.accept_prepared()
        old.enqueue_request(transaction, dispatch=DispatchStatus.NOT_APPLICABLE)
        old.admit_request(transaction, Mock())
        old.activate_request(transaction)
        old.begin_retirement()
        self.assertIs(old.status().phase, LifecyclePhase.RETIREMENT_PENDING)
        old.begin_drain()
        old.authorize_close()
        replacement.begin_drain()
        replacement.confirm_drained()
        self.assertFalse(replacement.can_start_close())
        replacement.authorize_close()
        replacement.begin_close(Mock())
        replacement.record_release(transport, ReleaseStatus.CONFIRMED)
        replacement.finish_cleanup(self._operation_outcome(OutcomeKind.SUCCEEDED))
        self.assertIs(replacement.status().phase, LifecyclePhase.RELEASED)
        self.assertIs(old.status().phase, LifecyclePhase.DRAINING)
        self.assertFalse(old.can_start_close())
        old.begin_request_release(transaction)
        old.record_request_release(transaction, ReleaseStatus.CONFIRMED)
        old.finish_request(transaction, self._operation_outcome(OutcomeKind.SUCCEEDED))
        old.confirm_drained()
        self.assertTrue(old.can_start_close())

    async def test_drain_accounts_for_concurrent_database_reservations_in_all_active_phases(self) -> None:
        # Require release of acquiring, active, and already returning reservations.
        lifetime = ResourceLifecycle('test resource')
        requests = tuple(RequestId(number) for number in range(3))
        lifetime.begin_preparation(Mock())
        lifetime.record_close_obligation(ReleaseObligationId(0))
        lifetime.finish_preparation(self._operation_outcome(OutcomeKind.SUCCEEDED))
        lifetime.accept_prepared()
        for request in requests:
            lifetime.enqueue_request(request, dispatch=DispatchStatus.NOT_APPLICABLE)
            lifetime.admit_request(request, Mock())
        lifetime.activate_request(requests[1])
        lifetime.activate_request(requests[2])
        lifetime.begin_request_release(requests[2])
        lifetime.record_request_release(requests[2], ReleaseStatus.CONFIRMED)
        lifetime.begin_drain()
        lifetime.authorize_close()
        with self.assertRaises(RuntimeError):
            lifetime.confirm_drained()
        lifetime.finish_request(requests[2], self._operation_outcome(OutcomeKind.SUCCEEDED))
        with self.assertRaises(RuntimeError):
            lifetime.confirm_drained()
        lifetime.begin_request_release(requests[1])
        lifetime.record_request_release(requests[1], ReleaseStatus.CONFIRMED)
        lifetime.finish_request(requests[1], self._operation_outcome(OutcomeKind.CANCELLED))
        with self.assertRaises(RuntimeError):
            lifetime.confirm_drained()
        lifetime.begin_request_release(requests[0])
        lifetime.record_request_release(requests[0], ReleaseStatus.CONFIRMED)
        lifetime.finish_request(requests[0], self._operation_outcome(OutcomeKind.FAILED, failure=OSError('acquisition failed')))
        lifetime.confirm_drained()
        self.assertTrue(lifetime.can_start_close())

    async def test_cutoff_preparation_cancellation_and_independent_release_obligations(self) -> None:
        # Retain every acquired transport while configuration cut-off cancels preparation.
        lifetime = ResourceLifecycle('test resource')
        request_cancel = Mock()
        first, second, third = (ReleaseObligationId(i) for i in range(3))
        lifetime.begin_preparation(request_cancel)
        for obligation in (first, second, third):
            lifetime.record_close_obligation(obligation)
        with self.assertRaises(RuntimeError):
            lifetime.record_close_obligation(first)
        self.assertTrue(lifetime.request_cancellation(OperationKind.PREPARATION, CancellationReason.CONFIGURATION_CUTOFF))
        lifetime.mark_cancellation_unwinding(OperationKind.PREPARATION)
        self.assertIs(lifetime.cancellation_status(OperationKind.PREPARATION), CancellationPhase.UNWINDING)
        self.assertFalse(lifetime.request_cancellation(OperationKind.PREPARATION, CancellationReason.CLEANUP_DEADLINE))
        request_cancel.assert_called_once_with()
        lifetime.finish_preparation(self._operation_outcome(OutcomeKind.CANCELLED))
        self.assertIs(lifetime.cancellation_status(OperationKind.PREPARATION), CancellationPhase.SETTLED)
        self.assertIs(lifetime.status().phase, LifecyclePhase.DRAINING)
        lifetime.confirm_drained()
        lifetime.authorize_close()
        lifetime.begin_close(Mock())
        lifetime.record_release(first, ReleaseStatus.CONFIRMED)
        lifetime.record_release(second, ReleaseStatus.UNCONFIRMED)
        failure = OSError('one transport stayed open')
        lifetime.finish_cleanup(self._operation_outcome(OutcomeKind.FAILED, failure=failure))
        status = await asyncio.wait_for(lifetime.wait_for_cleanup(), 2)
        self.assertIs(status.phase, LifecyclePhase.RELEASE_OUTSTANDING)
        self.assertEqual(dict(status.release_obligations), {
            first: ReleaseStatus.CONFIRMED,
            second: ReleaseStatus.UNCONFIRMED,
            third: ReleaseStatus.OUTSTANDING,
        })
        assert status.close_outcome is not None
        self.assertIs(status.close_outcome.failure, failure)
        with self.assertRaises(RuntimeError):
            lifetime.record_release(first, ReleaseStatus.OUTSTANDING)

    async def test_close_permission_is_independent_and_cannot_be_reused(self) -> None:
        # Require both drain completion and authorization, in either order.
        for authorize_first in (True, False):
            with self.subTest(authorize_first=authorize_first):
                lifetime = ResourceLifecycle('test resource')
                obligation = ReleaseObligationId(0)
                lifetime.begin_preparation(Mock())
                lifetime.record_close_obligation(obligation)
                lifetime.finish_preparation(self._operation_outcome(OutcomeKind.SUCCEEDED))
                lifetime.begin_drain()
                if authorize_first:
                    lifetime.authorize_close()
                    lifetime.authorize_close()
                else:
                    lifetime.confirm_drained()
                self.assertFalse(lifetime.can_start_close())
                with self.assertRaises(RuntimeError):
                    lifetime.begin_close(Mock())
                if authorize_first:
                    lifetime.confirm_drained()
                else:
                    lifetime.authorize_close()
                lifetime.begin_close(Mock())
                self.assertIs(lifetime.status().close_authorization, CloseAuthorization.CONSUMED)
                with self.assertRaises(RuntimeError):
                    lifetime.begin_close(Mock())
                lifetime.record_release(obligation, ReleaseStatus.CONFIRMED)
                lifetime.finish_cleanup(self._operation_outcome(OutcomeKind.SUCCEEDED))
                with self.assertRaises(RuntimeError):
                    lifetime.authorize_close()

    async def test_cancellation_callback_failure_does_not_drop_obligation_or_reissue(self) -> None:
        # Surface cancellation delivery failure while retaining the original resource.
        lifetime = ResourceLifecycle('test resource')
        obligation = ReleaseObligationId(0)
        failure = OSError('provider cancellation request failed')
        callback = Mock(side_effect=failure)
        lifetime.begin_preparation(callback)
        lifetime.record_close_obligation(obligation)
        with self.assertRaises(OSError) as raised:
            lifetime.request_cancellation(OperationKind.PREPARATION, CancellationReason.SHUTDOWN)
        self.assertIs(raised.exception, failure)
        self.assertFalse(lifetime.request_cancellation(OperationKind.PREPARATION, CancellationReason.CLEANUP_DEADLINE))
        callback.assert_called_once_with()
        self.assertIs(lifetime.status().phase, LifecyclePhase.PREPARING)
        self.assertEqual(dict(lifetime.status().release_obligations), {obligation: ReleaseStatus.OUTSTANDING})
        self.assertIs(lifetime.cancellation_reason(OperationKind.PREPARATION), CancellationReason.SHUTDOWN)

    async def test_close_callback_failure_does_not_prevent_late_confirmation(self) -> None:
        # Let a provider confirm release after a cancellation request itself fails.
        lifetime = ResourceLifecycle('test resource')
        obligation = ReleaseObligationId(0)
        lifetime.begin_preparation(Mock())
        lifetime.record_close_obligation(obligation)
        lifetime.finish_preparation(self._operation_outcome(OutcomeKind.SUCCEEDED))
        lifetime.begin_drain()
        lifetime.authorize_close()
        lifetime.confirm_drained()
        callback = Mock(side_effect=OSError('could not interrupt close'))
        lifetime.begin_close(callback)
        with self.assertRaises(OSError):
            lifetime.request_cancellation(OperationKind.CLOSE, CancellationReason.CLEANUP_DEADLINE)
        self.assertFalse(lifetime.request_cancellation(OperationKind.CLOSE, CancellationReason.CLEANUP_DEADLINE))
        callback.assert_called_once_with()
        self.assertIs(lifetime.status().phase, LifecyclePhase.CLOSING)
        lifetime.record_release(obligation, ReleaseStatus.CONFIRMED)
        lifetime.finish_cleanup(self._operation_outcome(OutcomeKind.SUCCEEDED))
        self.assertIs((await asyncio.wait_for(lifetime.wait_for_cleanup(), 2)).phase, LifecyclePhase.RELEASED)

    async def test_queue_must_settle_before_retirement_and_dispatch_requires_active_request(self) -> None:
        # Guard retirement, admission and dispatch transitions against invalid order.
        lifetime = ResourceLifecycle('test resource')
        request = RequestId(0)
        with self.assertRaises(RuntimeError):
            lifetime.accept_prepared()
        lifetime.begin_preparation(Mock())
        lifetime.finish_preparation(self._operation_outcome(OutcomeKind.SUCCEEDED))
        lifetime.accept_prepared()
        lifetime.enqueue_request(request, dispatch=DispatchStatus.PENDING)
        with self.assertRaises(RuntimeError):
            lifetime.record_dispatch(request)
        with self.assertRaises(RuntimeError):
            lifetime.begin_drain()
        lifetime.finish_request(request, self._operation_outcome(OutcomeKind.CANCELLED))
        self.assertIs(lifetime.request_status(request).dispatch, DispatchStatus.PENDING)
        lifetime.begin_drain()
        with self.assertRaises(RuntimeError):
            lifetime.enqueue_request(RequestId(1), dispatch=DispatchStatus.PENDING)

    async def test_shutdown_observers_are_independent_in_both_drain_and_close(self) -> None:
        # Cancel one observer in each phase without affecting terminal outcome delivery.
        lifetime = ResourceLifecycle('test resource')
        obligation = ReleaseObligationId(0)
        lifetime.begin_preparation(Mock())
        lifetime.record_close_obligation(obligation)
        lifetime.finish_preparation(self._operation_outcome(OutcomeKind.SUCCEEDED))
        lifetime.begin_drain()
        lifetime.authorize_close()
        survivor = asyncio.create_task(lifetime.wait_for_cleanup())
        for phase in (LifecyclePhase.DRAINING, LifecyclePhase.CLOSING):
            with self.subTest(phase=phase):
                self.assertIs(lifetime.status().phase, phase)
                entered = asyncio.Event()

                async def observe() -> None:
                    entered.set()
                    await lifetime.wait_for_cleanup()

                observer = asyncio.create_task(observe())
                await asyncio.wait_for(entered.wait(), 2)
                observer.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await observer
                self.assertFalse(survivor.done())
                if phase is LifecyclePhase.DRAINING:
                    lifetime.confirm_drained()
                    lifetime.begin_close(Mock())
        lifetime.record_release(obligation, ReleaseStatus.CONFIRMED)
        lifetime.finish_cleanup(self._operation_outcome(OutcomeKind.SUCCEEDED))
        self.assertEqual(await asyncio.wait_for(survivor, 2), lifetime.status())

    async def test_acquiring_reservation_handles_cancellation_between_admission_and_use(self) -> None:
        # Keep a cancelled acquisition counted through release and prevent dispatch.
        lifetime = ResourceLifecycle('test resource')
        obligation = ReleaseObligationId(0)
        request = RequestId(0)
        cancel = Mock()
        lifetime.begin_preparation(Mock())
        lifetime.record_close_obligation(obligation)
        lifetime.finish_preparation(self._operation_outcome(OutcomeKind.SUCCEEDED))
        lifetime.accept_prepared()
        lifetime.enqueue_request(request, dispatch=DispatchStatus.PENDING)
        lifetime.admit_request(request, cancel)
        lifetime.begin_drain()
        lifetime.authorize_close()
        self.assertTrue(lifetime.request_cancellation(request, CancellationReason.CLEANUP_DEADLINE))
        lifetime.mark_cancellation_unwinding(request)
        self.assertIs(lifetime.request_status(request).cancellation, CancellationPhase.UNWINDING)
        with self.assertRaises(RuntimeError):
            lifetime.confirm_drained()
        lifetime.begin_request_release(request)
        self.assertFalse(lifetime.request_cancellation(request, CancellationReason.CALLER))
        cancel.assert_called_once_with()
        lifetime.record_request_release(request, ReleaseStatus.CONFIRMED)
        lifetime.finish_request(request, self._operation_outcome(OutcomeKind.CANCELLED))
        self.assertIs(lifetime.request_status(request).dispatch, DispatchStatus.PENDING)
        lifetime.confirm_drained()
        self.assertTrue(lifetime.can_start_close())

    async def test_status_snapshot_retains_original_evidence_after_close(self) -> None:
        # Preserve the observed state and time as the resource advances to a terminal outcome.
        lifetime = ResourceLifecycle('test resource')
        obligation = ReleaseObligationId(0)
        lifetime.begin_preparation(Mock())
        lifetime.record_close_obligation(obligation)
        lifetime.finish_preparation(self._operation_outcome(OutcomeKind.SUCCEEDED))
        lifetime.begin_drain()
        snapshot = lifetime.status()
        lifetime.confirm_drained()
        lifetime.authorize_close()
        lifetime.begin_close(Mock())
        lifetime.record_release(obligation, ReleaseStatus.CONFIRMED)
        completed = self._operation_outcome(OutcomeKind.SUCCEEDED)
        lifetime.finish_cleanup(completed)
        self.assertIs(snapshot.phase, LifecyclePhase.DRAINING)
        self.assertEqual(dict(snapshot.release_obligations), {obligation: ReleaseStatus.OUTSTANDING})
        self.assertIsNone(snapshot.close_outcome)
        self.assertIs((await lifetime.wait_for_cleanup()).close_outcome, completed)


class LifecycleRegressionTests(unittest.IsolatedAsyncioTestCase):
    """
    Protect the shutdown and cancellation guarantees covered by the lifecycle review.
    """

    async def test_joining_startup_waiter_cannot_cancel_the_primary_preparation(self) -> None:
        # A later observer leaving startup should leave the initiating owner's preparation running.
        preparation = _Hold()
        resource = DummyManagedResource(prepare=preparation.run)
        self.addAsyncCleanup(resource.close)
        self.addCleanup(preparation.resume.set)
        primary = asyncio.create_task(resource.connect())
        await preparation.wait_entered()
        joined = asyncio.Event()

        async def observe_startup() -> None:
            joined.set()
            await resource.connect()

        observer = asyncio.create_task(observe_startup())
        await asyncio.wait_for(joined.wait(), 2)
        observer.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await observer
        preparation.resume.set()
        outcome = await asyncio.wait_for(primary, 2)
        self.assertIs(outcome.kind, OutcomeKind.SUCCEEDED)

    async def test_worker_cancelled_before_dispatch_settles_request_and_releases_queue_position(self) -> None:
        # A scheduler-cancelled worker should leave a terminal outcome and a usable queue.
        resource = DummyManagedResource()
        await asyncio.wait_for(resource.connect(), 2)
        loop = asyncio.get_running_loop()
        create_task = loop.create_task
        captured: list[asyncio.Task[Any]] = []
        errors: list[dict[str, Any]] = []
        finished = asyncio.Event()
        work = AsyncMock()
        old_handler = loop.get_exception_handler()

        def schedule(coroutine: Coroutine[Any, Any, Any], **options: Any) -> asyncio.Task[Any]:
            """
            Retain the request worker so cancellation can reach it before its first turn.
            """
            task = create_task(coroutine, **options)
            captured.append(task)
            return task

        try:
            loop.set_exception_handler(lambda _loop, context: errors.append(context))
            with patch.object(loop, 'create_task', side_effect=schedule):
                request = resource.submit(work, track_dispatch=True)
            worker, = captured
            worker.add_done_callback(lambda _task: finished.set())
            worker.cancel()
            await asyncio.wait_for(finished.wait(), 2)
            work.assert_not_awaited()
            self.assertIs(resource.request_status(request).phase, RequestPhase.FINISHED)
            self.assertFalse(errors)
            self.assertIs((await asyncio.wait_for(resource.wait_request(request), 2)).kind, OutcomeKind.CANCELLED)
            following = resource.submit(AsyncMock())
            self.assertIs((await asyncio.wait_for(resource.wait_request(following), 2)).kind, OutcomeKind.SUCCEEDED)
            self.assertIs((await asyncio.wait_for(resource.close(), 2)).phase, LifecyclePhase.RELEASED)
        finally:
            loop.set_exception_handler(old_handler)
            resource.begin_cleanup()

    async def test_successful_cleanup_cannot_settle_while_a_request_is_active(self) -> None:
        # Require a confirmed drain before claiming successful clean-up.
        lifetime = ResourceLifecycle('test resource')
        now = asyncio.get_running_loop().time()
        outcome = Outcome(OutcomeKind.SUCCEEDED, now, None, None)
        resource = ReleaseObligationId(0)
        request = RequestId(0)
        lifetime.begin_preparation(Mock())
        lifetime.record_close_obligation(resource)
        lifetime.finish_preparation(outcome)
        lifetime.accept_prepared()
        lifetime.enqueue_request(request, dispatch=DispatchStatus.NOT_APPLICABLE)
        lifetime.admit_request(request, Mock())
        lifetime.activate_request(request)
        lifetime.begin_drain()
        lifetime.authorize_close()
        with self.assertRaises(RuntimeError):
            lifetime.finish_cleanup(outcome)
        self.assertIs(lifetime.status().phase, LifecyclePhase.DRAINING)

    async def test_failed_release_leaves_provider_close_outcome_unset(self) -> None:
        # Distinguish an unsuccessful drain from an attempted provider close.
        provider_close = AsyncMock()
        return_failure = OSError('could not return the resource')
        resource = DummyManagedResource(close=provider_close)
        await asyncio.wait_for(resource.connect(), 2)
        request = resource.submit(AsyncMock(), release=AsyncMock(side_effect=return_failure))
        outcome = await asyncio.wait_for(resource.wait_request(request), 2)
        status = await asyncio.wait_for(resource.close(), 2)
        self.assertIs(outcome.failure, return_failure)
        self.assertIs(status.phase, LifecyclePhase.RELEASE_OUTSTANDING)
        provider_close.assert_not_awaited()
        assert status.pre_close_outcome is not None
        self.assertIs(status.pre_close_outcome.failure, return_failure)
        self.assertIsNone(status.close_outcome)


class LauncherTeardownRegressionTests(unittest.TestCase):
    """
    Check the lifetime guarantee at the boundary of a launcher-owned event loop.
    """

    def test_runner_teardown_records_outstanding_release_when_close_cannot_start(self) -> None:
        # A launcher should settle an outstanding close or record an unresolved outcome.
        active = asyncio.Event()
        released = asyncio.Event()
        provider_close = AsyncMock()
        resource = DummyManagedResource(close=provider_close)

        async def work() -> None:
            active.set()
            await asyncio.Future()

        async def release() -> None:
            released.set()

        async def run_until_deadline() -> None:
            """
            Leave the runner with an active reservation that prevents resource closure.
            """
            await resource.connect()
            resource.submit(work, release=release)
            await asyncio.wait_for(active.wait(), 2)
            resource.begin_cleanup()
            self.assertIs(resource.lifecycle_status().phase, LifecyclePhase.DRAINING)
            # Simulate the launcher deadline by leaving the runner while work is outstanding.

        with asyncio.Runner() as runner:
            runner.run(run_until_deadline())
        self.assertTrue(released.is_set())
        # Runner cancels the parked close worker. The request still reaches release.
        self.assertIn(resource.lifecycle_status().phase, (
            LifecyclePhase.RELEASED, LifecyclePhase.RELEASE_OUTSTANDING, LifecyclePhase.RELEASE_UNCONFIRMED,
        ))

class LifecycleLoggingTests(unittest.IsolatedAsyncioTestCase):
    """
    Verify readable, non-duplicated diagnostics for resource phase changes.
    """

    async def test_named_resource_logs_each_actual_transition_once(self) -> None:
        # Report the resource name and both phases on the Solala logger.
        resource = DummyManagedResource(logging_name='history pool')
        with self.assertLogs('solala', level='DEBUG') as logs:
            await asyncio.wait_for(resource.connect(), 2)
            resource.begin_cleanup()
            resource.begin_cleanup()
            await asyncio.wait_for(resource.close(), 2)

        expected = (
            ('UNOPENED', 'PREPARING'),
            ('PREPARING', 'PREPARED'),
            ('PREPARED', 'AVAILABLE'),
            ('AVAILABLE', 'DRAINING'),
            ('DRAINING', 'DRAINED'),
            ('DRAINED', 'CLOSING'),
            ('CLOSING', 'RELEASED'),
        )
        self.assertEqual(
            [record.getMessage() for record in logs.records],
            [f'history pool lifecycle: {before} -> {after}' for before, after in expected] + ['history pool closed'],
        )

    async def test_deadline_cancels_requests_when_provider_cancellation_and_logging_fail(self) -> None:
        # Deliver deadline cancellation even when a provider and its logger both fail.
        lifecycle = ResourceLifecycle('test provider')
        entered = asyncio.Event()
        finish = asyncio.Event()
        cancel_provider = Mock(side_effect=OSError('provider cancellation failed'))
        close_provider = AsyncMock()
        lifecycle.adopt_prepared_resource(
            (ReleaseObligationId(0),), close_provider, cancel_provider_work=cancel_provider,
        )

        async def request() -> None:
            """
            Hold provider access until cancellation or test cleanup.
            """
            entered.set()
            await finish.wait()

        waiter = asyncio.create_task(lifecycle.run_request(request))
        try:
            async with asyncio.timeout(2):
                await entered.wait()
                lifecycle.start_draining()
                with patch.object(LOGGER, 'exception', side_effect=OSError('handler failed')):
                    lifecycle.expire_cleanup()
                with self.assertRaises(asyncio.CancelledError):
                    await waiter
        finally:
            finish.set()
            await asyncio.gather(waiter, return_exceptions=True)
            await lifecycle.close_resource()
        cancel_provider.assert_called_once_with()
        close_provider.assert_awaited_once_with()

    async def test_failed_log_handler_does_not_interrupt_resource_transitions(self) -> None:
        # Keep preparation, requests and clean-up working if a log handler raises.
        resource = DummyManagedResource(logging_name='replacement controller')
        with patch.object(LOGGER, 'debug', side_effect=OSError('handler failed')):
            self.assertIs((await asyncio.wait_for(resource.connect(), 2)).kind, OutcomeKind.SUCCEEDED)
            request = resource.submit(AsyncMock())
            self.assertIs((await asyncio.wait_for(resource.wait_request(request), 2)).kind, OutcomeKind.SUCCEEDED)
            self.assertIs((await asyncio.wait_for(resource.close(), 2)).phase, LifecyclePhase.RELEASED)


class WorkerInterruptionTests(unittest.IsolatedAsyncioTestCase):
    """
    Exercise interruption outside the normal cancellation authority.
    """

    async def test_preparation_worker_cancelled_before_dispatch_releases_the_startup_waiter(self) -> None:
        # Settle startup and clean-up even when preparation never runs its first instruction.
        prepare = AsyncMock()
        provider_close = AsyncMock()
        resource = DummyManagedResource(prepare=prepare, close=provider_close)
        loop = asyncio.get_running_loop()
        original_create_task = loop.create_task

        def cancel_before_start(work: Coroutine[Any, Any, Any], **options: Any) -> asyncio.Task[Any]:
            """
            Inject cancellation at task creation before preparation can acquire a resource.
            """
            task = original_create_task(work, **options)
            if isinstance(work, CoroutineType) and work.cr_code.co_name == '_prepare':
                task.cancel()
            return task

        with patch.object(loop, 'create_task', side_effect=cancel_before_start):
            with self.assertRaises(asyncio.CancelledError):
                await resource.connect()
        status = await asyncio.wait_for(resource.close(), 2)
        self.assertIs(status.phase, LifecyclePhase.RELEASED)
        self.assertEqual(status.release_obligations, ())
        self.assertIsNotNone(status.preparation_outcome)
        assert status.preparation_outcome is not None
        self.assertIs(status.preparation_outcome.kind, OutcomeKind.CANCELLED)
        prepare.assert_not_awaited()
        provider_close.assert_not_awaited()

    async def test_external_cancellation_during_return_keeps_release_outstanding(self) -> None:
        # Detect a worker cancelled while returning a database-style reservation.
        returning = _Hold()
        provider_close = AsyncMock()
        resource = DummyManagedResource(close=provider_close)
        self.addAsyncCleanup(resource.close)
        self.addCleanup(returning.resume.set)
        await asyncio.wait_for(resource.connect(), 2)
        loop = asyncio.get_running_loop()
        original_create_task = loop.create_task
        workers: list[asyncio.Task[Any]] = []

        def track(work: Coroutine[Any, Any, Any], **options: Any) -> asyncio.Task[Any]:
            """
            Retain the operation worker so the test can simulate external cancellation.
            """
            task = original_create_task(work, **options)
            workers.append(task)
            return task

        with patch.object(loop, 'create_task', side_effect=track):
            request = resource.submit(AsyncMock(), release=returning.run)
            await returning.wait_entered()
        _, return_worker = workers
        return_worker.cancel()
        status = await asyncio.wait_for(resource.close(), 2)
        self.assertIs((await resource.wait_request(request)).kind, OutcomeKind.CANCELLED)
        self.assertIs(status.phase, LifecyclePhase.RELEASE_OUTSTANDING)
        self.assertIsNone(status.close_outcome)
        assert status.pre_close_outcome is not None
        self.assertIs(status.pre_close_outcome.kind, OutcomeKind.CANCELLED)
        provider_close.assert_not_awaited()

    async def test_running_close_can_confirm_release_after_receiving_cancellation(self) -> None:
        # Preserve successful release when provider close handles the deadline request.
        entered = asyncio.Event()
        interrupted = asyncio.Event()
        finish = asyncio.Event()

        async def close_provider() -> None:
            """
            Complete close after handling one cancellation request.
            """
            entered.set()
            try:
                await finish.wait()
            except asyncio.CancelledError:
                interrupted.set()
                await finish.wait()

        resource = DummyManagedResource(close=close_provider)
        self.addAsyncCleanup(resource.close)
        self.addCleanup(finish.set)
        await asyncio.wait_for(resource.connect(), 2)
        resource.begin_cleanup()
        async with asyncio.timeout(2):
            await entered.wait()
            resource.request_deadline_cancellation()
            await interrupted.wait()
            resource.request_deadline_cancellation()
            finish.set()
            status = await resource.close()
        self.assertIs(status.phase, LifecyclePhase.RELEASED)
        assert status.close_outcome is not None
        self.assertIs(status.close_outcome.kind, OutcomeKind.SUCCEEDED)
