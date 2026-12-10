"""
Store one delegate slot's occupant and its retirement state.
"""

import json
from asyncio import Lock
from dataclasses import dataclass, field
from functools import partial
from uuid import uuid4

from solala.control.drain import Drain, DrainHandle
from solala.control.drainable import Drainable
from solala.utils.change_listener import ChangeListener, dispatch_change, schedule_change_listener
from solala.utils.json_extras import JSONDict


@dataclass(frozen=True)
class PreparedDelegateConnection:
    """
    Hold the connection identity and serialized redacted connection info from preparation.
    """

    info: str
    connection_id: str = field(default_factory=lambda: uuid4().hex, init=False)


class DelegatePublicist:
    """
    Notify slot listeners about visible changes to any delegate slot in one control run.
    """

    def __init__(self) -> None:
        self._listeners: list[ChangeListener] = []

    def add_listener(self, listener: ChangeListener) -> None:
        """
        Register a slot listener once on the control event loop.
        """
        if listener not in self._listeners:
            self._listeners.append(listener)

    def remove_listener(self, listener: ChangeListener) -> None:
        """
        Remove a slot listener if registered.
        """
        if listener in self._listeners:
            self._listeners.remove(listener)

    def notify_change(self) -> None:
        """
        Schedule slot listeners after the changed state is visible and its locks are released.
        """
        dispatch_change(self._listeners, partial(schedule_change_listener, name='Slot listener'))


class DelegateSlot[Manager: Drainable]:
    """
    Own occupancy, retirement and request serialization for a single slot.

    The control package owns configuration commits, notification and shutdown
    policy. Call state transitions on the control event loop under the locks
    required by the slot's configuration function.
    """

    def __init__(self) -> None:
        """
        Create a vacant slot with an independent request lock.
        """
        self._occupant: Manager | None = None
        self._retirement: DrainHandle | None = None
        self._connection: PreparedDelegateConnection | None = None
        self.request_lock = Lock()

    @property
    def occupant(self) -> Manager | None:
        """
        Return the available or retiring manager, or None when vacant.
        """
        return self._occupant

    @property
    def available_manager(self) -> Manager | None:
        """
        Return the manager eligible to receive work.
        """
        return self._occupant if self._retirement is None else None

    @property
    def retirement(self) -> DrainHandle | None:
        """
        Return the drain that currently keeps the occupant unavailable.
        """
        return self._retirement

    def set_occupant(self, manager: Manager | None) -> None:
        """
        Apply a committed vacancy or install a manager in a vacant slot.

        The configuration function owns snapshot queueing and must retain
        the previous handle for the clean-up handoff.
        """
        self._occupant = manager
        self._retirement = None
        self._connection = None

    def publish_connection(self, connection: PreparedDelegateConnection) -> None:
        """
        Record the prepared connection info for the occupant within its configuration turn.
        """
        assert self._occupant is not None
        self._connection = connection

    def snapshot(self) -> JSONDict:
        """
        Return detached reporting data without calling the delegate.
        """
        if self._occupant is None:
            return {'state': 'vacant'}
        state = 'available' if self._retirement is None else 'retiring'
        connection = self._connection
        if connection is None:
            return {'state': state}
        return {'state': state, 'connection_id': connection.connection_id, 'connection_info': json.loads(connection.info)}

    def begin_retirement(self, drain: Drain) -> DrainHandle | None:
        """
        Revoke admission on the occupant, or return its existing retirement.
        """
        if self._retirement is None and self._occupant is not None:
            self._retirement = drain.drain(self._occupant)
        return self._retirement
