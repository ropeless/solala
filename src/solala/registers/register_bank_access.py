"""
Access a managed register bank through catalogue entries and read or write operations.

Registers may be backed by networked devices. This interface manages
pending operations and keeps results tied to the register they came from.

- Slow reads. The GUI asks for a batch and receives each result as it
  becomes available. BankManager shares one in-flight read per register
  instance across batches, aliases, and tabs. A cancelled batch stops
  waiting while a later batch can join the same read.
- Stale connections. Before starting I/O, BankManager resolves the entry
  and checks that the connection can still accept operations. The connection
  owner retires access before closing and waits for operations already
  underway. A dialog opened before a reconnect cannot write to the replacement
  device under the same name.
- Stale readings. Successful and unconfirmed managed writes invalidate
  earlier readings of that register. If a write supersedes a result before
  it is yielded, the batch obtains a fresh reading. A result can still be
  superseded after it is yielded.

Example:
    Look up a writable boolean register, read its current value, submit a
    chosen value, and read it again. The caller supplies the bank and the
    desired switch state. Validation and write errors propagate to the caller.

    ```python
    from contextlib import aclosing

    from solala.registers.register_bank_access import RegisterBankAccess, RegisterReading

    async def set_switch(
        access: RegisterBankAccess, name: str, on: bool,
    ) -> tuple[RegisterReading | None, RegisterReading | None]:
        # Find the catalog reference for the named register.
        reference = next((entry.reference for entry in access.catalog()
                          if entry.reference.name == name), None)
        if reference is None:
            raise ValueError(f'Unknown register {name!r}')

        async def read_current() -> RegisterReading | None:
            # Close the stream after taking one result.
            async with aclosing(access.read_many((reference,))) as readings:
                reading = await anext(readings, None)
                # A write or disconnect may have superseded the result.
                return reading if reading is not None and access.is_current(reading) else None

        # Read the value before writing.
        before = await read_current()
        # Validate the proposed value without device I/O.
        access.validate_write(reference, on)
        # Submit the write using the same reference.
        await access.write(reference, on)
        # Read again after the write.
        return before, await read_current()
    ```
"""

from collections.abc import AsyncGenerator, Iterable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Protocol

from solala.registers.register_constraint import RegisterConstraint
from solala.registers.types import RegisterType, RegisterValue


@dataclass(frozen=True, eq=False)
class RegisterReference:
    """
    Identify a register in a catalogue for the lifetime of its registration.

    Two RegisterReference objects compare equal only when they are the same
    object, even when their names match. Pass back the original reference
    object when requesting an operation so a replacement under the same
    name remains distinct.
    """

    name: str


@dataclass(frozen=True)
class CatalogEntry:
    """
    Describe a published register and its declared write constraints.

    Use `validate_write()` to check a proposed value for the current entry.
    """

    reference: RegisterReference
    register_type: RegisterType
    writable: bool
    constraints: tuple[RegisterConstraint, ...]


@dataclass(frozen=True)
class RegisterReading:
    """
    Report the outcome of one managed read as an immutable snapshot.

    The reference identifies the exact registration that was requested.
    A successful reading has a typed `value` and no `error`. An unsuccessful
    reading has `value` set to `None` and an error message.

    Use `RegisterBankAccess.is_current()` to check whether a successful or
    unconfirmed managed write or a change in registration superseded the
    result.
    """

    reference: RegisterReference
    value: RegisterValue | None = None
    error: str | None = None


class RegisterBankAccess(Protocol):
    """
    Define the register operations exposed to clients of a managed bank of registers.

    The catalog is a metadata snapshot. Each entry supplies a name, declared
    type, writability, and the original register constraints in order.
    Pass the entry's opaque reference back to this bank. A reference stays
    valid while the same register instance and connection are continuously
    published under that name. Refresh the catalog if the reference expires.

    Batch reads yield each result as it completes, in no guaranteed order.
    A reading contains either a value or an error for its entry. Concurrent
    batches and aliases share one in-flight read per register instance.
    Cancel the iteration or close a partially consumed stream to release
    the caller's waits. A shared device read can continue and be joined by
    another caller. Call `is_current()` before displaying a result that
    might have been superseded by a write, replacement, or disconnect.
    Clients own filtering, refresh timing, and display state.

    Write validation accepts a typed value and checks the current entry,
    declared type, and constraints without device I/O. `write()` checks the
    reference and validates again before I/O. It raises
    `RegisterValueUnavailable` for an expired entry, `ReadOnlyError` for a
    read-only entry, and `RegisterWriteError` with diagnostics when the
    register reports an unconfirmed write. Successful and unconfirmed
    managed writes invalidate readings that started earlier. Cancelling the
    wait for an issued write can leave the operation running, so cancellation
    alone gives no indication of whether the device applied it.

    Connection owners retire entries and drain in-flight operations before
    closing the transport. Clients use this protocol on the owning asyncio
    event loop. A reference identifies a registration, so it cannot detect
    another client changing a live register between reading and writing it.
    """

    def catalog(self) -> tuple[CatalogEntry, ...]:
        """
        Return metadata for the current register entries.
        """
        ...

    def transaction(self, reference: RegisterReference) -> AbstractAsyncContextManager[None]:
        """
        Reserve one delegate connection for a series of managed register operations.

        Start while client writes are admitted. Use only references for that
        connection and await the operations before leaving the context.

        Retirement cancels queued and active transactions. The connection
        owner retains issued work until the work releases the connection.
        """
        ...

    def read_many(self, references: Iterable[RegisterReference]) -> AsyncGenerator[RegisterReading, None]:
        """
        Stream readings as they become available.

        Cancelling iteration releases this batch's pending waits and
        propagates cancellation. If stopping early, close the generator
        with `aclose()` or use `contextlib.aclosing()` so the same cleanup
        runs on an early return or break. Underlying reads already started
        remain in flight and can be shared by other batches.

        If a successful or unconfirmed managed write supersedes a result
        before it is yielded, the batch obtains a fresh reading for the same
        reference.
        If the reference expires, the batch yields an unavailable outcome
        for that reference. A yielded result can later become stale. Pass
        it to `is_current()` to check whether it remains current.

        Args:
            references: Catalog references to read. Repeated references are
                included once per batch.

        Yields:
            The value or read error for each requested registration.
        """
        ...

    def is_current(self, reading: RegisterReading) -> bool:
        """
        Check whether the supplied reading still matches its registration and write state.

        Return `False` if the bank did not produce the supplied reading from
        a register read, if its entry was removed or replaced, if its
        connection was retired, or if a successful or unconfirmed managed
        write superseded it. A read error can still be current if the
        registration and write state are unchanged.
        """
        ...

    def validate_write(self, reference: RegisterReference, value: RegisterValue) -> None:
        """
        Validate a proposed write without device I/O.

        Resolve the reference to the currently published register and check
        that it is writable. Check the typed value against the register's
        declared type, then evaluate its constraints in order. This method
        does not parse or coerce input. An integer register rejects `'25'`
        and `True`, while a float register accepts either `25` or `25.0`.

        Args:
            reference: The original reference returned by the catalog.
            value: The already-typed value to check.

        Raises:
            RegisterValueUnavailable: If the reference is no longer current.
            ReadOnlyError: If the register is read-only.
            TypeError: If the value is incompatible with the declared type.
            RegisterConstraintError: If a constraint rejects the value. The
                exception contains the value and the first failed constraint.
        """
        ...

    async def write(self, reference: RegisterReference, value: RegisterValue) -> None:
        """
        Write a value to the current register entry.

        Recheck the reference and validate the value before device I/O, even
        if the caller already ran `validate_write()`. Successful and
        unconfirmed writes invalidate readings that began earlier. Once the
        write task has started, cancelling the caller's wait can leave the write
        running. A failed or unconfirmed write may have reached the device.

        Args:
            reference: The original reference returned by the catalog.
            value: The already-typed value to write.

        Raises:
            RegisterValueUnavailable: If the reference expires before the
                write begins.
            ReadOnlyError: If the register is read-only.
            TypeError: If the value is incompatible with the declared type.
            RegisterConstraintError: If a constraint rejects the value.
            RegisterWriteError: If the register reports an unsuccessful or
                unconfirmed write. The exception carries any diagnostics.
            asyncio.CancelledError: If the caller's wait is cancelled.

        Other errors raised by the underlying register propagate to the caller.
        """
        ...
