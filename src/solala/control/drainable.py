"""
Define the drain contract for owners of request admission and active work.
"""

from typing import Protocol


class Drainable(Protocol):
    """
    Revoke request access and drain active work during retirement.

    Call these methods on the event loop that owns the requests. A delegate
    manager owns the drain, provider close, and per-resource outcome reporting.
    Drain coordinates the handoff and forwards deadline cancellation.
    """

    def begin_drain(self) -> None:
        """
        Permanently revoke access and cancel queued and active requests.

        End caller waits at revocation and discard results returned after
        cancellation. Retain admitted work until it releases its resources.
        Repeated calls have no effect. This transition schedules no worker.
        """

    def stage_close(self) -> None:
        """
        Schedule the close worker without authorizing it to close.

        Call after revoking access. Scheduling refusal leaves access revoked
        and the close obligation pending. A repeated call can retry staging.
        """

    async def wait_drained(self) -> None:
        """
        Observe active work finishing, including any cancellation clean-up.

        Call after begin_drain(). Return immediately if no active work remains.
        Cancelling the wait leaves admission closed and does not cancel active work.

        More than one caller may wait, and another caller can continue waiting
        after a waiter is cancelled. Request failures reach the request's
        caller through the usual result path.
        """

    def cancel_cleanup(self) -> None:
        """
        Request cancellation of outstanding work owned by this retirement.

        Drain calls this on the owning event loop after begin_drain() at
        the clean-up deadline. Request cancellation of active work and
        any provider close in progress through the delegate manager. Return
        without waiting or authorizing close. Repeated calls are harmless.
        """

    async def close(self) -> None:
        """
        Authorize close and wait for the delegate manager's owned clean-up.

        Call after a successful handoff or when preparation releases an
        unpublished manager. The call is safe while active work is draining.
        The manager waits for accepted work to release the resource before
        starting provider close and reports the per-resource outcome.
        Repeated calls join the same clean-up. Cancelling a waiter leaves
        the close obligation with the manager.
        """
