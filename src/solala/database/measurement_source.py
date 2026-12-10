"""
Assemble a measurement row from current telemetry and completed control state.
"""

import asyncio
import math
from collections.abc import Awaitable, Callable, Coroutine
from datetime import UTC, date, datetime
from typing import Any

from solala.database.measurement import Measurement
from solala.delegates.power_controller.power_status import PowerStatus
from solala.delegates.power_pricer.price import Price
from solala.delegates.solar_forecaster.solar_forecast import DailySolarForecast
from solala.registers.errors import RegisterValueUnavailable
from solala.utils.time_extras import local_time_zone, now


async def collect_measurement(
        at: datetime,
        *,
        read_power: Callable[[], Coroutine[Any, Any, PowerStatus | None]],
        read_price: Callable[[], Coroutine[Any, Any, Price]],
        read_forecast: Callable[[date], Coroutine[Any, Any, DailySolarForecast]],
        read_control: Callable[[], Awaitable[tuple[object | None, str, str, str, str]]],
) -> Measurement:
    """
    Collect a measurement from valid power telemetry and one controller generation.

    Resolve the readings before borrowing a database connection.

    Args:
        at: Timezone-aware measurement timestamp.
        read_power: Read power telemetry from the power controller.
        read_price: Read a current price from the power pricer.
        read_forecast: Read the daily solar forecast from the solar forecaster.
        read_control: Read completed control state and the power controller generation.

    Returns:
        The measurement with None for price or forecast fields when no actual
        price or solar forecast covers the sample time.

    Raises:
        ValueError: Essential power telemetry is unavailable or the controller generation changes.
        asyncio.CancelledError: Collection or a reading task was cancelled.
    """
    generation, battery_mode, battery_policy, inverter_mode, inverter_policy = await read_control()
    day = at.astimezone(local_time_zone()).date()
    async with asyncio.TaskGroup() as readings:
        power_task = readings.create_task(read_power())
        price_task = readings.create_task(_read_optional_source(read_price))
        forecast_task = readings.create_task(_read_optional_source(lambda: read_forecast(day)))
    power, price, forecast = power_task.result(), price_task.result(), forecast_task.result()
    if (await read_control())[0] is not generation:
        raise ValueError('The controller changed during measurement sampling')
    if power is None or not all(math.isfinite(value) for value in (
            power.solar_power, power.grid_power, power.house_power, power.battery_power, power.state_of_charge,
    )):
        raise ValueError('Power telemetry is unavailable')
    if price is not None and (
            price.is_estimate
            or price.start_time.utcoffset() is None
            or price.end_time.utcoffset() is None
            or not price.start_time.astimezone(UTC) <= at.astimezone(UTC) <= now().astimezone(UTC)
            < price.end_time.astimezone(UTC)
            or not math.isfinite(price.buy_price)
            or not math.isfinite(price.feed_in_price)
            or not math.isfinite(price.renewables)
    ):
        price = None
    current_forecast = forecast.find_contemporary(at) if forecast is not None else None

    return Measurement(
        timestamp=at,
        solar_power=power.solar_power,
        grid_power=power.grid_power,
        house_power=power.house_power,
        battery_power=power.battery_power,
        battery_charge=power.state_of_charge,
        buy_price=price.buy_price if price is not None else None,
        feed_in_price=price.feed_in_price if price is not None else None,
        renewables=price.renewables if price is not None else None,
        accumulated_solar_energy=power.accumulated_solar_energy,
        accumulated_grid_energy_import=power.accumulated_grid_energy_import,
        accumulated_grid_energy_export=power.accumulated_grid_energy_export,
        accumulated_battery_energy_charge=power.accumulated_battery_energy_charge,
        accumulated_battery_energy_discharge=power.accumulated_battery_energy_discharge,
        battery_mode=battery_mode,
        battery_policy=battery_policy,
        inverter_mode=inverter_mode,
        inverter_policy=inverter_policy,
        forecast_irradiance=current_forecast.irradiance if current_forecast else None,
        forecast_temperature=current_forecast.temperature if current_forecast else None,
        forecast_power=current_forecast.power if current_forecast else None,
        forecast_weather=current_forecast.weather if current_forecast else None,
    )


async def _read_optional_source[T](read: Callable[[], Awaitable[T]]) -> T | None:
    """
    Read a price or forecast for a measurement.

    A cache can raise CancelledError when a delegate change invalidates a
    refresh. Treat an invalidated refresh as unavailable and propagate a
    cancellation requested on the reading task.

    Args:
        read: Read a price or forecast from a source that can report unavailability.

    Returns:
        The reading, or None when unavailable.

    Raises:
        asyncio.CancelledError: The measurement reading task was cancelled.
    """
    try:
        return await read()
    except RegisterValueUnavailable:
        return None
    except asyncio.CancelledError:
        task = asyncio.current_task()
        if task is None or task.cancelling():
            raise
        return None
