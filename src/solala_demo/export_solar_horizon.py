"""
Export Solala measurements and site geometry for estimating horizon shading.
"""

import csv
from pathlib import Path

import psycopg

from solala.utils.local_config_help import config

HISTORY_DAYS: int = 90
OUTPUT_PATH: Path = Path(config.OUT) / 'solar_horizon_measurements.csv'


def query_data() -> tuple[list[str], list[tuple[object, ...]]]:
    """
    Read measurements and column names from the configured database.

    Returns:
        Export column names and measurement rows.
    Raises:
        SystemExit: If the history window is invalid or contains no measurements.
    """
    if HISTORY_DAYS <= 0:
        raise SystemExit('HISTORY_DAYS must be positive')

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
                SELECT timestamp AT TIME ZONE 'UTC' AS timestamp_utc, solar_power AS measured_power_w, accumulated_solar_energy AS cumulative_solar_energy_wh, forecast_power AS forecast_power_w, forecast_irradiance AS forecast_irradiance_wm2, forecast_weather, inverter_mode, inverter_policy
                FROM measurement
                WHERE timestamp >= now() - make_interval(days => %s)
                  AND solar_power IS NOT NULL
                ORDER BY timestamp
                """,
                (HISTORY_DAYS,),
            )
            columns = cursor.description
            assert columns is not None
            headers = [column.name for column in columns]
            rows = cursor.fetchall()

    if not rows:
        raise SystemExit(f'No solar power measurements found in the last {HISTORY_DAYS} days.')

    return headers, rows


def write_data(
        headers: list[str],
        rows: list[tuple[object, ...]],
        site_geometry: dict[str, object],
) -> None:
    """
    Write measurements and site geometry to a new CSV file.

    Args:
        headers: Export column names from the query.
        rows: Measurement rows matching the query column order.
        site_geometry: Site geometry column names and their fixed values.
    """
    site_geometry_values = tuple(site_geometry.values())

    with OUTPUT_PATH.open('x', encoding='utf-8', newline='') as output:
        writer = csv.writer(output)
        writer.writerow(
            [*headers, *site_geometry],
        )
        writer.writerows((*row, *site_geometry_values) for row in rows)


def main() -> None:
    """
    Export recent measurements from the configured database to a new CSV file.

    Keep zero-output readings and missing forecasts so the export can show when
    generation starts and stops. Timestamp values are in UTC.

    Raises:
        SystemExit: If the export fails or contains no measurements.
    """

    try:
        site_geometry: dict[str, object] = {
            'latitude_deg': config.LATITUDE,
            'longitude_deg': config.LONGITUDE,
            'panel_tilt_deg': config.PANEL_TILT,
            'panel_orientation_clockwise_from_north_deg': config.PANEL_ORIENTATION,
        }

        headers, rows = query_data()
        write_data(headers, rows, site_geometry)

    except (AttributeError, ValueError, psycopg.Error, OSError) as error:
        raise SystemExit(f'Export failed: {error}') from error

    print(f'Exported {len(rows):,} measurements to {OUTPUT_PATH}')


if __name__ == '__main__':
    main()
