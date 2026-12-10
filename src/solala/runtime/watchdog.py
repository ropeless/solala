"""
Enforce the final shutdown deadline outside the event loop.
"""

import os
import signal
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from threading import Event, Lock, Thread, current_thread, main_thread
from time import monotonic
from types import FrameType

from solala.constants import Constants
from solala.logger import LOGGER

type ShutdownSignalHandler = Callable[[int, FrameType | None], None]


class ProcessShutdownWatchdog:
    """
    Force process exit if a standalone launcher exceeds the final deadline.
    """

    def __init__(self) -> None:
        """
        Create an unarmed watchdog for one Solala run.
        """
        self._cancel_exit: Event | None = None
        self._arm_lock = Lock()
        self._signal_started_at: float | None = None
        self._signal_handler: ShutdownSignalHandler | None = None
        self._pending_signals: list[int] = []

    @property
    def signal_started_at(self) -> float | None:
        """
        Return the monotonic time when the process signal handler observed its first stop signal.
        """
        return self._signal_started_at

    @contextmanager
    def capture_signals(self) -> Iterator[None]:
        """
        Own process stop signals through runner teardown on the main thread.

        Install before starting a runner and keep the scope open until the
        runner exits. The first signal arms the watchdog even before a launcher
        can attach its event-loop handler. Restore prior signal handlers on exit.
        """
        with ExitStack() as handlers:
            if current_thread() is main_thread():
                signals = (signal.SIGINT, signal.SIGTERM)
                if hasattr(signal, 'SIGBREAK'):
                    signals += (signal.SIGBREAK,)
                for sig in signals:
                    previous = signal.signal(sig, self._receive_signal)
                    handlers.callback(signal.signal, sig, previous)
            try:
                yield
            finally:
                self._signal_handler = None
                self._pending_signals.clear()

    def attach_signal_handler(self, handler: ShutdownSignalHandler) -> None:
        """
        Forward stop signals to the launcher and deliver any pending signals.

        Args:
            handler: Launcher callback that schedules work on the owning event loop.
        """
        self._signal_handler = handler
        for sig in self._pending_signals:
            handler(sig, None)
        self._pending_signals.clear()

    def arm(self, seconds: float) -> None:
        """
        Schedule forced process exit once on a daemon thread.

        Set an absolute deadline before creating the worker.
        Log a thread creation failure and let runtime shutdown continue.

        Args:
            seconds: Remaining time before forced process exit.
        """
        deadline = monotonic() + seconds
        # A signal can interrupt a programmatic call that is already arming the watchdog.
        if not self._arm_lock.acquire(blocking=False):
            return
        try:
            if self._cancel_exit is None:
                cancelled = Event()
                worker = Thread(target=self._exit_at, args=(deadline, cancelled), daemon=True)
                self._cancel_exit = cancelled
                try:
                    worker.start()
                except (OSError, RuntimeError):
                    cancelled.set()
                    self._cancel_exit = None
                    LOGGER.exception('Could not start the process shutdown watchdog')
        finally:
            self._arm_lock.release()

    def cancel(self) -> None:
        """
        Release the final deadline before the caller continues running.
        """
        if self._cancel_exit is not None:
            self._cancel_exit.set()

    @staticmethod
    def _exit_at(deadline: float, cancelled: Event) -> None:
        """
        Exit at the final deadline, accounting for time spent starting the worker.

        Args:
            deadline: Absolute process monotonic time for forced exit.
            cancelled: Event set by a caller that releases the final deadline.
        """
        if not cancelled.wait(max(0.0, deadline - monotonic())):
            os._exit(1)

    def _receive_signal(self, sig: int, frame: FrameType | None) -> None:
        """
        Arm the final deadline from the first stop signal and notify the launcher.

        Args:
            sig: Stop signal number.
            frame: Interrupted frame, if supplied by the signal module.
        """
        if self._signal_started_at is None:
            started = self._signal_started_at = monotonic()
            remaining = started + Constants.SHUTDOWN_FINAL_TIMEOUT.total_seconds() - monotonic()
            self.arm(max(0.0, remaining))
        if self._signal_handler is None:
            self._pending_signals.append(sig)
        else:
            self._signal_handler(sig, frame)
