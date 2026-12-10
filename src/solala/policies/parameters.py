"""
Provide policy parameters as writable registers.
"""

from collections.abc import Iterable
from typing import cast

from solala.registers.register import WritableRegister
from solala.registers.register_constraint import RegisterConstraint
from solala.registers.types import RegisterValue


class Parameter[T: (str, int, float, bool)](WritableRegister):
    """
    Each policy parameter is a writable register, guaranteed not to block on read or write.
    The only failure mode of a parameter is a RegisterTypeError or RegisterConstraintError
    when setting the register.
    """

    def __init__(
            self,
            initial_value: T,
            constraints: Iterable[RegisterConstraint],
            register_type: type[T],
    ) -> None:
        """
        Validate and store the initial parameter value without device I/O.

        Args:
            initial_value: Starting value for the parameter.
            constraints: Register constraints applied in the supplied order.
            register_type: Declared type for register validation.

        Raises:
            RegisterTypeError: The initial value is incompatible with the declared type.
            RegisterConstraintError: A constraint rejects the initial value.
        """
        super().__init__(
            register_type=register_type,
            constraints=constraints,
        )
        self.validate_write(initial_value)
        self._value: T = initial_value

    @property
    def value(self) -> T:
        return self._value

    async def _set(self, value: RegisterValue) -> None:
        """
        Store the value validated by the writable register interface.
        """
        self._value = cast(T, value)

    async def get(self) -> T:
        return self._value


class FloatParameter(Parameter[float]):
    """
    A policy parameter with a float register type.
    """

    def __init__(
            self,
            initial_value: float = 0.0,
            constraints: Iterable[RegisterConstraint] = (),
    ) -> None:
        super().__init__(
            register_type=float,
            constraints=constraints,
            initial_value=initial_value,
        )


class IntParameter(Parameter[int]):
    """
    A policy parameter with an integer register type.
    """

    def __init__(
            self,
            initial_value: int = 0,
            constraints: Iterable[RegisterConstraint] = (),
    ) -> None:
        super().__init__(
            register_type=int,
            constraints=constraints,
            initial_value=initial_value,
        )
