"""
Define the shared battery and inverter policy interfaces.
"""

from abc import ABC, abstractmethod
from collections.abc import Iterable, Mapping
from types import MappingProxyType
from typing import Literal, final

from solala.modes.modes import BatteryMode, FixedLimitInverterMode, InverterMode, SimpleInverterMode
from solala.policies.parameters import Parameter
from solala.registers.types import RegisterValue

# Special policy return value
type NoChange = Literal['NoChange']
NOCHANGE: NoChange = 'NoChange'


class Policy[T](ABC):
    """
    Select a requested mode for the battery or inverter.

    A policy declares its writable parameter registers and the names of its
    required published registers. The control step reads the required registers
    and supplies their values and the previous request to `execute()`.
    """

    def __init__(
            self,
            target: type[T] | tuple[type, ...],
            parameters: Mapping[str, Parameter],
            required_registers: Iterable[str],
    ) -> None:
        """
        Record the accepted modes, parameter registers, and published input names.

        Args:
            target: Accepted mode class or classes.
            parameters: Writable parameters indexed by their unqualified names.
            required_registers: Published register names needed for evaluation.
        """
        self._target = target
        self._parameters = MappingProxyType(dict(parameters))
        self._required_registers = tuple(required_registers)

    @property
    @final
    def target(self) -> type[T] | tuple[type, ...]:
        """
        Return the accepted mode class or classes.
        """
        return self._target

    @property
    @final
    def parameters(self) -> Mapping[str, Parameter]:
        return self._parameters

    @property
    @final
    def required_registers(self) -> tuple[str, ...]:
        """
        Return the register names the control loop must resolve for evaluation.
        """
        return self._required_registers

    @abstractmethod
    def execute(self, register_values: Mapping[str, RegisterValue], previous: T | None) -> T | NoChange:
        """
        Evaluate the policy against the supplied values and configured parameters.

        Args:
            register_values: Values for every required register. The mapping may include extra entries.
            previous: Previous requested mode, or None if no mode has been requested.

        Returns:
            A complete requested mode, or NOCHANGE to keep the previous request.
        """
        ...


class InverterPolicy(Policy[InverterMode], ABC):
    """
    Define a policy that requests a simple inverter mode or a fixed limit.
    """

    def __init__(
            self,
            parameters: Mapping[str, Parameter],
            required_registers: Iterable[str],
    ) -> None:
        super().__init__(
            target=(SimpleInverterMode, FixedLimitInverterMode),
            parameters=parameters,
            required_registers=required_registers,
        )


class BatteryPolicy(Policy[BatteryMode], ABC):
    """
    Define a policy that requests a battery mode.
    """

    def __init__(
            self,
            parameters: Mapping[str, Parameter],
            required_registers: Iterable[str],
    ) -> None:
        super().__init__(
            target=BatteryMode,
            parameters=parameters,
            required_registers=required_registers,
        )
