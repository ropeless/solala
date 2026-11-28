from collections.abc import Awaitable, Callable
from functools import partial
from typing import cast

from solala.control.control_settings import ControlSettings, ControlUpdate, is_finite_price
from solala.control.control_mode import BatteryMode, BatteryPolicy, ControlMode, InverterMode, InverterPolicy
from solala.registers.register import WritableRegister
from solala.registers.register_bank import RegisterBank
from solala.registers.register_constraint import PERCENTAGE, RegisterConstraint, enum_strings
from solala.registers.types import NUMERIC_REGISTER_TYPES, RegisterType, RegisterValue, value_okay


_FINITE_PRICE = RegisterConstraint(
    description='Finite price',
    accepts=lambda value: is_finite_price(cast(float, value)),
    supported_types=NUMERIC_REGISTER_TYPES,
)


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
            constraint: RegisterConstraint,
    ) -> None:
        super().__init__(register_type, constraints=(constraint,))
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


def build_control_registers(controls: ControlSettings) -> RegisterBank:
    """
    Bind the battery, inverter, and parameter registers to the settings service.
    """
    register = partial(_ControlRegister, controls)
    return RegisterBank({
        'status/battery/mode': register(
            lambda mode: mode.battery_mode.name,
            lambda value: controls.request_battery_mode(BatteryMode[cast(str, value)]),
            str, enum_strings(*(mode.name for mode in BatteryMode if mode is not BatteryMode.UNKNOWN)),
        ),
        'status/battery/policy': register(
            lambda mode: mode.battery_policy.name,
            lambda value: controls.update(ControlUpdate(battery_policy=BatteryPolicy[cast(str, value)])),
            str, enum_strings(*(policy.name for policy in BatteryPolicy)),
        ),
        'status/inverter/mode': register(
            lambda mode: mode.inverter_mode.name,
            lambda value: controls.request_inverter_mode(InverterMode[cast(str, value)]),
            str, enum_strings(*(mode.name for mode in InverterMode if mode is not InverterMode.UNKNOWN)),
        ),
        'status/inverter/policy': register(
            lambda mode: mode.inverter_policy.name,
            lambda value: controls.update(ControlUpdate(inverter_policy=InverterPolicy[cast(str, value)])),
            str, enum_strings(*(policy.name for policy in InverterPolicy)),
        ),
        'status/parameter/fixed_limit_pct': register(
            lambda mode: mode.fixed_limit_pct,
            lambda value: controls.update(ControlUpdate(fixed_limit_pct=cast(float, value))),
            float, PERCENTAGE,
        ),
        'status/parameter/start_charge_price_threshold': register(
            lambda mode: mode.start_charge_price_threshold,
            lambda value: controls.update(ControlUpdate(start_charge_price_threshold=cast(float, value))),
            float, _FINITE_PRICE,
        ),
        'status/parameter/stop_charge_price_threshold': register(
            lambda mode: mode.stop_charge_price_threshold,
            lambda value: controls.update(ControlUpdate(stop_charge_price_threshold=cast(float, value))),
            float, _FINITE_PRICE,
        ),
        'status/parameter/enable_export_price_threshold': register(
            lambda mode: mode.enable_export_price_threshold,
            lambda value: controls.update(ControlUpdate(enable_export_price_threshold=cast(float, value))),
            float, _FINITE_PRICE,
        ),
        'status/parameter/disable_export_price_threshold': register(
            lambda mode: mode.disable_export_price_threshold,
            lambda value: controls.update(ControlUpdate(disable_export_price_threshold=cast(float, value))),
            float, _FINITE_PRICE,
        ),
    })
