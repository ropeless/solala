"""
Track delegate retirements until the control package hands them to clean-up.
"""

import asyncio
from typing import Protocol, Callable, Awaitable

from solala.control.drainable import Drainable


class DrainHandle(Protocol):
    """
    Let the holder of a drainable track retirement.

    The handle observes the drain independently of who owns resource close.
    Call its methods on the delegate drainable's event loop.
    """

    async def wait_drained(self) -> None:
        """
        Wait for the active work to finish.

        Cancelling this wait leaves the drainable draining. After handoff,
        the delegate manager's close owns the remaining wait for drain.
        """

    def schedule_close(self) -> None:
        """
        Hand this retirement to clean-up after its slot change commits.

        If scheduling raises, the retirement remains pending for retry.
        Repeated calls after a successful handoff have no effect.
        """


class _PendingDrain(DrainHandle):
    """
    Keep the drainable alive while Drain tracks its retirement by identity.
    """

    def __init__(self, drainable: Drainable, handoff: Callable[[_PendingDrain], None]) -> None:
        """
        Store the drainable after its request admission has been revoked.
        """
        self._handoff = handoff
        self.drainable = drainable
        self._cancellation_requested = False

    async def wait_drained(self) -> None:
        """
        Wait for the drainable's active work to finish.
        """
        await self.drainable.wait_drained()

    def schedule_close(self) -> None:
        """
        Ask the owning Drain to hand this retirement to clean-up after commit.
        """
        self._handoff(self)

    def cancel_cleanup(self) -> None:
        """
        Forward the clean-up deadline once without authorizing close.

        The delegate manager decides which work can be cancelled.
        """
        if self._cancellation_requested:
            return
        self._cancellation_requested = True
        self.drainable.cancel_cleanup()


class Drain:
    """
    Record retirements and hand each one to the control package's clean-up owner.

    Use one instance on the control event loop. A slot starts retirement
    and can observe drain through the returned handle. After a committed
    vacancy, the slot can hand close to clean-up. At the configuration
    cut-off, shutdown takes over the retirements that remain.
    """

    def __init__(
            self,
            schedule_cleanup: Callable[[Callable[[], Awaitable[None]], Drainable], None],
    ) -> None:
        """
        Create the retirement service with the clean-up owner's scheduler.

        The scheduler synchronously accepts a close job and identifies its drainable for later execution.
        If scheduling raises, the scheduler must leave the job unaccepted.
        Drain treats cancellation raised synchronously by scheduling as refusal.
        The clean-up owner retains and supervises accepted jobs.
        """
        self._pending: dict[int, _PendingDrain] = {}
        self._accepted: set[_PendingDrain] = set()
        self._deadline_tasks: set[asyncio.Task[None]] = set()
        self._schedule_cleanup = schedule_cleanup

    def drain(self, drainable: Drainable) -> DrainHandle:
        """
        Revoke admission synchronously and record the delegate retirement.

        Call after satisfying any controller retirement barrier. Retrying
        with the same drainable instance before handoff returns the existing
        handle without revoking admission again.

        Once clean-up accepts the retirement, the caller must never submit
        that drainable instance again.
        """
        key = id(drainable)
        if key in self._pending:
            return self._pending[key]

        drainable.begin_drain()
        handle = _PendingDrain(drainable, self._handoff)
        self._pending[key] = handle
        return handle

    @property
    def has_pending(self) -> bool:
        """
        Report whether any recorded retirement still needs a close handoff.
        """
        return bool(self._pending)

    def take_over_draining(self) -> tuple[Exception, ...]:
        """
        Hand all recorded retirements to the shutdown sequence for clean-up.

        The caller must seal configuration changes and cancel outstanding
        slot changes before calling. The caller can also start retirement of
        the remaining delegates and include them in this handoff. A scheduler
        failure leaves the unaccepted retirement recorded for retry. Return
        each scheduling failure after attempting every pending handoff.
        """
        failures: list[Exception] = []
        for handle in tuple(self._pending.values()):
            try:
                self._handoff(handle)
            except Exception as error:
                failures.append(error)
        return tuple(failures)

    def _handoff(self, handle: _PendingDrain) -> None:
        """
        Give the clean-up owner one authorized drain-and-close job.
        """
        key = id(handle.drainable)
        if self._pending.get(key) is not handle or handle in self._accepted:
            return

        accepted = asyncio.Event()

        async def cleanup() -> None:
            """
            Wait for synchronous acceptance before authorizing resource close.
            """
            await accepted.wait()
            try:
                await handle.drainable.close()
            finally:
                self._accepted.discard(handle)

        self._accepted.add(handle)
        try:
            handle.drainable.stage_close()
            self._schedule_cleanup(cleanup, handle.drainable)
        except BaseException as error:
            self._accepted.discard(handle)
            if isinstance(error, asyncio.CancelledError):
                raise RuntimeError(f'Delegate clean-up scheduling cancelled: {error}') from error
            raise
        del self._pending[key]
        accepted.set()

    def track_deadline_task(self, task: asyncio.Task[None]) -> None:
        """
        Track delegate work that can block retirement from starting.

        The control package registers the task at creation on the control
        event loop. Completion removes the task from deadline tracking.
        """
        self._deadline_tasks.add(task)
        task.add_done_callback(self._deadline_tasks.discard)

    def cancel_cleanup(self) -> None:
        """
        Request deadline cancellation for pending and accepted retirements.

        Call on the control event loop. The call neither waits nor authorizes
        close. Accepted jobs can close after their active work stops.
        """
        for handle in (*self._pending.values(), *self._accepted):
            handle.cancel_cleanup()
        for task in self._deadline_tasks:
            if not task.done() and not task.cancelling():
                task.cancel()
