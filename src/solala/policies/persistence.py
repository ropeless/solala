"""
Persist portfolio factory descriptions and selected policy keys.
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict

from solala.policies.standard_portfolio import build_battery_portfolio, build_inverter_portfolio


class PortfolioSettings(BaseModel):
    """
    Describe a standard portfolio factory and its selected policy.
    """

    model_config = ConfigDict(frozen=True, extra='forbid')

    type: Literal['standard'] = 'standard'
    selected: str = 'IDLE'


def validate_portfolio_selection(settings: PortfolioSettings, *, battery: bool) -> PortfolioSettings:
    """
    Check that the registered factory provides the saved selection for this device.
    """
    portfolio = build_battery_portfolio() if battery else build_inverter_portfolio()
    if settings.selected not in portfolio:
        raise ValueError(f'Unknown portfolio selection: {settings.selected}')
    return settings
