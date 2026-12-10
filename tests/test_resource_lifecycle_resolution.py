"""Verify the resolved resource lifecycle boundaries."""

import asyncio
import unittest
from collections.abc import Callable, Coroutine
from contextlib import AbstractContextManager
from types import CoroutineType
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

from solala.runtime.dummy_managed_resource import DummyManagedResource
from solala.runtime.resource_lifecycle import (
    CancellationDeliveryStatus, CancellationPhase, CancellationReason, DispatchStatus, LifecyclePhase, OperationKind,
    CloseScope, DrainScope, Outcome, OutcomeKind, PreparationScope, ReleaseObligationId, ReleaseStatus, RequestId, RequestPhase,
    ExecutionExit, Failed, RequestExecutionScope, RequestReturnScope, ResourceLifecycle,
)
from tests.test_resource_lifecycle_boundaries import _Hold


class ResourceLifecycleResolutionTests(unittest.IsolatedAsyncioTestCase):
    """
    Cover release evidence, bounded shutdown observation, and cancellation delivery.
    """

    async def test_staged_worker_reservation_drains_without_provider_drain_hook(self) -> None:
        # Keep a managed worker's reservation safe even without an external drain.
        lifetime = ResourceLifecycle('test resource')
        held = asyncio.Event()
        release = asyncio.Event()
        obligation = ReleaseObligationId(0)

        async def use_resource() -> None:
            """
            Hold an admitted use until the test returns it.
            """
            with lifetime.reserving():
                held.set()
                await release.wait()

        async def prepare(context: AbstractContextManager[PreparationScope]) -> None:
            """
            Acquire the resource and stage a worker behind acceptance.
            """
            with context as scope:
                scope.add_close_obligation(obligation)
                scope.start_worker(use_resource, name='test worker')

        async def close(context: CloseScope) -> None:
            """
            Confirm resource release after drain.
            """
            with context as scope:
                scope.record_release(obligation, ReleaseStatus.CONFIRMED)

        self.addAsyncCleanup(lifetime.close_resource)
        self.addCleanup(release.set)
        async with asyncio.timeout(2):
            async with lifetime.connecting(prepare, close):
                pass
            await held.wait()
            lifetime.start_cleanup()
            self.assertIs(lifetime.status().phase, LifecyclePhase.DRAINING)
            release.set()
            await lifetime.wait_for_cleanup()
            self.assertIs(lifetime.status().phase, LifecyclePhase.RELEASED)

    async def test_deadline_reaches_worker_after_resource_close(self) -> None:
        # Cancel a worker still pending after it has released a reservation.
        lifetime = ResourceLifecycle('test resource')
        held = asyncio.Event()
        release = asyncio.Event()
        cancelled = asyncio.Event()
        finished = asyncio.Event()
        failure = OSError('resource close failed')

        async def worker() -> None:
            """
            Hold a reservation during quiescing, then remain active after return.
            """
            with lifetime.reserving():
                held.set()
                await release.wait()
            try:
                await finished.wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        async def prepare(context: AbstractContextManager[PreparationScope]) -> None:
            """
            Finish preparation without provider work.
            """
            with context:
                pass

        async def drain(context: DrainScope) -> None:
            """
            Wait for provider reservation evidence independently.
            """
            with context as scope:
                await release.wait()
                scope.confirm()

        async def close(context: CloseScope) -> None:
            """
            Complete the close operation.
            """
            with context:
                raise failure

        self.addAsyncCleanup(lifetime.close_resource)
        self.addCleanup(release.set)
        self.addCleanup(finished.set)
        async with asyncio.timeout(2):
            async with lifetime.connecting(prepare, close, drain=drain):
                pass
            lifetime.start_background(worker, name='test worker')
            await held.wait()
            closing = asyncio.create_task(lifetime.close_resource())
            try:
                await asyncio.sleep(0)
                release.set()
                await lifetime.wait_for_cleanup()
                self.assertFalse(closing.done())
                self.assertFalse(cancelled.is_set())
                with self.assertLogs('solala', level='ERROR') as logs:
                    lifetime.expire_cleanup()
                    await cancelled.wait()
                await closing
                exc_info = logs.records[0].exc_info
                assert exc_info is not None
                self.assertIs(exc_info[1], failure)
            finally:
                if not closing.done():
                    closing.cancel()
                await asyncio.gather(closing, return_exceptions=True)

    async def test_acceptance_observer_failure_does_not_revoke_available_resource(self) -> None:
        # Isolate a fallible observer from synchronous resource acceptance.
        lifetime = ResourceLifecycle('test resource')
        failure = OSError('observer failed')
        startup_failed = Mock()

        async def prepare(context: AbstractContextManager[PreparationScope]) -> None:
            """
            Finish preparation successfully before notifying the observer.
            """
            with context:
                pass

        async def drain(context: DrainScope) -> None:
            """
            Confirm the pre-close drain.
            """
            with context as scope:
                scope.confirm()

        async def close(context: CloseScope) -> None:
            """
            Complete the close operation.
            """
            with context:
                pass

        self.addAsyncCleanup(lifetime.close_resource)
        with self.assertLogs('solala', level='ERROR') as logs:
            await asyncio.wait_for(lifetime.open_resource(
                prepare, close, revoke_admission=Mock(), drain=drain,
                on_accept=Mock(side_effect=failure), on_failure=startup_failed,
            ), 2)
        self.assertIs(lifetime.status().phase, LifecyclePhase.AVAILABLE)
        startup_failed.assert_not_called()
        exc_info = logs.records[0].exc_info
        assert exc_info is not None
        self.assertIs(exc_info[1], failure)

    async def test_scheduling_failure_observer_cannot_escape_optional_startup(self) -> None:
        # Keep optional startup settled if its failure observer and logging both raise.
        lifetime = ResourceLifecycle('test resource')
        failure = RuntimeError('close worker scheduling refused')
        prepare = AsyncMock()
        observer = Mock(side_effect=asyncio.CancelledError)
        with (
            patch.object(asyncio.get_running_loop(), 'create_task', side_effect=failure),
            patch('solala.runtime.resource_lifecycle.LOGGER') as logger,
        ):
            logger.exception.side_effect = OSError('log handler failed')
            await lifetime.open_resource(
                prepare, AsyncMock(), revoke_admission=Mock(), drain=AsyncMock(),
                on_accept=Mock(), on_failure=observer,
            )
        observer.assert_called_once_with(failure)
        prepare.assert_not_awaited()
        self.assertIs(lifetime.status().phase, LifecyclePhase.UNOPENED)

    async def test_startup_scheduler_cancellation_releases_unopened_lifetime(self) -> None:
        # Cancel startup before acquisition without cancelling its caller.
        loop = asyncio.get_running_loop()
        create_task = loop.create_task
        for refused_worker in (1, 2):
            with self.subTest(refused_worker=refused_worker):
                lifetime = ResourceLifecycle('test resource')
                prepare = AsyncMock()
                close = AsyncMock()
                calls = 0

                def schedule(work: Coroutine[Any, Any, Any], **options: Any) -> asyncio.Task[Any]:
                    """
                    Cancel the scheduling of one startup worker synchronously.
                    """
                    nonlocal calls
                    calls += 1
                    if calls == refused_worker:
                        raise asyncio.CancelledError
                    return create_task(work, **options)

                with patch.object(loop, 'create_task', side_effect=schedule):
                    await lifetime.open_resource(
                        prepare, close, revoke_admission=Mock(), drain=AsyncMock(),
                        on_accept=Mock(), on_failure=Mock(),
                    )
                status = lifetime.status()
                self.assertIs(status.phase, LifecyclePhase.RELEASED)
                assert status.preparation_outcome is not None
                self.assertIs(status.preparation_outcome.kind, OutcomeKind.CANCELLED)
                prepare.assert_not_awaited()
                close.assert_not_awaited()

    async def test_startup_observer_cancellation_preserves_preparation_failure(self) -> None:
        # Keep the preparation outcome when a synchronous failure observer raises cancellation.
        lifetime = ResourceLifecycle('test resource')
        failure = OSError('preparation failed')
        observer = Mock(side_effect=asyncio.CancelledError)

        async def prepare(context: AbstractContextManager[PreparationScope]) -> None:
            """
            Fail without acquiring a resource.
            """
            with context:
                raise failure

        with self.assertLogs('solala', level='ERROR'):
            await asyncio.wait_for(lifetime.open_resource(
                prepare, AsyncMock(), revoke_admission=Mock(), drain=AsyncMock(),
                on_accept=Mock(), on_failure=observer,
            ), 2)
        status = lifetime.status()
        assert status.preparation_outcome is not None
        self.assertIs(status.preparation_outcome.failure, failure)
        self.assertIs(status.phase, LifecyclePhase.RELEASED)
        observer.assert_called_once_with(failure)

    async def test_close_callback_outcome_includes_failure_after_its_scope(self) -> None:
        # Observe the provider's entire close callback before settling clean-up.
        lifetime = ResourceLifecycle('test resource')
        entered = asyncio.Event()
        release = asyncio.Event()
        failure = OSError('close callback failed after leaving its scope')

        async def prepare(context: AbstractContextManager[PreparationScope]) -> None:
            """
            Finish preparation for the test lifetime.
            """
            with context:
                pass

        async def close(scope: CloseScope) -> None:
            """
            Raise a failure after exiting the supplied close scope.
            """
            with scope:
                pass
            entered.set()
            await release.wait()
            raise failure

        async with lifetime.connecting(prepare, close):
            pass
        waiter = asyncio.create_task(lifetime.close_resource())
        try:
            async with asyncio.timeout(2):
                await entered.wait()
                self.assertIs(lifetime.status().phase, LifecyclePhase.CLOSING)
                self.assertFalse(waiter.done())
                release.set()
                with self.assertRaises(OSError) as caught:
                    await waiter
                self.assertIs(caught.exception, failure)
        finally:
            release.set()
            await asyncio.gather(waiter, return_exceptions=True)

    async def test_execution_failure_after_its_scope_still_runs_finalizer(self) -> None:
        # Finalize an admitted request when a provider fails after leaving its context.
        lifetime = ResourceLifecycle('test resource')
        lifetime.adopt_prepared_resource((), AsyncMock())
        self.addAsyncCleanup(lifetime.close_resource)
        failure = OSError('execution callback failed after leaving its scope')
        finalizer = Mock()

        async def execute(scope: RequestExecutionScope) -> int:
            """
            Admit provider access and then fail outside the execution context.
            """
            with scope:
                scope.activate()
            raise failure

        async def finalize(scope: RequestReturnScope, execution: ExecutionExit) -> None:
            """
            Record the original failure and confirm release.
            """
            with scope:
                finalizer(execution)
                scope.record_release(ReleaseStatus.CONFIRMED)

        handle = lifetime.queue_request(execute, finalize, track_dispatch=False)
        self.assertEqual(await asyncio.wait_for(handle.wait(), 2), Failed(failure))
        finalizer.assert_called_once_with(ExecutionExit(failure))

    async def test_return_callback_failure_preserves_confirmed_release(self) -> None:
        # Record a finalizer's exception even after it confirms resource release.
        lifetime = ResourceLifecycle('test resource')
        lifetime.adopt_prepared_resource((), AsyncMock())
        self.addAsyncCleanup(lifetime.close_resource)
        failure = OSError('return callback failed after leaving its scope')

        async def execute(scope: RequestExecutionScope) -> int:
            """
            Complete an admitted request successfully.
            """
            with scope:
                scope.activate()
                return 1
            raise AssertionError('Execution should finish successfully')

        async def finalize(scope: RequestReturnScope, _execution: ExecutionExit) -> None:
            """
            Confirm provider release before raising a return callback error.
            """
            with scope:
                scope.record_release(ReleaseStatus.CONFIRMED)
            raise failure

        handle = lifetime.queue_request(execute, finalize, track_dispatch=False)
        self.assertEqual(await asyncio.wait_for(handle.wait(), 2), Failed(failure))
        status = lifetime.request_status(handle.request_id)
        self.assertIs(status.release_status, ReleaseStatus.CONFIRMED)
        assert status.return_outcome is not None
        self.assertIs(status.return_outcome.failure, failure)

    async def test_acceptance_gate_failure_does_not_block_other_observers(self) -> None:
        # Open the other gates when one raises cancellation during publication.
        lifetime = ResourceLifecycle('test resource')
        gate = asyncio.Event()
        failed_gate = Mock(spec=asyncio.Event)
        failed_gate.set.side_effect = asyncio.CancelledError
        accepted = Mock()

        async def prepare(context: AbstractContextManager[PreparationScope]) -> None:
            """
            Register an unsuccessful gate before a working gate.
            """
            with context as scope:
                scope.release_on_acceptance(failed_gate)
                scope.release_on_acceptance(gate)

        async def close(scope: CloseScope) -> None:
            """
            Complete clean-up for an accepted resource with no obligations.
            """
            with scope:
                pass

        self.addAsyncCleanup(lifetime.close_resource)
        with self.assertLogs('solala', level='ERROR'):
            await lifetime.open_resource(
                prepare, close, revoke_admission=Mock(return_value=True), drain=AsyncMock(),
                on_accept=accepted, on_failure=Mock(),
            )
        self.assertTrue(gate.is_set())
        accepted.assert_called_once_with()
        self.assertIs(lifetime.status().phase, LifecyclePhase.AVAILABLE)

    async def test_preparation_callback_cancellation_after_its_scope_prevents_acceptance(self) -> None:
        # Keep a callback's own cancellation separate from cancellation of its waiter.
        lifetime = ResourceLifecycle('test resource')
        accepted = Mock()

        async def prepare(context: AbstractContextManager[PreparationScope]) -> None:
            """
            Leave the preparation scope before cancelling the provider callback.
            """
            with context:
                pass
            raise asyncio.CancelledError

        await lifetime.open_resource(
            prepare, AsyncMock(), revoke_admission=Mock(), drain=AsyncMock(),
            on_accept=accepted, on_failure=Mock(),
        )
        status = lifetime.status()
        self.assertIs(status.phase, LifecyclePhase.RELEASED)
        assert status.preparation_outcome is not None
        self.assertIs(status.preparation_outcome.kind, OutcomeKind.CANCELLED)
        accepted.assert_not_called()

    async def test_finished_request_cannot_drain_without_confirmation_of_return(self) -> None:
        # Keep an admitted use outstanding when its operation has ended.
        lifetime = ResourceLifecycle('connection pool')
        success = Outcome(OutcomeKind.SUCCEEDED, asyncio.get_running_loop().time(), None, None)
        request = RequestId(0)
        lifetime.begin_preparation(Mock())
        lifetime.finish_preparation(success)
        lifetime.accept_prepared()
        lifetime.enqueue_request(request, dispatch=DispatchStatus.NOT_APPLICABLE)
        lifetime.admit_request(request, Mock())
        lifetime.activate_request(request)
        lifetime.begin_drain()
        lifetime.begin_request_release(request)
        lifetime.finish_request(request, success)
        with self.assertRaises(RuntimeError):
            lifetime.confirm_drained()
        lifetime.record_request_release(request, ReleaseStatus.CONFIRMED)
        lifetime.confirm_drained()
        self.assertIs(lifetime.status().phase, LifecyclePhase.DRAINED)

    async def test_repeated_external_cancellation_cannot_interrupt_owned_return(self) -> None:
        # Keep a return worker and its reservation until the provider confirms release.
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
            Capture the request worker separately from the return worker.
            """
            task = original_create_task(work, **options)
            workers.append(task)
            return task

        with patch.object(loop, 'create_task', side_effect=track):
            request = resource.submit(AsyncMock(), release=returning.run)
        await returning.wait_entered()
        worker, = workers
        worker.cancel()
        asyncio.get_running_loop().call_soon(worker.cancel, None)
        observer = asyncio.create_task(resource.wait_request(request))
        await asyncio.sleep(0)
        resource.begin_cleanup()
        self.assertFalse(observer.done())
        self.assertIs(resource.request_status(request).phase, RequestPhase.RELEASING)
        provider_close.assert_not_awaited()
        returning.resume.set()
        self.assertIs((await asyncio.wait_for(observer, 2)).kind, OutcomeKind.CANCELLED)
        report = await asyncio.wait_for(resource.close(), 2)
        self.assertIs(report.phase, LifecyclePhase.RELEASED)
        provider_close.assert_awaited_once_with()

    async def test_shutdown_waits_past_cleanup_deadline_for_first_safe_close(self) -> None:
        # Keep the loop available for a late-ready close within the final budget.
        returning = _Hold()
        provider_close = AsyncMock()
        resource = DummyManagedResource(close=provider_close)
        self.addAsyncCleanup(resource.close)
        self.addCleanup(returning.resume.set)
        await asyncio.wait_for(resource.connect(), 2)
        resource.submit(AsyncMock(), release=returning.run_through_cancellation)
        await returning.wait_entered()

        loop = asyncio.get_running_loop()
        shutdown = asyncio.create_task(resource.close_for_shutdown(
            cleanup_deadline=loop.time(), final_deadline=loop.time() + 2,
        ))
        await asyncio.wait_for(returning.cancelled.wait(), 2)
        self.assertFalse(shutdown.done())
        provider_close.assert_not_awaited()
        returning.resume.set()
        self.assertIs((await asyncio.wait_for(shutdown, 2)).phase, LifecyclePhase.RELEASED)
        provider_close.assert_awaited_once_with()

    async def test_final_deadline_reports_pending_release_without_claiming_completion(self) -> None:
        # Return a truthful snapshot when the shutdown budget is exhausted.
        returning = _Hold()
        resource = DummyManagedResource()
        self.addAsyncCleanup(resource.close)
        self.addCleanup(returning.resume.set)
        await asyncio.wait_for(resource.connect(), 2)
        resource.submit(AsyncMock(), release=returning.run_through_cancellation)
        await returning.wait_entered()
        now = asyncio.get_running_loop().time()
        status = await resource.close_for_shutdown(cleanup_deadline=now, final_deadline=now)
        self.assertIs(status.phase, LifecyclePhase.DRAINING)
        self.assertIsNone(status.close_outcome)
        self.assertTrue(status.release_obligations)
        await asyncio.wait_for(returning.cancelled.wait(), 2)
        returning.resume.set()
        self.assertIs((await asyncio.wait_for(resource.close(), 2)).phase, LifecyclePhase.RELEASED)

    async def test_failed_cancellation_delivery_remains_observable_after_operation_settles(self) -> None:
        # Preserve a delivery exception independently of the provider's outcome.
        lifetime = ResourceLifecycle('database pool')
        failure = OSError('cancellation channel unavailable')
        cancel = Mock(side_effect=failure)
        lifetime.begin_preparation(cancel)
        with self.assertRaises(OSError):
            lifetime.request_cancellation(OperationKind.PREPARATION, CancellationReason.SHUTDOWN)
        lifetime.finish_preparation(Outcome(OutcomeKind.SUCCEEDED, asyncio.get_running_loop().time(), None, None))
        delivery = lifetime.cancellation_delivery(OperationKind.PREPARATION)
        assert delivery is not None
        self.assertIs(delivery.reason, CancellationReason.SHUTDOWN)
        self.assertIs(delivery.failure, failure)
        self.assertIs(lifetime.cancellation_status(OperationKind.PREPARATION), CancellationPhase.SETTLED)
        self.assertFalse(lifetime.request_cancellation(OperationKind.PREPARATION, CancellationReason.CLEANUP_DEADLINE))
        cancel.assert_called_once_with()

    async def test_late_confirmation_advances_phase_and_keeps_interrupted_close_outcome(self) -> None:
        # Reconcile release evidence without overwriting the result of the close attempt.
        lifetime = ResourceLifecycle('delegate transports')
        first, second = ReleaseObligationId(0), ReleaseObligationId(1)
        now = asyncio.get_running_loop().time()
        lifetime.begin_preparation(Mock())
        for obligation in (first, second):
            lifetime.record_close_obligation(obligation)
        lifetime.finish_preparation(Outcome(OutcomeKind.SUCCEEDED, now, None, None))
        lifetime.begin_drain()
        lifetime.confirm_drained()
        lifetime.authorize_close()
        lifetime.begin_close(Mock())
        lifetime.record_release(second, ReleaseStatus.UNCONFIRMED)
        interrupted = Outcome(OutcomeKind.CANCELLED, now, None, CancellationReason.CLEANUP_DEADLINE)
        lifetime.finish_cleanup(interrupted)

        previous = await lifetime.wait_for_cleanup()
        self.assertIs(previous.phase, LifecyclePhase.RELEASE_OUTSTANDING)
        lifetime.record_release(first, ReleaseStatus.CONFIRMED)
        self.assertIs(lifetime.status().phase, LifecyclePhase.RELEASE_UNCONFIRMED)
        lifetime.record_release(second, ReleaseStatus.CONFIRMED)
        final = await lifetime.wait_for_cleanup()
        self.assertIs(final.phase, LifecyclePhase.RELEASED)
        self.assertIs(final.close_outcome, interrupted)
        self.assertIs(previous.phase, LifecyclePhase.RELEASE_OUTSTANDING)
        with self.assertRaises(RuntimeError):
            lifetime.begin_close(Mock())

    async def test_declined_cancellation_is_distinct_from_delivery_failure(self) -> None:
        # Record a provider declining cancellation without inventing an exception or retry.
        lifetime = ResourceLifecycle('delegate')
        callback = Mock(return_value=False)
        lifetime.begin_preparation(callback)
        self.assertTrue(lifetime.request_cancellation(OperationKind.PREPARATION, CancellationReason.CALLER))
        delivery = lifetime.cancellation_delivery(OperationKind.PREPARATION)
        assert delivery is not None
        self.assertIs(delivery.status, CancellationDeliveryStatus.DECLINED)
        self.assertIsNone(delivery.failure)
        self.assertFalse(lifetime.request_cancellation(OperationKind.PREPARATION, CancellationReason.SHUTDOWN))
        callback.assert_called_once_with()

    async def test_late_request_release_is_required_even_after_resource_release_is_confirmed(self) -> None:
        # Count unresolved request evidence separately from provider evidence.
        lifetime = ResourceLifecycle('connection pool')
        obligation = ReleaseObligationId(0)
        request = RequestId(0)
        now = asyncio.get_running_loop().time()
        success = Outcome(OutcomeKind.SUCCEEDED, now, None, None)
        failure = Outcome(OutcomeKind.FAILED, now, OSError('return result was lost'), None)
        lifetime.begin_preparation(Mock())
        lifetime.record_close_obligation(obligation)
        lifetime.finish_preparation(success)
        lifetime.accept_prepared()
        lifetime.enqueue_request(request, dispatch=DispatchStatus.NOT_APPLICABLE)
        lifetime.admit_request(request, Mock())
        lifetime.activate_request(request)
        lifetime.begin_drain()
        lifetime.begin_request_release(request)
        lifetime.record_request_release(request, ReleaseStatus.UNCONFIRMED)
        lifetime.finish_request(request, failure)
        lifetime.finish_cleanup(failure)

        lifetime.record_release(obligation, ReleaseStatus.CONFIRMED)
        self.assertIs(lifetime.status().phase, LifecyclePhase.RELEASE_UNCONFIRMED)
        lifetime.record_request_release(request, ReleaseStatus.CONFIRMED)
        self.assertIs(lifetime.status().phase, LifecyclePhase.RELEASED)
        self.assertIs(lifetime.request_status(request).outcome, failure)
        self.assertIs(lifetime.status().pre_close_outcome, failure)

    async def test_second_shutdown_waiter_cannot_extend_final_deadline(self) -> None:
        # Share the original shutdown budget when a second waiter proposes more time.
        returning = _Hold()
        resource = DummyManagedResource()
        self.addAsyncCleanup(resource.close)
        self.addCleanup(returning.resume.set)
        await asyncio.wait_for(resource.connect(), 2)
        resource.submit(AsyncMock(), release=returning.run_through_cancellation)
        await returning.wait_entered()
        now = asyncio.get_running_loop().time()

        first = await resource.close_for_shutdown(cleanup_deadline=now, final_deadline=now)
        await asyncio.wait_for(returning.cancelled.wait(), 2)
        second = await asyncio.wait_for(resource.close_for_shutdown(
            cleanup_deadline=now + 60, final_deadline=now + 120,
        ), 2)
        self.assertEqual(second, first)
        self.assertIs(second.phase, LifecyclePhase.DRAINING)

    async def test_cancelled_shutdown_waiter_leaves_deadline_delivery_with_resource(self) -> None:
        # Apply the established clean-up deadline after its first observer leaves.
        running = asyncio.Event()
        cancelled = asyncio.Event()
        scheduled = asyncio.Event()
        resource = DummyManagedResource()
        self.addAsyncCleanup(resource.close)
        await asyncio.wait_for(resource.connect(), 2)

        async def operation() -> None:
            """
            Signal that the resource owner delivered cancellation.
            """
            running.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        request = resource.submit(operation)
        await asyncio.wait_for(running.wait(), 2)
        loop = asyncio.get_running_loop()
        original_call_at = loop.call_at
        fire_deadline: list[Callable[[], None]] = []

        def track(when: float, callback: Callable[..., None], *args: Any, **options: Any) -> asyncio.TimerHandle:
            """
            Capture the owned deadline callback without advancing wall-clock time.
            """
            handle = original_call_at(when, callback, *args, **options)
            if getattr(callback, '__name__', None) == 'request_cleanup_deadline_cancellation':
                fire_deadline.append(lambda: callback(*args))
                scheduled.set()
            return handle

        with patch.object(loop, 'call_at', side_effect=track):
            now = loop.time()
            waiter = asyncio.create_task(resource.close_for_shutdown(
                cleanup_deadline=now + 60, final_deadline=now + 120,
            ))
            try:
                await asyncio.wait_for(scheduled.wait(), 2)
            finally:
                waiter.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await waiter

        apply_deadline, = fire_deadline
        apply_deadline()
        await asyncio.wait_for(cancelled.wait(), 2)
        outcome = await asyncio.wait_for(resource.wait_request(request), 2)
        self.assertIs(outcome.cancellation_reason, CancellationReason.CLEANUP_DEADLINE)
        self.assertIs((await asyncio.wait_for(resource.close(), 2)).phase, LifecyclePhase.RELEASED)
    async def test_cancelled_preparation_cannot_publish_after_provider_returns_success(self) -> None:
        # Retain the withdrawal decision when an already-started provider call completes.
        lifetime = ResourceLifecycle('prepared replacement')
        obligation = ReleaseObligationId(0)
        success = Outcome(OutcomeKind.SUCCEEDED, asyncio.get_running_loop().time(), None, None)
        lifetime.begin_preparation(Mock(return_value=True))
        lifetime.record_close_obligation(obligation)
        lifetime.request_cancellation(OperationKind.PREPARATION, CancellationReason.CONFIGURATION_CUTOFF)
        lifetime.finish_preparation(success)
        with self.assertRaises(RuntimeError):
            lifetime.accept_prepared()
        self.assertFalse(lifetime.can_admit_requests())
        lifetime.begin_drain()
        lifetime.confirm_drained()
        lifetime.authorize_close()
        lifetime.begin_close(Mock())
        lifetime.record_release(obligation, ReleaseStatus.CONFIRMED)
        lifetime.finish_cleanup(success)
        self.assertIs(lifetime.status().phase, LifecyclePhase.RELEASED)

    async def test_cancelled_acquisition_cannot_activate_even_if_it_obtains_the_resource(self) -> None:
        # Keep a cancelled acquisition eligible for return while refusing new work.
        lifetime = ResourceLifecycle('database reservation')
        success = Outcome(OutcomeKind.SUCCEEDED, asyncio.get_running_loop().time(), None, None)
        request = RequestId(0)
        lifetime.begin_preparation(Mock())
        lifetime.finish_preparation(success)
        lifetime.accept_prepared()
        lifetime.enqueue_request(request, dispatch=DispatchStatus.PENDING)
        lifetime.admit_request(request, Mock(return_value=True))
        lifetime.request_cancellation(request, CancellationReason.CALLER)
        with self.assertRaises(RuntimeError):
            lifetime.activate_request(request)
        self.assertIs(lifetime.request_status(request).dispatch, DispatchStatus.PENDING)
        lifetime.begin_request_release(request)
        with self.assertRaises(RuntimeError):
            lifetime.record_dispatch(request)
        lifetime.record_request_release(request, ReleaseStatus.CONFIRMED)
        lifetime.finish_request(request, success)
        lifetime.begin_drain()
        lifetime.confirm_drained()
        self.assertIs(lifetime.status().phase, LifecyclePhase.DRAINED)

    async def test_cancelled_active_request_cannot_make_its_first_dispatch(self) -> None:
        # Refuse the device command once cancellation has withdrawn its dispatch.
        lifetime = ResourceLifecycle('delegate connection')
        success = Outcome(OutcomeKind.SUCCEEDED, asyncio.get_running_loop().time(), None, None)
        request = RequestId(0)
        lifetime.begin_preparation(Mock())
        lifetime.finish_preparation(success)
        lifetime.accept_prepared()
        lifetime.enqueue_request(request, dispatch=DispatchStatus.PENDING)
        lifetime.admit_request(request, Mock(return_value=True))
        lifetime.activate_request(request)
        lifetime.request_cancellation(request, CancellationReason.CLEANUP_DEADLINE)
        with self.assertRaises(RuntimeError):
            lifetime.record_dispatch(request)
        self.assertIs(lifetime.request_status(request).dispatch, DispatchStatus.PENDING)
        lifetime.begin_request_release(request)
        lifetime.record_request_release(request, ReleaseStatus.CONFIRMED)
        lifetime.finish_request(request, success)

    async def test_return_worker_scheduling_failure_leaves_request_release_unconfirmed(self) -> None:
        # Refuse pool close when a request's return cannot be scheduled.
        return_hook = AsyncMock()
        provider_close = AsyncMock()
        failure = RuntimeError('return worker was rejected')
        resource = DummyManagedResource(close=provider_close)
        await asyncio.wait_for(resource.connect(), 2)
        loop = asyncio.get_running_loop()
        original_create_task = loop.create_task

        def reject_return(work: Coroutine[Any, Any, Any], **options: Any) -> asyncio.Task[Any]:
            """
            Reject only the separately scheduled return worker.
            """
            if isinstance(work, CoroutineType) and work.cr_code.co_name == '_run_return':
                raise failure
            return original_create_task(work, **options)

        with patch.object(loop, 'create_task', side_effect=reject_return):
            request = resource.submit(AsyncMock(), release=return_hook)
            outcome = await asyncio.wait_for(resource.wait_request(request), 2)
        self.assertIs(outcome.failure, failure)
        status = await asyncio.wait_for(resource.close(), 2)
        self.assertIs(status.phase, LifecyclePhase.RELEASE_OUTSTANDING)
        self.assertIs(resource.request_status(request).release_status, ReleaseStatus.UNCONFIRMED)
        return_hook.assert_not_awaited()
        provider_close.assert_not_awaited()

    async def test_preparation_scope_records_failure_and_preserves_acquired_resource(self) -> None:
        # Retain the prepared connection's close obligation when validation raises.
        lifetime = ResourceLifecycle('delegate')
        obligation = ReleaseObligationId(0)
        failure = OSError('validation failed after acquisition')
        with lifetime.preparing(Mock()) as preparation:
            preparation.add_close_obligation(obligation)
            raise failure

        status = lifetime.status()
        self.assertIs(status.phase, LifecyclePhase.DRAINING)
        self.assertIs(status.preparation_outcome, preparation.outcome)
        self.assertIs(preparation.outcome.failure, failure)
        self.assertEqual(dict(status.release_obligations), {obligation: ReleaseStatus.OUTSTANDING})
        with self.assertRaises(RuntimeError), preparation:
            self.fail('A settled preparation scope must refuse a second entry')

    async def test_close_scope_keeps_failure_and_verified_release_independent(self) -> None:
        # Preserve provider failure even when the provider has already confirmed release.
        lifetime = ResourceLifecycle('database pool')
        obligation = ReleaseObligationId(0)
        failure = OSError('provider report failed after release')
        with lifetime.preparing(Mock()) as preparation:
            preparation.add_close_obligation(obligation)
        self.assertIs(lifetime.status().phase, LifecyclePhase.PREPARED)
        lifetime.accept_prepared()
        lifetime.begin_drain()
        lifetime.confirm_drained()
        lifetime.authorize_close()
        with lifetime.closing(Mock()) as close:
            close.record_release(obligation, ReleaseStatus.CONFIRMED)
            raise failure

        status = await lifetime.wait_for_cleanup()
        self.assertIs(status.phase, LifecyclePhase.RELEASED)
        self.assertIs(status.close_outcome, close.outcome)
        self.assertIs(close.outcome.failure, failure)

    async def test_return_scope_requires_evidence_even_when_hook_returns_normally(self) -> None:
        # Preserve separate execution and return outcomes without inferring release.
        lifetime = ResourceLifecycle('database reservation')
        request = RequestId(0)
        with lifetime.preparing(Mock()):
            pass
        lifetime.accept_prepared()
        lifetime.enqueue_request(request, dispatch=DispatchStatus.NOT_APPLICABLE)
        with lifetime.executing_request(request, Mock()) as execution:
            lifetime.activate_request(request)
        with lifetime.returning_request(request) as returned:
            pass
        lifetime.finish_request(request, execution.outcome)

        status = lifetime.request_status(request)
        self.assertIs(status.execution_outcome, execution.outcome)
        self.assertIs(status.return_outcome, returned.outcome)
        self.assertIs(returned.outcome.kind, OutcomeKind.SUCCEEDED)
        self.assertIs(status.release_status, ReleaseStatus.UNCONFIRMED)
        lifetime.begin_drain()
        with self.assertRaises(RuntimeError):
            lifetime.confirm_drained()

    async def test_return_interruption_does_not_inherit_request_cancellation_reason(self) -> None:
        # Distinguish authorised cancellation of a request from interruption of return.
        lifetime = ResourceLifecycle('database reservation')
        request = RequestId(0)
        with lifetime.preparing(Mock()):
            pass
        lifetime.accept_prepared()
        lifetime.enqueue_request(request, dispatch=DispatchStatus.NOT_APPLICABLE)
        with lifetime.executing_request(request, Mock()) as execution:
            lifetime.activate_request(request)
            lifetime.request_cancellation(request, CancellationReason.CALLER)
            raise asyncio.CancelledError

        with lifetime.returning_request(request) as returned:
            raise asyncio.CancelledError

        lifetime.finish_request(request, execution.outcome)
        status = lifetime.request_status(request)
        self.assertIs(execution.outcome.cancellation_reason, CancellationReason.CALLER)
        self.assertIsNone(returned.outcome.cancellation_reason)
        self.assertIs(status.return_outcome, returned.outcome)
        self.assertIs(status.release_status, ReleaseStatus.UNCONFIRMED)

    async def test_lifecycle_owns_request_completion_for_independent_waiters(self) -> None:
        # Allow an owner to expose one terminal result without a second result future.
        lifetime = ResourceLifecycle('delegate')
        request = RequestId(0)
        with lifetime.preparing(Mock()):
            pass
        lifetime.accept_prepared()
        lifetime.enqueue_request(request, dispatch=DispatchStatus.NOT_APPLICABLE)
        entered = asyncio.Event()

        async def observe() -> Outcome:
            entered.set()
            return await lifetime.wait_for_request(request)

        abandoned = asyncio.create_task(observe())
        await asyncio.wait_for(entered.wait(), 2)
        abandoned.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await abandoned

        failure = OSError('device rejected request')
        with lifetime.executing_request(request, Mock()):
            lifetime.activate_request(request)
            raise failure
        with lifetime.returning_request(request) as scope:
            scope.record_release(ReleaseStatus.CONFIRMED)
        outcome = lifetime.finish_scoped_request(request, interruption=None)
        self.assertIs((await lifetime.wait_for_request(request)).failure, failure)
        self.assertIs(outcome, lifetime.request_status(request).outcome)

    async def test_lifecycle_advances_cleanup_using_release_evidence_from_all_requests(self) -> None:
        # Keep one independent close waiter blocked until two admitted requests release.
        lifetime = ResourceLifecycle('database pool')
        first, second = RequestId(0), RequestId(1)
        with lifetime.preparing(Mock()):
            pass
        lifetime.accept_prepared()
        for request in (first, second):
            lifetime.enqueue_request(request, dispatch=DispatchStatus.NOT_APPLICABLE)
            with lifetime.executing_request(request, Mock()):
                lifetime.activate_request(request)
        lifetime.begin_drain()
        lifetime.start_cleanup()
        ready = asyncio.create_task(lifetime.wait_for_close_authorization())
        try:
            for request in (first, second):
                self.assertIs(lifetime.status().phase, LifecyclePhase.DRAINING)
                self.assertFalse(ready.done())
                with lifetime.returning_request(request) as scope:
                    scope.record_release(ReleaseStatus.CONFIRMED)
                lifetime.finish_scoped_request(request, interruption=None)
            self.assertTrue(await asyncio.wait_for(ready, 2))
        finally:
            if not ready.done():
                ready.cancel()
                await asyncio.gather(ready, return_exceptions=True)
        self.assertIs(lifetime.status().phase, LifecyclePhase.DRAINED)

    async def test_cleanup_scheduling_refusal_does_not_skip_deadline_cancellation(self) -> None:
        # Cancel admitted work even when the first close worker cannot be scheduled.
        lifetime = ResourceLifecycle('test resource')
        entered = asyncio.Event()
        release = asyncio.Event()
        cancelled = asyncio.Event()
        close = AsyncMock()
        lifetime.adopt_prepared_resource((ReleaseObligationId(0),), close)

        async def operation() -> None:
            """
            Keep access until the test releases the cancellation clean-up.
            """
            entered.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled.set()
                await release.wait()
                raise

        waiter = asyncio.create_task(lifetime.run_request(operation))
        try:
            async with asyncio.timeout(2):
                await entered.wait()
                with (
                    patch.object(asyncio.get_running_loop(), 'create_task', side_effect=RuntimeError('close refused')),
                    self.assertLogs('solala', level='WARNING'),
                    self.assertRaisesRegex(RuntimeError, 'close refused'),
                ):
                    lifetime.expire_cleanup()
                self.assertFalse(lifetime.can_admit_requests())
                await cancelled.wait()
                close.assert_not_awaited()
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await waiter
        finally:
            release.set()
            await asyncio.gather(waiter, return_exceptions=True)
            await lifetime.close_resource()
        close.assert_awaited_once_with()

    async def test_failed_deadline_cancellation_still_reaches_other_requests(self) -> None:
        # Retain one delivery failure while applying the deadline to all admitted work.
        lifetime = ResourceLifecycle('pool')
        first, second = RequestId(0), RequestId(1)
        failure = OSError('first cancellation failed')
        cancel_first = Mock(side_effect=failure)
        cancel_second = Mock()
        with lifetime.preparing(Mock()):
            pass
        lifetime.accept_prepared()
        for request, cancel in ((first, cancel_first), (second, cancel_second)):
            lifetime.enqueue_request(request, dispatch=DispatchStatus.NOT_APPLICABLE)
            with lifetime.executing_request(request, cancel):
                lifetime.activate_request(request)

        lifetime.request_cleanup_deadline_cancellation()
        lifetime.request_cleanup_deadline_cancellation()
        cancel_first.assert_called_once_with()
        cancel_second.assert_called_once_with()
        delivery = lifetime.cancellation_delivery(first)
        assert delivery is not None
        self.assertIs(delivery.status, CancellationDeliveryStatus.FAILED)
        self.assertIs(delivery.failure, failure)
        self.assertIs(lifetime.cancellation_reason(second), CancellationReason.CLEANUP_DEADLINE)
        self.assertIs(lifetime.status().phase, LifecyclePhase.DRAINING)

    async def test_preparation_cannot_publish_after_close_worker_is_cancelled(self) -> None:
        # Keep an acquired resource unpublished if its staged close worker is lost.
        lifetime = ResourceLifecycle('pool')
        obligation = ReleaseObligationId(0)
        close = AsyncMock()
        loop = asyncio.get_running_loop()
        original_create_task = loop.create_task
        workers: list[asyncio.Task[object]] = []

        def track(work: Coroutine[Any, Any, Any], **options: Any) -> asyncio.Task[Any]:
            """
            Capture the staged close worker so preparation can cancel it.
            """
            task = original_create_task(work, **options)
            if isinstance(work, CoroutineType) and work.cr_code.co_name == '_run_cleanup':
                workers.append(task)
            return task

        async def prepare(context: AbstractContextManager[PreparationScope]) -> None:
            """
            Acquire the resource and cancel the close worker before acceptance.
            """
            with context as scope:
                scope.add_close_obligation(obligation)
                worker, = workers
                worker.cancel()

        with patch.object(loop, 'create_task', side_effect=track):
            async with lifetime.connecting(prepare, close) as outcome:
                self.assertIs(outcome.kind, OutcomeKind.CANCELLED)
        status = await asyncio.wait_for(lifetime.wait_for_cleanup(), 2)
        self.assertIs(status.phase, LifecyclePhase.RELEASE_OUTSTANDING)
        self.assertEqual(status.release_obligations, ((obligation, ReleaseStatus.OUTSTANDING),))
        self.assertIsNotNone(status.pre_close_outcome)
        close.assert_not_awaited()
