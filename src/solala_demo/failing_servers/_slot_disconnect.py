"""
Run a dummy server check for slot-disconnect and background clean-up ordering.
"""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Literal
from unittest.mock import patch

from fastapi import HTTPException
from nicegui import app

from solala.control.control_loop import get_settings
from solala.delegates.power_pricer.dummy_power_pricer.dummy_power_pricer import DummyPowerPricer
from solala.delegates.solar_forecaster.dummy_solar_forecaster.dummy_solar_forecaster import DummySolarForecaster
from solala.utils.local_config_help import config
from solala_demo.demo_dummy_server import main as run_dummy_server


def run_slot_disconnect_demo[Delegate: (DummyPowerPricer, DummySolarForecaster)](
        *,
        slot: Literal['pricer', 'forecaster'],
        delegate_type: type[Delegate],
        disconnect: Callable[[], Awaitable[None]],
) -> None:
    """
    Serve a slot-disconnect check with settings persistence disabled.

    The caller supplies the slot name, its dummy delegate type, and the matching
    control package entry point. The check requires a connected delegate.
    """
    check_lock = asyncio.Lock()

    async def disconnect_check() -> dict[str, bool]:
        """
        Observe slot-disconnect while resource closure is held open.

        Release resource closure even if the check times out. The control package
        owns the background clean-up task.
        """
        async with check_lock:
            if getattr(await get_settings(), slot) is None:
                raise HTTPException(status_code=409, detail='Restart the demo to reconnect the dummy delegate.')

            close_started = asyncio.Event()
            release_close = asyncio.Event()
            close_finished = asyncio.Event()
            original_close = delegate_type.close

            async def close(delegate: Delegate) -> None:
                """
                Hold resource closure until the check observes slot-disconnect.
                """
                close_started.set()
                await release_close.wait()
                try:
                    await original_close(delegate)
                finally:
                    close_finished.set()

            with patch.object(delegate_type, original_close.__name__, close):
                request = asyncio.ensure_future(disconnect())
                try:
                    async with asyncio.timeout(5):
                        await close_started.wait()
                        await asyncio.shield(request)
                        slot_vacant = getattr(await get_settings(), slot) is None
                        background_close_pending = not close_finished.is_set()
                finally:
                    release_close.set()
                    await request
                    if close_started.is_set():
                        await asyncio.wait_for(close_finished.wait(), 5)

            return {
                f'{slot}_slot_vacant': slot_vacant,
                'background_close_pending_at_disconnect': background_close_pending,
            }

    config['DUMMY_SETTINGS_PATH'] = None
    app.post('/disconnect-check')(disconnect_check)
    run_dummy_server()
