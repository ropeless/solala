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
from solala.delegates.solar_forecaster.weather_code import WeatherCode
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
    Collect a sample without borrowing a database connection.
    """
    generation, battery_mode, battery_policy, inverter_mode, inverter_policy = await read_control()
    day = at.astimezone(local_time_zone()).date()
    async with asyncio.TaskGroup() as readings:
        power_task = readings.create_task(read_power())
        price_task = readings.create_task(read_price())
        forecast_task = readings.create_task(read_forecast(day))
    power, price, forecast = power_task.result(), price_task.result(), forecast_task.result()
    if (await read_control())[0] is not generation:
        raise ValueError('The controller changed during measurement sampling')
    if power is None or not all(math.isfinite(value) for value in (
            power.solar_power, power.grid_power, power.house_power, power.battery_power, power.state_of_charge,
    )):
        raise ValueError('Power telemetry is unavailable')
    if (
            price.is_estimate
            or price.start_time.utcoffset() is None
            or price.end_time.utcoffset() is None
            or not price.start_time.astimezone(UTC) <= at.astimezone(UTC) <= now().astimezone(UTC)
            < price.end_time.astimezone(UTC)
            or not math.isfinite(price.buy_price)
            or not math.isfinite(price.feed_in_price)
    ):
        raise ValueError('A current, actual price is required for measurement sampling')
    current_forecast = forecast.find_contemporary(at)

    return Measurement(
        timestamp=at,
        solar_power=power.solar_power,
        grid_power=power.grid_power,
        house_power=power.house_power,
        battery_power=power.battery_power,
        battery_charge=power.state_of_charge,
        buy_price=price.buy_price,
        feed_in_price=price.feed_in_price,
        renewables=price.renewables,
        accumulated_solar_energy=power.accumulated_solar_energy,
        accumulated_grid_energy_import=power.accumulated_grid_energy_import,
        accumulated_grid_energy_export=power.accumulated_grid_energy_export,
        accumulated_battery_energy_charge=power.accumulated_battery_energy_charge,
        accumulated_battery_energy_discharge=power.accumulated_battery_energy_discharge,
        battery_mode=battery_mode,
        battery_policy=battery_policy,
        inverter_mode=inverter_mode,
        inverter_policy=inverter_policy,
        forecast_irradiance=current_forecast.irradiance if current_forecast else 0.0,
        forecast_temperature=current_forecast.temperature if current_forecast else 0.0,
        forecast_power=current_forecast.power if current_forecast else 0.0,
        forecast_weather=current_forecast.weather if current_forecast else WeatherCode.UNKNOWN,
    )
