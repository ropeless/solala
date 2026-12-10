"""
Demonstrate measurement collection through the control loop and database service.
"""

import asyncio
import selectors
from datetime import date
from types import FrameType

from solala.utils.local_config_help import config
from solala.database.config import DatabaseConnection
from solala.logger import LOGGER
from solala.runtime.supervisor import RuntimeSupervisor
from solala.runtime.watchdog import ProcessShutdownWatchdog
from solala.server.database import build_database_service
from solala.settings import Settings, DummyControllerConnection, DummyPricerConnection, \
    DummySolarForecasterConnection


async def main(watchdog: ProcessShutdownWatchdog | None = None) -> None:
    """
    Run the control loop briefly and display today's database measurements.

    Args:
        watchdog: Process watchdog supplied by a standalone launcher that owns stop signals.
    """
    database = DatabaseConnection(
        role=config.DATABASE_APP_ROLE,
        password=config.DATABASE_APP_PASSWORD,
        host=config.DATABASE_HOST,
        port=config.DATABASE_PORT,
        database_name=config.DATABASE_NAME,
    )

    settings = Settings(
        controller=DummyControllerConnection(),
        pricer=DummyPricerConnection(),
        forecaster=DummySolarForecasterConnection(),
    )

    database_service = build_database_service()
    runtime = RuntimeSupervisor(database_service=database_service, watchdog=watchdog)
    runtime.start(settings=settings, database=database, recording=config.DATABASE_WRITE)
    loop = asyncio.get_running_loop()

    def request_shutdown(_sig: int, _frame: FrameType | None) -> None:
        """
        Deliver a captured process stop signal on the supervisor's event loop.

        Args:
            _sig: Stop signal number.
            _frame: Interrupted frame, if supplied by the signal module.
        """
        if not loop.is_closed():
            loop.call_soon_threadsafe(runtime.request_shutdown)

    try:
        if watchdog is not None:
            watchdog.attach_signal_handler(request_shutdown)
        try:
            await runtime.wait_started()
            for measurement in await database_service.measurements(date.today()):
                print(measurement)
            print('done.')
        except asyncio.CancelledError:
            task = asyncio.current_task()
            assert task is not None
            if task.cancelling() or not runtime.shutdown_requested:
                raise
            # Join the supervisor when shutdown cancels startup or the history read.
    except BaseException:
        result, = await asyncio.gather(runtime.close(), return_exceptions=True)
        if isinstance(result, BaseException):
            LOGGER.error('Database demo clean-up failed while handling an earlier failure', exc_info=result)
        raise
    else:
        runtime.request_shutdown()
        await runtime.wait()


if __name__ == '__main__':
    process_watchdog = ProcessShutdownWatchdog()
    with process_watchdog.capture_signals():
        asyncio.run(
            main(process_watchdog),
            loop_factory=(lambda: asyncio.SelectorEventLoop(selectors.SelectSelector())),
        )
