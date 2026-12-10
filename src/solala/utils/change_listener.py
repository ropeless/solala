"""
Define the shared contract and dispatch for change notifications.
"""

import asyncio
from collections.abc import Callable, Iterable
from typing import Protocol

from solala.logger import LOGGER


class ChangeListener(Protocol):
    """
    Receive a request to refresh from current state.
    """

    async def update(self) -> None:
        """
        Request a refresh after a notification source changes.
        """
        ...


def dispatch_change(listeners: Iterable[ChangeListener], schedule: Callable[[ChangeListener], None]) -> None:
    """
    Schedule a change notification for each listener registered at dispatch.

    The notification source calls this after making the changed state visible and releasing
    the locks that protect it. The scheduler owns callback execution and failure handling.
    Take a snapshot before scheduling so registration changes apply to later dispatches.
    """
    for listener in tuple(listeners):
        schedule(listener)


def schedule_change_listener(listener: ChangeListener, *, name: str) -> None:
    """
    Schedule a notification independently of resource admission.
    """
    notification = _notify_change_listener(listener, name)
    # A custom task factory may raise any ordinary exception.
    # noinspection PyBroadException
    try:
        asyncio.create_task(notification)
    except Exception:
        notification.close()
        LOGGER.exception(f'Could not schedule {name}')


async def _notify_change_listener(listener: ChangeListener, name: str) -> None:
    """
    Run a scheduled callback and isolate its failure from other listeners.
    """
    # Listeners can raise any ordinary exception at this boundary.
    # noinspection PyBroadException
    try:
        await listener.update()
    except Exception:
        LOGGER.exception(f'{name} {type(listener).__name__} notification failed')
