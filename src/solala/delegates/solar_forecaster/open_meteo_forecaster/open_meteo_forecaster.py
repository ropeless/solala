"""
Derive solar forecasts from weather data and the configured panel system.
"""

import asyncio
import math
from datetime import datetime, timezone, date, timedelta
from itertools import chain, repeat

import httpx

from solala.constants import (
    DEFAULT_EASTERN_HORIZON_CUTOFF,
    DEFAULT_INVERTER_EFFICIENCY,
    DEFAULT_INVERTER_LIMIT,
    DEFAULT_PANEL_TEMPERATURE_COEFFICIENT,
    DEFAULT_WESTERN_HORIZON_CUTOFF,
)
from solala.delegates.solar_forecaster.solar_forecast import DailySolarForecast, SolarForecast
from solala.delegates.solar_forecaster.solar_forecaster import SolarForecaster
from solala.delegates.solar_forecaster.weather_code import WeatherCode
from solala.utils.time_extras import ensure_date
from solala.utils.json_extras import JSONDict

API_URL = 'https://api.open-meteo.com/v1/forecast'
_OPEN_METEO_ALBEDO = 0.2


class OpenMeteoForecaster(SolarForecaster):
    """
    Solar forecaster that retrieves hourly weather and irradiance forecasts
    from the Open-Meteo API and estimates solar power output using the panel
    and inverter characteristics.
    """

    def __init__(
            self,
            *,
            latitude: float,
            longitude: float,
            panel_orientation: float,
            panel_tilt: float,
            panel_capacity: float,
            panel_temperature_coefficient: float = DEFAULT_PANEL_TEMPERATURE_COEFFICIENT,
            inverter_limit: float = DEFAULT_INVERTER_LIMIT,
            inverter_efficiency: float = DEFAULT_INVERTER_EFFICIENCY,
            eastern_horizon_cutoff: float = DEFAULT_EASTERN_HORIZON_CUTOFF,
            western_horizon_cutoff: float = DEFAULT_WESTERN_HORIZON_CUTOFF,
    ) -> None:
        """
        Store the solar forecaster options for asynchronous preparation.

        Args:
            latitude: Latitude of the location in decimal degrees.
            longitude: Longitude of the location in decimal degrees.
            panel_orientation: Panel azimuth in degrees clockwise from true north (0 north, 90 east).
            panel_tilt: Panel tilt from horizontal in degrees.
            panel_capacity: Capacity of the solar panels in W.
            panel_temperature_coefficient: Panel temperature coefficient in 1/°C.
            inverter_limit: Maximum inverter AC output power in W.
            inverter_efficiency: Inverter efficiency as a fraction between 0 and 1.
            eastern_horizon_cutoff: Eastern horizon elevation in degrees above horizontal.
            western_horizon_cutoff: Western horizon elevation in degrees above horizontal.
        Raises:
            ValueError: If a cutoff is outside the range 0 to 90 degrees.
        """
        if not (0 <= eastern_horizon_cutoff <= 90 and 0 <= western_horizon_cutoff <= 90):
            raise ValueError('Horizon cutoffs must be between 0 and 90 degrees')

        self._client: httpx.AsyncClient | None = None
        self._client_lock = asyncio.Lock()
        self._closed = False
        self._latitude = latitude
        self._longitude = longitude
        self._panel_orientation = panel_orientation
        self._panel_tilt = panel_tilt
        self._panel_capacity = panel_capacity
        self._inverter_limit = inverter_limit
        self._inverter_efficiency = inverter_efficiency
        self._panel_temperature_coefficient = panel_temperature_coefficient
        self._eastern_horizon_cutoff = eastern_horizon_cutoff
        self._western_horizon_cutoff = western_horizon_cutoff

    async def prepare(self) -> None:
        """
        Create the HTTP client without loading certificate trust on the event loop.
        """
        await self._get_client()

    async def get_forecast(self, day: date) -> DailySolarForecast:
        # Forecast data is requested from the Open-Meteo API using UTC
        # timestamps, which are converted to the local timezone before
        # selecting the requested day.

        """
        Fetch forecast data around the requested day and compute the panel output intervals.
        """
        day: date = ensure_date(day)
        start_date = day - timedelta(days=1)
        end_date = day + timedelta(days=1)

        # We use the Open-Meteo API to get hourly solar irradiance forecast
        # with UTC timestamps, then manage the conversion to local time ourselves.
        apply_shading = (
            (self._eastern_horizon_cutoff > 0 or self._western_horizon_cutoff > 0)
            and math.isfinite(self._panel_orientation) and math.isfinite(self._panel_tilt)
        )
        hourly_fields = 'global_tilted_irradiance,temperature_2m,wind_speed_10m,weather_code,is_day'
        if apply_shading:
            hourly_fields += ',shortwave_radiation,diffuse_radiation'

        # Solala measures clockwise from north. Open-Meteo measures from south
        # and also accepts NaN to select azimuth tracking.
        api_azimuth = self._panel_orientation
        if math.isfinite(api_azimuth):
            api_azimuth = api_azimuth % 360 - 180

        params = {
            'latitude': self._latitude,
            'longitude': self._longitude,
            'hourly': hourly_fields,
            'tilt': self._panel_tilt,
            'azimuth': api_azimuth,
            'timezone': 'GMT',
            'start_date': start_date.isoformat(),
            'end_date': end_date.isoformat(),
            'wind_speed_unit': 'ms',
        }

        client = await self._get_client()
        response = await client.get(API_URL, params=params)
        response.raise_for_status()
        data = response.json()

        hourly = data['hourly']
        now = datetime.now().astimezone()
        tz = now.tzinfo
        duration = timedelta(hours=1)
        forecasts: list[SolarForecast] = []

        # Radiation values are averages over the preceding hour. Shift them
        # to the timestamp at the start of the same hour.
        shortwave = chain(hourly.get('shortwave_radiation', [])[1:], repeat(None))
        diffuse = chain(hourly.get('diffuse_radiation', [])[1:], repeat(None))
        for timestamp, irradiance, temperature, wind_speed, weather_code, is_day, shortwave_value, diffuse_value in zip(
                hourly['time'],
                hourly['global_tilted_irradiance'][1:],
                hourly['temperature_2m'],
                hourly['wind_speed_10m'],
                hourly['weather_code'],
                hourly['is_day'],
                shortwave,
                diffuse,
        ):
            # API timestamps are UTC; attach the UTC timezone.
            utc_time = datetime.fromisoformat(timestamp).replace(
                tzinfo=timezone.utc
            )
            local_time = utc_time.astimezone(tz)

            if local_time.date() != day:
                continue

            # It is possible to get small positive irradiance even when
            # the sun is below the horizon (is_day == 0). We ignore the small
            # positive irradiance at night.
            if irradiance is None or irradiance < 0 or not is_day:
                irradiance = 0
            elif apply_shading:
                irradiance = self._apply_horizon_shading(utc_time, irradiance, shortwave_value, diffuse_value)

            wind_speed = max(0.0, wind_speed)  # deal with API rounding errors

            forecasts.append(SolarForecast(
                start_time=local_time,
                end_time=local_time + duration,
                irradiance=irradiance,
                temperature=temperature,
                power=self.power(irradiance, temperature, wind_speed),
                weather=_weather(weather_code, is_day)
            ))

        return DailySolarForecast(forecasts)

    def get_connection_info(self) -> JSONDict:
        return {
            'connection': 'Open-Meteo',
            'latitude': self._latitude,
            'longitude': self._longitude,
            'eastern_horizon_cutoff': self._eastern_horizon_cutoff,
            'western_horizon_cutoff': self._western_horizon_cutoff,
            'panel_orientation': self._panel_orientation,
            'panel_tilt': self._panel_tilt,
            'panel_capacity': self._panel_capacity,
            'panel_temperature_coefficient': self._panel_temperature_coefficient,
            'inverter_limit': self._inverter_limit,
            'inverter_efficiency': self._inverter_efficiency,
        }

    async def close(self) -> None:
        """
        Prevent further HTTP use and release any client created during preparation.
        """
        async with self._client_lock:
            self._closed = True
            if self._client is not None:
                await self._client.aclose()
                self._client = None

    def power(
            self,
            irradiance: float,
            temperature: float,
            wind_speed: float,
    ) -> float:
        """
        Calculate the AC power output of a solar panel system given the
        irradiance, ambient temperature, and wind speed. The calculation
        incorporates a Faiman-style temperature estimate, temperature
        correction factor, and a simplified DC-to-AC conversion accounting for
        inverter efficiency and capacity limit.

        Args:
            irradiance: Solar irradiance in watts per square meter.
            temperature: Ambient temperature in degrees Celsius.
            wind_speed: Wind speed in meters per second.

        Returns:
            AC power output in watts.
        """

        # Faiman-style module temperature estimate.
        cell_temp = temperature + irradiance / (
                25.0 + 6.84 * wind_speed
        )

        # Temperature-corrected DC output.
        temp_factor = max(
            0.0,
            1.0 + self._panel_temperature_coefficient * (cell_temp - 25.0),
        )
        dc_watts = self._panel_capacity * irradiance / 1000.0 * temp_factor

        # Simplified DC-to-AC conversion.
        ac_watts = max(0.0, min(dc_watts * self._inverter_efficiency, self._inverter_limit))

        return ac_watts

    def _apply_horizon_shading(
            self,
            start: datetime,
            irradiance: float,
            shortwave: float | None,
            diffuse: float | None,
    ) -> float:
        """
        Remove the blocked share of direct irradiance from an hourly forecast.

        Sample the panel-facing component of sunlight at five-minute intervals
        within the hour. Estimate the diffuse and ground-reflected components
        using the same isotropic sky model and albedo as Open-Meteo.

        Args:
            start: Start of the forecast hour in UTC.
            irradiance: Total irradiance on the panel in watts per square metre.
            shortwave: Global horizontal irradiance, if available.
            diffuse: Diffuse horizontal irradiance, if available.
        Returns:
            Adjusted irradiance, or the original value when the components are unavailable.
        """
        if shortwave is None or diffuse is None:
            return irradiance

        tilt = math.radians(self._panel_tilt)
        azimuth = math.radians(self._panel_orientation)
        east_normal = math.sin(tilt) * math.sin(azimuth)
        north_normal = math.sin(tilt) * math.cos(azimuth)
        up_normal = math.cos(tilt)
        eastern_limit = math.sin(math.radians(self._eastern_horizon_cutoff))
        western_limit = math.sin(math.radians(self._western_horizon_cutoff))

        total_incidence = 0.0
        blocked_incidence = 0.0
        for minute in range(0, 60, 5):
            midpoint = start + timedelta(minutes=minute + 2.5)
            east, north, up = _sun_direction(midpoint, self._latitude, self._longitude)
            if up <= 0:
                continue
            incidence = max(0.0, east * east_normal + north * north_normal + up * up_normal)
            total_incidence += incidence
            limit = eastern_limit if east > 0 else western_limit
            if up < limit:
                blocked_incidence += incidence

        if blocked_incidence == 0:
            return irradiance

        sky_view = (1 + up_normal) / 2
        reflected_irradiance = max(0.0, shortwave) * _OPEN_METEO_ALBEDO * (1 - sky_view)
        non_direct_irradiance = max(0.0, diffuse) * sky_view + reflected_irradiance
        direct_irradiance = max(0.0, irradiance - non_direct_irradiance)
        return irradiance - direct_irradiance * (blocked_incidence / total_incidence)

    async def _get_client(self) -> httpx.AsyncClient:
        """
        Share one HTTP client, preparing it on first use for standalone callers.
        """
        async with self._client_lock:
            if self._closed:
                raise RuntimeError('Open-Meteo solar forecaster is closed')
            client = self._client
            if client is None:
                trust_context = await asyncio.to_thread(httpx.create_ssl_context)
                client = httpx.AsyncClient(verify=trust_context)
                self._client = client
            return client


def _sun_direction(when: datetime, latitude: float, longitude: float) -> tuple[float, float, float]:
    """
    Compute the geometric direction of the sun using the US Naval Observatory approximation.

    Reference: https://aa.usno.navy.mil/faq/sun_approx

    Args:
        when: A timezone-aware datetime.
        latitude: Site latitude in degrees, positive north.
        longitude: Site longitude in degrees, positive east.
    Returns:
        East, north, and up components of the unit vector towards the sun.
    """
    days = (when - datetime(2000, 1, 1, 12, tzinfo=timezone.utc)).total_seconds() / 86400
    anomaly = math.radians(357.529 + 0.98560028 * days)
    ecliptic_longitude = math.radians(
        280.459 + 0.98564736 * days + 1.915 * math.sin(anomaly) + 0.020 * math.sin(2 * anomaly),
    )
    obliquity = math.radians(23.439 - 0.00000036 * days)
    right_ascension = math.atan2(
        math.cos(obliquity) * math.sin(ecliptic_longitude), math.cos(ecliptic_longitude),
    )
    declination = math.asin(math.sin(obliquity) * math.sin(ecliptic_longitude))
    sidereal_angle = (280.46061837 + 360.98564736629 * days + longitude) % 360
    hour_angle = math.radians(sidereal_angle) - right_ascension
    latitude_radians = math.radians(latitude)

    east = -math.cos(declination) * math.sin(hour_angle)
    meridian = math.cos(declination) * math.cos(hour_angle)
    north = math.cos(latitude_radians) * math.sin(declination) - math.sin(latitude_radians) * meridian
    up = math.sin(latitude_radians) * math.sin(declination) + math.cos(latitude_radians) * meridian
    return east, north, up


def _weather(code: int, is_day: bool) -> WeatherCode:
    """
    Convert an Open-Meteo WMO weather code to a Solala weather code.

    Args:
        code: Open-Meteo WMO weather code.
        is_day: Whether the forecast timestamp is during daylight.

    Returns:
        The corresponding Solala weather code.
    """
    if not is_day:
        return WeatherCode.NIGHT

    # Map an Open-Meteo WMO weather code to a Solala WeatherCode.
    if code == 0:
        return WeatherCode.CLEAR_DAY

    if code == 1:
        return WeatherCode.CLOUDY_1

    if code == 2:
        return WeatherCode.CLOUDY_2

    if code == 3:
        return WeatherCode.CLOUDY_4

    if code in (45, 48):
        return WeatherCode.FOG

    # Drizzle
    if code in (51, 53):
        return WeatherCode.RAINY_1
    if code == 55:
        return WeatherCode.RAINY_2

    # Freezing drizzle
    if code in (56, 57):
        return WeatherCode.RAIN_AND_SLEET_MIX

    # Rain
    if code == 61:
        return WeatherCode.RAINY_1
    if code == 63:
        return WeatherCode.RAINY_2
    if code == 65:
        return WeatherCode.RAINY_3

    # Freezing rain
    if code in (66, 67):
        return WeatherCode.RAIN_AND_SLEET_MIX

    # Snowfall
    if code in (71, 77):
        return WeatherCode.SNOWY_1
    if code == 73:
        return WeatherCode.SNOWY_2
    if code == 75:
        return WeatherCode.SNOWY_3

    # Rain showers
    if code == 80:
        return WeatherCode.RAINY_1
    if code == 81:
        return WeatherCode.RAINY_2
    if code == 82:
        return WeatherCode.RAINY_3

    # Snow showers
    if code == 85:
        return WeatherCode.SNOWY_1
    if code == 86:
        return WeatherCode.SNOWY_3

    # Thunderstorms
    if code == 95:
        return WeatherCode.THUNDERSTORMS
    if code == 96:
        return WeatherCode.THUNDERSTORM_SEVERE
    if code == 99:
        return WeatherCode.THUNDERSTORM_SEVERE

    return WeatherCode.UNKNOWN
