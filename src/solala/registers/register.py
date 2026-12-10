"""
Define asynchronous register reads, validation, and writes.
"""

from __future__ import annotations
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Iterable
from inspect import isawaitable
from typing import final

from solala.registers.errors import ReadOnlyError, RegisterConstraintError, RegisterTypeError
from solala.registers.register_constraint import EnumeratedRegisterConstraint, RegisterConstraint
from solala.registers.types import ALL_REGISTER_TYPES, RegisterType, RegisterValue, check_type, value_okay


class Register(ABC):
    """
    Base class for typed registers that support asynchronous access.

    A register has a fixed value type and may be either writable or read-only.
    Its value may change between reads, and reading may require I/O and fail.
    The caller determines how to handle read and write exceptions.
    """

    def __init__(self, register_type: RegisterType) -> None:
        """
        Initialise the register.

        Args:
            register_type: The type of values held by the register.
        """
        if register_type not in ALL_REGISTER_TYPES:
            raise TypeError(f'Unexpected register type: {register_type!r}')
        self._register_type = register_type

    @property
    @final
    def reg_type(self) -> RegisterType:
        """
        Return the type of values held by the register.
        """
        return self._register_type

    @property
    @final
    def writable(self) -> bool:
        """
        Return whether the register can be written to.
        """
        return isinstance(self, WritableRegister)

    @final
    def as_writable(self) -> WritableRegister:
        """
        If the register can be written to, provide its writable interface.

        Raises:
            ReadOnlyError: If the register is not writable.
        """
        if isinstance(self, WritableRegister):
            return self
        raise ReadOnlyError()

    @abstractmethod
    async def get(self) -> RegisterValue:
        """
        Get the current register value.

        Implementations return a value compatible with the declared type.

        Returns:
            The current register value.

        Raises:
            RegisterValueUnavailable: If no value is available.
        """


class WritableRegister(Register):

    """
    Validate requested values before passing writes to the underlying register implementation.
    """
    def __init__(
            self,
            register_type: RegisterType,
            *,
            constraints: Iterable[RegisterConstraint] = (),
    ) -> None:
        """
        Initialise a writable register with its ordered write constraints.

        Raises:
            TypeError: If a constraint does not support the declared register type.
            ValueError: If more than one enumerated constraint is supplied.
        """
        super().__init__(register_type)
        self._constraints = tuple(constraints)
        for constraint in self._constraints:
            if register_type not in constraint.supported_types:
                raise TypeError(f'Constraint {constraint.description!r} does not support {register_type.__name__} registers')
        if sum(isinstance(constraint, EnumeratedRegisterConstraint) for constraint in self._constraints) > 1:
            raise ValueError('A register can have at most one enumerated constraint')

    @property
    @final
    def constraints(self) -> tuple[RegisterConstraint, ...]:
        """
        Return the constraints in the order they are checked.
        """
        return self._constraints

    @final
    async def set(self, value: RegisterValue) -> None:
        """
        Set the register value.

        Args:
            value: The new value for the register.

        Raises:
            TypeError: If the value is not of the expected type.
            RegisterConstraintError: If a constraint rejects the value.
        """
        self.validate_write(value)
        await self._set(value)

    @final
    def validate_write(self, value: RegisterValue) -> None:
        """
        Check the register type and constraints without performing I/O.
        Raises:
            RegisterTypeError: If the value is not of the expected type.
            RegisterConstraintError: If a constraint rejects the value.
        """
        if not value_okay(value, self.reg_type):
            raise RegisterTypeError(value, self.reg_type)
        for constraint in self.constraints:
            if not constraint.accepts(value):
                raise RegisterConstraintError(value, constraint)

    @abstractmethod
    async def _set(self, value: RegisterValue) -> None:
        """
        Write a value to the register.

        Args:
            value: The value to write.
        """
        ...


class ConstantRegister(Register):
    """
    A register with a constant value.

    The value is set when the register is created and cannot be changed.
    """

    def __init__(self, value: RegisterValue, register_type: RegisterType | None = None) -> None:
        """
        Initialise the register with its constant value.

        Args:
            value: The value returned whenever the register is read.
            register_type: The register value type. If omitted, it is inferred
                from the given value.
        """
        if register_type is None:
            register_type: RegisterType = check_type(type(value))
        elif not value_okay(value, register_type):
            raise TypeError(f'Expected {register_type}, got {type(value)}')

        super().__init__(register_type)
        self._value = value

    async def get(self) -> RegisterValue:
        return self._value


class CallRegister(Register):
    """
    A read-only register backed by a synchronous or asynchronous callable.

    The callable is called on each read, and awaitable results are awaited.

    Note that the return type of the callable is checked and a TypeError
    is raised if not compatible with the declared register type.
    """

    def __init__(
            self,
            f: Callable[[], RegisterValue | Awaitable[RegisterValue]],
            register_type: RegisterType,
    ) -> None:
        """
        Initialise the register.

        Args:
            f: The function called whenever the register is read.
            register_type: The declared type of values returned by the reader.
        """
        super().__init__(register_type)
        self._f = f

    async def get(self) -> RegisterValue:
        result = self._f()
        value = await result if isawaitable(result) else result
        if not value_okay(value, self.reg_type):
            raise TypeError(f'Expected {self.reg_type}, got {type(value)}')
        return value
