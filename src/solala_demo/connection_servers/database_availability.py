"""Open and withdraw database read admission while the dashboard is running."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date, datetime, time
from typing import Self
from unittest.mock import patch

from nicegui import app, ui

from solala.database import database_service
from solala.database.config import DatabaseConnection
from solala.database.database_service import DatabaseService
from solala.database.measurement import Measurement
from solala.delegates.solar_forecaster.weather_code import WeatherCode
from solala.settings import Settings
from solala.utils.json_extras import JSONDict
from solala.utils.time_extras import now
from solala_demo.connection_servers._common import run_connection_demo


class _DemoPool:
    """
    Serve fixed sample history through the normal database service lifecycle.
    """

    def __init__(self, **_settings: object) -> None:
        self._closed_to_reads = False

    @staticmethod
    async def open(*, wait: bool) -> None:
        """
        Open the in-memory pool.
        """

    def begin_close(self) -> None:
        """
        Stop granting reservations.
        """
        self._closed_to_reads = True

    @staticmethod
    async def wait_drained() -> None:
        """
        Return once the in-memory reads have finished.
        """

    @staticmethod
    async def close() -> None:
        """
        Release the in-memory pool.
        """

    @asynccontextmanager
    async def reserve_database(self) -> AsyncIterator[Self]:
        """
        Give an admitted request access to synthetic history.
        """
        if self._closed_to_reads:
            raise ConnectionError('Demo history is closed to reads')
        yield self

    @staticmethod
    def get_connection_info() -> JSONDict:
        """
        Identify the demo history connection in the Connection tab.
        """
        return {'connection': 'demo history'}

    @staticmethod
    async def get_measurements(day: date) -> tuple[Measurement, ...]:
        """
        Return sample readings for the day selected on the Graphs tab.
        """
        return tuple(
            Measurement(
                timestamp=datetime.combine(day, time(hour), tzinfo=now().tzinfo),
                solar_power=solar_power,
                grid_power=0,
                house_power=600,
                battery_power=600 - solar_power,
                battery_charge=charge,
                buy_price=25,
                feed_in_price=5,
                renewables=50,
                accumulated_solar_energy=energy,
                accumulated_grid_energy_import=0,
                accumulated_grid_energy_export=0,
                accumulated_battery_energy_charge=0,
                accumulated_battery_energy_discharge=0,
                battery_mode='IDLE',
                battery_policy='IDLE',
                inverter_mode='IDLE',
                inverter_policy='IDLE',
                forecast_irradiance=400,
                forecast_temperature=22,
                forecast_power=solar_power,
                forecast_weather=WeatherCode.CLEAR_DAY,
            )
            for hour, solar_power, charge, energy in ((8, 600, 40, 100), (12, 1300, 65, 2200), (16, 800, 75, 4100))
        )


def main() -> None:
    """
    Serve a dashboard that can gain and lose read-only history on demand.
    """
    lock = asyncio.Lock()
    reads_withdrawn = asyncio.Event()

    async def open_reads() -> None:
        """
        Start read-only history through the normal database service.
        """
        async with lock:
            if reads_withdrawn.is_set():
                ui.notify('Restart the demo to reopen history.')
                return
            service: DatabaseService = app.state.solala_database_service
            if not service.available:
                await service.start(DatabaseConnection(role='demo', password=''), recording=False)

    async def withdraw_reads() -> None:
        """
        Withdraw read admission without closing the GUI.
        """
        async with lock:
            service: DatabaseService = app.state.solala_database_service
            if not service.available:
                ui.notify('Open read-only history first.')
                return
            service.quiesce()
            reads_withdrawn.set()

    def demo_controls() -> None:
        """
        Build the actions that open and withdraw sample history.
        """
        ui.button('Open read-only history', on_click=open_reads)
        ui.button('Withdraw history reads', on_click=withdraw_reads)

    with patch.object(database_service, 'SolalaDatabaseConnections', _DemoPool):
        run_connection_demo('Database availability', Settings(), demo_controls)


if __name__ == '__main__':
    main()
