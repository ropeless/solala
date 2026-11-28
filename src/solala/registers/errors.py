from solala.registers.register_constraint import RegisterConstraint
from solala.registers.types import RegisterValue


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


class RegisterConstraintError(ValueError):
    """
    Report the proposed value and the constraint that rejected it.
    """

    def __init__(self, value: RegisterValue, constraint: RegisterConstraint) -> None:
        self.value = value
        self.constraint = constraint
        super().__init__(f'Rejected {value!r}: {constraint.description}')
