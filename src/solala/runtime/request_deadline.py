"""
Track a request deadline independently of its caller and resource release.
"""

import asyncio
from collections.abc import Callable, Coroutine, Iterator
from contextlib import contextmanager, suppress
from typing import Any

from solala.logger import LOGGER


class RequestTimeout(TimeoutError):
    """
    Identify a delegate request that expired while queued or executing.
    """

    def __init__(self, *, queued: bool) -> None:
        """
        Preserve the phase at expiry for reporting and command outcomes.
        """
        self.queued = queued
        super().__init__('Request timed out while queued' if queued else 'Request timed out during execution')


class RequestDeadline:
    """
Share one absolute deadline among the owner and all request waiters.

    Use one instance per accepted request on the owning event loop. The
    deadline can expire while the request still holds provider resources.
"""

    def __init__(self, seconds: float, report: Callable[[RequestTimeout | None], None]) -> None:
        """
        Arm expiry at acceptance and report it independently of waiter lifetime.

        The observer receives a timeout on expiry or None on timely success.
        """
        self._loop = asyncio.get_running_loop()
        self.at = self._loop.time() + seconds
        self.expiry: asyncio.Future[RequestTimeout] = self._loop.create_future()
        self._report = report
        self._started = False
        self._timer = self._loop.call_at(self.at, self._expire)

    @property
    def expired(self) -> bool:
        """
        Apply elapsed expiry before exposing whether a request timed out.
        """
        if not self._timer.cancelled() and self._loop.time() >= self.at:
            self._expire()
        return self.expiry.done()

    def start(self) -> None:
        """
        Reject expired queued work before recording the start of execution.
        """
        self.check()
        self._started = True

    def check(self) -> None:
        """
        Apply elapsed expiry even if the event loop has yet to run the timer.

        Raises:
            RequestTimeout: The request has reached its deadline.
        """
        if self.expired:
            raise RequestTimeout(queued=self.expiry.result().queued)

    @contextmanager
    def running(self) -> Iterator[None]:
        """
        Record execution and its outcome on the request owner's task.

        Enter before invoking the provider. A provider exception propagates to
        the worker owner even if the request timed out while executing.
        """
        self.start()
        try:
            yield
        except asyncio.CancelledError:
            self.close()
            raise
        except Exception:
            with suppress(RequestTimeout):
                self.finish(succeeded=False)
            raise
        except BaseException:
            self.close()
            raise
        else:
            self.finish(succeeded=True)

    def finish(self, *, succeeded: bool) -> None:
        """
        Record a timely outcome and clear health only on timely success.
        """
        try:
            self.check()
        finally:
            self.close()
        if succeeded:
            self._notify(None)

    def start_worker[Result](self, operation: Coroutine[Any, Any, Result]) -> asyncio.Task[Result]:
        """
        Schedule a worker and disarm expiry on scheduling refusal or worker exit.
        """
        try:
            worker = asyncio.create_task(operation)
        except BaseException:
            operation.close()
            self.close()
            raise
        worker.add_done_callback(lambda _: self.close())
        return worker

    def close(self) -> None:
        """
        Disarm expiry after a known outcome or withdrawal.
        """
        self._timer.cancel()

    def _expire(self) -> None:
        """
        Give every waiter one expiry result and report the phase once.
        """
        if self._timer.cancelled() or self.expiry.done():
            return
        if self._loop.time() < self.at:
            self._timer = self._loop.call_at(self.at, self._expire)
            return
        error = RequestTimeout(queued=not self._started)
        self.expiry.set_result(error)
        self._notify(error)

    def _notify(self, error: RequestTimeout | None) -> None:
        """
        Keep observer exceptions outside the request's outcome path.
        """
        try:
            self._report(error)
        except (Exception, asyncio.CancelledError):
            with suppress(Exception, asyncio.CancelledError):
                LOGGER.exception('Delegate request deadline observer failed')
