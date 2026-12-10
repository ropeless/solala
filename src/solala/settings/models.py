"""
Define Solala settings for startup and for settings snapshots.
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from solala.policies.persistence import PortfolioSettings, validate_portfolio_selection
from solala.settings.connections import ConsumerConnection, ControllerConnection, ForecasterConnection, PricerConnection


class Settings(BaseModel):
    """
    Describe all or part of a Solala configuration in serialisable form.

    Startup input can omit fields. A settings snapshot includes every occupied
    delegate slot, both current policies and all effective policy parameters.
    The control package supplies that completeness when taking a snapshot.
    """

    model_config = ConfigDict(extra='forbid')

    format_version: Literal['version 2'] = 'version 2'

    controller: ControllerConnection | None = None
    pricer: PricerConnection | None = None
    forecaster: ForecasterConnection | None = None
    consumers: dict[str, ConsumerConnection] | None = None

    battery_portfolio: PortfolioSettings | None = None
    inverter_portfolio: PortfolioSettings | None = None

    @field_validator('battery_portfolio')
    @classmethod
    def _validate_battery_portfolio(cls, value: PortfolioSettings | None) -> PortfolioSettings | None:
        """
        Validate any supplied selection against the battery portfolio.
        """
        return validate_portfolio_selection(value, battery=True) if value is not None else None

    @field_validator('inverter_portfolio')
    @classmethod
    def _validate_inverter_portfolio(cls, value: PortfolioSettings | None) -> PortfolioSettings | None:
        """
        Validate any supplied selection against the inverter portfolio.
        """
        return validate_portfolio_selection(value, battery=False) if value is not None else None

    # Mode and policy parameters
    fixed_limit_pct: float | None = Field(default=None, strict=True, ge=0, le=100, allow_inf_nan=False)
    disable_export_price_threshold: float | None = Field(default=None, strict=True, allow_inf_nan=False)
    enable_export_price_threshold: float | None = Field(default=None, strict=True, allow_inf_nan=False)
    start_charge_price_threshold: float | None = Field(default=None, strict=True, allow_inf_nan=False)
    stop_charge_price_threshold: float | None = Field(default=None, strict=True, allow_inf_nan=False)
