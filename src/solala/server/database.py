"""
Compose the database service with the public control data sources.
"""

from functools import partial

from solala.control import control_loop
from solala.control.control_health import Severity
from solala.control.control_mode import mode_name
from solala.database.measurement_source import collect_measurement
from solala.database.database_service import DatabaseService


async def _control_fields() -> tuple[object | None, str, str, str, str]:
    generation, state = await control_loop.completed_control_mode()
    return (
        generation, mode_name(state.battery_mode), state.battery_policy,
        mode_name(state.inverter_mode), state.inverter_policy,
    )


def _report_database_failure(message: str | None) -> None:
    health = control_loop.get_health_reporter()
    if message is None:
        health.report_success('database_measurement')
    else:
        health.report_failure('database_measurement', Severity.CAUTION, message)


def build_database_service() -> DatabaseService:
    """
    Provide measurement and health dependencies to a new database service.
    """
    return DatabaseService(
        partial(
            collect_measurement,
            read_power=control_loop.get_measured_power_status,
            read_price=control_loop.get_price_now_no_estimate,
            read_forecast=control_loop.get_solar_forecast,
            read_control=_control_fields,
        ),
        report_failure=_report_database_failure,
    )
