"""
Take settings snapshots for the control package's configuration updates.
"""

from collections.abc import Mapping

from solala.control.control_mode import ControlMode
from solala.policies.persistence import PortfolioSettings
from solala.settings import ConsumerConnection, ControllerConnection, ForecasterConnection, PricerConnection, Settings


def take_settings_snapshot(
        control: ControlMode,
        *,
        controller: ControllerConnection | None,
        pricer: PricerConnection | None,
        forecaster: ForecasterConnection | None,
        consumers: Mapping[str, ConsumerConnection],
) -> Settings:
    """
    Take a settings snapshot as defined by the control runtime design.

    The caller supplies consistent connection settings, current policies and
    policy parameters from one configuration. The control loop's snapshot
    entry point checks the connections lock before reading live state.
    Capture excludes operating modes and health state.
    A deep copy detaches nested connection settings. The caller owns the
    returned snapshot and decides whether to queue it for persistence.

    Args:
        control: Current policy selections and effective parameter values.
        controller: Connection settings for the power controller slot, if occupied.
        pricer: Connection settings for the power pricer slot, if occupied.
        forecaster: Connection settings for the solar forecaster slot, if occupied.
        consumers: Connection settings keyed by the name of each occupied consumer slot.
    """
    return Settings(
        controller=controller,
        pricer=pricer,
        forecaster=forecaster,
        consumers=dict(consumers),
        battery_portfolio=PortfolioSettings(selected=control.battery_policy),
        inverter_portfolio=PortfolioSettings(selected=control.inverter_policy),
        fixed_limit_pct=control.fixed_limit_pct,
        disable_export_price_threshold=control.disable_export_price_threshold,
        enable_export_price_threshold=control.enable_export_price_threshold,
        start_charge_price_threshold=control.start_charge_price_threshold,
        stop_charge_price_threshold=control.stop_charge_price_threshold,
    ).model_copy(deep=True)
