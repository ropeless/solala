"""Show available, vacant, replaced, and retiring delegate slots."""

import asyncio
from collections.abc import Awaitable, Callable
from functools import partial
from unittest.mock import patch

from nicegui import ui

from solala.control import control_loop
from solala.database.database_service import DatabaseService
from solala.delegates.power_pricer.dummy_power_pricer.dummy_power_pricer import DummyPowerPricer
from solala.runtime.supervisor import RuntimeSupervisor
from solala.runtime.watchdog import ProcessShutdownWatchdog
from solala.server import server
from solala.settings import (
    ConsumerConnection, DummyConsumerConnection, DummyControllerConnection, DummyPricerConnection,
    DummySolarForecasterConnection, Settings,
)
from solala_demo.connection_servers._common import run_connection_demo

_CONSUMER = 'example_consumer'
_SHUTDOWN_OBSERVATION_SECONDS = 15
_PRICER_CLOSE_DELAY_SECONDS = 6


def _slot_controls(
        name: str,
        connect: Callable[[], Awaitable[None]],
        disconnect: Callable[[], Awaitable[None]],
) -> None:
    """
    Add connect, same-settings replacement, and disconnect controls for a slot.
    """
    with ui.row().classes('items-center'):
        ui.label(name).classes('w-40')
        ui.button('Connect or replace', on_click=connect)
        ui.button('Disconnect', on_click=disconnect)


def main() -> None:
    """
    Run a dummy dashboard and retain the HTTP view briefly during demo shutdown.
    """
    controller = DummyControllerConnection()
    pricer = DummyPricerConnection()
    forecaster = DummySolarForecasterConnection()
    consumer = DummyConsumerConnection(current=5)
    consumers: dict[str, ConsumerConnection] = {_CONSUMER: consumer}
    settings = Settings(controller=controller, pricer=pricer, forecaster=forecaster, consumers=consumers)
    observing_shutdown = asyncio.Event()
    original_close = DummyPowerPricer.close

    async def close_pricer(delegate: DummyPowerPricer) -> None:
        """
        Keep the pricer in retirement long enough to inspect its slot.
        """
        if observing_shutdown.is_set():
            await asyncio.sleep(_PRICER_CLOSE_DELAY_SECONDS)
        await original_close(delegate)

    def build_supervisor(
            *,
            database_service: DatabaseService,
            watchdog: ProcessShutdownWatchdog | None,
            on_shutdown: Callable[[], None],
    ) -> RuntimeSupervisor:
        """
        Delay only the HTTP stop callback when shutdown was requested from the demo page.
        """
        def stop_http() -> None:
            if observing_shutdown.is_set():
                asyncio.get_running_loop().call_later(_SHUTDOWN_OBSERVATION_SECONDS, on_shutdown)
            else:
                on_shutdown()

        return RuntimeSupervisor(database_service=database_service, watchdog=watchdog, on_shutdown=stop_http)

    def observe_retirement() -> None:
        """
        Start real shutdown while keeping the Connection tab visible.
        """
        observing_shutdown.set()
        control_loop.exit_control_loop()

    def demo_controls() -> None:
        """
        Build the actions for each dummy delegate slot.
        """
        _slot_controls(
            'Power controller', partial(control_loop.connect_controller, controller), control_loop.disconnect_controller,
        )
        _slot_controls('Power pricer', partial(control_loop.connect_pricer, pricer), control_loop.disconnect_pricer)
        _slot_controls(
            'Solar forecaster', partial(control_loop.connect_forecaster, forecaster), control_loop.disconnect_forecaster,
        )
        _slot_controls(
            'Example consumer', partial(control_loop.connect_consumer, _CONSUMER, consumer),
            partial(control_loop.disconnect_consumer, _CONSUMER),
        )
        ui.label('Reconnect the power pricer before starting shutdown. Restart the demo to repeat shutdown.')
        ui.button('Start shutdown to observe retirement', on_click=observe_retirement)

    with (
        patch.object(DummyPowerPricer, 'close', close_pricer),
        patch.object(server, 'RuntimeSupervisor', build_supervisor),
    ):
        run_connection_demo('Delegate slots', settings, demo_controls)


if __name__ == '__main__':
    main()
