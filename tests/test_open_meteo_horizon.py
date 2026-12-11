"""
Exercise horizon shading through the Open-Meteo forecast entry point.
"""

from datetime import datetime, timedelta, timezone
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import httpx

from solala.delegates.solar_forecaster.open_meteo_forecaster.open_meteo_forecaster import OpenMeteoForecaster


class HorizonForecastTests(IsolatedAsyncioTestCase):
    """
    Check the delivered forecast using hourly radiation values from a mock HTTP response.
    """

    async def test_cutoffs_remove_direct_light_on_the_configured_side(self) -> None:
        # Check zero defaults, each side independently, and alignment of preceding-hour data.
        start = datetime(2026, 3, 20, tzinfo=timezone.utc)
        times = [start + timedelta(hours=hour) for hour in range(25)]
        for east, west in ((0, 0), (90, 0), (0, 90), (37, 0)):
            for hour, cutoff in ((8, east), (15, west)):
                with self.subTest(east=east, west=west, hour=hour):
                    when = times[hour]
                    hourly = {
                        'time': [stamp.replace(tzinfo=None).isoformat() for stamp in times],
                        'global_tilted_irradiance': [500] * len(times),
                        'temperature_2m': [25] * len(times),
                        'wind_speed_10m': [0] * len(times),
                        'weather_code': [0] * len(times),
                        'is_day': [int(7 <= stamp.hour <= 17) for stamp in times],
                    }
                    if east or west:
                        hourly['shortwave_radiation'] = [500] * len(times)
                        hourly['diffuse_radiation'] = [100 + stamp.hour for stamp in times]

                    forecaster = OpenMeteoForecaster(
                        latitude=0, longitude=0, panel_orientation=0, panel_tilt=0, panel_capacity=1000,
                        eastern_horizon_cutoff=east, western_horizon_cutoff=west,
                    )
                    response = httpx.Response(
                        200, json={'hourly': hourly}, request=httpx.Request('GET', 'https://example.com'),
                    )
                    with patch.object(OpenMeteoForecaster, '_get_client') as get_client:
                        get_client.return_value.get.return_value = response
                        local_timezone = datetime.now().astimezone().tzinfo
                        forecast = await forecaster.get_forecast(when.astimezone(local_timezone).date())
                        intervals = [interval for interval in forecast if interval.start_time == when]
                        self.assertEqual(len(intervals), 1)
                        requested = get_client.return_value.get.call_args.kwargs['params']['hourly']

                    self.assertEqual('diffuse_radiation' in requested, bool(east or west))
                    interval = intervals[0]
                    if cutoff == 37:
                        self.assertGreater(interval.irradiance, 101 + hour)
                        self.assertLess(interval.irradiance, 500)
                    else:
                        expected = 101 + hour if cutoff else 500
                        self.assertAlmostEqual(interval.irradiance, expected)
                    self.assertEqual(interval.power, forecaster.power(interval.irradiance, 25, 0))

    async def test_true_north_azimuth_is_converted_only_for_the_api(self) -> None:
        # An east-facing vertical panel receives the blocked beam from the east.
        when = datetime(2026, 3, 20, 8, tzinfo=timezone.utc)
        next_hour = when + timedelta(hours=1)
        timestamps = [stamp.replace(tzinfo=None).isoformat() for stamp in (when, next_hour)]
        hourly = {
            'time': timestamps,
            'global_tilted_irradiance': [500, 500],
            'shortwave_radiation': [500, 500],
            'diffuse_radiation': [100, 100],
            'temperature_2m': [25, 25],
            'wind_speed_10m': [0, 0],
            'weather_code': [0, 0],
            'is_day': [1, 1],
        }
        response = httpx.Response(
            200, json={'hourly': hourly}, request=httpx.Request('GET', 'https://example.com'),
        )
        local_timezone = datetime.now().astimezone().tzinfo
        local_day = when.astimezone(local_timezone).date()
        for orientation, api_azimuth in ((0, -180), (90, -90), (180, 0), (270, 90), (360, -180)):
            with self.subTest(orientation=orientation):
                forecaster = OpenMeteoForecaster(
                    latitude=0, longitude=0, panel_orientation=orientation, panel_tilt=90, panel_capacity=1000,
                    eastern_horizon_cutoff=90,
                )
                with patch.object(OpenMeteoForecaster, '_get_client') as get_client:
                    get_client.return_value.get.return_value = response
                    forecasts = await forecaster.get_forecast(local_day)
                    params = get_client.return_value.get.call_args.kwargs['params']

                self.assertEqual(params['azimuth'], api_azimuth)
                self.assertEqual(forecaster.get_connection_info()['panel_orientation'], orientation)
                if orientation in (90, 270):
                    expected = 100 if orientation == 90 else 500
                    self.assertAlmostEqual(forecasts.forecasts[0].irradiance, expected)
