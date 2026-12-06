import asyncio
import inspect
from collections.abc import Awaitable, Callable
from datetime import date
from typing import Any, Protocol, Coroutine

from solala.constants import Constants
from solala.control import control_loop
from solala.control.loop_listener import LoopListener
from solala.logger import LOGGER
from solala.server.control_lock import ControlLock
from solala.server.css_colours import Colours


class _CancellableTimer(Protocol):
    """
    Declare the cancellation operation required of page-owned timers.
    """
    def cancel(self) -> None:
        ...


class _SessionListener:
    """
    Adapt a UI listener so its updates cannot outlive the owning page session.

    The control loop may schedule updates from a previously captured listener
    snapshot, so unregistering the listener alone is not sufficient.
    """

    def __init__(self, listener: LoopListener) -> None:
        self._listener = listener
        self._closed = False
        self._task: asyncio.Task[Any] | None = None
        self._pending = False

    async def update(self) -> None:
        if self._closed:
            return
        if self._task is not None:
            self._pending = True
            return
        self._task = asyncio.current_task()
        try:
            self._pending = True
            while self._pending and not self._closed:
                self._pending = False
                try:
                    await self._listener.update()
                except Exception:
                    LOGGER.exception('Page listener %s refresh failed', type(self._listener).__name__)
        finally:
            self._task = None

    def stop(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._task is not None:
            self._task.cancel()

    async def close(self) -> None:
        self.stop()
        if self._task is not None:
            await asyncio.gather(self._task, return_exceptions=True)


class PageSession:
    """
    Own resources that should exist only while a page is active and provide
    a delegation back to the session owner for tab selection.

    Registered clean-up callbacks run in reverse registration order when the
    session closes. Callbacks may be synchronous or asynchronous; failures
    are logged without preventing subsequent clean-up.
    """

    def __init__(
            self,
            colours: Colours,
            select_tab: Callable[[str], Awaitable[None]],
            initial_day: date | None = None,
            on_day_change: Callable[[date], Awaitable[None]] | None = None,
            graph_series: dict[str, dict[str, bool]] | None = None,
            on_legend_change: Callable[[str, dict[str, bool]], Awaitable[None]] | None = None,
            register_filter: str = '',
            on_register_filter_change: Callable[[str], None] | None = None,
            control_lock: ControlLock | None = None,
    ) -> None:
        """
        Initialise the session with page colours and tab navigation delegation.

        Args:
            colours: Colours used by the page.
            select_tab: Asynchronous callback for selecting a named tab.
            initial_day: Date restored on refresh, if available.
            on_day_change: Callback to persist date navigation.
            graph_series: Shared graph legend selections.
            on_legend_change: Callback to persist graph legend changes.
            register_filter: Initial register filter pattern.
            on_register_filter_change: Callback to persist valid register filters.
            control_lock: GUI session's control lock, shared across pages.
        """
        self.initial_day = initial_day
        self.on_day_change = on_day_change
        self.graph_series = graph_series if graph_series is not None else {}
        self.on_legend_change = on_legend_change
        self.register_filter = register_filter
        self.on_register_filter_change = on_register_filter_change
        self._control_lock = control_lock
        self._control_lock_listeners: list[Callable[[bool], None]] = []
        self._listeners: dict[LoopListener, _SessionListener] = {}
        self._cleanup: list[Callable[[], Awaitable[None] | None]] = []
        self._close_task: asyncio.Task[None] | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._closed: bool = False
        self._colours: Colours = colours
        self._select_tab: Callable[[str], Awaitable[None]] = select_tab

    @property
    def closed(self) -> bool:
        """
        Report whether this page session has been closed.
        """
        return self._closed

    @property
    def colours(self) -> Colours:
        """
        Return the page's colour palette.
        """
        return self._colours

    @property
    def controls_locked(self) -> bool:
        """
        Report whether this page can currently accept control actions.
        """
        return not Constants.CONTROLS_ENABLED or self._closed or self._control_lock is None or self._control_lock.locked

    def set_controls_locked(self, locked: bool) -> None:
        """
        Apply a swipe from this page while it is active.
        """
        if Constants.CONTROLS_ENABLED and not self._closed and self._control_lock is not None:
            self._control_lock.set_locked(locked)

    def accept_control_action(self) -> bool:
        """
        Accept an action from this page while it is active and unlocked.
        """
        if not Constants.CONTROLS_ENABLED or self._closed or self._control_lock is None:
            return False
        return self._control_lock.accept_action()

    def add_control_lock_listener(self, listener: Callable[[bool], None]) -> None:
        """
        Update a page element with the current lock state and future changes.
        """
        if not self._closed:
            locked = self.controls_locked
            self._control_lock_listeners.append(listener)
            listener(locked)

    def control_lock_changed(self, locked: bool) -> None:
        """
        Update this page's elements when the shared control lock changes.
        """
        if not self._closed:
            for listener in self._control_lock_listeners:
                listener(locked)

    def add_cleanup(self, cleanup: Callable[[], Awaitable[None] | None]) -> None:
        """
        Register a callback to run when the session closes.

        Args:
            cleanup: Synchronous or asynchronous resource clean-up callback.

        Raises:
            RuntimeError: If the session has already closed.
        """
        if self._closed:
            raise RuntimeError('Cannot add resources to a closed page session')
        self._cleanup.append(cleanup)

    async def _add_listener(
            self,
            listener: LoopListener,
            register: Callable[[LoopListener], Coroutine[Any, Any, None]],
            unregister: Callable[[LoopListener], Awaitable[None]],
    ) -> None:
        """
        Register a session-owned listener and clean up in-flight notifications
        before allowing its UI elements to be destroyed.
        """
        if self._closed:
            raise RuntimeError('Cannot add resources to a closed page session')

        wrapped = self._get_listener(listener)
        registration = asyncio.create_task(register(wrapped))
        try:
            await asyncio.shield(registration)
        except asyncio.CancelledError:
            try:
                await registration
            except Exception:
                pass
            else:
                await unregister(wrapped)
            raise

        async def cleanup() -> None:
            # Disable and drain callbacks before unregistering. This also
            # protects against updates scheduled from an older snapshot.
            try:
                await wrapped.close()
            finally:
                await unregister(wrapped)

        if self._closed:
            # The session may have closed while registration was in progress.
            # Its clean-up loop cannot own this listener, so release it here.
            await cleanup()
            raise RuntimeError('Cannot add resources to a closed page session')

        self.add_cleanup(cleanup)

    def _get_listener(self, listener: LoopListener) -> _SessionListener:
        """
        Return the adapter shared by all refresh requests for this updater.
        """
        wrapped = self._listeners.get(listener)
        if wrapped is None:
            wrapped = _SessionListener(listener)
            self.add_cleanup(wrapped.close)
            self._listeners[listener] = wrapped
        return wrapped

    def refresh(self, listener: LoopListener) -> asyncio.Task[None]:
        """
        Schedule a refresh through the same listener used by loop notifications.

        Args:
            listener: Page updater to refresh.
        Returns:
            The task that handles this request. If a refresh is already running,
            the task queues a rerun and can finish before the rerun starts.
        """
        return asyncio.create_task(self._get_listener(listener).update())

    async def add_control_listener(self, listener: LoopListener) -> None:
        """
        Register a control-loop listener for the lifetime of this page.
        """
        await self._add_listener(
            listener,
            control_loop.add_control_loop_listener,
            control_loop.remove_control_loop_listener,
        )

    async def add_database_listener(self, listener: LoopListener) -> None:
        """
        Register a database-loop listener for the lifetime of this page.
        """
        await self._add_listener(
            listener,
            control_loop.add_database_loop_listener,
            control_loop.remove_database_loop_listener,
        )

    def add_task(self, task: asyncio.Task[None]) -> None:
        """
        Arrange for an unfinished task to be cancelled and awaited on close.

        Args:
            task: Task owned by the page session.
        """
        task.add_done_callback(self._task_finished)
        if self._closed:
            task.cancel()
        else:
            self._tasks.add(task)

    def _task_finished(self, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        if not task.cancelled():
            error = task.exception()
            if error is not None:
                LOGGER.error('Page background task failed', exc_info=error)

    def add_timer(self, timer: _CancellableTimer) -> None:
        """
        Arrange for the timer to be cancelled when the page closes.

        Args:
            timer: Object exposing a synchronous `cancel()` method.
        """
        self.add_cleanup(timer.cancel)

    async def select_tab(self, tab_name: str) -> None:
        """
        Select a tab through the page's navigation callback.

        Args:
            tab_name: Name of the tab to activate.
        """
        await self._select_tab(tab_name)

    def stop(self) -> None:
        """
        Cancel active page work and block new work before the UI is removed.
        """
        if self._closed:
            return
        self._closed = True
        self._control_lock_listeners.clear()
        for listener in self._listeners.values():
            listener.stop()
        for task in self._tasks:
            if not task.done() and not task.cancelling():
                task.cancel()

    async def close(self) -> None:
        """
        Stop refreshes and release registered resources in reverse registration order.

        Clean-up exceptions are logged and remaining callbacks still run.
        Concurrent callers wait for the same cleanup, which survives caller cancellation.
        """
        self.stop()
        task = self._close_task or asyncio.create_task(self._run_cleanup())
        self._close_task = task
        if task is not asyncio.current_task():
            await asyncio.shield(task)

    async def _run_cleanup(self) -> None:
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        while self._cleanup:
            cleanup = self._cleanup.pop()
            try:
                result = cleanup()
                if inspect.isawaitable(result):
                    await result
            except Exception:
                LOGGER.exception('Error cleaning up page resource')
