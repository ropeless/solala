"""
Define complete battery and inverter mode requests.

Each request carries its command and any parameters needed to apply it.
Fixed-limit inverter requests include the cap as a percentage of rated power.
"""

from enum import StrEnum, auto
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field


class BatteryCommand(StrEnum):
    """
    Identify the commands that select a battery operating mode.
    """

    ENABLE = auto()
    DISABLE = auto()
    FORCE_CHARGE = auto()
    FORCE_DISCHARGE = auto()
    CHARGE_ONLY = auto()
    DISCHARGE_ONLY = auto()


class InverterCommand(StrEnum):
    """
    Operating modes requested for the inverter.
    """

    ENABLE = auto()
    DISABLE = auto()
    FIXED_LIMIT = auto()
    ZERO_EXPORT = auto()


class BatteryMode(BaseModel):
    """
    Request a battery operating mode.
    """

    model_config = ConfigDict(frozen=True, extra='forbid')

    command: BatteryCommand


class SimpleInverterMode(BaseModel):
    """
    Request an inverter mode that requires no parameters.
    """

    model_config = ConfigDict(frozen=True, extra='forbid')

    command: Literal[InverterCommand.ENABLE, InverterCommand.DISABLE, InverterCommand.ZERO_EXPORT]


class FixedLimitInverterMode(BaseModel):
    """
    Cap inverter output at a percentage of rated power.
    """

    model_config = ConfigDict(frozen=True, extra='forbid')

    limit_pct: Annotated[float, Field(strict=True, ge=0, le=100, allow_inf_nan=False)]
    command: Literal[InverterCommand.FIXED_LIMIT] = InverterCommand.FIXED_LIMIT


type InverterMode = Annotated[
    SimpleInverterMode | FixedLimitInverterMode,
    Field(discriminator='command'),
]
