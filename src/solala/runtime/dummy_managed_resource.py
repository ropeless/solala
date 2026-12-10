"""
Provide a controllable managed resource without network or device I/O.
"""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager
from functools import partial

from solala.runtime.resource_lifecycle import (
    CloseScope,
    DrainScope,
    ExecutionExit,
    LifecycleStatus,
    OperationKind,
    Outcome,
    PreparationScope,
    ReleaseObligationId,
    ReleaseStatus,
    Reply,
    RequestHandle,
    RequestId,
    RequestExecutionScope,
    RequestReturnScope,
    RequestStatus,
    ResourceLifecycle,
)


# A hook may finish immediately, wait for an event, raise, or handle cancellation.
Operation = Callable[[], Awaitable[None]]
# Each dummy instance simulates acquisition of one resource.
_RESOURCE = ReleaseObligationId(0)


async def _complete() -> None:
    """
    Complete a dummy operation immediately.
    """


class DummyManagedResource:
    """
    Exercise one managed lifetime with a FIFO queue and one active request.

    The dummy acquires a single close obligation before invoking the preparation
    hook. Hooks can use events to control progress and can raise exceptions to
    simulate provider failures. One instance runs on one event loop for one
    lifetime. Operation results are returned as Outcome values.
    """

    def __init__(
            self,
            *,
            prepare: Operation = _complete,
            close: Operation = _complete,
            drain: Operation | None = None,
            revoke_admission: Callable[[], None] | None = None,
            acceptance_gate: asyncio.Event | None = None,
            logging_name: str = 'dummy resource',
    ) -> None:
        """
        Set provider hooks and a non-sensitive diagnostic name for an unopened resource.
        """
        self._prepare_hook = prepare
        self._close_hook = close
        self._drain_hook = drain
        self._revoke_admission = revoke_admission
        self._acceptance_gate = acceptance_gate
        self._lifecycle = ResourceLifecycle(logging_name)

    def lifecycle_status(self) -> LifecycleStatus:
        """
        Return the resource state without exposing lifecycle transition authority.
        """
        return self._lifecycle.status()

    def request_status(self, request: RequestId) -> RequestStatus:
        """
        Return the recorded state of a submitted request.
        """
        return self._lifecycle.request_status(request)

    async def connect(self) -> Outcome:
        """
        Prepare and publish the resource once, or observe the existing attempt.

        Only cancellation of the initiating call withdraws preparation. Later
        callers observe the same attempt without acquiring cancellation authority.
        """
        async with self._lifecycle.connecting(
            self._prepare, self._close,
            revoke_admission=self._revoke_admission,
            drain=partial(self._drain, self._drain_hook) if self._drain_hook is not None else None,
        ) as outcome:
            return outcome

    def cancel_connection(self) -> bool:
        """
        Request cancellation of preparation once while it remains eligible.
        """
        with self._lifecycle.cancelling(OperationKind.PREPARATION) as requested:
            return requested

    def submit(
            self,
            operation: Operation,
            *,
            release: Operation = _complete,
            track_dispatch: bool = False,
            on_result: Callable[[Outcome], None] | None = None,
    ) -> RequestId:
        """
        Queue an operation and its release hook synchronously.

        The release hook runs after active work even when the operation fails
        or is cancelled. Enable dispatch tracking to record entry into the
        operation as a potentially externally visible action. Supply on_result
        for a one-shot reply on the owning event loop, including during drain.
        """
        return self._lifecycle.queue_operation(
            partial(self._execute, operation, track_dispatch),
            partial(self._return_access, release),
            track_dispatch=track_dispatch,
            on_result=on_result,
        )

    def submit_typed[T](
            self,
            operation: Callable[[], Awaitable[T]],
            *,
            finalize: Callable[[ExecutionExit], Awaitable[None]],
            track_dispatch: bool = False,
            on_result: Callable[[Reply[T]], None] | None = None,
    ) -> RequestHandle[T]:
        """
        Queue a value-producing operation and an exit-aware finalizer.
        """
        return self._lifecycle.queue_request(
            partial(self._execute_typed, operation, track_dispatch),
            partial(self._finalize, finalize),
            track_dispatch=track_dispatch,
            on_result=on_result,
        )

    def quiesce(self) -> None:
        """
        Seal admission while an ongoing preparation can still unwind.
        """
        with self._lifecycle.quiescing():
            pass

    def withdraw_result(self, request: RequestId) -> bool:
        """
        Withdraw a pending result callback without cancelling the request.
        """
        with self._lifecycle.withdrawing_result(request) as withdrawn:
            return withdrawn

    async def wait_request(self, request: RequestId) -> Outcome:
        """
        Observe a submitted request independently of ownership and cancellation.
        """
        return await self._lifecycle.wait_for_request(request)

    def cancel_request(self, request: RequestId) -> bool:
        """
        Withdraw a queued request or request cancellation of active work once.

        A request already returning its resource keeps running through release.
        """
        with self._lifecycle.cancelling(request) as requested:
            return requested

    def begin_cleanup(self) -> None:
        """
        Revoke admission and authorize close without scheduling a cleanup waiter.
        """
        with self._lifecycle.cleaning_up():
            pass

    async def close(self) -> LifecycleStatus:
        """
        Begin cleanup and observe its terminal status without owning the work.
        """
        async with self._lifecycle.closing_and_waiting() as status:
            return status

    async def close_for_shutdown(self, *, cleanup_deadline: float, final_deadline: float) -> LifecycleStatus:
        """
        Model a launcher continuing to run its loop until the final deadline.

        Apply the first supplied absolute clean-up deadline once. Continue
        observing until clean-up settles or the final deadline expires.
        Final expiry leaves a snapshot of outstanding release with the caller.
        The caller still owns event-loop teardown.
        """
        async with self._lifecycle.shutting_down(
            cleanup_deadline=cleanup_deadline, final_deadline=final_deadline,
        ) as status:
            return status

    def request_deadline_cancellation(self) -> None:
        """
        Apply shared clean-up deadline policy once.

        Cancel active operations or an already running close attempt.
        A close that becomes safe after expiry may still make its first attempt.
        """
        with self._lifecycle.cancelling_at_deadline():
            pass

    async def _prepare(self, context: AbstractContextManager[PreparationScope]) -> None:
        """
        Model acquisition before provider setup can suspend or fail.
        """
        with context as scope:
            scope.add_close_obligation(_RESOURCE)
            if self._acceptance_gate is not None:
                scope.release_on_acceptance(self._acceptance_gate)
            await self._prepare_hook()

    @staticmethod
    async def _drain(operation: Operation, context: DrainScope) -> None:
        """
        Wait for simulated provider reservations to release.
        """
        with context as scope:
            await operation()
            scope.confirm()

    async def _close(self, context: CloseScope) -> None:
        """
        Run the dummy provider's close and confirm release after success.
        """
        with context as scope:
            scope.record_release(_RESOURCE, ReleaseStatus.UNCONFIRMED)
            await self._close_hook()
            scope.record_release(_RESOURCE, ReleaseStatus.CONFIRMED)

    async def _execute(
            self,
            operation: Operation,
            track_dispatch: bool,
            context: RequestExecutionScope,
    ) -> None:
        """
        Mark provider access and optional dispatch before running the operation.
        """
        with context as scope:
            scope.activate()
            if track_dispatch:
                scope.record_dispatch()
            await operation()

    @staticmethod
    async def _execute_typed[T](
            operation: Callable[[], Awaitable[T]],
            track_dispatch: bool,
            context: RequestExecutionScope,
    ) -> T:
        """
        Return the provisional value after recording actual provider dispatch.
        """
        with context as scope:
            scope.activate()
            if track_dispatch:
                scope.record_dispatch()
            return await operation()
        # The context recorded and suppressed an execution failure.
        error = context.exit.error
        assert error is not None
        raise error

    @staticmethod
    async def _finalize(
            finalize: Callable[[ExecutionExit], Awaitable[None]],
            context: RequestReturnScope,
            execution: ExecutionExit,
    ) -> None:
        """
        Forward the original exit and confirm return on success.
        """
        with context as scope:
            await finalize(execution)
            scope.record_release(ReleaseStatus.CONFIRMED)

    @staticmethod
    async def _return_access(release: Operation, context: RequestReturnScope) -> None:
        """
        Run the dummy provider's return hook and confirm successful release.
        """
        with context as scope:
            await release()
            scope.record_release(ReleaseStatus.CONFIRMED)
