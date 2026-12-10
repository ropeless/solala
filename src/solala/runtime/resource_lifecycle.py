"""
Define the lifecycle of one resource owned by a Solala service.

Resource owners such as a delegate manager or database service compose this
state machine. Owners retain their request queues, provider operations and
authority to release resources.
"""

from __future__ import annotations

import asyncio
import math
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Iterable, Iterator
from contextlib import AbstractContextManager, asynccontextmanager, contextmanager, nullcontext, suppress
from contextvars import Context, copy_context
from dataclasses import dataclass, replace
from enum import Enum, auto
from functools import partial
from types import TracebackType
from typing import Any, NewType, NoReturn, Self

from solala.logger import LOGGER
from solala.runtime.request_deadline import RequestDeadline, RequestTimeout


class LifecyclePhase(Enum):
    """
    Describe progress through one resource lifetime.
    """

    UNOPENED = auto()  # No resource has been acquired.
    PREPARING = auto()  # Acquisition or setup is in progress.
    PREPARED = auto()  # Preparation succeeded and publication is still pending.
    AVAILABLE = auto()  # The resource owner can admit requests.
    RETIREMENT_PENDING = auto()  # Retirement is waiting for an owner-specific barrier.
    DRAINING = auto()  # Admission is revoked and existing uses are releasing the resource.
    DRAINED = auto()  # The owner has confirmed that all active uses have released it.
    CLOSING = auto()  # An authorized close attempt is in progress.
    RELEASED = auto()  # All close obligations have been discharged.
    RELEASE_OUTSTANDING = auto()  # An attempt ended with a resource known to remain held.
    RELEASE_UNCONFIRMED = auto()  # An attempt ended without reliable evidence of release.


class CloseAuthorization(Enum):
    """
    Track permission to make a close attempt independently of drain progress.
    """

    PENDING = auto()  # Clean-up has yet to receive authority to close.
    AUTHORIZED = auto()  # Clean-up may start closing once the resource is drained.
    CONSUMED = auto()  # An authorized close attempt has started.


class ReleaseStatus(Enum):
    """
    Describe the evidence for one close obligation.
    """

    OUTSTANDING = auto()  # The resource is known to require release.
    UNCONFIRMED = auto()  # Available evidence cannot establish whether release occurred.
    CONFIRMED = auto()  # The owner has verified release or safe discard.


class RequestPhase(Enum):
    """
    Describe one request independently of the resource lifetime.
    """

    QUEUED = auto()  # The caller can withdraw the request before admission.
    ACQUIRING = auto()  # An accepted request is obtaining access and counts toward the drain.
    ACTIVE = auto()  # The request is using its resource.
    RELEASING = auto()  # Provider work is still returning access or finalizing a transaction.
    FINISHED = auto()  # The request has a terminal outcome. Release evidence is tracked separately.


class DispatchStatus(Enum):
    """
    Track whether an operation with an external effect reached dispatch.
    """

    NOT_APPLICABLE = auto()  # The request has no separately tracked dispatch boundary.
    PENDING = auto()  # The owner has yet to dispatch the operation.
    DISPATCHED = auto()  # The operation may have taken effect even if acknowledgement fails.


class CancellationPhase(Enum):
    """
    Track cancellation of a particular operation independently of resource progress.
    """

    NONE = auto()  # The owner has issued no cancellation request.
    REQUESTED = auto()  # The owner has issued or attempted the cancellation request.
    UNWINDING = auto()  # The operation observed cancellation and is still settling.
    SETTLED = auto()  # The operation has ended. Its outcome has its own record.


class CancellationDeliveryStatus(Enum):
    """
    Track the result of asking an operation to cancel.
    """

    REQUESTING = auto()  # The cancellation callback is running.
    REQUESTED = auto()  # The callback accepted the request. The operation can still run.
    DECLINED = auto()  # The callback reported that no request was delivered.
    FAILED = auto()  # The callback raised while attempting delivery.


class CancellationReason(Enum):
    """
    Identify which policy authorized cancellation.
    """

    CALLER = auto()  # A caller withdrew a request or cancelled eligible preparation.
    RETIREMENT = auto()  # An owner retired the resource and withdrew queued work.
    SHUTDOWN = auto()  # A first shutdown request withdrew work that could no longer start.
    CONFIGURATION_CUTOFF = auto()  # Uncommitted configuration or preparation lost eligibility.
    CLEANUP_DEADLINE = auto()  # The shared clean-up deadline reached eligible outstanding work.


class OperationKind(Enum):
    """
    Identify an operation associated with the whole resource lifetime.
    """

    PREPARATION = auto()  # Acquisition and setup owned by preparation.
    CLOSE = auto()  # A provider close attempt holding the close authorization.


class OutcomeKind(Enum):
    """
    Classify how a task ended independently of the release it was responsible for.
    """

    SUCCEEDED = auto()  # The operation completed successfully.
    FAILED = auto()  # The operation raised a failure.
    CANCELLED = auto()  # The operation ended in cancellation.


# The owner assigns request and obligation identifiers unique within a lifetime.
# NewType gives a static type checker enough information to catch a mix-up,
# such as passing a request ID to record_release().
RequestId = NewType('RequestId', int)
ReleaseObligationId = NewType('ReleaseObligationId', int)

# A cancellation target is either a lifetime operation or one identified request.
CancellationTarget = OperationKind | RequestId

# The callback requests cancellation synchronously. The lifecycle ignores the returned value.
RequestCancellation = Callable[[], object]


@dataclass(frozen=True)
class Outcome:
    """
    Record a terminal operation result and its event-loop clock time.

    Record a failure exception for FAILED and the known origin for CANCELLED,
    when the owner can establish an origin. Release requires separate evidence.
    """

    kind: OutcomeKind  # How the operation ended.
    completed_at: float  # Monotonic event-loop time at completion, even when observation is delayed.
    failure: BaseException | None  # Exception retained with its traceback for reporting.
    cancellation_reason: CancellationReason | None  # None when origin is unknown or inapplicable.


@dataclass(frozen=True)
class CancellationDelivery:
    """
    Record a cancellation delivery independently of the operation's outcome.
    """

    reason: CancellationReason
    status: CancellationDeliveryStatus
    failure: BaseException | None = None


@dataclass(frozen=True)
class RequestStatus:
    """
    Expose request state without exposing the resource or its operation task.
    """

    phase: RequestPhase  # Current progress through admission, execution and release.
    dispatch: DispatchStatus  # Basis for reporting whether an external effect is possible.
    cancellation: CancellationPhase  # State of any cancellation request to the operation.
    outcome: Outcome | None  # Terminal result, when present.
    release_status: ReleaseStatus | None = None  # No reservation exists before admission.
    execution_outcome: Outcome | None = None  # Result of acquisition and execution, when scoped.
    return_outcome: Outcome | None = None  # Result of resource return, when scoped.


@dataclass(frozen=True)
class LifecycleStatus:
    """
    Expose a resource phase, close authority, and the evidence for resource release.
    """

    phase: LifecyclePhase  # Resource state observed on the owning event loop.
    close_authorization: CloseAuthorization  # Authority for the current close attempt.
    release_obligations: tuple[tuple[ReleaseObligationId, ReleaseStatus], ...]  # Detached release evidence.
    preparation_outcome: Outcome | None  # Result of acquisition and setup, when recorded.
    close_outcome: Outcome | None  # Result of the provider close attempt, when recorded.
    pre_close_outcome: Outcome | None = None  # Clean-up that ended before provider close began.


@dataclass(frozen=True)
class Succeeded[T]:
    """
    Carry a value after execution and release have succeeded.
    """

    value: T


@dataclass(frozen=True)
class Failed:
    """
    Carry the primary failure for the caller.
    """

    error: BaseException


@dataclass(frozen=True)
class Cancelled:
    """
    Carry the known origin of cancellation.
    """

    reason: CancellationReason | None


type Reply[T] = Succeeded[T] | Failed | Cancelled


@dataclass(frozen=True)
class ExecutionExit:
    """
    Preserve the original exception for provider transaction finalization.
    """

    error: BaseException | None


class RequestHandle[T]:
    """
    Observe a typed reply independently of its worker and optional callback.
    """

    request_id: RequestId

    def __init__(self, on_result: Callable[[Reply[T]], None] | None) -> None:
        """
        Create an independent reply cell on the owning event loop.
        """
        self._reply: asyncio.Future[Reply[T]] = asyncio.get_running_loop().create_future()
        self._on_result = on_result

    async def wait(self, deadline: RequestDeadline | None = None) -> Reply[T]:
        """
        Wait for the independent reply or the request's expiry.
        """
        if deadline is None:
            return await asyncio.shield(self._reply)
        await asyncio.wait((self._reply, deadline.expiry), return_when=asyncio.FIRST_COMPLETED)
        deadline.check()
        return self._reply.result()

    def withdraw_result(self) -> bool:
        """
        Withdraw the callback and leave the request and reply intact.
        """
        callback, self._on_result = self._on_result, None
        return callback is not None

    def _deliver(self, reply: Reply[T]) -> None:
        """
        Record the reply before invoking the optional callback once.
        """
        self._reply.set_result(reply)
        callback, self._on_result = self._on_result, None
        if callback is not None:
            callback(reply)


class OperationScope:
    """
    Capture one operation on the owning event loop.

    Provider exceptions and cancellation become Outcome values. Other
    BaseException values are recorded and propagate. The owner retains the task.
    """

    def __init__(
            self,
            lifecycle: ResourceLifecycle,
            target: CancellationTarget | None,
            finish: Callable[[Outcome], None],
    ) -> None:
        """
        Bind this scope to the operation's cancellation target and terminal recorder.
        """
        self._lifecycle = lifecycle
        self._target = target
        self._finish = finish
        self._provider_running = False
        self._entered = False
        self.exit = ExecutionExit(None)
        self._outcome: Outcome | None = None
        self._withdrawal_reason: CancellationReason | None = None

    @property
    def entered(self) -> bool:
        """
        Report whether the single-use context has been entered.
        """
        return self._entered

    @property
    def finished(self) -> bool:
        """
        Report whether the scope has recorded its outcome.
        """
        return self._outcome is not None

    @property
    def outcome(self) -> Outcome:
        """
        Return the recorded result after exiting the scope.
        """
        if self._outcome is None:
            raise RuntimeError('The operation scope has not finished')
        return self._outcome

    def __enter__(self) -> Self:
        """
        Start observing the operation. Each scope is single-use.
        """
        if self._entered:
            raise RuntimeError('An operation scope can only be entered once')
        self._entered = True
        return self

    def __exit__(
            self,
            _error_type: type[BaseException] | None,
            error: BaseException | None,
            _traceback: TracebackType | None,
    ) -> bool:
        """
        Capture the context exit and settle it immediately for direct callers.

        A lifecycle-owned provider callback can still be running. Its worker
        settles the phase once the callback exits.
        """
        self._require_running()
        self._capture_exit(error)
        if not self._provider_running:
            self._finish(self.outcome)
        return isinstance(error, (Exception, asyncio.CancelledError))

    async def run_provider(self, provider: Callable[[Self], Awaitable[None]]) -> None:
        """
        Run a provider callback and record its outcome when the callback exits.

        The lifecycle worker calls this method once on a new scope. The
        callback must use that scope. Capture exceptions and cancellation
        even outside the scope. Preserve a failure or cancellation already
        recorded by the scope, and report a separate ordinary exception.

        Defer the lifecycle recorder until the callback has stopped using the
        resource. Process-level exceptions still propagate to the worker owner.
        """
        self._provider_running = True
        try:
            await provider(self)
            if not self.finished:
                raise RuntimeError('Provider did not complete the lifecycle context')
        except (Exception, asyncio.CancelledError) as error:
            if not self.finished or self.outcome.kind is OutcomeKind.SUCCEEDED:
                self._capture_exit(error)
            elif error is not self.exit.error and isinstance(error, Exception):
                with suppress(Exception, asyncio.CancelledError):
                    LOGGER.error('Provider callback failed after its lifecycle context exited', exc_info=error)
        except BaseException as error:
            if not self.finished or self.exit.error is None:
                self._capture_exit(error)
            raise
        finally:
            self._provider_running = False
            if self.finished:
                self._finish(self.outcome)

    def _capture_exit(self, error: BaseException | None) -> None:
        """
        Capture the outcome and original exception for the lifecycle recorder.
        """
        self.exit = ExecutionExit(error)
        outcome = self._lifecycle.operation_outcome(self._target, error)
        if self._withdrawal_reason is not None:
            outcome = replace(outcome, cancellation_reason=self._withdrawal_reason)
        self._outcome = outcome

    def _require_running(self) -> None:
        """
        Permit state changes only while the scope is active.
        """
        if not self._entered or self.finished:
            raise RuntimeError('The operation scope is not running')


class PreparationScope(OperationScope):
    """
    Track preparation and its close obligations before publication.
    """

    def start_worker(self, work: Callable[[], Awaitable[None]], *, name: str) -> None:
        """
        Stage a worker that can hold reservations after acceptance.
        """
        self._require_running()
        self._lifecycle.stage_worker(work, name=name)

    def release_on_acceptance(self, gate: asyncio.Event) -> None:
        """
        Open a staged worker's gate only when preparation is accepted.
        """
        self._require_running()
        self._lifecycle.stage_acceptance_gate(gate)

    def add_close_obligation(self, obligation: ReleaseObligationId) -> None:
        """
        Register each acquired resource before preparation can suspend again.
        """
        self._require_running()
        self._lifecycle.record_close_obligation(obligation)

    def withdraw(self, reason: CancellationReason) -> NoReturn:
        """
        End preparation that has lost eligibility, preserving its obligations.
        """
        self._require_running()
        self._withdrawal_reason = reason
        raise asyncio.CancelledError


class RequestExecutionScope(OperationScope):
    """
    Capture acquisition and execution and expose the provider's transition points.
    """

    def __init__(self, lifecycle: ResourceLifecycle, request: RequestId, finish: Callable[[Outcome], None]) -> None:
        """
        Bind the scope to one admitted request and its terminal execution recorder.
        """
        super().__init__(lifecycle, request, finish)
        self._request = request

    def activate(self) -> None:
        """
        Record that the provider has obtained access for this admitted request.
        """
        self._require_running()
        self._lifecycle.activate_request(self._request)

    def record_dispatch(self) -> None:
        """
        Record that a provider action is about to become externally visible.
        """
        self._require_running()
        self._lifecycle.record_dispatch(self._request)


class ReservationScope:
    """
    Identify provider use and the point when reserved work starts returning.
    """

    def __init__(self) -> None:
        """
        Start in the cancellation-eligible acquisition or execution phase.
        """
        self.return_started = False

    def begin_return(self) -> None:
        """
        Mark finalization as a separate cancellation target at the clean-up deadline.
        """
        self.return_started = True


class DrainScope(OperationScope):
    """
    Capture drain completion and explicit provider evidence.
    """

    confirmed = False

    def confirm(self) -> None:
        """
        Confirm that the provider's accepted reservations have returned.
        """
        self._require_running()
        self.confirmed = True


class CloseScope(OperationScope):
    """
    Record a close attempt independently of evidence that resources were released.
    """

    def record_release(self, obligation: ReleaseObligationId, evidence: ReleaseStatus) -> None:
        """
        Supply provider-specific release evidence for one close obligation.
        """
        self._require_running()
        self._lifecycle.record_release(obligation, evidence)


class RequestReturnScope(OperationScope):
    """
    Capture request return and release evidence while the owner retains the worker.
    """

    def __init__(self, lifecycle: ResourceLifecycle, finish: Callable[[Outcome, ReleaseStatus], None]) -> None:
        """
        Bind the return recorder. Request cancellation has no authority over return.
        """
        super().__init__(lifecycle, None, self._finish_return)
        self._record_evidence = finish
        self._evidence = ReleaseStatus.UNCONFIRMED

    def record_release(self, evidence: ReleaseStatus) -> None:
        """
        Supply evidence of verified return, discard, or an unresolved release.
        """
        self._require_running()
        if self._evidence is ReleaseStatus.CONFIRMED and evidence is not ReleaseStatus.CONFIRMED:
            raise RuntimeError('Confirmed request release cannot be reopened')
        self._evidence = evidence

    def _finish_return(self, outcome: Outcome) -> None:
        """
        Record both the return result and its release evidence.
        """
        self._record_evidence(outcome, self._evidence)


@dataclass(frozen=True)
class _QueuedRequest:
    """
    Hold the provider contexts needed by a queued request.
    """

    execute: Callable[[RequestExecutionScope], Awaitable[None]]
    release: Callable[[RequestReturnScope], Awaitable[None]] | None
    context: Context
    concurrent: bool


class ResourceLifecycle:
    """
    Manage one resource lifetime from preparation to release, including admitted work.

    A service creates one instance per resource attempt and uses it on the owning event loop. The
    service supplies provider callbacks, identifies when work acquires or returns access, and
    confirms release of reservations and resources. The runtime supervisor supplies the shutdown
    deadlines. An observer can stop waiting while the lifecycle still owns work and release
    obligations.

    The lifecycle stages preparation and accepts eligible resources synchronously. It controls
    request admission, schedules and retains workers, and records execution, cancellation, return,
    and close outcomes. During retirement or shutdown, it seals admission, drains accepted requests
    and reservations, requests cancellation of eligible work at the shared clean-up deadline, and
    authorizes close only after drain is confirmed. It provides status snapshots and independent
    waits for owners and observers, and retains unresolved obligations when release cannot be
    confirmed.

    A context that yields a status or an already applied action leaves its caller's body in the
    caller's ownership. Exceptions and cancellation in that body propagate to the caller. A
    reservation context also removes the caller's reservation on every exit.
    """

    def __init__(self, logging_name: str, *, requests_allowed: Callable[[], bool] | None = None) -> None:
        """
        Create a lifecycle for a resource that has yet to be acquired.

        Supply a non-sensitive logging name. Requests run exclusively unless
        admitted as concurrent. Each request owns access through provider
        return. An optional owner policy can
        stop request admission and result delivery independently of clean-up.

        Initialize the unopened phase, pending close authorization, empty request and release
        records, and the signals and task references used to coordinate work.
        """
        self._logging_name = logging_name
        self._requests_allowed = requests_allowed
        self._phase = LifecyclePhase.UNOPENED
        self._close_authorization = CloseAuthorization.PENDING
        self._release_obligations: dict[ReleaseObligationId, ReleaseStatus] = {}
        self._preparation_outcome: Outcome | None = None
        self._close_outcome: Outcome | None = None
        self._pre_close_outcome: Outcome | None = None
        self._requests: dict[RequestId, RequestStatus] = {}
        self._next_request = 0
        self._pending: OrderedDict[RequestId, _QueuedRequest] = OrderedDict()
        self._request_results: dict[RequestId, Callable[[Outcome], None]] = {}
        self._discard_request_history: set[RequestId] = set()
        self._cancellations: dict[CancellationTarget, CancellationPhase] = {}
        self._cancellation_deliveries: dict[CancellationTarget, CancellationDelivery] = {}
        self._cancel_callbacks: dict[CancellationTarget, RequestCancellation] = {}
        self._cleanup_finished = asyncio.Event()
        self._drain_finished = asyncio.Event()
        self._close_ready = asyncio.Event()
        self._request_finished: dict[RequestId, asyncio.Event] = {}
        self._request_workers: dict[RequestId, asyncio.Task[None]] = {}
        self._serial_request: RequestId | None = None
        self._return_workers: dict[RequestId, asyncio.Task[None]] = {}
        self._preparation: asyncio.Task[Outcome] | None = None
        self._preparation_started = False
        self._cleanup: asyncio.Task[None] | None = None
        self._managed_drain = False
        self._background_workers: set[asyncio.Task[None]] = set()
        self._reservations: dict[asyncio.Task[object], ReservationScope] = {}
        self._cancelled_workers: set[asyncio.Task[None]] = set()
        self._shutdown_requested = False
        self._cleanup_reported = False
        self._report_expired_cleanup = False
        self._on_accept: Callable[[], None] | None = None
        self._on_start_failure: Callable[[BaseException], None] | None = None
        self._report_adopted_cleanup = False
        self._adopted_cleanup: Callable[[], Coroutine[Any, Any, None]] | None = None
        self._adopted_drain: Callable[[], Awaitable[None]] | None = None
        self._cancel_provider_work: Callable[[], None] | None = None
        self._quiesced = False
        self._revoke_admission: Callable[[], bool | None] | None = None
        self._acceptance_gates: list[asyncio.Event] = []
        self._provider_drain_ready = asyncio.Event()
        self._provider_drained = True
        self._cleanup_interruption: Outcome | None = None
        self._shutdown_deadlines: tuple[float, float] | None = None
        self._shutdown_timer: asyncio.TimerHandle | None = None
        self._deadline_reached = False

    def status(self) -> LifecycleStatus:
        """
        Expose the current resource state to an observer.

        Return a snapshot of phase, close authorization, release evidence, and preparation and
        clean-up outcomes. Observation confers no control over the workers.

        Build a LifecycleStatus from the current state and copy the obligation entries into a tuple.
        """
        return LifecycleStatus(
            phase=self._phase,
            close_authorization=self._close_authorization,
            release_obligations=tuple(self._release_obligations.items()),
            preparation_outcome=self._preparation_outcome,
            close_outcome=self._close_outcome,
            pre_close_outcome=self._pre_close_outcome,
        )

    def request_status(self, request: RequestId) -> RequestStatus:
        """
        Expose how one request has progressed through the lifecycle.

        The request identifier must belong to this lifetime. An unknown identifier raises KeyError.

        Return the stored RequestStatus, including execution, return, and terminal outcomes when
        available.
        """
        return self._requests[request]

    def can_admit_requests(self) -> bool:
        """
        Check whether the lifecycle permits new requests.

        A true result is a snapshot. The service applies any additional admission policy and must
        recheck at the actual start of work.

        Check that admission has yet to be revoked and that the resource is available or retirement
        is pending.
        """
        return (
            not self._quiesced
            and self._phase in (LifecyclePhase.AVAILABLE, LifecyclePhase.RETIREMENT_PENDING)
            and self._request_policy_open()
        )

    def can_start_close(self) -> bool:
        """
        Check whether the close worker may start provider close.

        Close requires a confirmed drain and unused close authorization. A successful check leaves
        authorization available.

        Read the resource phase and the close authorization together.
        """
        return self._phase is LifecyclePhase.DRAINED and self._close_authorization is CloseAuthorization.AUTHORIZED

    @property
    def shutdown_requested(self) -> bool:
        """
        Distinguish explicit shutdown from clean-up after unsuccessful preparation.

        The property reflects an explicit lifecycle shutdown request, including quiescing.

        Return the shutdown request flag.
        """
        return self._shutdown_requested

    async def open_resource(
            self,
            prepare: Callable[[AbstractContextManager[PreparationScope]], Awaitable[None]],
            close: Callable[[CloseScope], Awaitable[None]],
            *,
            revoke_admission: Callable[[], bool | None],
            drain: Callable[[DrainScope], Awaitable[None]],
            on_accept: Callable[[], None],
            on_failure: Callable[[BaseException], None],
    ) -> None:
        """
        Start an optional resource and keep responsibility for partial acquisition.

        Call on the owning event loop with provider callbacks and synchronous observers for
        acceptance and startup failure. A lifetime already starting, already used, or shutting down
        skips the new attempt. The initiating caller can withdraw preparation by cancelling its
        wait.

        Install the observers, stage the close worker, and run preparation. Notify acceptance or
        startup failure and, for an unsuccessful preparation outcome, wait for the lifecycle-owned
        clean-up.
        """
        if self._shutdown_requested or self._phase is not LifecyclePhase.UNOPENED or self._preparation is not None:
            return
        self._on_accept = on_accept
        self._on_start_failure = on_failure
        try:
            outcome = await self._prepare_and_accept(prepare, close, revoke_admission, drain)
        except Exception as error:
            if self._preparation_outcome is None or self._preparation_outcome.kind is OutcomeKind.SUCCEEDED:
                self._notify_start_failure(error)
            return
        if outcome.kind is not OutcomeKind.SUCCEEDED:
            await self.wait_for_cleanup()

    def adopt_prepared_resource(
            self,
            obligations: Iterable[ReleaseObligationId],
            close: Callable[[], Awaitable[None]],
            *,
            revoke_admission: Callable[[], bool | None] | None = None,
            drain: Callable[[], Awaitable[None]] | None = None,
            cancel_provider_work: Callable[[], None] | None = None,
    ) -> None:
        """
        Take synchronous ownership of a resource already prepared by a caller.

        Call at the ownership handoff on an unopened lifetime. The caller owns
        acquired resources until this call succeeds. A close worker is scheduled
        when retirement or clean-up starts.

        The drain callback returns successfully only once provider work has ended.
        The close callback returns successfully only once all supplied obligations
        have been released. Use the scoped preparation interface for separate evidence.

        Bind the drain and close callbacks to their evidence scopes, register the
        obligations, and accept the prepared resource.
        """
        obligations = tuple(obligations)
        if len(set(obligations)) != len(obligations):
            raise ValueError('Close obligation identifiers must be unique')
        self.begin_preparation(lambda: False)
        for obligation in obligations:
            self.record_close_obligation(obligation)
        self._revoke_admission = revoke_admission
        self._provider_drained = drain is None
        self._adopted_drain = drain
        self._cancel_provider_work = cancel_provider_work
        self._report_adopted_cleanup = True

        async def close_resource(scope: CloseScope) -> None:
            """
            Confirm all obligations when the provider completes its close.
            """
            with scope:
                for release_id in obligations:
                    scope.record_release(release_id, ReleaseStatus.UNCONFIRMED)
                await close()
                for release_id in obligations:
                    scope.record_release(release_id, ReleaseStatus.CONFIRMED)

        async def drain_resource(scope: DrainScope) -> None:
            """
            Confirm provider drain on successful completion.
            """
            assert drain is not None
            with scope:
                await drain()
                scope.confirm()

        self._adopted_cleanup = partial(
            self._run_cleanup, close_resource, drain_resource if drain is not None else None,
        )
        self.finish_preparation(self.operation_outcome(None, None))
        self.accept_prepared()

    def start_draining(self) -> None:
        """
        Start retirement while leaving close authorization with the caller.

        The owner satisfies any retirement barriers before calling. Revoke
        admission and advance drain synchronously. Close scheduling and
        authorization happen separately.
        """
        self._begin_managed_drain(CancellationReason.RETIREMENT)
        self._advance_cleanup()

    def stage_close(self) -> None:
        """
        Schedule a close worker without granting close authority.

        A scheduler refusal leaves the worker available for retry. Request
        admission remains closed throughout the handoff.
        """
        self._start_adopted_cleanup()

    async def wait_drained(self) -> None:
        """
        Observe drain completion before the caller authorizes close.

        Start retirement first. Cancelling the wait leaves accepted work and
        the close obligation with the lifecycle.

        Wait for confirmed drain or a terminal pre-close outcome. Surface an
        unreported pre-close failure to the caller.
        """
        drain = self._adopted_drain
        if drain is not None and self._adopted_cleanup is not None and not self._provider_drained:
            await self._provider_drain_ready.wait()
            if self._adopted_cleanup is not None and not self._provider_drained and not self._cleanup_finished.is_set():
                await drain()
                self._provider_drained = True
                self._advance_cleanup()

        await self._drain_finished.wait()
        if self._pre_close_outcome is not None:
            if (error := self._pre_close_outcome.failure) is not None:
                raise error
            raise asyncio.CancelledError('Resource drain did not finish')

    async def close_resource(self) -> None:
        """
        Shut down a resource and observe completion of its owned work.

        Repeated callers join the same clean-up. Cancelling a waiter leaves the workers running. At
        most one waiter receives an unreported clean-up failure as an exception.

        Record shutdown, start clean-up, and wait for resource clean-up and remaining background
        workers. Claim and raise a genuine failure if no reporter has already claimed it.
        """
        self._shutdown_requested = True
        self.start_cleanup()
        await self.wait_for_cleanup()
        if self._background_workers:
            await asyncio.wait(tuple(self._background_workers))
        if (error := self._claim_cleanup_failure()) is not None:
            raise error

    def expire_cleanup(self) -> None:
        """
        Apply the shared clean-up deadline when the supervisor stops waiting.

        Call when the shared deadline is reached. Request cancellation of outstanding
        clean-up once and report genuine clean-up failures once.

        Enable late failure reporting, request cancellation of eligible work, and report any
        clean-up failure already recorded.
        """
        self._report_expired_cleanup = True
        self.request_cleanup_deadline_cancellation()
        if self._cleanup_finished.is_set():
            self._report_late_cleanup()

    def stage_worker(self, work: Callable[[], Awaitable[None]], *, name: str) -> None:
        """
        Stage a background worker whose work can start after resource acceptance.

        Call during preparation. If admission has already been revoked, skip staging. Scheduling
        errors reach the preparation context.

        Create a start gate, schedule and retain the worker, and register its gate to open at
        synchronous acceptance.
        """
        self._require_phase(LifecyclePhase.PREPARING)
        if self._quiesced:
            return
        ready = asyncio.Event()
        self._schedule_background_worker(work, name, ready)
        self.stage_acceptance_gate(ready)

    def start_background(self, work: Callable[[], Awaitable[None]], *, name: str) -> None:
        """
        Run provider work that accompanies an available resource.

        The lifecycle admits work only while admission is open. Scheduling and ordinary worker
        failures are logged. A worker must use the reservation context if it obtains access that has
        to drain.

        Schedule and retain a gated worker, register its completion callback, then open the gate.

        Args:
            work: Provider coroutine factory. Invocation waits for the start gate to open.
            name: Worker name used in diagnostics.
        """
        if self.can_admit_requests():
            try:
                self.start_owned_worker(work, name=name)
            except (Exception, asyncio.CancelledError):
                with suppress(Exception, asyncio.CancelledError):
                    LOGGER.exception(f'Could not schedule {name}')

    def start_owned_worker(self, work: Callable[[], Awaitable[None]], *, name: str) -> None:
        """
        Start a background worker needed by an adopted resource.

        Admission must be open. Scheduling failure propagates so the caller
        can settle its setup before publishing the resource.

        Schedule and retain the worker, then open its start gate.

        Args:
            work: Provider coroutine factory. Invocation waits for the start gate to open.
            name: Worker name used in diagnostics.

        Raises:
            RuntimeError: Resource admission has closed.
        """
        if not self.can_admit_requests():
            raise RuntimeError('Resource admission has closed')
        ready = asyncio.Event()
        self._schedule_background_worker(work, name, ready)
        ready.set()

    @contextmanager
    def reserving(self) -> Iterator[ReservationScope]:
        """
        Keep an admitted provider reservation in the drain through connection or resource return.

        Enter before obtaining access, keep the context open through provider finalization, and call
        begin_return before finalization starts. Admission must be open, and a task can hold only
        one reservation in this lifetime.

        Track the reservation while its task unwinds, including after a deadline cancellation.
        Remove the lifecycle's task record on exit. The provider must separately retain any
        release obligation the task did not confirm.
        """
        if not self.can_admit_requests():
            raise RuntimeError('Resource admission has closed')
        worker = asyncio.current_task()
        assert worker is not None
        if worker in self._reservations:
            raise RuntimeError('A worker already holds a reservation')
        scope = ReservationScope()
        self._reservations[worker] = scope
        try:
            yield scope
        finally:
            del self._reservations[worker]
            self._advance_cleanup()

    @asynccontextmanager
    async def connecting(
            self,
            prepare: Callable[[AbstractContextManager[PreparationScope]], Awaitable[None]],
            close: Callable[[CloseScope], Awaitable[None]],
            *,
            revoke_admission: Callable[[], bool | None] | None = None,
            drain: Callable[[DrainScope], Awaitable[None]] | None = None,
    ) -> AsyncIterator[Outcome]:
        """
        Prepare one resource and expose the preparation outcome through a context.

        The provider enters the supplied preparation and close contexts. The initiating caller can
        withdraw preparation by cancelling its wait. Later callers observe the same attempt. Owners
        with a separate publication barrier can use the lower-level transitions.

        Stage close before preparation, run the eligible preparation, accept success synchronously,
        and yield the recorded preparation outcome.
        """
        outcome = await self._prepare_and_accept(prepare, close, revoke_admission, drain)
        yield outcome

    async def run_request[T](
            self,
            operation: Callable[[], Awaitable[T]],
            *,
            deadline: RequestDeadline | None = None,
    ) -> T:
        """
        Run an exclusive operation and observe its reply independently.
        """
        return await self._run_owned_request(operation, concurrent=False, deadline=deadline)

    async def run_concurrent_request[T](self, operation: Callable[[], Awaitable[T]]) -> T:
        """
        Run an independent operation alongside other concurrent operations.

        The resource owner controls access to its underlying capacity. It
        must keep its reservation through the operation's resource return.
        """
        return await self._run_owned_request(operation, concurrent=True, deadline=None)

    async def _run_owned_request[T](
            self,
            operation: Callable[[], Awaitable[T]],
            *,
            concurrent: bool,
            deadline: RequestDeadline | None,
    ) -> T:
        """
        Run a scoped operation and return its value through an independent wait.

        The operation owns its provider access through return. Cancellation of the
        waiter withdraws queued work. The lifecycle retains admitted work through
        completion.

        Retirement ends the caller's wait even while admitted work is releasing
        access. Translate the independent reply and discard released request history.
        """
        if not self.can_admit_requests():
            if deadline is not None:
                deadline.close()
            raise asyncio.CancelledError('Resource admission has closed')

        async def execute(scope: RequestExecutionScope) -> T:
            """
            Record activation and capture the provider outcome.
            """
            with scope:
                with deadline.running() if deadline is not None else nullcontext():
                    scope.activate()
                    return await operation()
            error = scope.exit.error
            assert error is not None
            raise error

        try:
            handle = self.queue_request(
                execute, None, track_dispatch=False, retain_history=False, concurrent=concurrent,
            )
        except BaseException:
            if deadline is not None:
                deadline.close()
            raise
        try:
            reply = await handle.wait(deadline)
        except (asyncio.CancelledError, RequestTimeout):
            status = self._requests.get(handle.request_id)
            if status is not None and status.phase is RequestPhase.QUEUED:
                self.withdraw_queued_request(handle.request_id, CancellationReason.CALLER)
                if deadline is not None:
                    deadline.close()
            raise
        if deadline is not None:
            deadline.close()
        if not self._request_policy_open():
            raise asyncio.CancelledError('Resource admission has closed')
        if isinstance(reply, Succeeded):
            return reply.value
        if isinstance(reply, Failed):
            raise reply.error
        raise asyncio.CancelledError('Resource request cancelled')

    def queue_request[T](
            self,
            execute: Callable[[RequestExecutionScope], Awaitable[T]],
            finalize: Callable[[RequestReturnScope, ExecutionExit], Awaitable[None]] | None,
            *,
            track_dispatch: bool,
            on_result: Callable[[Reply[T]], None] | None = None,
            retain_history: bool = True,
            concurrent: bool = False,
    ) -> RequestHandle[T]:
        """
        Queue typed provider work and return a handle for its eventual reply.

        Admission must be open. The execution and finalization callbacks enter their supplied
        contexts. Finalization receives the original execution exit, and success requires confirmed
        release. Pass None only when execution itself returns all access on every exit.
        The optional reply callback may be withdrawn independently of the work. Set
        retain_history to false in order to discard released request records after reply delivery.
        Concurrent requests may overlap one another. All other requests take an exclusive turn.

        Wrap the typed work as a managed request, retain the provisional value until finalization
        settles, and deliver success, failure, or cancellation through the handle.
        """
        handle = RequestHandle(on_result)
        values: list[T] = []
        execution_scope: RequestExecutionScope | None = None

        async def run(scope: RequestExecutionScope) -> None:
            """
            Hold the provisional value until finalization settles.
            """
            nonlocal execution_scope
            execution_scope = scope
            values.append(await execute(scope))

        async def release(scope: RequestReturnScope) -> None:
            """
            Pass the original execution exit into provider finalization.
            """
            assert execution_scope is not None and finalize is not None
            await finalize(scope, execution_scope.exit)

        def deliver(outcome: Outcome) -> None:
            """
            Resolve a typed reply from the recorded terminal outcome.
            """
            if outcome.kind is OutcomeKind.CANCELLED:
                reply: Reply[T] = Cancelled(outcome.cancellation_reason)
            elif outcome.kind is OutcomeKind.FAILED:
                assert outcome.failure is not None
                reply = Failed(outcome.failure)
            else:
                reply = Succeeded(values[0])
            handle._deliver(reply)

        return_access = release if finalize is not None else None
        handle.request_id = self.queue_operation(
            run, return_access, track_dispatch=track_dispatch, on_result=deliver, concurrent=concurrent,
        )
        if not retain_history:
            self._discard_request_history.add(handle.request_id)
        return handle

    def queue_operation(
            self,
            execute: Callable[[RequestExecutionScope], Awaitable[None]],
            release: Callable[[RequestReturnScope], Awaitable[None]] | None,
            *,
            track_dispatch: bool,
            on_result: Callable[[Outcome], None] | None,
            concurrent: bool = False,
    ) -> RequestId:
        """
        Queue provider work whose caller needs a terminal outcome.

        Admission must be open. The provider records the actual dispatch point if tracking is
        enabled. Pass None for release only when execution returns all access on every exit.
        The optional callback can receive a reply after admission closes if the caller still wants it.

        Assign a request identifier, set the initial dispatch state, retain the execution and
        release callbacks, and schedule queued work when its exclusive or concurrent turn is available.
        """
        request = RequestId(self._next_request)
        dispatch = DispatchStatus.PENDING if track_dispatch else DispatchStatus.NOT_APPLICABLE
        self.enqueue_request(request, dispatch=dispatch)
        self._pending[request] = _QueuedRequest(execute, release, copy_context(), concurrent)
        if on_result is not None:
            self._request_results[request] = on_result
        self._start_queued_requests()
        return request

    @contextmanager
    def cancelling(
            self,
            target: CancellationTarget,
            *,
            reason: CancellationReason = CancellationReason.CALLER,
    ) -> Iterator[bool]:
        """
        Withdraw a queued request or ask an active operation to cancel.

        The target must identify a known request or a lifecycle operation. A true result means
        queued work was withdrawn or a cancellation callback was invoked. An active cancellation
        request does not establish how the operation ended.

        Settle queued work immediately or use the registered cancellation callback for eligible
        work, then yield whether action was taken.
        """
        if isinstance(target, int) and self.request_status(target).phase is RequestPhase.QUEUED:
            self.withdraw_queued_request(target, reason)
            yield True
        else:
            yield self.request_cancellation(target, reason)

    @contextmanager
    def withdrawing_result(self, request: RequestId) -> Iterator[bool]:
        """
        Let a caller withdraw interest in an undelivered outcome callback.

        The request must belong to this lifetime. Withdrawal leaves the request and its recorded
        outcome available. The context yields whether it removed a callback.

        Validate the request and remove any pending callback before yielding.
        """
        self.request_status(request)
        yield self._request_results.pop(request, None) is not None

    @contextmanager
    def quiescing(self) -> Iterator[None]:
        """
        Seal new work at the start of shutdown while preparation can still settle.

        Enter on the owning event loop. Admission is revoked synchronously and repeated calls are
        harmless. Preparation cancellation is requested separately.

        Record the shutdown request, withdraw work that is still queued, and invoke the provider
        admission hook if registered.
        """
        self._shutdown_requested = True
        self._quiesce(CancellationReason.SHUTDOWN)
        yield

    @contextmanager
    def cleaning_up(self) -> Iterator[None]:
        """
        Start resource clean-up for a caller that needs synchronous initiation.

        The context starts ownership transfer on entry and can be repeated. Exiting the context
        leaves clean-up with its workers.

        Revoke admission, withdraw queued work, and advance clean-up according to the current phase
        and recorded release evidence.
        """
        self.start_cleanup()
        yield

    @asynccontextmanager
    async def closing_and_waiting(self) -> AsyncIterator[LifecycleStatus]:
        """
        Start clean-up and wait for a terminal resource snapshot.

        Cancellation stops the wait while clean-up keeps its owner. The returned snapshot can
        contain unresolved release. Background workers may still be active after resource clean-up
        settles.

        Start clean-up, wait for the resource completion signal, and yield its status.
        """
        self.start_cleanup()
        yield await self.wait_for_cleanup()

    @asynccontextmanager
    async def shutting_down(self, *, cleanup_deadline: float, final_deadline: float) -> AsyncIterator[LifecycleStatus]:
        """
        Observe resource clean-up across a shared deadline and a final observation deadline.

        Supply finite, ordered absolute times from the owning event loop clock. The first pair is
        retained. The final deadline bounds observation while the launcher retains responsibility
        for event-loop teardown.

        Schedule the shared cancellation request, initiate clean-up, and yield either the settled
        resource or its latest status at the end of observation.
        """
        yield await self._close_for_shutdown(cleanup_deadline=cleanup_deadline, final_deadline=final_deadline)

    @contextmanager
    def cancelling_at_deadline(self) -> Iterator[None]:
        """
        Apply the phase-specific cancellation policy at the shared clean-up deadline.

        Enter when the shared deadline is reached. Repeated calls have no additional effect, and a
        later safe first close remains eligible.

        Request cancellation of eligible workers and operations using the same path as the deadline
        timer.
        """
        self.request_cleanup_deadline_cancellation()
        yield

    async def wait_for_request(self, request: RequestId) -> Outcome:
        """
        Observe the terminal outcome of one submitted request.

        The request identifier must belong to this lifetime. Cancelling this wait leaves the request
        and any resource obligations with their owners.

        Wait for the request completion signal and return the stored outcome.
        """
        await self._request_finished[request].wait()
        outcome = self.request_status(request).outcome
        assert outcome is not None
        return outcome

    async def wait_for_close_authorization(self) -> bool:
        """
        Park a close worker until close is available or unnecessary.

        A true result reports confirmed drain and unused close authorization. A false result means
        those conditions no longer hold when the waiter wakes.

        Wait for the close readiness signal and recheck the current phase and authorization.
        """
        await self._close_ready.wait()
        return self.can_start_close()

    def start_cleanup(self, reason: CancellationReason = CancellationReason.SHUTDOWN) -> None:
        """
        Revoke access and move the resource toward safe release.

        Call on the owning event loop. Owners using their own queue must first withdraw its queued
        work. Admitted requests and reservations retain access through release.

        Seal admission, cancel eligible background work, and either finish an unopened lifetime,
        request preparation cancellation, or begin drain. Authorize close during drain and advance
        when release evidence permits.
        """
        self._begin_managed_drain(reason)
        if self._phase is LifecyclePhase.UNOPENED:
            self.finish_unopened()
        elif self._phase is LifecyclePhase.PREPARING:
            self.request_cancellation(OperationKind.PREPARATION, reason)
        elif self._phase in (LifecyclePhase.DRAINING, LifecyclePhase.DRAINED):
            self.stage_close()
            self._managed_drain = True
            self.authorize_close()
        self._advance_cleanup()

    def request_cleanup_deadline_cancellation(self) -> None:
        """
        Request cancellation of outstanding work at the shared clean-up deadline.

        Deadline delivery is idempotent. Request cancellation of outstanding returns
        and allow a first safe close after expiry. Cancellation does not establish release.

        Claim the deadline, seal admission, and cancel eligible work even if starting close fails.
        An independent retirement drain keeps close
        authorization with its caller.
        """
        if not self._mark_cleanup_deadline_reached():
            return
        reason = CancellationReason.CLEANUP_DEADLINE
        pending_requests = sum(status.phase is not RequestPhase.FINISHED for status in self._requests.values())
        pending_workers = sum(not worker.done() for worker in self._background_workers)
        # A logging handler failure must leave cancellation eligible.
        with suppress(Exception, asyncio.CancelledError):
            LOGGER.warning(
                f'{self._logging_name} at the shared clean-up deadline in {self._phase.name} '
                f'with {pending_requests} pending requests, {len(self._reservations)} reservations, '
                f'and {pending_workers} background workers',
            )
        self._cancel_background_workers(include_reserved=True)
        self._cancel_outstanding_returns()
        if self._cancel_provider_work is not None:
            try:
                self._cancel_provider_work()
            except (Exception, asyncio.CancelledError):
                # A failed report must not stop cancellation of the remaining work.
                with suppress(Exception, asyncio.CancelledError):
                    LOGGER.exception(f'{self._logging_name} provider cancellation failed')
        try:
            if self._phase is not LifecyclePhase.PREPARING:
                if not self._managed_drain or self._close_authorization is not CloseAuthorization.PENDING:
                    self._quiesce(reason)
                    self.start_cleanup(reason)
        finally:
            for target in tuple(self._cancel_callbacks):
                try:
                    self.request_cancellation(target, reason)
                except (Exception, asyncio.CancelledError):
                    # The delivery failure remains recorded. Continue with other targets.
                    continue

    async def wait_for_cleanup(self) -> LifecycleStatus:
        """
        Observe the terminal resource clean-up status.

        A cancelled waiter leaves preparation, drain, and close owned by their workers. The terminal
        phase can retain unresolved release and does not imply a retry.

        Wait for the resource completion signal and return a snapshot.
        """
        await self._cleanup_finished.wait()
        return self.status()

    async def wait_for_cleanup_until(self, deadline: float) -> LifecycleStatus:
        """
        Observe resource clean-up within an absolute time limit.

        Use the owning event loop clock. Expiry returns the current status and leaves work running.
        Caller cancellation propagates.

        Apply an absolute timeout around the resource completion wait and take a snapshot if the
        timeout expires.
        """
        try:
            async with asyncio.timeout_at(deadline):
                return await self.wait_for_cleanup()
        except TimeoutError:
            return self.status()

    def preparing(self, request_cancellation: RequestCancellation) -> PreparationScope:
        """
        Give provider preparation a context that records its outcome.

        Call on an unopened lifetime and supply a synchronous cancellation callback. Enter the
        context around acquisition and register each close obligation before suspending again.

        Register preparation cancellation authority, enter the preparing phase, and create the scope
        that records preparation completion.
        """
        self.begin_preparation(request_cancellation)
        return PreparationScope(self, OperationKind.PREPARATION, self.finish_preparation)

    def executing_request(self, request: RequestId, request_cancellation: RequestCancellation) -> RequestExecutionScope:
        """
        Give admitted acquisition and execution a context that records their outcome.

        The request must be queued and admission must still be open. The provider marks when access
        is obtained and, if tracked, when dispatch occurs.

        Register cancellation authority, move the request into acquisition, and return a scope that
        records execution separately from release.
        """
        self.admit_request(request, request_cancellation)
        return RequestExecutionScope(self, request, partial(self._record_execution, request))

    def returning_request(self, request: RequestId) -> RequestReturnScope:
        """
        Give provider return a context that records its outcome and release evidence.

        The request must be acquiring or active. The provider supplies evidence of return or safe
        discard. The request stays protected from new cancellation while returning.

        Move the request into release and bind a scope to the return and release recorder.
        """
        self.begin_request_release(request)
        return RequestReturnScope(self, partial(self._record_return, request))

    def closing(self, request_cancellation: RequestCancellation) -> CloseScope:
        """
        Give provider close a context that records its outcome.

        Close requires confirmed drain and unused authorization. The provider must supply release
        evidence for each obligation.

        Apply an elapsed clean-up deadline before entering close, then register close cancellation
        and create the scope for the close outcome.
        """
        self._apply_elapsed_cleanup_deadline()
        self.begin_close(request_cancellation)
        return CloseScope(self, OperationKind.CLOSE, self.finish_cleanup)

    def operation_outcome(self, target: CancellationTarget | None, error: BaseException | None) -> Outcome:
        """
        Classify how an operation ended using the lifecycle clock.

        Pass the original exception, or None on success. A cancellation target is optional and
        provides any known cancellation origin.

        Create a timestamped success, failure, or cancellation outcome. For a targeted cancellation,
        mark recorded delivery as unwinding and attach its reason.
        """
        now = asyncio.get_running_loop().time()
        if isinstance(error, asyncio.CancelledError):
            reason = None
            if target is not None:
                self.mark_cancellation_unwinding(target)
                reason = self.cancellation_reason(target)
            return Outcome(OutcomeKind.CANCELLED, now, None, reason)
        if error is not None:
            return Outcome(OutcomeKind.FAILED, now, error, None)
        return Outcome(OutcomeKind.SUCCEEDED, now, None, None)

    def begin_preparation(self, request_cancellation: RequestCancellation) -> None:
        """
        Begin tracking preparation before provider acquisition can suspend.

        The resource must be unopened. The owner supplies a synchronous callback that can request
        cancellation of preparation.

        Register the callback under the preparation target and move the resource into the preparing
        phase.
        """
        self._require_phase(LifecyclePhase.UNOPENED)
        self._cancel_callbacks[OperationKind.PREPARATION] = request_cancellation
        self._transition(LifecyclePhase.PREPARING)

    def stage_acceptance_gate(self, gate: asyncio.Event) -> None:
        """
        Hold staged work until a prepared resource is accepted.

        Register an event during preparation. A gate registered for an unsuccessful attempt does not
        open.

        Add the gate to the events opened by synchronous acceptance.
        """
        self._require_phase(LifecyclePhase.PREPARING)
        self._acceptance_gates.append(gate)

    def record_close_obligation(self, obligation: ReleaseObligationId) -> None:
        """
        Make acquired resources accountable before preparation can be interrupted.

        Call during preparation with an identifier unique to this lifetime. Record each obligation
        before the next suspension. Failure or cancellation leaves the obligation in force.

        Add the identifier to the release record with outstanding evidence.
        """
        self._require_phase(LifecyclePhase.PREPARING)
        if obligation in self._release_obligations:
            raise RuntimeError('Close obligation is already recorded')
        self._release_obligations[obligation] = ReleaseStatus.OUTSTANDING

    def finish_preparation(self, outcome: Outcome) -> None:
        """
        Settle preparation and determine whether publication or release can follow.

        Record one outcome while preparing. Successful preparation leaves a resource ready for
        acceptance. Failed or cancelled preparation still requires clean-up where an obligation
        remains.

        Record the outcome and settle preparation cancellation. Move to prepared, draining, or
        released according to the outcome and release evidence, and notify the configured failure
        observer when applicable.
        """
        self._require_phase(LifecyclePhase.PREPARING)
        self._preparation_outcome = outcome
        if outcome.kind is not OutcomeKind.SUCCEEDED:
            self._acceptance_gates.clear()
        self._settle_cancellation(OperationKind.PREPARATION)
        if outcome.kind is OutcomeKind.SUCCEEDED:
            self._transition(LifecyclePhase.PREPARED)
        elif all(status is ReleaseStatus.CONFIRMED for status in self._release_obligations.values()):
            self._transition(LifecyclePhase.RELEASED)
            self._signal_cleanup_finished()
        else:
            self._transition(LifecyclePhase.DRAINING)

        if outcome.failure is not None:
            self._notify_start_failure(outcome.failure)

    def finish_unopened(self) -> None:
        """
        Settle a lifetime whose acquisition never began.

        The resource must still be unopened. This transition creates no provider close attempt.

        Move to the released phase and signal resource clean-up completion.
        """
        self._require_phase(LifecyclePhase.UNOPENED)
        self._transition(LifecyclePhase.RELEASED)
        self._signal_cleanup_finished()

    def accept_prepared(self) -> None:
        """
        Publish an eligible prepared resource and transfer responsibility synchronously.

        The resource must be prepared and preparation must still be eligible. The owner completes
        fallible staging before this point. An acceptance observer's failure leaves the accepted
        resource in place.

        Move to available, open and clear the staged gates, and invoke the acceptance observer if
        present.
        """
        self._require_phase(LifecyclePhase.PREPARED)
        if self._quiesced:
            raise RuntimeError('Resource admission has closed')
        self._require_not_withdrawn(OperationKind.PREPARATION)
        self._transition(LifecyclePhase.AVAILABLE)
        for gate in self._acceptance_gates:
            try:
                gate.set()
            except (Exception, asyncio.CancelledError):
                with suppress(Exception, asyncio.CancelledError):
                    LOGGER.exception(f'{self._logging_name} acceptance gate failed')
        self._acceptance_gates.clear()
        if self._on_accept is not None:
            try:
                self._on_accept()
            except (Exception, asyncio.CancelledError):
                with suppress(Exception, asyncio.CancelledError):
                    LOGGER.exception(f'{self._logging_name} acceptance observer failed')

    def begin_retirement(self) -> None:
        """
        Mark a resource as waiting for an owner-specific retirement barrier.

        The resource must be available. The owner enforces any additional admission rules while
        retirement is pending.

        Move to retirement pending so the owner can settle the barrier before starting drain.
        """
        self._require_phase(LifecyclePhase.AVAILABLE)
        self._transition(LifecyclePhase.RETIREMENT_PENDING)

    def begin_drain(self) -> None:
        """
        Start tracking the end of admitted use after access is revoked.

        Call from prepared, available, or retirement pending, with queued requests already settled.
        Calling again during drain is harmless. Admitted work keeps access through return.

        Check that no request remains queued and move to draining.
        """
        if self._phase is LifecyclePhase.DRAINING:
            return
        self._require_phase(LifecyclePhase.AVAILABLE, LifecyclePhase.RETIREMENT_PENDING, LifecyclePhase.PREPARED)
        if any(status.phase is RequestPhase.QUEUED for status in self._requests.values()):
            raise RuntimeError('Settle queued requests before beginning the drain')
        self._transition(LifecyclePhase.DRAINING)

    def confirm_drained(self) -> None:
        """
        Record that the resource can safely proceed toward close.

        Call while draining, after provider reservations have returned, any provider drain is
        confirmed, and every request has settled with no unresolved release.

        Check the reservation and request records, move to drained, and wake the close worker if
        authorization is available.
        """
        self._require_phase(LifecyclePhase.DRAINING)
        if self._reservations or not self._provider_drained:
            raise RuntimeError('Provider reservations still need drain confirmation')
        if any(status.phase is not RequestPhase.FINISHED for status in self._requests.values()):
            raise RuntimeError('Some requests still have work in progress')
        if any(
                status.release_status in (ReleaseStatus.OUTSTANDING, ReleaseStatus.UNCONFIRMED)
                for status in self._requests.values()
        ):
            raise RuntimeError('Accepted requests still have unconfirmed release')
        self._transition(LifecyclePhase.DRAINED)
        self._drain_finished.set()
        if self.can_start_close():
            self._close_ready.set()

    def authorize_close(self) -> None:
        """
        Give clean-up authority to close when the resource has drained.

        Call during draining, after drain, or during a close already in progress. Repeated
        authorization cannot restore consumed authority.

        Authorize close if permission is still pending, then signal readiness if the resource is
        drained.
        """
        self._require_phase(LifecyclePhase.DRAINING, LifecyclePhase.DRAINED, LifecyclePhase.CLOSING)
        if self._close_authorization is CloseAuthorization.PENDING:
            self._close_authorization = CloseAuthorization.AUTHORIZED
        if self.can_start_close():
            self._close_ready.set()

    def begin_close(self, request_cancellation: RequestCancellation) -> None:
        """
        Cross the synchronous boundary into the provider close attempt.

        Confirmed drain and unused authorization are required. The caller supplies a cancellation
        callback and applies any elapsed clean-up deadline before crossing the boundary.

        Register the close callback, consume authorization, and move to closing.
        """
        if not self.can_start_close():
            raise RuntimeError('Close requires authorization and a confirmed drain')
        self._cancel_callbacks[OperationKind.CLOSE] = request_cancellation
        self._close_authorization = CloseAuthorization.CONSUMED
        self._transition(LifecyclePhase.CLOSING)

    def record_release(self, obligation: ReleaseObligationId, status: ReleaseStatus) -> None:
        """
        Keep provider release evidence separate from how clean-up ended.

        The obligation must have been registered. The owner supplies evidence, and confirmed release
        cannot be reopened.

        Update the obligation's evidence and reconcile the phase if clean-up has already settled.
        """
        previous = self._release_obligations[obligation]
        if previous is ReleaseStatus.CONFIRMED and status is not ReleaseStatus.CONFIRMED:
            raise RuntimeError('A confirmed release cannot be reopened')
        self._release_obligations[obligation] = status
        self._reconcile_release()

    def finish_cleanup(self, outcome: Outcome) -> None:
        """
        Settle clean-up with the evidence available at the end of the attempt.

        Call while draining, drained, or closing, once all requests and provider reservations have
        settled. Before close, only a failed or cancelled outcome can settle clean-up.

        Record the outcome in the close or pre-close record, settle close cancellation if relevant,
        and derive the terminal phase from release evidence before waking observers.
        """
        self._require_phase(LifecyclePhase.DRAINING, LifecyclePhase.DRAINED, LifecyclePhase.CLOSING)
        if self._reservations:
            raise RuntimeError('Some provider reservations still have work in progress')
        if any(status.phase is not RequestPhase.FINISHED for status in self._requests.values()):
            raise RuntimeError('Some requests still have work in progress')
        if self._phase is LifecyclePhase.CLOSING:
            self._close_outcome = outcome
            self._settle_cancellation(OperationKind.CLOSE)
        else:
            if outcome.kind is OutcomeKind.SUCCEEDED:
                raise RuntimeError('Successful clean-up requires a close attempt')
            self._pre_close_outcome = outcome
        self._transition(self._phase_from_release_evidence())
        self._signal_cleanup_finished()

    def enqueue_request(self, request: RequestId, *, dispatch: DispatchStatus) -> None:
        """
        Register a queued request and make its outcome observable.

        Admission must be open and the request identifier unused. Queueing does not grant provider
        access.

        Create a queued status and completion signal, record the initial dispatch state, and advance
        the identifier allocator past the supplied identifier.
        """
        if not self.can_admit_requests() or request in self._requests:
            raise RuntimeError('Request cannot be queued')
        self._requests[request] = RequestStatus(RequestPhase.QUEUED, dispatch, CancellationPhase.NONE, None)
        self._request_finished[request] = asyncio.Event()
        self._next_request = max(self._next_request, request + 1)

    def admit_request(self, request: RequestId, request_cancellation: RequestCancellation) -> None:
        """
        Account for a request once it is permitted to acquire access.

        Recheck admission at the start of a queued request. The owner supplies a cancellation
        callback and must admit the request before the first acquisition suspension.

        Register cancellation authority and move the request to acquiring with an outstanding
        release obligation.
        """
        if not self.can_admit_requests():
            raise RuntimeError('Admission has closed')
        status = self._require_request(request, RequestPhase.QUEUED)
        self._cancel_callbacks[request] = request_cancellation
        self._requests[request] = replace(
            status, phase=RequestPhase.ACQUIRING, release_status=ReleaseStatus.OUTSTANDING,
        )

    def activate_request(self, request: RequestId) -> None:
        """
        Record that an admitted request has obtained usable access.

        The request must be acquiring and must still be eligible. The owner marks the actual access
        boundary.

        Check the phase and cancellation history, then move the request to active.
        """
        status = self._require_request(request, RequestPhase.ACQUIRING)
        self._require_not_withdrawn(request)
        self._requests[request] = replace(status, phase=RequestPhase.ACTIVE)

    def record_dispatch(self, request: RequestId) -> None:
        """
        Record the boundary where a provider operation can take effect externally.

        The request must be active, eligible, and tracking dispatch as pending. The provider marks
        the actual dispatch point.

        Validate eligibility and replace the pending marker with dispatched.
        """
        status = self._require_request(request, RequestPhase.ACTIVE)
        self._require_not_withdrawn(request)
        if status.dispatch is not DispatchStatus.PENDING:
            raise RuntimeError('Request has no pending dispatch')
        self._requests[request] = replace(status, dispatch=DispatchStatus.DISPATCHED)

    def begin_request_release(self, request: RequestId) -> None:
        """
        Keep accepted access accounted for while provider finalization returns it.

        The request must be acquiring or active. Returning does not itself establish release.

        Move the request to releasing so later lifecycle cancellation requests cannot target it.
        """
        status = self._require_request(request, RequestPhase.ACQUIRING, RequestPhase.ACTIVE)
        self._requests[request] = replace(status, phase=RequestPhase.RELEASING)

    def record_request_release(self, request: RequestId, evidence: ReleaseStatus) -> None:
        """
        Track whether an admitted request returned or safely discarded access.

        The request must be releasing or finished with an existing release obligation. The owner can
        supply late evidence, but confirmed release cannot be reopened.

        Update release evidence on the request record and reconcile a terminal resource phase if
        necessary.
        """
        status = self._require_request(request, RequestPhase.RELEASING, RequestPhase.FINISHED)
        if status.release_status is None:
            raise RuntimeError('The request was never admitted')
        if status.release_status is ReleaseStatus.CONFIRMED and evidence is not ReleaseStatus.CONFIRMED:
            raise RuntimeError('A confirmed request release cannot be reopened')
        self._requests[request] = replace(status, release_status=evidence)
        self._reconcile_release()

    def withdraw_queued_request(self, request: RequestId, reason: CancellationReason) -> None:
        """
        Settle a request that will no longer be admitted.

        Only a queued request can be withdrawn. Withdrawal starts neither provider acquisition nor
        dispatch.

        Remove the request from the managed queue, timestamp its cancellation, and record the
        terminal outcome.
        """
        self._require_request(request, RequestPhase.QUEUED)
        self._pending.pop(request, None)
        outcome = Outcome(OutcomeKind.CANCELLED, asyncio.get_running_loop().time(), None, reason)
        self.finish_request(request, outcome)

    def finish_scoped_request(self, request: RequestId, *, interruption: Outcome | None) -> Outcome:
        """
        Choose a request's terminal outcome after execution and return.

        The releasing request must have both outcomes recorded. Preserve an execution failure or
        cancellation as primary. Success requires confirmed release.

        Select the execution, interruption, or return outcome in precedence order. Convert apparent
        success with missing release evidence to failure, then settle the request.
        """
        status = self._require_request(request, RequestPhase.RELEASING)
        execution = status.execution_outcome
        returned = status.return_outcome
        if execution is None or returned is None:
            raise RuntimeError('Request execution and return must both settle')
        outcome = execution if execution.kind is not OutcomeKind.SUCCEEDED else interruption or returned
        if outcome.kind is OutcomeKind.SUCCEEDED and status.release_status is not ReleaseStatus.CONFIRMED:
            outcome = self.operation_outcome(None, RuntimeError('Request ended without evidence of release'))
        self.finish_request(request, outcome)
        return outcome

    def finish_request(self, request: RequestId, outcome: Outcome) -> None:
        """
        Publish one terminal request outcome independently of its observers.

        Only queued or releasing requests may settle here. The owner supplies the outcome, and an
        unresolved release obligation remains in force.

        Settle cancellation, record the terminal status, and wake waiters and any remaining
        callback. Recheck clean-up and start it if release is unresolved on a managed lifetime.
        """
        status = self._require_request(request, RequestPhase.QUEUED, RequestPhase.RELEASING)
        self._settle_cancellation(request)
        self._requests[request] = replace(
            status, phase=RequestPhase.FINISHED, cancellation=CancellationPhase.SETTLED, outcome=outcome,
        )
        self._request_finished[request].set()
        if request in self._request_results:
            asyncio.get_running_loop().call_soon(self._deliver_request_result, request, outcome)
        else:
            self._discard_released_request(request)
        if (
                self._preparation is not None
                and status.release_status in (ReleaseStatus.OUTSTANDING, ReleaseStatus.UNCONFIRMED)
        ):
            self.start_cleanup()
        else:
            self._advance_cleanup()

    def cancellation_status(self, target: CancellationTarget) -> CancellationPhase:
        """
        Show progress of cancellation for a lifecycle operation or request.

        A target without a cancellation record is reported as having no recorded cancellation
        progress.

        Read the recorded phase or return the default phase.
        """
        return self._cancellations.get(target, CancellationPhase.NONE)

    def cancellation_reason(self, target: CancellationTarget) -> CancellationReason | None:
        """
        Expose the known origin of a cancellation request.

        Return None when the target has no recorded cancellation delivery.

        Read the reason from the target's cancellation delivery record.
        """
        delivery = self.cancellation_delivery(target)
        return delivery.reason if delivery is not None else None

    def cancellation_delivery(self, target: CancellationTarget) -> CancellationDelivery | None:
        """
        Expose whether a cancellation request was accepted, declined, or failed.

        Delivery evidence remains available after the target settles. Return None if no delivery was
        recorded.

        Read the target's delivery record without changing its outcome or cancellation phase.
        """
        return self._cancellation_deliveries.get(target)

    def request_cancellation(self, target: CancellationTarget, reason: CancellationReason) -> bool:
        """
        Ask an eligible operation or request to cancel once.

        A registered callback is required. Returning requests and targets already requested or
        settled are ineligible. Return true when the callback was invoked. Delivery failure is
        recorded and re-raised.

        Record the reason and request before invoking the callback. Record accepted or declined
        delivery, or retain the exception if the callback raises.
        """
        if self.cancellation_status(target) is not CancellationPhase.NONE:
            return False
        callback = self._cancel_callbacks.get(target)
        if callback is None:
            return False
        if isinstance(target, int):
            if self._requests[target].phase is RequestPhase.RELEASING:
                return False
            worker = self._request_workers.get(target)
            reservation = self._reservations.get(worker) if worker is not None else None
            if reservation is not None and reservation.return_started:
                return False
        self._cancellation_deliveries[target] = CancellationDelivery(reason, CancellationDeliveryStatus.REQUESTING)
        self._set_cancellation(target, CancellationPhase.REQUESTED)
        try:
            accepted = callback()
        except (Exception, asyncio.CancelledError) as error:
            self._cancellation_deliveries[target] = CancellationDelivery(
                reason, CancellationDeliveryStatus.FAILED, error,
            )
            raise
        status = CancellationDeliveryStatus.DECLINED if accepted is False else CancellationDeliveryStatus.REQUESTED
        self._cancellation_deliveries[target] = CancellationDelivery(reason, status)
        return True

    def mark_cancellation_unwinding(self, target: CancellationTarget) -> None:
        """
        Record that an operation observed a previously requested cancellation.

        Only requested cancellation can advance to unwinding. Other phases stay as recorded.

        Check the current cancellation phase and update it to unwinding when applicable.
        """
        if self.cancellation_status(target) is CancellationPhase.REQUESTED:
            self._set_cancellation(target, CancellationPhase.UNWINDING)

    def _request_policy_open(self) -> bool:
        """
        Check the owner's policy at a request boundary without changing resource ownership.
        """
        return self._requests_allowed is None or self._requests_allowed()

    def _record_cleanup_worker_failure(self, outcome: Outcome) -> None:
        """
        Retain the reason an owned clean-up worker stopped unexpectedly.

        An interrupted worker does not establish release. When close has started, the provider's
        recorded evidence still determines the terminal release phase.

        Store the interruption. Settle a close already in progress or revisit drain so clean-up can
        settle after admitted work ends.
        """
        self._cleanup_interruption = outcome
        if self._phase is LifecyclePhase.CLOSING:
            self.finish_cleanup(outcome)
        else:
            self._advance_cleanup()

    @staticmethod
    def _schedule_worker[T](work: Coroutine[Any, Any, T]) -> asyncio.Task[T]:
        """
        Create an owned worker without leaking a coroutine when scheduling fails.

        Call on the owning event loop with a new coroutine. A scheduling exception goes back to the
        caller.

        Create the task. Close the unscheduled coroutine before propagating a scheduling exception.
        """
        try:
            return asyncio.create_task(work)
        except BaseException:
            work.close()
            raise

    def _worker_failure(self, task: asyncio.Task[object], target: CancellationTarget | None) -> Outcome | None:
        """
        Observe a worker that exits without its normal result path.

        Call after the task has finished. Return no failure for a normal task exit. A target is
        optional and can supply a cancellation reason.

        Read task cancellation or its exception and convert an abnormal exit to an Outcome.
        """
        if task.cancelled():
            return self.operation_outcome(target, asyncio.CancelledError())
        if (failure := task.exception()) is not None:
            return self.operation_outcome(target, failure)
        return None

    def _record_worker_exit(self, request: RequestId, outcome: Outcome) -> None:
        """
        Settle a request whose worker stopped before normal completion.

        The request must be known. Already finished requests are left alone, and abnormal exit alone
        does not confirm release for an admitted request.

        Move any active or acquiring request to release, record unconfirmed evidence where needed,
        and finish using the earlier execution failure when one exists.
        """
        status = self._requests[request]
        if status.phase is RequestPhase.FINISHED:
            return
        if status.phase in (RequestPhase.ACQUIRING, RequestPhase.ACTIVE):
            self.begin_request_release(request)
        if status.phase is not RequestPhase.QUEUED and status.release_status is not ReleaseStatus.CONFIRMED:
            self.record_request_release(request, ReleaseStatus.UNCONFIRMED)
        primary = status.execution_outcome
        if primary is not None and primary.kind is not OutcomeKind.SUCCEEDED:
            outcome = primary
        self.finish_request(request, outcome)

    async def _close_for_shutdown(self, *, cleanup_deadline: float, final_deadline: float) -> LifecycleStatus:
        """
        Coordinate resource clean-up against the shared and final observation deadlines.

        Use finite, ordered absolute times from the owning event loop clock. Retain the first
        budget. Expiry of observation leaves release obligations with this lifetime.

        Arm the shared deadline timer, start clean-up, and observe to the shared deadline. Apply
        elapsed cancellation if needed and continue observing to the final deadline.
        """
        if not math.isfinite(cleanup_deadline) or not math.isfinite(final_deadline) or cleanup_deadline > final_deadline:
            raise ValueError('Shutdown deadlines must be finite and ordered')
        deadlines = self._shutdown_deadlines
        if deadlines is None:
            if not self._cleanup_finished.is_set() and not self._deadline_reached:
                self._shutdown_timer = asyncio.get_running_loop().call_at(
                    cleanup_deadline, self.request_cleanup_deadline_cancellation,
                )
            deadlines = cleanup_deadline, final_deadline
            self._shutdown_deadlines = deadlines
        cleanup_deadline, final_deadline = deadlines
        self.start_cleanup()
        self._apply_elapsed_cleanup_deadline()
        status = await self.wait_for_cleanup_until(cleanup_deadline)
        if self._cleanup_finished.is_set():
            return status
        self._apply_elapsed_cleanup_deadline()
        return await self.wait_for_cleanup_until(final_deadline)

    def _start_adopted_cleanup(self) -> None:
        """
        Start one deferred close worker for an adopted resource.

        Keep the factory available if scheduling fails. After successful
        scheduling the worker retains responsibility for provider drain and close.

        Register the worker and the callback that observes abnormal exit.
        """
        factory = self._adopted_cleanup
        if factory is not None:
            try:
                cleanup = self._schedule_worker(factory())
            except asyncio.CancelledError as error:
                raise RuntimeError(f'Could not schedule {self._logging_name} clean-up: {error}') from error
            self._cleanup = cleanup
            self._adopted_cleanup = None
            cleanup.add_done_callback(self._cleanup_worker_finished)

    def _schedule_background_worker(
            self,
            work: Callable[[], Awaitable[None]],
            name: str,
            ready: asyncio.Event,
    ) -> None:
        """
        Give a background worker a lifecycle-owned task before it can run.

        Supply an unopened start gate. The caller decides when admission or acceptance permits the
        gate to open. Scheduling errors propagate to the caller.

        Create the gated task, retain it, and register the completion callback that observes and
        removes it.

        Args:
            name: name of worker, for logging purposes only.
        """
        worker = self._schedule_worker(self._run_background_worker(work, name, ready))
        self._background_workers.add(worker)
        worker.add_done_callback(self._background_worker_finished)

    @staticmethod
    async def _run_background_worker(
            work: Callable[[], Awaitable[None]],
            name: str,
            ready: asyncio.Event,
    ) -> None:
        """
        Run an owned background callback after its start gate opens.

        The callback can run only once the caller opens the gate. Ordinary provider failures are
        logged, and task cancellation can propagate.

        Wait for the gate, await the provider callback, and report any ordinary exception.

        Args:
            name: name of worker, for logging purposes only.
        """
        await ready.wait()
        try:
            await work()
        except Exception:
            with suppress(Exception, asyncio.CancelledError):
                LOGGER.exception(f'{name} failed')

    def _background_worker_finished(self, worker: asyncio.Task[None]) -> None:
        """
        Observe the end of a retained background worker and release its task reference.

        The callback receives a finished task that is still registered. The last worker can retire a
        remaining shutdown timer once resource clean-up has settled.

        Remove the worker and its cancellation marker, retrieve any abnormal exception, and retire
        an unnecessary deadline timer.
        """
        self._background_workers.remove(worker)
        self._cancelled_workers.discard(worker)
        if self._cleanup_finished.is_set() and not self._background_workers:
            self._cancel_shutdown_timer()
        if not worker.cancelled():
            worker.exception()

    def _cancel_background_workers(self, *, include_reserved: bool) -> None:
        """
        Request cancellation of background workers that are eligible to stop.

        Skip returning reservations here. The clean-up deadline handles
        them as separate operations. Include active reservations only when
        the caller applies the deadline.

        Inspect the current worker and reservation records, remember each eligible cancellation, and
        call cancel on tasks that are still running and have no cancellation in progress.
        """
        for worker in tuple(self._background_workers):
            reservation = self._reservations.get(worker)
            if reservation is not None and (reservation.return_started or not include_reserved):
                continue
            if worker in self._cancelled_workers:
                continue
            if not worker.done():
                self._cancelled_workers.add(worker)
                if not worker.cancelling():
                    worker.cancel()

    def _cancel_outstanding_returns(self) -> None:
        """
        Request cancellation of returns active at the shared clean-up deadline.

        The deadline is delivered once. An earlier cancellation of ordinary
        work does not cancel the subsequent return.
        """
        returning = {worker for worker, reservation in self._reservations.items() if reservation.return_started}
        returning.update(self._return_workers.values())
        for worker in returning:
            if not worker.done():
                worker.cancel()

    def _notify_start_failure(self, error: BaseException) -> None:
        """
        Notify the optional startup observer of a scheduling or preparation failure.

        Observer failure and cancellation leave the runtime and recorded provider
        outcome intact. Report any observer failure without interrupting clean-up.
        """
        if self._on_start_failure is None:
            return
        try:
            self._on_start_failure(error)
        except (Exception, asyncio.CancelledError):
            with suppress(Exception, asyncio.CancelledError):
                LOGGER.exception(f'{self._logging_name} startup failure observer failed')

    def _cleanup_failure(self) -> BaseException | None:
        """
        Find a genuine failure that can be reported from resource clean-up.

        Return the recorded exception only for a failed close or pre-close outcome. A pending or
        cancelled clean-up supplies no exception.

        Select the close outcome when present, otherwise the pre-close outcome, and extract its
        failure.
        """
        outcome = self._close_outcome or self._pre_close_outcome
        return outcome.failure if outcome is not None and outcome.kind is OutcomeKind.FAILED else None

    def _claim_cleanup_failure(self) -> BaseException | None:
        """
        Give one observer responsibility for reporting a clean-up failure.

        A previously claimed failure, cancellation, or pending outcome yields
        no exception. Claiming leaves the recorded outcome available.

        Read a genuine failure and mark it claimed before returning it.
        """
        if self._cleanup_reported:
            return None
        error = self._cleanup_failure()
        if error is not None:
            self._cleanup_reported = True
        return error

    def _report_cleanup_failure(self, message: str) -> None:
        """
        Make one observer responsible for logging a genuine clean-up failure.

        A recorded failure is logged at most once across clean-up observers. Calls with no claimable
        failure have no effect.

        Check the outcome and mark the report claimed before passing the exception to the logger.
        """
        if (error := self._claim_cleanup_failure()) is not None:
            # The recorded outcome remains available if a log handler fails.
            with suppress(Exception, asyncio.CancelledError):
                LOGGER.error(message, exc_info=error)

    def _report_late_cleanup(self) -> None:
        """
        Report a genuine failure after the shared clean-up deadline.

        Use after deadline reporting has taken responsibility. The common clean-up claim prevents
        duplicate reporting.

        Build a resource-specific deadline message and pass it to the failure reporter.
        """
        self._report_cleanup_failure(f'{self._logging_name} clean-up failed after its deadline')

    def _begin_managed_drain(self, reason: CancellationReason) -> None:
        """
        Set up the same drain for retirement and shutdown.

        Revoke admission and stop eligible workers before any attempt to
        schedule clean-up. The caller still controls close authorization.
        """
        self._quiesce(reason)
        if reason is CancellationReason.RETIREMENT:
            self._cancel_active_requests(reason)
        self._cancel_background_workers(include_reserved=reason is CancellationReason.RETIREMENT)
        if self._phase in (LifecyclePhase.PREPARED, LifecyclePhase.AVAILABLE, LifecyclePhase.RETIREMENT_PENDING):
            self.begin_drain()
        if self._phase is LifecyclePhase.DRAINING:
            self._managed_drain = True

    def _quiesce(self, reason: CancellationReason) -> None:
        """
        Seal new work before the owner withdraws provider access.

        Call on the owning event loop. Repeated calls leave admission sealed. The provider hook is
        synchronous, and its failure is retained for clean-up.

        Set the admission flag, withdraw managed requests that are still queued, and invoke the
        registered provider hook if present. A true result from the hook confirms an already
        drained provider.
        """
        if self._quiesced:
            return
        self._quiesced = True
        for request in tuple(self._pending) + tuple(self._request_workers):
            if self.request_status(request).phase is RequestPhase.QUEUED:
                self.withdraw_queued_request(request, reason)
        if self._revoke_admission is not None:
            try:
                provider_drained = self._revoke_admission()
                if isinstance(provider_drained, bool) and provider_drained:
                    self._provider_drained = True
                    self._provider_drain_ready.set()
            except (Exception, asyncio.CancelledError) as error:
                self._cleanup_interruption = self.operation_outcome(None, error)

    def cancel_requests(self, reason: CancellationReason) -> None:
        """
        Seal request admission and end ordinary work while retaining release ownership.
        """
        self._quiesce(reason)
        self._cancel_active_requests(reason)

    def _cancel_active_requests(self, reason: CancellationReason) -> None:
        """
        End active caller waits while retaining the workers that release access.

        Queue each cancellation reply before requesting cancellation of its
        worker. Requests already returning access keep their return worker.
        """
        loop = asyncio.get_running_loop()
        for request, status in tuple(self._requests.items()):
            if status.phase not in (RequestPhase.ACQUIRING, RequestPhase.ACTIVE, RequestPhase.RELEASING):
                continue
            if request in self._request_results:
                outcome = Outcome(OutcomeKind.CANCELLED, loop.time(), None, reason)
                loop.call_soon(self._deliver_request_result, request, outcome)
            try:
                self.request_cancellation(request, reason)
            except (Exception, asyncio.CancelledError):
                # Keep the cancellation delivery failure in the request record.
                continue

    async def _prepare_and_accept(
            self,
            prepare: Callable[[AbstractContextManager[PreparationScope]], Awaitable[None]],
            close: Callable[[CloseScope], Awaitable[None]],
            revoke_admission: Callable[[], bool | None] | None,
            drain: Callable[[DrainScope], Awaitable[None]] | None,
    ) -> Outcome:
        """
        Stage close ownership before allowing preparation to acquire resources.

        An unopened eligible lifetime can start one preparation attempt. The initiating caller can
        withdraw preparation. Other callers wait for the same owned task.

        Schedule close and gated preparation, register the preparation scope before opening its
        gate, and observe the task without transferring worker ownership to the waiter.
        Cancellation raised by scheduling settles the unopened lifetime independently.
        """
        preparation = self._preparation
        initiated = preparation is None
        if preparation is None:
            self._require_phase(LifecyclePhase.UNOPENED)
            if self._quiesced:
                raise RuntimeError('Resource admission has closed')
            ready = asyncio.get_running_loop().create_future()
            waiter = asyncio.current_task()
            assert waiter is not None
            try:
                cleanup = self._schedule_worker(self._run_cleanup(close, drain))
                self._cleanup = cleanup
                self._provider_drained = drain is None
                self._revoke_admission = revoke_admission
                cleanup.add_done_callback(self._cleanup_worker_finished)
                initial_count = waiter.cancelling()
                preparation = self._schedule_worker(self._prepare(ready, waiter, initial_count, prepare))
            except asyncio.CancelledError as error:
                outcome = self.operation_outcome(OperationKind.PREPARATION, error)
                self._preparation_outcome = outcome
                self.finish_unopened()
                return outcome
            except BaseException:
                if self._cleanup is not None:
                    self.finish_unopened()
                raise
            self._preparation = preparation
            preparation.add_done_callback(self._preparation_worker_finished)
            self.begin_preparation(self._cancel_preparation)
            finish = partial(self._finish_owned_preparation, waiter, initial_count)
            ready.set_result(PreparationScope(self, OperationKind.PREPARATION, finish))
        try:
            await asyncio.wait((preparation,))
        except asyncio.CancelledError:
            if initiated:
                try:
                    self.request_cancellation(OperationKind.PREPARATION, CancellationReason.CALLER)
                except (Exception, asyncio.CancelledError):
                    # Delivery failure is recorded separately from caller cancellation.
                    pass
            raise
        return preparation.result()

    def _apply_elapsed_cleanup_deadline(self) -> None:
        """
        Honor the absolute clean-up deadline even before the timer callback runs.

        If no shutdown budget is set, there is no elapsed deadline to apply. Deadline delivery
        itself is idempotent.

        Compare the owning event loop clock with the stored clean-up deadline and invoke the shared
        cancellation path when due.
        """
        if self._shutdown_deadlines is not None:
            deadline, _ = self._shutdown_deadlines
            if asyncio.get_running_loop().time() >= deadline:
                self.request_cleanup_deadline_cancellation()

    def _mark_cleanup_deadline_reached(self) -> bool:
        """
        Claim the single delivery of the shared clean-up deadline.

        Return false if delivery was already claimed or resource clean-up and background work have
        both finished.

        Record that the deadline was reached and cancel its timer when the claim succeeds.
        """
        if self._deadline_reached or (self._cleanup_finished.is_set() and not self._background_workers):
            return False
        self._deadline_reached = True
        self._cancel_shutdown_timer()
        return True

    async def _prepare(
            self,
            ready: asyncio.Future[PreparationScope],
            waiter: asyncio.Task[object],
            initial_count: int,
            prepare: Callable[[AbstractContextManager[PreparationScope]], Awaitable[None]],
    ) -> Outcome:
        """
        Run provider preparation and publish only an eligible result.

        Preparation waits for its registered scope. Acquisition requires a live close owner, and
        successful preparation is accepted only after the preparation context checks eligibility.

        Check for withdrawal before invoking the provider, then accept successful preparation or
        send unsuccessful preparation through clean-up. Return the recorded preparation outcome.
        """
        scope = await ready
        self._preparation_started = True
        reason = self._preparation_withdrawal(waiter, initial_count)
        if reason is not None or not self._has_close_worker():
            with scope:
                if reason is not None:
                    scope.withdraw(reason)
                raise asyncio.CancelledError
        else:
            await scope.run_provider(prepare)
        outcome = self._preparation_outcome
        assert outcome is not None
        if outcome.kind is OutcomeKind.SUCCEEDED:
            self.accept_prepared()
        else:
            self.start_cleanup()
        return outcome

    def _finish_owned_preparation(
            self,
            waiter: asyncio.Task[object],
            initial_count: int,
            outcome: Outcome,
    ) -> None:
        """
        Record preparation only after its callback and eligibility checks finish.

        Recheck withdrawal and close ownership before recording success. A
        withdrawn preparation keeps any acquired close obligations.
        """
        if outcome.kind is OutcomeKind.SUCCEEDED:
            reason = self._preparation_withdrawal(waiter, initial_count)
            if reason is not None or not self._has_close_worker():
                outcome = self.operation_outcome(OperationKind.PREPARATION, asyncio.CancelledError())
                if reason is not None:
                    outcome = replace(outcome, cancellation_reason=reason)
        self.finish_preparation(outcome)

    def _preparation_withdrawal(self, waiter: asyncio.Task[object], initial_count: int) -> CancellationReason | None:
        """
        Detect an invalidated preparation even before its initiating waiter resumes.

        Return a known cancellation reason or None. Detect a fresh cancellation request relative to
        the waiter's count at initiation.

        Check the recorded preparation cancellation, then the initiating waiter's cancellation count
        and whether admission has been revoked.
        """
        reason = self.cancellation_reason(OperationKind.PREPARATION)
        if reason is None and waiter.cancelling() > initial_count:
            return CancellationReason.CALLER
        if reason is None and self._quiesced:
            return CancellationReason.SHUTDOWN
        return reason

    def _has_close_worker(self) -> bool:
        """
        Verify that preparation has a live worker to receive its close obligation.

        A missing, finished, or cancelling close worker cannot take responsibility for a newly
        prepared resource.

        Read the retained close task and check whether it can still run.
        """
        worker = self._cleanup
        return worker is not None and not worker.done() and not worker.cancelling()

    def _cancel_preparation(self) -> None:
        """
        Request cancellation of provider preparation that has already started.

        An unstarted preparation worker observes the recorded withdrawal at its gate. An already
        cancelling worker receives no further cancellation through this callback.

        Check whether preparation entered its worker and cancel the retained task if necessary.
        """
        if self._preparation_started:
            assert self._preparation is not None
            if not self._preparation.cancelling():
                self._preparation.cancel()

    def _preparation_worker_finished(self, task: asyncio.Task[Outcome]) -> None:
        """
        Recover from a preparation worker that exits before its scope settles.

        Call with the completed preparation worker. Normal exit is already handled by the owned
        preparation path.

        Retrieve any abnormal outcome, settle preparation if it remains in progress, and start
        clean-up for any retained obligations.
        """
        outcome = self._worker_failure(task, OperationKind.PREPARATION)
        if outcome is not None:
            if self._phase is LifecyclePhase.PREPARING:
                self.finish_preparation(outcome)
            self.start_cleanup()

    def _start_queued_requests(self) -> None:
        """
        Start eligible workers from the managed queue in admission order.

        Workers hold access through release. An exclusive request waits for
        all existing workers. Scheduling refusal settles the affected request
        without acquiring access.

        Dequeue in order, schedule each worker behind a gate, register task ownership and the
        completion callback, then open the gate.
        """
        if not self._request_policy_open():
            for request in tuple(self._pending):
                self.withdraw_queued_request(request, CancellationReason.SHUTDOWN)
            return
        while self.can_admit_requests() and self._pending and self._serial_request is None:
            request = next(iter(self._pending))
            work = self._pending[request]
            if not work.concurrent and self._request_workers:
                break
            del self._pending[request]
            ready = asyncio.Event()
            try:
                worker = work.context.run(self._schedule_worker, self._run_request(request, work, ready))
            except (Exception, asyncio.CancelledError) as error:
                self._record_worker_exit(request, self.operation_outcome(request, error))
                continue
            self._request_workers[request] = worker
            if not work.concurrent:
                self._serial_request = request
            worker.add_done_callback(partial(self._request_worker_finished, request))
            ready.set()

    async def _run_request(self, request: RequestId, work: _QueuedRequest, ready: asyncio.Event) -> None:
        """
        Carry one admitted request through provider execution and return.

        The worker waits until its task is registered. A queued request already withdrawn exits
        before admission. Accepted work retains its worker position through return.

        Check the request after the start gate, execute in a scope, observe owned return, and settle
        the combined outcome.
        """
        await ready.wait()
        status = self._requests.get(request)
        if status is None or status.phase is RequestPhase.FINISHED:
            return
        if not self.can_admit_requests():
            self.withdraw_queued_request(request, CancellationReason.SHUTDOWN)
            return
        task = asyncio.current_task()
        assert task is not None
        scope = self.executing_request(request, task.cancel)
        await scope.run_provider(work.execute)
        interruption = await self._return_owned_request(request, work.release)
        self.finish_scoped_request(request, interruption=interruption)

    def _request_worker_finished(self, request: RequestId, task: asyncio.Task[None]) -> None:
        """
        Free a managed request position after observing the worker's exit.

        The callback receives the registered finished worker. A normal worker has already settled
        its request, while abnormal exit can still require release evidence.

        Remove the task reference, record any premature exit, and schedule the next eligible queued
        work.
        """
        del self._request_workers[request]
        if self._serial_request == request:
            self._serial_request = None
        outcome = self._worker_failure(task, request)
        if outcome is not None and request in self._requests:
            self._record_worker_exit(request, outcome)
        self._start_queued_requests()

    def _discard_released_request(self, request: RequestId) -> None:
        """
        Drop settled history when the caller keeps the reply on its handle.

        A request with unresolved release stays registered for clean-up.

        Remove the completed request, its signal, and its cancellation records
        after the reply has been delivered.
        """
        if request not in self._discard_request_history:
            return
        status = self._requests[request]
        if status.phase is RequestPhase.FINISHED and status.release_status in (None, ReleaseStatus.CONFIRMED):
            self._discard_request_history.remove(request)
            del self._requests[request]
            del self._request_finished[request]
            del self._cancellations[request]
            self._cancellation_deliveries.pop(request, None)

    def _deliver_request_result(self, request: RequestId, outcome: Outcome) -> None:
        """
        Deliver one caller outcome independently of the worker's release.

        Retirement can settle the caller first. Keep the work record until
        release has settled. A callback failure leaves the outcome intact.
        """
        callback = self._request_results.pop(request, None)
        if callback is None:
            return
        if outcome.kind is not OutcomeKind.CANCELLED and not self._request_policy_open():
            outcome = Outcome(
                OutcomeKind.CANCELLED, asyncio.get_running_loop().time(), None, CancellationReason.SHUTDOWN,
            )
        try:
            callback(outcome)
        except (Exception, asyncio.CancelledError):
            with suppress(Exception, asyncio.CancelledError):
                LOGGER.exception(f'{self._logging_name} request {request} result callback failed')
        finally:
            self._discard_released_request(request)

    async def _run_cleanup(
            self,
            close: Callable[[CloseScope], Awaitable[None]],
            drain: Callable[[DrainScope], Awaitable[None]] | None,
    ) -> None:
        """
        Advance owned clean-up from provider drain to provider close.

        An optional provider drain must succeed and confirm release of accepted uses. Close requires
        the lifecycle's separate authorization and drain checks.

        Wait for the provider drain gate if needed, record a failed or unconfirmed drain, or advance
        on confirmation. Then wait for close authorization and invoke the close callback in its
        scope.
        """
        if drain is not None:
            await self._provider_drain_ready.wait()
            if self._cleanup_finished.is_set():
                return
            if not self._provider_drained:
                draining = DrainScope(self, None, lambda _: None)
                await draining.run_provider(drain)
                if not draining.confirmed or draining.outcome.kind is not OutcomeKind.SUCCEEDED:
                    outcome = draining.outcome
                    if outcome.kind is OutcomeKind.SUCCEEDED:
                        outcome = self.operation_outcome(None, RuntimeError('Provider did not confirm drain'))
                    self.finish_cleanup(outcome)
                    return
                self._provider_drained = True
                self._advance_cleanup()
        if not await self.wait_for_close_authorization():
            return
        task = asyncio.current_task()
        assert task is not None
        scope = self.closing(task.cancel)
        await scope.run_provider(close)

    def _cleanup_worker_finished(self, task: asyncio.Task[None]) -> None:
        """
        Observe the close worker's exit and preserve any unresolved release.

        The callback receives the retained finished worker. Normal close has already recorded its
        outcome. An abnormal exit can leave obligations outstanding.

        Clear the worker reference, retrieve its outcome if abnormal, and record the interruption
        before advancing clean-up.
        """
        assert task is self._cleanup
        self._cleanup = None
        outcome = self._worker_failure(task, OperationKind.CLOSE)
        if outcome is not None:
            self._record_cleanup_worker_failure(outcome)
            self.start_cleanup()

    async def _return_owned_request(
            self,
            request: RequestId,
            release: Callable[[RequestReturnScope], Awaitable[None]] | None,
    ) -> Outcome | None:
        """
        Confirm provider return independently of a waiting caller.

        The return scope protects work from cancellation of its waiter. Preserve the waiter's first
        interruption separately, and require the provider to supply release evidence.

        Enter the release phase. When execution has already returned all access, confirm release
        synchronously. Otherwise schedule and retain the return worker and observe its outcome.
        Refusal or cancellation before the return scope starts leaves release unconfirmed.
        """
        scope = self.returning_request(request)
        if release is None:
            with scope:
                scope.record_release(ReleaseStatus.CONFIRMED)
            return None

        try:
            worker = self._schedule_worker(self._run_return(scope, release))
        except (Exception, asyncio.CancelledError):
            with scope:
                raise
            return None

        self._return_workers[request] = worker
        interruption = None
        try:
            while not worker.done():
                try:
                    await asyncio.wait((worker,))
                except asyncio.CancelledError as error:
                    if interruption is None:
                        interruption = self.operation_outcome(request, error)
            if worker.cancelled() and not scope.finished:
                with scope:
                    worker.result()
            else:
                worker.result()
            return interruption
        finally:
            del self._return_workers[request]

    @staticmethod
    async def _run_return(
            scope: RequestReturnScope,
            release: Callable[[RequestReturnScope], Awaitable[None]],
    ) -> None:
        """
        Give the provider callback authority to return one request's access.

        The provider must enter the supplied return scope and supply evidence of release or safe
        discard.

        Run the callback through the common provider path so early exit and normal completion reach
        the return recorder.
        """
        await scope.run_provider(release)

    def _advance_cleanup(self) -> None:
        """
        Advance a managed drain only when accepted uses have settled.

        A tracked reservation or unfinished request keeps the drain open. Unresolved release or a
        stopped close worker must be retained as a clean-up outcome and leave close unauthorized.

        Check the current phase and accepted work. Settle unresolved clean-up, confirm drain when
        provider evidence is available, or signal the provider drain worker.
        """
        if self._phase is LifecyclePhase.DRAINED:
            if self._cleanup_interruption is not None:
                self.finish_cleanup(self._cleanup_interruption)
            return
        if self._phase is not LifecyclePhase.DRAINING or not self._managed_drain:
            return
        if self._reservations or any(status.phase is not RequestPhase.FINISHED for status in self._requests.values()):
            return
        for status in self._requests.values():
            if status.release_status in (ReleaseStatus.OUTSTANDING, ReleaseStatus.UNCONFIRMED):
                for outcome in (status.return_outcome, status.outcome):
                    if outcome is not None and outcome.kind is not OutcomeKind.SUCCEEDED:
                        self.finish_cleanup(outcome)
                        return
                error = RuntimeError('Request ended without evidence of release')
                self.finish_cleanup(self.operation_outcome(None, error))
                return
        if self._cleanup_interruption is not None:
            self.finish_cleanup(self._cleanup_interruption)
        elif self._provider_drained:
            self.confirm_drained()
        else:
            self._provider_drain_ready.set()

    def _signal_cleanup_finished(self) -> None:
        """
        Wake resource observers after a terminal clean-up outcome is recorded.

        Resource completion can leave background workers active and release unconfirmed. Keep any
        deadline needed by remaining workers and claim eligible failure reporting once.

        Signal resource completion and wake drain and close workers. Clear staged gates, retire an
        unnecessary timer, and report startup or late clean-up failure when this lifetime owns the
        report.
        """
        self._cleanup_finished.set()
        self._drain_finished.set()
        self._close_ready.set()
        self._provider_drain_ready.set()
        self._acceptance_gates.clear()
        if not self._background_workers:
            self._cancel_shutdown_timer()
        if self._close_outcome is not None:
            # Diagnostics must leave the recorded close outcome intact.
            with suppress(Exception, asyncio.CancelledError):
                if self._close_outcome.kind is OutcomeKind.CANCELLED:
                    LOGGER.info(f'{self._logging_name} close cancelled with release phase {self._phase.name}')
                elif self._close_outcome.kind is OutcomeKind.SUCCEEDED and self._phase is LifecyclePhase.RELEASED:
                    LOGGER.info(f'{self._logging_name} closed')
        if self._report_expired_cleanup:
            self._report_late_cleanup()
        elif self._report_adopted_cleanup:
            self._report_cleanup_failure(f'{self._logging_name} clean-up failed')
        elif not self._shutdown_requested and self._on_start_failure is not None:
            self._report_cleanup_failure(f'Could not close the startup {self._logging_name}')

    def _cancel_shutdown_timer(self) -> None:
        """
        Retire a shared clean-up timer that is no longer needed.

        Calling without a timer has no effect. Retiring a timer does not alter the recorded deadline
        or work outcomes.

        Cancel the saved timer handle and clear the reference.
        """
        if self._shutdown_timer is not None:
            self._shutdown_timer.cancel()
            self._shutdown_timer = None

    def _record_execution(self, request: RequestId, outcome: Outcome) -> None:
        """
        Keep acquisition and execution results available before provider return.

        The request must be acquiring or active, and execution can settle only once.

        Check the request phase and replace its status with the execution outcome recorded.
        """
        status = self._require_request(request, RequestPhase.ACQUIRING, RequestPhase.ACTIVE)
        if status.execution_outcome is not None:
            raise RuntimeError('Request execution outcome is already recorded')
        self._requests[request] = replace(status, execution_outcome=outcome)

    def _record_return(self, request: RequestId, outcome: Outcome, evidence: ReleaseStatus) -> None:
        """
        Persist the result and evidence of returning a request's access.

        The request must be releasing, with no recorded return outcome. The provider supplies
        release evidence separately from the return outcome.

        Record the release evidence and update the request with its terminal return outcome.
        """
        status = self._require_request(request, RequestPhase.RELEASING)
        if status.return_outcome is not None:
            raise RuntimeError('Request return outcome is already recorded')
        self.record_request_release(request, evidence)
        self._requests[request] = replace(self._requests[request], return_outcome=outcome)

    def _phase_from_release_evidence(self) -> LifecyclePhase:
        """
        Determine whether the resource's obligations have been discharged.

        Outstanding evidence takes precedence over unconfirmed evidence. A released phase requires
        confirmation of all recorded obligations.

        Inspect provider close obligations and admitted request release records and select the
        corresponding terminal phase.
        """
        evidence = set(self._release_obligations.values())
        evidence.update(status.release_status for status in self._requests.values() if status.release_status is not None)
        if ReleaseStatus.OUTSTANDING in evidence:
            return LifecyclePhase.RELEASE_OUTSTANDING
        if ReleaseStatus.UNCONFIRMED in evidence:
            return LifecyclePhase.RELEASE_UNCONFIRMED
        return LifecyclePhase.RELEASED

    def _reconcile_release(self) -> None:
        """
        Reflect late release evidence after a clean-up attempt has settled.

        Only a terminal clean-up phase is reconciled here. The recorded preparation and clean-up
        outcomes remain available.

        Derive the phase from current release evidence and transition if that phase changed.
        """
        if self._cleanup_finished.is_set():
            self._transition(self._phase_from_release_evidence())

    def _transition(self, phase: LifecyclePhase) -> None:
        """
        Record a resource phase change and emit a diagnostic for it.

        Callers validate transition eligibility before calling. Repeating the same phase does
        nothing, and a logging failure leaves the transition in effect.

        Commit the new phase, then log the resource name and the previous and new phases.
        """
        previous = self._phase
        if phase is previous:
            return
        self._phase = phase
        # A logging handler failure must leave the lifecycle transition in effect.
        with suppress(Exception, asyncio.CancelledError):
            LOGGER.debug(f'{self._logging_name} lifecycle: {previous.name} -> {phase.name}')

    def _require_not_withdrawn(self, target: CancellationTarget) -> None:
        """
        Prevent withdrawn work from starting or publishing new effects.

        Any recorded cancellation delivery retains withdrawal intent, including a failed or declined
        delivery. Observing or releasing existing work remains permitted.

        Check the cancellation delivery record and raise RuntimeError if withdrawal was recorded.
        """
        if target in self._cancellation_deliveries:
            raise RuntimeError('A withdrawn operation cannot start new work')

    def _require_phase(self, *phases: LifecyclePhase) -> None:
        """
        Guard a transition with the allowed source phases.

        The resource must currently be in one of the supplied phases. Otherwise, raise RuntimeError.

        Compare the current phase with the allowed phases and report the invalid phase if the check
        fails.
        """
        if self._phase not in phases:
            raise RuntimeError(f'Operation is invalid in lifecycle phase {self._phase.name}')

    def _require_request(self, request: RequestId, *phases: RequestPhase) -> RequestStatus:
        """
        Guard a request transition with the allowed source phases.

        The identifier must belong to the lifetime. An unknown identifier raises KeyError and an
        unexpected request phase raises RuntimeError.

        Look up the request and return its status after validating the phase.
        """
        status = self._requests[request]
        if status.phase not in phases:
            raise RuntimeError(f'Operation is invalid in request phase {status.phase.name}')
        return status

    def _set_cancellation(self, target: CancellationTarget, phase: CancellationPhase) -> None:
        """
        Keep cancellation progress consistent between lifecycle records and request snapshots.

        A request target must be known to this lifetime. A lifecycle operation has no separate
        request snapshot.

        Update the target's cancellation phase and replace the request status as well when the
        target is a request.
        """
        self._cancellations[target] = phase
        if isinstance(target, int):
            self._requests[target] = replace(self._requests[target], cancellation=phase)

    def _settle_cancellation(self, target: CancellationTarget) -> None:
        """
        Remove cancellation authority once an operation or request has ended.

        Settlement preserves the reason and delivery evidence for observation after completion.

        Remove the registered callback and mark cancellation progress settled.
        """
        self._cancel_callbacks.pop(target, None)
        self._set_cancellation(target, CancellationPhase.SETTLED)
