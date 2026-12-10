"""
Demonstrate a register discovery failure during controller replacement.
"""

from nicegui import ui

from solala.control.control_loop import connect_controller
from solala.control.control_loop_error import ControlLoopError
from solala.delegates.power_controller.dummy_power_controller.dummy_power_controller import (
    FailureLocation,
)
from solala.settings import DummyControllerConnection, DummyControllerFailure
from solala.utils.local_config_help import config
from solala_demo.demo_dummy_server import main as run_dummy_server


async def _try_replacement() -> None:
    """
    Submit a replacement whose register discovery fails during preparation.

    The control package reports the failure and owns delegate clean-up.
    """
    try:
        await connect_controller(DummyControllerConnection(
            failure=DummyControllerFailure(
                location=FailureLocation.get_registers,
                exception=TimeoutError('Simulated register discovery timeout'),
            ),
        ))
    except ControlLoopError:
        ui.notify('Replacement failed. Check the server log.')


def _replacement_check() -> None:
    """
    Build the page that lets the operator request a failing replacement.
    """
    ui.button('Try failing replacement', on_click=_try_replacement)


def main() -> None:
    """
    Run the dummy server with a replacement check page and persistence disabled.
    """
    config['DUMMY_SETTINGS_PATH'] = None
    ui.page('/replacement-check')(_replacement_check)
    run_dummy_server()


if __name__ == '__main__':
    main()
