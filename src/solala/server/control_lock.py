import asyncio
from collections.abc import Callable

from solala.server.ui_state import UIState


class ControlLock:
    """
    Manage a GUI session's control lock and inactivity deadline.

    The owner passes its server-side UI state and a callback that updates the
    active page when the lock changes. The owner locks on client deletion to
    cancel the timer.
    """

    def __init__(self, state: UIState, timeout: float, on_change: Callable[[bool], None]) -> None:
        self._state = state
        self._state.controls_locked = True
        self._timeout = timeout
        self._on_change = on_change
        self._timer: asyncio.TimerHandle | None = None
        self._deadline: float | None = None

    @property
    def locked(self) -> bool:
        """
        Return the current lock state, enforcing expiry even before the timer runs.
        """
        if self._deadline is not None and asyncio.get_running_loop().time() >= self._deadline:
            self.set_locked(True)
        return self._state.controls_locked

    def set_locked(self, locked: bool) -> None:
        """
        Apply a lock state change and start or cancel its timer.
        """
        if self._state.controls_locked == locked:
            return
        self._state.controls_locked = locked
        if locked:
            if self._timer is not None:
                self._timer.cancel()
            self._timer = None
            self._deadline = None
        else:
            self._restart_timer()
        self._on_change(locked)

    def accept_action(self) -> bool:
        """
        Allow an action only while unlocked and renew the deadline on acceptance.

        The caller checks that the action is valid and calls this immediately
        before submitting it.
        """
        if self.locked:
            return False
        self._restart_timer()
        return True

    def _restart_timer(self) -> None:
        """
        Schedule expiry one full timeout from the current action.
        """
        if self._timer is not None:
            self._timer.cancel()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._timeout
        self._deadline = deadline
        self._timer = loop.call_at(deadline, self._expire)

    def _expire(self) -> None:
        """
        Lock at the current deadline, rescheduling if the event loop fires early.
        """
        deadline = self._deadline
        if deadline is None:
            return
        loop = asyncio.get_running_loop()
        if loop.time() >= deadline:
            self.set_locked(True)
        else:
            self._timer = loop.call_at(deadline, self._expire)
