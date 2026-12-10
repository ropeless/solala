"""
Demonstrate a one-shot controller command failure in the GUI.
"""

from solala.delegates.power_controller.dummy_power_controller.dummy_power_controller import (
    FailureLocation,
)
from solala.settings import DummyControllerFailure
from solala_demo.failing_servers._common import run_failing_server


def main() -> None:
    """
    Demonstrate a one-shot battery command failure, retries, and recovery.

    Select DISABLE and watch the System Health occurrence count increase.
    Select ENABLE to let a successful command clear the warning.
    """
    run_failing_server(
        'battery command timeout',
        controller_failure=DummyControllerFailure(
            location=FailureLocation.disable_battery,
            exception=TimeoutError('Simulated battery disable timeout'),
        ),
    )


if __name__ == '__main__':
    main()
