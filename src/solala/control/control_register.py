"""
Expose control settings as writable registers that submit configuration updates.
"""

from collections.abc import Awaitable, Callable
from functools import partial
from typing import cast

from solala.control.control_settings import ControlSettings, ControlUpdate
from solala.control.control_mode import ControlMode, format_mode
from solala.control.register_manager import CONTROL_STATUS_REGISTER_PREFIX
from solala.modes.modes import BatteryMode, InverterMode
from solala.policies.standard_portfolio import build_battery_portfolio, build_inverter_portfolio
from solala.registers.register import CallRegister, Register, WritableRegister
from solala.registers.register_bank import RegisterBank
from solala.registers.register_constraint import RegisterConstraint, enum_strings
from solala.registers.types import RegisterType, RegisterValue, value_okay


class _ControlRegister(WritableRegister):
    """
    Read the current control status and submit requests to ControlSettings.
    """

    def __init__(
            self,
            controls: ControlSettings,
            read: Callable[[ControlMode], RegisterValue],
            write: Callable[[RegisterValue], Awaitable[None]],
            register_type: RegisterType,
            constraints: RegisterConstraint | tuple[RegisterConstraint, ...],
    ) -> None:
        super().__init__(register_type, constraints=constraints if isinstance(constraints, tuple) else (constraints,))
        self._controls = controls
        self._read = read
        self._write = write

    async def get(self) -> RegisterValue:
        value = self._read(await self._controls.status_snapshot())
        if not value_okay(value, self.reg_type):
            raise TypeError(f'Expected {self.reg_type}, got {type(value)}')
        return value

    async def _set(self, value: RegisterValue) -> None:
        await self._write(value)


def build_control_registers(
        controls: ControlSettings,
        *,
        read_believed_modes: Callable[[], tuple[BatteryMode | None, InverterMode | None]],
) -> RegisterBank:
    """
    Bind control registers to the believed modes and the settings service.

    Use the names and constraints from each portfolio's parameter catalogue.
    """
    register = partial(_ControlRegister, controls)
    battery = build_battery_portfolio()
    inverter = build_inverter_portfolio()

    def read_battery_mode() -> str:
        return format_mode(read_believed_modes()[0])

    def read_inverter_mode() -> str:
        return format_mode(read_believed_modes()[1])

    prefix = CONTROL_STATUS_REGISTER_PREFIX
    entries: dict[str, Register] = {
        f'{prefix}battery/policy': register(
            lambda mode: mode.battery_policy,
            lambda value: controls.update(ControlUpdate(battery_policy=cast(str, value))),
            str, enum_strings(*battery),
        ),
        f'{prefix}battery/mode': CallRegister(read_battery_mode, str),
        f'{prefix}inverter/policy': register(
            lambda mode: mode.inverter_policy,
            lambda value: controls.update(ControlUpdate(inverter_policy=cast(str, value))),
            str, enum_strings(*inverter),
        ),
        f'{prefix}inverter/mode': CallRegister(read_inverter_mode, str),
    }

    async def write_parameter(field: str, value: RegisterValue) -> None:
        await controls.update(ControlUpdate(**{field: cast(float, value)}))

    for portfolio in (battery, inverter):
        for name, parameter in portfolio.parameters.items():
            path = f'{prefix}parameter/{name}'
            if path in entries:
                raise ValueError(f'Duplicate control register: {path}')
            entries[path] = register(
                lambda mode, field=name: getattr(mode, field),
                partial(write_parameter, name), parameter.reg_type, parameter.constraints,
            )
    return RegisterBank(entries)
