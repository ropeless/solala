"""
Fetch and print a solar forecast using the local demo configuration.
"""

import asyncio
from datetime import date

from solala.utils.local_config_help import config
from solala.delegates.solar_forecaster.open_meteo_forecaster.open_meteo_forecaster import OpenMeteoForecaster
from solala.delegates.solar_forecaster.solar_forecaster import DailySolarForecast


async def main() -> None:
    """
    Request today's solar forecast using the local demo configuration and print each result.
    """
    forecaster = OpenMeteoForecaster(
        latitude=config.LATITUDE,
        longitude=config.LONGITUDE,
        panel_tilt=config.PANEL_TILT,
        panel_orientation=config.PANEL_ORIENTATION,
        panel_capacity=config.PANEL_CAPACITY,
        inverter_limit=config.INVERTER_LIMIT,
    )

    daily_forecast: DailySolarForecast = await forecaster.get_forecast(date.today())

    for forecast in daily_forecast:
        print(forecast.to_json(datetime_format='%Y-%m-%d %H:%M:%S'))


if __name__ == '__main__':
    asyncio.run(main())
