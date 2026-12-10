"""
Represent Solala's active battery and inverter settings for the runtime and UI.
"""

import copy
from dataclasses import dataclass
from typing import Self

from solala.constants import DEFAULT_DISABLE_FEED_IN_PRICE_THRESHOLD, DEFAULT_ENABLE_FEED_IN_PRICE_THRESHOLD, \
    DEFAULT_START_CHARGE_PRICE_THRESHOLD, DEFAULT_STOP_CHARGE_PRICE_THRESHOLD, DEFAULT_FIXED_LIMIT_PCT
from solala.modes.modes import BatteryMode, FixedLimitInverterMode, InverterMode
from solala.utils.json_extras import JSONDict


@dataclass
class ControlMode:
    """
    Carry operating modes, policies, and associated policy parameters.

    Configuration and policy evaluation use the requested modes. Completed
    command and operator status snapshots use the believed modes.

    Attributes:
        battery_mode: Battery operating mode in this snapshot.
        inverter_mode: Inverter operating mode in this snapshot.
        battery_policy: Policy governing automatic battery mode selection.
        inverter_policy: Policy governing automatic inverter mode selection.
        fixed_limit_pct: Fixed inverter output limit as a percentage of rated power.
        disable_export_price_threshold: Feed-in price below which export is disabled.
        enable_export_price_threshold: Feed-in price above which export is re-enabled.
        start_charge_price_threshold: Buy price below which forced charging starts.
        stop_charge_price_threshold: Buy price above which forced charging stops.
    """
    battery_mode: BatteryMode | None = None
    inverter_mode: InverterMode | None = None
    battery_policy: str = 'IDLE'
    inverter_policy: str = 'IDLE'

    # Mode and policy parameters
    fixed_limit_pct: float = DEFAULT_FIXED_LIMIT_PCT
    disable_export_price_threshold: float = DEFAULT_DISABLE_FEED_IN_PRICE_THRESHOLD
    enable_export_price_threshold: float = DEFAULT_ENABLE_FEED_IN_PRICE_THRESHOLD
    start_charge_price_threshold: float = DEFAULT_START_CHARGE_PRICE_THRESHOLD
    stop_charge_price_threshold: float = DEFAULT_STOP_CHARGE_PRICE_THRESHOLD

    def to_json(self) -> JSONDict:
        """
        Convert the control settings to a JSON-compatible dictionary.

        Returns:
            A dictionary containing separate battery and inverter settings,
            with mode descriptions and portfolio keys. Configured parameters
            are grouped under 'parameter'.
        """
        battery: JSONDict = {
            'policy': self.battery_policy,
            'mode': format_mode(self.battery_mode),
        }
        inverter: JSONDict = {
            'policy': self.inverter_policy,
            'mode': format_mode(self.inverter_mode),
        }
        parameter: JSONDict = {
            'fixed_limit_pct': self.fixed_limit_pct,
            'start_charge_price_threshold': self.start_charge_price_threshold,
            'stop_charge_price_threshold': self.stop_charge_price_threshold,
            'disable_export_price_threshold': self.disable_export_price_threshold,
            'enable_export_price_threshold': self.enable_export_price_threshold,
        }
        return {
            'battery': battery,
            'inverter': inverter,
            'parameter': parameter,
        }

    def copy(self) -> Self:
        return copy.copy(self)


def mode_name(mode: BatteryMode | InverterMode | None) -> str:
    """
    Return the mode label used in measurement rows.
    """
    return 'UNKNOWN' if mode is None else mode.command.name


def format_mode(mode: BatteryMode | InverterMode | None) -> str:
    """
    Format the mode for operator display, including any parameters it carries.
    """
    name = mode_name(mode)
    if isinstance(mode, FixedLimitInverterMode):
        limit = str(mode.limit_pct).removesuffix('.0')
        return f'{name}({limit})'
    return name
