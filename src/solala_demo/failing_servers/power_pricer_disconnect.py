"""
Check that power pricer slot-disconnect returns before background resource closure.
"""

from solala.control.control_loop import disconnect_pricer
from solala.delegates.power_pricer.dummy_power_pricer.dummy_power_pricer import DummyPowerPricer
from solala_demo.failing_servers._slot_disconnect import run_slot_disconnect_demo


def main() -> None:
    """
    Run the dummy server with the power pricer slot-disconnect check.
    """
    run_slot_disconnect_demo(slot='pricer', delegate_type=DummyPowerPricer, disconnect=disconnect_pricer)


if __name__ == '__main__':
    main()
