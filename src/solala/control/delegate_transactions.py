"""
Serialize transactions for one delegate connection and drain active work.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from solala.control.control_log import log


@dataclass(eq=False)
class _Transaction:
    """
    Identify a transaction until its work finishes.
    """
    task: asyncio.Task[object]
    finished: asyncio.Future[None]


_CURRENT_TRANSACTION: ContextVar[_Transaction | None] = ContextVar('delegate_transaction', default=None)


class DelegateTransactions:
    """
    Admit one transaction at a time on a single event loop.
    """

    def __init__(self, display_name: str) -> None:
        """
        Create an open transaction queue for one delegate lifetime.

        The connection owner supplies the display name used in queue diagnostics.

        Args:
            display_name: The name of the delegate, purely for log and diagnostic messages.
        """
        self._display_name = display_name
        self._lock = asyncio.Lock()
        self._queued: set[asyncio.Task[object]] = set()
        self._active: _Transaction | None = None
        self._retiring = False

    @property
    def current(self) -> bool:
        """
        Check whether this context belongs to the active transaction.
        """
        return self._active is not None and _CURRENT_TRANSACTION.get() is self._active

    @property
    def active(self) -> bool:
        """
        Check whether this connection has unfinished transaction work.
        """
        return self._active is not None

    def is_queued(self, task: asyncio.Task[object]) -> bool:
        """
        Check whether a task is still waiting for admission.
        """
        return task in self._queued

    @asynccontextmanager
    async def turn(self) -> AsyncIterator[None]:
        """
        Wait for an exclusive transaction turn and release it on exit.

        Admission closes at retirement. The owner must join any work running
        in child tasks before exiting the turn.
        """
        if self._retiring:
            raise asyncio.CancelledError(f'{self._display_name} is retiring')
        task = asyncio.current_task()
        assert task is not None
        self._queued.add(task)
        try:
            async with self._lock:
                self._queued.discard(task)
                if self._retiring:
                    raise asyncio.CancelledError(f'{self._display_name} is retiring')
                transaction = _Transaction(task, asyncio.get_running_loop().create_future())
                self._active = transaction
                token = _CURRENT_TRANSACTION.set(transaction)
                try:
                    yield
                finally:
                    _CURRENT_TRANSACTION.reset(token)
                    self._active = None
                    transaction.finished.set_result(None)
        finally:
            self._queued.discard(task)

    def begin_drain(self) -> None:
        """
        Close admission and request cancellation of queued and active transactions.
        """
        if self._retiring:
            return
        self._retiring = True
        queued = [task for task in self._queued if not task.cancelling()]
        for task in queued:
            task.cancel(f'{self._display_name} is retiring')
        if self._active is not None and not self._active.task.cancelling():
            self._active.task.cancel(f'{self._display_name} is retiring')

    async def wait_drained(self) -> None:
        """
        Wait for the active transaction to finish without cancelling it.
        """
        if self._active is not None:
            await asyncio.wait((self._active.finished,))

    def cancel_cleanup(self) -> None:
        """
        Request cancellation of the active transaction at the clean-up deadline.
        """
        if self._active is not None and not self._active.task.cancelling():
            log.debug(f'Cancelling the active transaction for {self._display_name} at the clean-up deadline')
            self._active.task.cancel(f'{self._display_name} transaction exceeded the clean-up deadline')
