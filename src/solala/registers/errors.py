"""
Describe validation, availability, and write failures for managed registers.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from solala.registers.register_constraint import RegisterConstraint
    from solala.registers.types import RegisterType, RegisterValue


class ReadOnlyError(AttributeError):
    """
    Raised when attempting to write to a read-only register.
    """

    def __init__(self) -> None:
        super().__init__('Register not writable')


class RegisterValueUnavailable(RuntimeError):
    """
    Indicate that a register has no value available for this read.
    """


class RegisterTypeError(TypeError):
    """
    Report a write value incompatible with the register's declared type.
    """

    def __init__(self, value: object, reg_type: RegisterType) -> None:
        """
        Keep the rejected value and the expected type with the error.

        Args:
            value: Value supplied for the register write.
            reg_type: Type declared by the register.
        """
        self.value = value
        self.reg_type = reg_type
        message = f'Register value {value!r} is not of type {reg_type!r}'
        super().__init__(message)


class RegisterWriteError(RuntimeError):
    """
    Report an unsuccessful or unconfirmed write with operation diagnostics.
    """

    def __init__(self, message: str, diagnostics: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.diagnostics = diagnostics


class RegisterConstraintError(ValueError):
    """
    Report the proposed value and the constraint that rejected it.
    """

    def __init__(self, value: RegisterValue, constraint: RegisterConstraint) -> None:
        self.value = value
        self.constraint = constraint
        super().__init__(f'Rejected {value!r}: {constraint.description}')
