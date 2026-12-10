"""
Publish register metadata and manage in-flight operations by connection.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Iterable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager, nullcontext
from dataclasses import dataclass, field
from weakref import WeakValueDictionary

from solala.control.control_health import ControlHealth
from solala.control.delegate_timeouts import DelegateTimeouts
from solala.control.delegate_transactions import DelegateTransactions
from solala.logger import LOGGER
from solala.registers.errors import RegisterValueUnavailable, RegisterWriteError
from solala.registers.register import Register, WritableRegister
from solala.registers.register_bank import RegisterBank
from solala.registers.register_bank_access import CatalogEntry, RegisterBankAccess, RegisterReading, RegisterReference
from solala.registers.types import RegisterValue
from solala.runtime.request_deadline import RequestDeadline, RequestTimeout


type _Operation = asyncio.Task[RegisterValue] | asyncio.Task[None]


class ManagedRegisterConnection:
    """
    Own register admission and operations for one connection.
    """

    def __init__(
            self,
            bank: BankManager,
            display_name: str,
            *,
            requests_allowed: Callable[[], bool] | None = None,
            health: ControlHealth | None = None,
    ) -> None:
        """
        Create an open register connection with an optional owner admission policy.
        """
        self._bank: BankManager | None = bank
        self._requests_allowed = requests_allowed
        self._timeouts = DelegateTimeouts(display_name, health)
        self.retired = False
        self._transactions = DelegateTransactions(display_name)
        self._operations: set[_Operation] = set()
        self._revoked: asyncio.Future[None] | None = None

    def belongs_to(self, bank: BankManager) -> bool:
        """
        Check whether the connection is still associated with this bank.
        """
        return self._bank is bank

    def begin_drain(self) -> None:
        """
        Revoke register admission and remove this connection's catalogue entries.
        """
        if not self.retired:
            self.retired = True
            self._timeouts.retire()
            if self._revoked is not None:
                self._revoked.set_result(None)
            self._transactions.begin_drain()
            self._cancel_operations()
            if self._bank is not None:
                self._bank.unpublish_connection(self)

    def revoke_admission(self) -> bool:
        """
        Withdraw register access and report whether accepted work has already drained.
        """
        self.begin_drain()
        return not self._transactions.active

    @property
    def in_transaction(self) -> bool:
        """
        Check whether this context may continue the active transaction.
        """
        return self._transactions.current

    def is_queued(self, task: asyncio.Task[object]) -> bool:
        """
        Check whether an operation is still waiting for a transaction turn.
        """
        return self._transactions.is_queued(task)

    def require_request_admission(self) -> None:
        """
        Reject a new transaction or result delivery after access is closed.
        """
        if self.retired:
            raise asyncio.CancelledError('Register connection is retiring')
        if self._requests_allowed is not None and not self._requests_allowed():
            raise asyncio.CancelledError('Configuration cut-off reached')

    def accept_request(self, operation: str) -> RequestDeadline:
        """
        Start the deadline before a request waits for a transaction turn.
        """
        self.require_request_admission()
        return self._timeouts.accept(operation)

    @asynccontextmanager
    async def transaction(self, deadline: RequestDeadline | None = None) -> AsyncIterator[None]:
        """
        Hold the delegate transaction turn through any outstanding register I/O.

        Helpers can reuse the active turn while admission is open. The outer
        owner keeps the turn until issued child operations have stopped.
        """
        if self.retired:
            raise asyncio.CancelledError('Register connection is retiring')
        if self.in_transaction:
            yield
            return
        self.require_request_admission()
        async with self._transactions.turn():
            self.require_request_admission()
            with deadline.running() if deadline is not None else nullcontext():
                try:
                    yield
                finally:
                    await self._finish_operations()

    async def run[Result](
            self,
            operation: Callable[[], Awaitable[Result]],
            *,
            name: str = 'delegate request',
    ) -> Result:
        """
        Run a delegate operation as one transaction with a separate caller wait.

        Keep the transaction alive through resource release if retirement
        ends the caller's wait first.
        """
        if self.in_transaction:
            async with self.transaction():
                result = await operation()
            self.require_request_admission()
            return result

        deadline = self.accept_request(name)

        async def execute() -> Result:
            """
            Own the transaction until the operation and its issued I/O stop.
            """
            async with self.transaction(deadline):
                return await operation()

        worker = deadline.start_worker(execute())
        worker.add_done_callback(self._observe_operation)
        try:
            return await self.wait_for_result(worker, deadline)
        except asyncio.CancelledError:
            if not self.retired and not worker.done() and not worker.cancelling():
                worker.cancel()
            raise

    async def wait_for_result[Result](
            self,
            worker: asyncio.Task[Result],
            deadline: RequestDeadline | None = None,
    ) -> Result:
        """
        End the wait at retirement or expiry while the worker retains its turn.
        """
        self.require_request_admission()
        if self._revoked is None:
            self._revoked = asyncio.get_running_loop().create_future()
        waits = (worker, self._revoked) if deadline is None else (worker, self._revoked, deadline.expiry)
        await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
        self.require_request_admission()
        if deadline is not None:
            try:
                deadline.check()
            except RequestTimeout as error:
                if error.queued and not worker.done() and not worker.cancelling():
                    worker.cancel()
                raise
        return worker.result()

    async def _finish_operations(self) -> None:
        """
        Keep the transaction active until any issued child operations have stopped.
        """
        cancelled = False
        while True:
            running = tuple(task for task in self._operations if not task.done())
            if not running:
                break
            try:
                await asyncio.wait(running)
            except asyncio.CancelledError:
                cancelled = True
        if cancelled:
            raise asyncio.CancelledError

    async def wait_drained(self) -> None:
        """
        Wait for admitted operations independently of waiter cancellation.
        """
        await self._transactions.wait_drained()

    def cancel_cleanup(self) -> None:
        """
        Request cancellation of this connection's unfinished register operations.
        """
        self._transactions.cancel_cleanup()
        self._cancel_operations()

    def _cancel_operations(self) -> None:
        """
        Request cancellation of child I/O while retaining it until it stops.
        """
        for operation in self._operations:
            if not operation.done() and not operation.cancelling():
                operation.cancel()

    async def close(self) -> None:
        """
        Release the bank association after the connection has drained.

        Raises:
            RuntimeError: If admission is open or register operations are still active.
        """
        if not self.retired or self._transactions.active:
            raise RuntimeError('Register connection must drain before close')
        self._bank = None

    def track(self, task: _Operation) -> None:
        """
        Keep child I/O in the active transaction and retrieve any unobserved exception.
        """
        if self.in_transaction:
            self._operations.add(task)

        task.add_done_callback(self._operation_finished)

    def _operation_finished(self, task: _Operation) -> None:
        """
        Remove finished child I/O and retrieve any unobserved exception.
        """
        self._operations.discard(task)
        self._observe_operation(task)

    @staticmethod
    def _observe_operation[Result](task: asyncio.Task[Result]) -> None:
        """
        Retrieve any exception when a waiter has already left.
        """
        if not task.cancelled():
            task.exception()


@dataclass
class _RegisterState:
    """
    Track shared reads and write revisions for one register and its aliases.
    """

    register: Register
    connection: ManagedRegisterConnection
    revision: int = 0
    waiters: int = 0
    reading: tuple[int, asyncio.Task[RegisterValue], RequestDeadline | None] | None = None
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

    def __init__(self, *, accept_writes: Callable[[], bool] | None = None) -> None:
        """
        Create a register bank with an optional application write-admission check.
        """
        self._accept_writes = accept_writes
        self._system = ManagedRegisterConnection(self, 'system registers')
        self._states: WeakValueDictionary[int, _RegisterState] = WeakValueDictionary()
        self._registrations: dict[str, _Registration] = {}

    def open_connection(
            self,
            display_name: str,
            *,
            requests_allowed: Callable[[], bool] | None = None,
            health: ControlHealth | None = None,
    ) -> ManagedRegisterConnection:
        """
        Create a register connection with the delegate owner's admission policy.
        """
        return ManagedRegisterConnection(self, display_name, requests_allowed=requests_allowed, health=health)

    def publish(
            self,
            bank: RegisterBank,
            *,
            owners: Mapping[str, ManagedRegisterConnection] | None = None,
            check_publication: Callable[[], None] | None = None,
    ) -> None:
        """
        Replace the live register catalogue and associate delegate entries with their connections.

        Specify an owner for at least one name of every delegate register.
        Aliases of the same register inherit that owner. Unowned registers use
        the system scope. References survive unchanged names and instances.

        Args:
            bank: Register definitions for the replacement catalogue.
            owners: Managed connections that own delegate register entries.
            check_publication: Optional admission check after metadata preparation
                and immediately before publication. An exception discards the candidate.
        """
        connections: dict[int, ManagedRegisterConnection] = {}
        for name, connection in (owners or {}).items():
            if not connection.belongs_to(self) or connection.retired:
                raise ValueError(f'Cannot publish {name!r} for an inactive connection')
            key = id(bank[name])
            if connections.setdefault(key, connection) is not connection:
                raise ValueError(f'Conflicting connection owners for {name!r}')

        registrations: dict[str, _Registration] = {}
        new_states: dict[int, _RegisterState] = {}
        for name, register in bank.items():
            key = id(register)
            connection = connections.get(key, self._system)
            state = self._states.get(key) or new_states.get(key)
            if state is None:
                state = _RegisterState(register, connection)
                new_states[key] = state
            elif state.connection is not connection:
                raise ValueError(f'Register {name!r} already belongs to another connection')
            previous = self._registrations.get(name)
            if previous is not None and previous.state is state:
                registrations[name] = previous
            else:
                constraints = register.constraints if isinstance(register, WritableRegister) else ()
                entry = CatalogEntry(RegisterReference(name), register.reg_type, register.writable, constraints)
                registrations[name] = _Registration(entry, state)
        if check_publication is not None:
            check_publication()
        self._registrations = registrations
        self._states.update(new_states)

    def catalog(self) -> tuple[CatalogEntry, ...]:
        """
        Return the currently published metadata without exposing live registers.
        """
        return tuple(registration.entry for registration in self._registrations.values())

    def _resolve(self, reference: RegisterReference) -> _RegisterState:
        registration = self._registrations.get(reference.name)
        if registration is not None and registration.entry.reference is reference:
            return registration.state
        raise RegisterValueUnavailable('Register is no longer available')

    def transaction(self, reference: RegisterReference) -> AbstractAsyncContextManager[None]:
        """
        Reserve exclusive access to the delegate connection for a series of operations.

        Use references from that connection and finish using them before exiting.
        Open a transaction while client writes are admitted. Retirement
        cancels queued and active requests and retains issued I/O through release.
        """
        return self._register_transaction(reference)

    @asynccontextmanager
    async def _register_transaction(self, reference: RegisterReference) -> AsyncIterator[None]:
        """
        Check application admission and reserve the reference's delegate turn.
        """
        connection = self._resolve(reference).connection
        if connection is self._system:
            raise RegisterValueUnavailable('System registers do not have a delegate transaction')
        admitted = connection.in_transaction
        if not admitted:
            self._require_write_admission()
        if admitted:
            async with connection.transaction():
                self._resolve(reference)
                yield
            return
        deadline = connection.accept_request('register transaction')
        try:
            async with asyncio.timeout_at(deadline.at), connection.transaction(deadline):
                self._require_write_admission()
                self._resolve(reference)
                yield
        except TimeoutError:
            deadline.check()
            raise
        finally:
            deadline.close()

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
        if not state.connection.in_transaction:
            self._require_write_admission()
        register = state.register.as_writable()
        if state.connection is not self._system:
            await self._write_device(reference, state, register, value)
            return
        await state.write_lock.acquire()
        try:
            self._resolve(reference)
            task = asyncio.create_task(self._write_value(reference, state, register, value))
        except BaseException:
            state.write_lock.release()
            raise

        def release_write_turn(_: asyncio.Task[None]) -> None:
            """
            Release the reservation even if the write task never starts.
            """
            state.write_lock.release()

        task.add_done_callback(release_write_turn)
        state.connection.track(task)
        await asyncio.shield(task)

    async def _write_device(
            self,
            reference: RegisterReference,
            state: _RegisterState,
            register: WritableRegister,
            value: RegisterValue,
    ) -> None:
        """
        Withdraw a queued device write on cancellation and leave issued I/O to finish.

        Treat an execution timeout as an unconfirmed write. Invalidate earlier
        readings before reporting it so callers can request a fresh readback.
        """
        connection = state.connection
        admitted = connection.in_transaction
        deadline = None if admitted else connection.accept_request('register write')
        write_revision: int | None = None

        async def write() -> None:
            """
            Run this write in the existing turn or obtain its own turn.
            """
            nonlocal write_revision
            async with connection.transaction(deadline):
                if not admitted:
                    self._require_write_admission()
                write_revision = state.revision
                await self._write_value(reference, state, register, value)

        task = asyncio.create_task(write()) if deadline is None else deadline.start_worker(write())
        connection.track(task)
        try:
            await connection.wait_for_result(task, deadline)
        except RequestTimeout as timeout:
            if timeout.queued or write_revision is None:
                raise
            if state.revision == write_revision:
                state.revision += 1
            raise RegisterWriteError('Register write timed out and its outcome is unconfirmed') from timeout
        except asyncio.CancelledError:
            if write_revision is None and not task.done() and not task.cancelling():
                task.cancel()
            raise

    def _require_write_admission(self) -> None:
        if self._accept_writes is not None and not self._accept_writes():
            raise RegisterValueUnavailable('Register writes are unavailable during startup or shutdown')

    async def _write_value(
            self,
            reference: RegisterReference,
            state: _RegisterState,
            register: WritableRegister,
            value: RegisterValue,
    ) -> None:
        """
        Revalidate the current reference and invalidate older readings if the write may have taken effect.
        """
        try:
            if state.connection is self._system:
                self._require_write_admission()
            self._resolve(reference)
            await register.set(value)
        except RegisterWriteError:
            state.revision += 1
            raise
        else:
            state.revision += 1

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

    def _start_read(
            self,
            reference: RegisterReference,
            state: _RegisterState,
    ) -> tuple[int, asyncio.Task[RegisterValue], RequestDeadline | None]:
        """
        Start one shared read and retain its original deadline for later waiters.
        """
        deadline = None if state.connection is self._system else state.connection.accept_request('register read')

        async def read() -> RegisterValue:
            """
            Take a device transaction turn and recheck the registration before I/O.
            """
            async with state.connection.transaction(deadline):
                self._resolve(reference)
                return await state.register.get()

        task = asyncio.create_task(state.register.get()) if deadline is None else deadline.start_worker(read())
        state.connection.track(task)
        pending = (state.revision, task, deadline)
        state.reading = pending

        def clear(_: asyncio.Task[RegisterValue]) -> None:
            if state.reading is pending and state.waiters == 0:
                state.reading = None

        task.add_done_callback(clear)
        return pending

    async def _read(self, reference: RegisterReference) -> RegisterReading:
        try:
            state = self._resolve(reference)
            if state.connection.in_transaction:
                return await self._read_in_transaction(reference, state)
            return await self._read_current(reference, state)
        except RegisterValueUnavailable as error:
            return RegisterReading(reference, error=str(error))

    async def _read_current(self, reference: RegisterReference, state: _RegisterState) -> RegisterReading:
        """
        Join the shared read and retry if a write supersedes the result before it is returned.
        """
        pending = state.reading
        if pending is None or pending[1].done():
            pending = self._start_read(reference, state)
        state.waiters += 1
        try:
            while True:
                revision, task, deadline = pending
                try:
                    if state.connection is self._system:
                        value = await asyncio.shield(task)
                    else:
                        value = await state.connection.wait_for_result(task, deadline)
                except Exception as error:
                    if not isinstance(error, (RegisterValueUnavailable, RequestTimeout)):
                        LOGGER.debug(f'Failed to read register {reference.name}', exc_info=True)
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
                latest_revision, latest_task, _ = latest
                if latest_task is task or (latest_task.done() and latest_revision != state.revision):
                    latest = self._start_read(reference, state)
                pending = latest
        finally:
            state.waiters -= 1
            if state.waiters == 0 and state.reading is not None:
                pending_task = state.reading[1]
                if state.connection.is_queued(pending_task):
                    if not pending_task.cancelling():
                        pending_task.cancel()
                    state.reading = None
                elif pending_task.done():
                    state.reading = None

    @staticmethod
    async def _read_in_transaction(reference: RegisterReference, state: _RegisterState) -> RegisterReading:
        """
        Read within the active turn without joining a read from another transaction.
        """
        revision = state.revision
        state.connection.require_request_admission()
        task = asyncio.create_task(state.register.get())
        state.connection.track(task)
        try:
            value = await state.connection.wait_for_result(task)
        except Exception as error:
            return _VersionedReading(
                reference=reference, revision=revision, error=str(error) or type(error).__name__,
            )
        return _VersionedReading(reference=reference, revision=revision, value=value)

    async def read_many(self, references: Iterable[RegisterReference]) -> AsyncGenerator[RegisterReading, None]:
        """
        Yield completed reads after rechecking admission and revision at delivery.

        Close a partial stream to release its waits.
        """
        pending = {asyncio.create_task(self._read(reference)) for reference in dict.fromkeys(references)}
        try:
            while pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    if task.cancelled():
                        continue
                    reading = task.result()
                    if isinstance(reading, _VersionedReading):
                        try:
                            current = self._resolve(reading.reference)
                            current.connection.require_request_admission()
                        except asyncio.CancelledError:
                            continue
                        except RegisterValueUnavailable:
                            current = None
                        if current is None or reading.revision != current.revision:
                            pending.add(asyncio.create_task(self._read(reading.reference)))
                            continue
                    yield reading
        finally:
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    def unpublish_connection(self, connection: ManagedRegisterConnection) -> None:
        """
        Remove a retired connection's entries from the catalogue.
        """
        self._registrations = {
            name: registration for name, registration in self._registrations.items()
            if registration.state.connection is not connection
        }
