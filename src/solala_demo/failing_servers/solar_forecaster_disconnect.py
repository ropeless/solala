"""
Check that solar forecaster slot-disconnect returns before background resource closure.
"""

from solala.control.control_loop import disconnect_forecaster
from solala.delegates.solar_forecaster.dummy_solar_forecaster.dummy_solar_forecaster import DummySolarForecaster
from solala_demo.failing_servers._slot_disconnect import run_slot_disconnect_demo


def main() -> None:
    """
    Run the dummy server with the solar forecaster slot-disconnect check.
    """
    run_slot_disconnect_demo(slot='forecaster', delegate_type=DummySolarForecaster, disconnect=disconnect_forecaster)


if __name__ == '__main__':
    main()
