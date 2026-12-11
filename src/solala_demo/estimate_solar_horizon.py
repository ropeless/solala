"""
Estimate eastern and western horizon cutoffs from Solala measurements.
"""

from collections import defaultdict
from datetime import date, datetime, timedelta, UTC
from math import asin, atan2, cos, degrees, floor, radians, sin
from statistics import median

import psycopg

from solala.utils.local_config_help import config

HISTORY_DAYS: int = 90
# Set to a timezone-aware timestamp before the first horizon-adjusted forecast.
HISTORY_END_UTC: datetime | None = None
MIN_FORECAST_POWER_W: float = 500.0
MIN_DAYS_PER_BIN: int = 5
MIN_RATIO_CONTRAST: float = 0.20
ELEVATION_BIN_DEG: int = 2
LOW_ELEVATION_DEG: range = range(10, 20)
HIGH_ELEVATION_DEG: range = range(46, 54)

type MeasurementRow = tuple[datetime, float, float]
type DailyRatios = dict[int, dict[date, list[float]]]


def main() -> int:
    """
    Print both effective cutoff angles from a read-only database query.

    Use historical forecasts recorded with both cutoffs disabled and with the
    correct panel azimuth. Otherwise, a forecast error can mask the shading
    the estimator is intended to measure.

    Returns:
        Zero when both cutoffs can be estimated, otherwise one.
    Raises:
        SystemExit: If configuration or database access fails.
    """
    if HISTORY_DAYS <= 0:
        raise SystemExit('HISTORY_DAYS must be positive')

    try:
        latitude = float(config.LATITUDE)
        longitude = float(config.LONGITUDE)
        end = HISTORY_END_UTC if HISTORY_END_UTC is not None else datetime.now(UTC)
        if end.utcoffset() is None:
            raise ValueError('HISTORY_END_UTC must include a timezone')
        end = end.astimezone(UTC)
        rows = _query_data(end - timedelta(days=HISTORY_DAYS), end)
    except (AttributeError, ValueError, psycopg.Error) as error:
        raise SystemExit(f'Estimation failed: {error}') from error

    east: DailyRatios = defaultdict(lambda: defaultdict(list))
    west: DailyRatios = defaultdict(lambda: defaultdict(list))
    for timestamp_utc, measured_power, forecast_power in rows:
        elevation, east_of_meridian = _solar_position(timestamp_utc, latitude, longitude)
        if LOW_ELEVATION_DEG.start <= elevation < HIGH_ELEVATION_DEG.stop:
            bin_start = floor(elevation / ELEVATION_BIN_DEG) * ELEVATION_BIN_DEG
            daily_ratios = east if east_of_meridian else west
            daily_ratios[bin_start][timestamp_utc.date()].append(measured_power / forecast_power)

    print(f'Analysed {len(rows):,} eligible readings from {HISTORY_DAYS} days ending {end.isoformat()}.')
    status = 0
    for side, daily_ratios in [('Eastern', east), ('Western', west)]:
        cutoff = _estimate_cutoff(daily_ratios)
        if cutoff is None:
            print(f'{side} horizon cutoff: insufficient data for a sustained transition.')
            status = 1
        else:
            print(f'{side} horizon cutoff: {cutoff:.1f} degrees above horizontal.')
    return status


def _query_data(start: datetime, end: datetime) -> list[MeasurementRow]:
    """
    Read timestamp and power for clear or mostly clear intervals with the inverter enabled.

    Args:
        start: Inclusive start of the history window.
        end: Exclusive end of the history window.
    Returns:
        UTC timestamps without an offset, measured power, and forecast power.
    """
    with psycopg.connect(
            user=config.DATABASE_APP_ROLE,
            password=config.DATABASE_APP_PASSWORD,
            host=config.DATABASE_HOST,
            port=config.DATABASE_PORT,
            dbname=config.DATABASE_NAME,
            connect_timeout=10,
    ) as connection:
        connection.read_only = True
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT timestamp AT TIME ZONE 'UTC', solar_power, forecast_power
                FROM measurement
                WHERE timestamp >= %s
                  AND timestamp < %s
                  AND solar_power >= 0
                  AND forecast_power >= %s
                  AND forecast_weather IN ('CLEAR_DAY', 'CLOUDY_1')
                  AND inverter_mode = 'ENABLE'
                """,
                (start, end, MIN_FORECAST_POWER_W),
            )
            rows = cursor.fetchall()
    return rows


def _estimate_cutoff(daily_ratios: DailyRatios) -> float | None:
    """
    Find the elevation where the measured-to-forecast ratio is halfway between
    the low- and high-elevation reference levels.

    Give each day equal weight within each bin. Require two consecutive bins
    above the midpoint and interpolate between bin centres.

    Args:
        daily_ratios: Power ratios grouped by elevation bin and UTC date.
    Returns:
        An effective cutoff in degrees, or None when coverage or contrast is too low.
    """
    profile: dict[int, float] = {}
    for start, by_day in daily_ratios.items():
        if len(by_day) >= MIN_DAYS_PER_BIN:
            daily_medians: list[float] = [float(median(ratios)) for ratios in by_day.values()]
            profile[start] = float(median(daily_medians))
    low = [ratio for start, ratio in profile.items() if start in LOW_ELEVATION_DEG]
    high = [ratio for start, ratio in profile.items() if start in HIGH_ELEVATION_DEG]
    if len(low) < 2 or len(high) < 2:
        return None

    lower_level = float(median(low))
    upper_level = float(median(high))
    if upper_level - lower_level < MIN_RATIO_CONTRAST:
        return None

    midpoint = (lower_level + upper_level) / 2
    for start in sorted(profile):
        below = profile[start]
        above = profile.get(start + ELEVATION_BIN_DEG)
        following = profile.get(start + 2 * ELEVATION_BIN_DEG)
        if above is not None and following is not None and below < midpoint <= min(above, following):
            fraction = (midpoint - below) / (above - below)
            return start + ELEVATION_BIN_DEG / 2 + fraction * ELEVATION_BIN_DEG
    return None


def _solar_position(timestamp_utc: datetime, latitude: float, longitude: float) -> tuple[float, bool]:
    """
    Compute the geometric elevation and identify the side of the local meridian.

    Use the US Naval Observatory approximation for the solar coordinates
    (https://aa.usno.navy.mil/faq/sun_approx).

    Args:
        timestamp_utc: A naive datetime representing a UTC timestamp.
        latitude: Site latitude in degrees, positive north.
        longitude: Site longitude in degrees, positive east.
    Returns:
        Elevation in degrees and whether the sun is east of the local meridian.
    """
    days = (timestamp_utc - datetime(2000, 1, 1, 12)).total_seconds() / 86400
    anomaly = radians(357.529 + 0.98560028 * days)
    ecliptic_longitude = radians(
        280.459 + 0.98564736 * days + 1.915 * sin(anomaly) + 0.020 * sin(2 * anomaly),
    )
    obliquity = radians(23.439 - 0.00000036 * days)
    right_ascension = atan2(cos(obliquity) * sin(ecliptic_longitude), cos(ecliptic_longitude))
    declination = asin(sin(obliquity) * sin(ecliptic_longitude))

    sidereal_angle = (280.46061837 + 360.98564736629 * days + longitude) % 360
    hour_angle = radians(sidereal_angle) - right_ascension
    site_latitude = radians(latitude)
    elevation_sine = (
            sin(site_latitude) * sin(declination) + cos(site_latitude) * cos(declination) * cos(hour_angle)
    )
    return degrees(asin(max(-1.0, min(1.0, elevation_sine)))), sin(hour_angle) < 0


if __name__ == '__main__':
    raise SystemExit(main())
