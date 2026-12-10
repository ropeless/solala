"""
Manage consumer reads and delegate closure on the control loop's event loop.
"""

import asyncio
from collections.abc import Awaitable, Callable
from time import monotonic
from typing import Literal

from solala.constants import Constants
from solala.control.control_health import ControlHealth
from solala.control.delegate_timeouts import DelegateTimeouts
from solala.control.drainable import Drainable
from solala.delegates.power_consumer.consumer_status import ConsumerStatus
from solala.delegates.power_consumer.power_consumer import PowerConsumer
from solala.registers.bank_manager import ManagedRegisterConnection
from solala.registers.register import Register
from solala.registers.register_bank import RegisterBank
from solala.runtime.request_deadline import RequestDeadline
from solala.runtime.resource_lifecycle import ReleaseObligationId, ResourceLifecycle
from solala.utils.json_extras import JSONDict


type ConsumerReadObserver = Callable[[PowerConsumerManager, Exception | None], None]
type _ReadOperation = Literal['status', 'register discovery']


class PowerConsumerManager(Drainable):
    """
    Run one background worker for a power consumer's status and register discovery.

    The worker reads the delegate on demand in acceptance order. Requests
    for the same operation share a queued or in-flight attempt and its deadline.

    Call `try_get_status()` to read the latest available status and queue a
    refresh if due. The method returns immediately.

    Call `request_register_discovery()` to queue discovery and return
    immediately. Read `discovered_registers` on a later client refresh.
    A value of None means the active connection has yet to publish a bank.
    The published definitions are fixed for that connection. A new request
    can retry a failed discovery.

    The worker reports completed attempts for the active connection to the
    configured observer. Retirement stops new requests and drains the worker
    before clean-up closes the delegate.
    """

    def __init__(
            self,
            *,
            consumer: PowerConsumer,
            on_status_complete: ConsumerReadObserver,
            on_registers_complete: ConsumerReadObserver,
            consumer_name: str,
            requests_allowed: Callable[[], bool] | None = None,
            health: ControlHealth | None = None,
    ) -> None:
        """
        Create a consumer manager and start its worker on the running event loop.

        The worker starts with empty caches and performs delegate reads when
        clients request them. Use the manager on the same event loop. The
        control package binds managed register retirement before publishing
        the manager. If preparation never publishes it, the caller must
        await close() to release the worker and the delegate's resources.

        Args:
            consumer: Delegate owned by this manager.
            on_status_complete: Callback for a completed status read.
            on_registers_complete: Callback for completed register discovery.
                Both callbacks receive this manager and the exception or None
                on success. Cancelled and retired reads produce no callback.
            consumer_name: Name of the power consumer, used only for logging.
            requests_allowed: Optional owner policy for admitting reads and reporting results.
            health: Optional operator health tracker for request timeouts.
        """
        self._consumer: PowerConsumer = consumer
        self._on_status_complete = on_status_complete
        self._on_registers_complete = on_registers_complete
        self._register_connection: ManagedRegisterConnection | None = None
        self._registers: RegisterBank | None = None
        self._status: ConsumerStatus | None = None
        self._status_cache_expiry: float = float('-inf')  # monotonic timestamp

        # Insertion order determines dispatch. Keep the active entry for coalescing.
        self._read_requests: dict[_ReadOperation, RequestDeadline] = {}
        self._timeouts = DelegateTimeouts(f'power consumer {consumer_name!r}', health)

        self._wake = asyncio.Event()
        self._lifecycle = ResourceLifecycle(f'power consumer {consumer_name!r}', requests_allowed=requests_allowed)
        self._lifecycle.adopt_prepared_resource(
            (ReleaseObligationId(0),), self._close_delegate,
            revoke_admission=self._revoke_register_access, drain=self._drain_provider,
            cancel_provider_work=self._cancel_register_work,
        )
        self._lifecycle.start_owned_worker(self._run, name='Power consumer reads')

    def bind_retirement(
            self,
            register_connection: ManagedRegisterConnection | None,
    ) -> None:
        """
        Bind the installed managed register connection before publication.
        """
        self._register_connection = register_connection

    def get_connection_info(self) -> JSONDict:
        """
        Get the consumer connection information.
        """
        # no special treatment needed
        return self._consumer.get_connection_info()

    def request_register_discovery(self) -> None:
        """
        Queue discovery if the connection is active and its bank is still unknown.
        """
        if self._lifecycle.can_admit_requests() and self._registers is None:
            self._queue_read('register discovery')

    @property
    def switch_register(self) -> Register:
        """
        Return the delegate's switch register for this connection.
        """
        return self._consumer.switch_register

    @property
    def discovered_registers(self) -> RegisterBank | None:
        """
        Return the published register definitions for the active connection.
        """
        return None if not self._lifecycle.can_admit_requests() else self._registers

    def try_get_status(self) -> ConsumerStatus | None:
        """
        Return the latest status and request a refresh if due.

        Once the status expiry duration has elapsed, the next request queues
        a refresh and still returns the previous reading. Return None until
        the first successful read, after a failed read, or after closure.
        """
        if not self._lifecycle.can_admit_requests():
            return None
        if monotonic() >= self._status_cache_expiry:
            self._queue_read('status')
        deadline = self._read_requests.get('status')
        return None if deadline is not None and deadline.expired else self._status

    def _queue_read(self, operation: _ReadOperation) -> None:
        """
        Accept one request or retain the existing request and deadline.
        """
        if operation not in self._read_requests:
            self._read_requests[operation] = self._timeouts.accept(operation)
            self._wake.set()

    def begin_drain(self) -> None:
        """
        Revoke demand and drain admitted reads and register transactions.
        """
        self._stop_timeouts()
        self._lifecycle.start_draining()

    def stage_close(self) -> None:
        """
        Schedule the lifecycle worker before the retirement handoff.
        """
        self._lifecycle.stage_close()

    async def wait_drained(self) -> None:
        """
        Observe drain without authorizing close or cancelling provider work.
        """
        await self._lifecycle.wait_drained()

    def cancel_cleanup(self) -> None:
        """
        Request deadline cancellation through the owners of consumer work.
        """
        self._lifecycle.expire_cleanup()

    async def close(self) -> None:
        """
        Release the delegate after its reads and register transactions drain.
        """
        self._stop_timeouts()
        await self._lifecycle.close_resource()

    def _stop_timeouts(self) -> None:
        """
        Stop timeout reporting for queued and active requests on this connection.
        """
        self._timeouts.retire()
        for deadline in self._read_requests.values():
            deadline.close()

    def _revoke_register_access(self) -> bool:
        """
        Withdraw register access owned by the installed connection.
        """
        return self._register_connection is None or self._register_connection.revoke_admission()

    def _cancel_register_work(self) -> None:
        """
        Request cancellation of work owned by the register connection.
        """
        if self._register_connection is not None:
            self._register_connection.cancel_cleanup()

    async def _drain_provider(self) -> None:
        """
        Drain any managed register transactions outside the consumer worker's lifecycle reservation.
        """
        if self._register_connection is not None:
            await self._register_connection.wait_drained()

    async def _close_delegate(self) -> None:
        """
        Detach the register connection and release the consumer transport.
        """
        try:
            if self._register_connection is not None:
                await self._register_connection.close()
        finally:
            await self._consumer.close()

    async def _run(self) -> None:
        """
        Serve queued reads until retirement stops admission.
        """
        while self._lifecycle.can_admit_requests():
            await self._wake.wait()
            self._wake.clear()
            while self._read_requests and self._lifecycle.can_admit_requests():
                operation = next(iter(self._read_requests))
                await self._run_read(operation, self._read_requests[operation])

    async def _run_read(self, operation: _ReadOperation, deadline: RequestDeadline) -> None:
        """
        Complete the head request before notifying its observer of a timely result.
        """
        status_read = operation == 'status'
        observer = self._on_status_complete if status_read else self._on_registers_complete
        error: Exception | None = None
        try:
            if status_read:
                self._got_status(await self._run_transaction(self._consumer.get_status, deadline))
            else:
                self._registers = await self._run_transaction(self._consumer.get_registers, deadline)
        except Exception as failure:
            if status_read:
                self._status = None
            else:
                self._registers = None
            error = failure
        finally:
            del self._read_requests[operation]
        if not deadline.expired:
            self._notify_read_complete(observer, error)

    async def _run_transaction[Result](
            self,
            operation: Callable[[], Awaitable[Result]],
            deadline: RequestDeadline,
    ) -> Result:
        """
        Run a worker request in the installed connection's transaction queue.
        """
        with self._lifecycle.reserving():
            if self._register_connection is None:
                with deadline.running():
                    result = await operation()
            else:
                async with self._register_connection.transaction(deadline):
                    result = await operation()
        if not self._lifecycle.can_admit_requests():
            raise asyncio.CancelledError('Consumer admission has closed')
        return result

    def _notify_read_complete(self, observer: ConsumerReadObserver, error: Exception | None) -> None:
        """
        Deliver the outcome to the selected observer while the connection is active.
        """
        if self._lifecycle.can_admit_requests():
            observer(self, error)

    def _got_status(self, status: ConsumerStatus) -> None:
        self._status = status
        # setting expiry must be set after setting status
        self._status_cache_expiry = monotonic() + Constants.CONSUMER_STATUS_CACHE_TIME.total_seconds()
