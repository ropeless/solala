import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from weakref import WeakKeyDictionary, WeakValueDictionary

from solala.logger import LOGGER
from solala.registers.errors import RegisterValueUnavailable, RegisterWriteError
from solala.registers.register import Register, WritableRegister
from solala.registers.register_bank import RegisterBank
from solala.registers.register_bank_access import CatalogEntry, RegisterBankAccess, RegisterReading, RegisterReference
from solala.registers.types import RegisterValue


class ConnectionReference:
    """
    Identify a single backing connection for its lifetime.
    """


type _Operation = asyncio.Task[RegisterValue] | asyncio.Task[None]


@dataclass(eq=False)
class _Connection:
    retired: bool = False
    operations: set[_Operation] = field(default_factory=set)
    closing: asyncio.Task[None] | None = None

    def track(self, task: _Operation) -> None:
        self.operations.add(task)

        def finished(completed: _Operation) -> None:
            self.operations.discard(completed)
            if not completed.cancelled():
                completed.exception()

        task.add_done_callback(finished)


@dataclass
class _RegisterState:
    register: Register
    connection: _Connection
    revision: int = 0
    waiters: int = 0
    reading: tuple[int, asyncio.Task[RegisterValue]] | None = None
    write_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


@dataclass(frozen=True)
class _Registration:
    entry: CatalogEntry
    state: _RegisterState


@dataclass(frozen=True, kw_only=True)
class _VersionedReading(RegisterReading):
    revision: int = field(repr=False, compare=False)


class BankManager(RegisterBankAccess):
    """
    Publish register metadata and manage operations on a single asyncio loop.
    """

    def __init__(self) -> None:
        self._system = _Connection()
        self._connections: WeakKeyDictionary[ConnectionReference, _Connection] = WeakKeyDictionary()
        self._states: WeakValueDictionary[int, _RegisterState] = WeakValueDictionary()
        self._registrations: dict[str, _Registration] = {}

    def open_connection(self) -> ConnectionReference:
        """
        Create an owner reference to retain until its transport is closed.
        """
        reference = ConnectionReference()
        self._connections[reference] = _Connection()
        return reference

    def publish(self, bank: RegisterBank, *, owners: Mapping[str, ConnectionReference] | None = None) -> None:
        """
        Replace the catalog and associate delegate entries with their connections.

        Specify an owner for at least one name of every delegate register.
        Aliases of the same register inherit that owner. Unowned registers use
        the system scope. References survive unchanged names and instances.
        """
        connections: dict[int, _Connection] = {}
        for name, owner in (owners or {}).items():
            connection = self._connections.get(owner)
            if connection is None or connection.retired:
                raise ValueError(f'Cannot publish {name!r} for an inactive connection')
            key = id(bank[name])
            if connections.setdefault(key, connection) is not connection:
                raise ValueError(f'Conflicting connection owners for {name!r}')

        registrations: dict[str, _Registration] = {}
        for name, register in bank.items():
            key = id(register)
            connection = connections.get(key, self._system)
            state = self._states.get(key)
            if state is None:
                state = _RegisterState(register, connection)
                self._states[key] = state
            elif state.connection is not connection:
                raise ValueError(f'Register {name!r} already belongs to another connection')
            previous = self._registrations.get(name)
            if previous is not None and previous.state is state:
                registrations[name] = previous
            else:
                constraints = register.constraints if isinstance(register, WritableRegister) else ()
                entry = CatalogEntry(RegisterReference(name), register.reg_type, register.writable, constraints)
                registrations[name] = _Registration(entry, state)
        self._registrations = registrations

    def catalog(self) -> tuple[CatalogEntry, ...]:
        """
        Return the currently published metadata without exposing live registers.
        """
        return tuple(registration.entry for registration in self._registrations.values())

    def _resolve(self, reference: RegisterReference) -> _RegisterState:
        registration = self._registrations.get(reference.name)
        if (registration is None or registration.entry.reference is not reference
                or registration.state.connection.retired):
            raise RegisterValueUnavailable('Register is no longer available')
        return registration.state

    def validate_write(self, reference: RegisterReference, value: RegisterValue) -> None:
        """
        Check a proposed value without performing device I/O.
        """
        self._resolve(reference).register.as_writable().validate_write(value)

    async def write(self, reference: RegisterReference, value: RegisterValue) -> None:
        """
        Write to the current entry and invalidate older readings if the device may have changed.
        """
        state = self._resolve(reference)
        register = state.register.as_writable()
        await state.write_lock.acquire()
        try:
            self._resolve(reference)
            task = asyncio.create_task(self._write_value(state, register, value))
        except BaseException:
            state.write_lock.release()
            raise
        state.connection.track(task)
        await asyncio.shield(task)

    @staticmethod
    async def _write_value(state: _RegisterState, register: WritableRegister, value: RegisterValue) -> None:
        try:
            await register.set(value)
        except RegisterWriteError:
            state.revision += 1
            raise
        else:
            state.revision += 1
        finally:
            state.write_lock.release()

    def is_current(self, reading: RegisterReading) -> bool:
        """
        Return whether the reading's registration and write state are still current.
        """
        if not isinstance(reading, _VersionedReading):
            return False
        try:
            state = self._resolve(reading.reference)
        except RegisterValueUnavailable:
            return False
        return reading.revision == state.revision

    @staticmethod
    def _start_read(state: _RegisterState) -> tuple[int, asyncio.Task[RegisterValue]]:
        task = asyncio.create_task(state.register.get())
        state.connection.track(task)
        pending = (state.revision, task)
        state.reading = pending

        def clear(_: asyncio.Task[RegisterValue]) -> None:
            if state.reading is pending and state.waiters == 0:
                state.reading = None

        task.add_done_callback(clear)
        return pending

    async def _read(self, reference: RegisterReference) -> RegisterReading:
        try:
            state = self._resolve(reference)
            return await self._read_current(reference, state)
        except RegisterValueUnavailable as error:
            return RegisterReading(reference, error=str(error))

    async def _read_current(self, reference: RegisterReference, state: _RegisterState) -> RegisterReading:
        pending = state.reading
        if pending is None or pending[1].done():
            pending = self._start_read(state)
        state.waiters += 1
        try:
            while True:
                revision, task = pending
                try:
                    value = await asyncio.shield(task)
                except Exception as error:
                    if not isinstance(error, RegisterValueUnavailable):
                        LOGGER.debug('Failed to read register %s', reference.name, exc_info=True)
                    reading = _VersionedReading(
                        reference=reference, error=str(error) or type(error).__name__, revision=revision,
                    )
                else:
                    reading = _VersionedReading(reference=reference, value=value, revision=revision)
                self._resolve(reference)
                if revision == state.revision:
                    return reading
                latest = state.reading
                assert latest is not None
                latest_revision, latest_task = latest
                if latest_task is task or (latest_task.done() and latest_revision != state.revision):
                    latest = self._start_read(state)
                pending = latest
        finally:
            state.waiters -= 1
            if state.waiters == 0 and state.reading is not None and state.reading[1].done():
                state.reading = None

    async def read_many(self, references: Iterable[RegisterReference]) -> AsyncGenerator[RegisterReading, None]:
        """
        Yield completed reads independently. Close a partial stream to release its waits.
        """
        pending = {asyncio.create_task(self._read(reference)) for reference in dict.fromkeys(references)}
        try:
            while pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    if task.cancelled():
                        continue
                    reading = task.result()
                    if isinstance(reading, _VersionedReading) and not self.is_current(reading):
                        pending.add(asyncio.create_task(self._read(reading.reference)))
                    else:
                        yield reading
        finally:
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    def retire_connection(self, owner: ConnectionReference) -> None:
        """
        Revoke a connection's catalogue entries before scheduling its close.
        """
        connection = self._connections[owner]
        connection.retired = True
        self._registrations = {name: registration for name, registration in self._registrations.items()
                               if registration.state.connection is not connection}

    async def close_connection(
            self, owner: ConnectionReference, close_transport: Callable[[], Awaitable[None]],
    ) -> None:
        """
        Retire a connection, drain its operations and invoke its transport close once.
        """
        connection = self._connections[owner]
        closing = connection.closing
        if closing is None:
            self.retire_connection(owner)
            closing = asyncio.create_task(self._drain_connection(connection, close_transport))
            connection.closing = closing
        cancelled = False
        while not closing.done():
            try:
                await asyncio.shield(closing)
            except asyncio.CancelledError:
                cancelled = True
        await closing
        if cancelled:
            raise asyncio.CancelledError

    @staticmethod
    async def _drain_connection(connection: _Connection, close_transport: Callable[[], Awaitable[None]]) -> None:
        await asyncio.gather(*connection.operations, return_exceptions=True)
        await close_transport()
