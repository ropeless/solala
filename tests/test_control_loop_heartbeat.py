"""
Test the control-loop heartbeat and the device reversion interval.
"""

import unittest
from datetime import timedelta
from unittest.mock import patch

from solala.constants import Constants
from solala.control import control_loop
from solala.control.control_loop_error import ControlLoopError
from solala.utils.time_extras import now


class ControlLoopHeartbeatTestCase(unittest.TestCase):
    """
    Verify the completion-based heartbeat and overdue timing contract.
    """

    def test_overdue_uses_last_completed_step_not_iteration_start(self) -> None:
        # Measure lateness from the most recent completed control step.
        state = control_loop._ControlState()
        current = now()
        state.iteration_start = current - timedelta(seconds=100)
        state.last_control_step = current

        with patch.object(control_loop, '_CONTROL_STATE', state):
            self.assertLess(control_loop.loop_check_overdue(), 1.0)

    def test_overdue_is_measured_after_expected_next_completion(self) -> None:
        # Allow a full control interval before counting a step as overdue.
        state = control_loop._ControlState()
        current = now()
        state.last_control_step = current - Constants.LOOP_TIME - timedelta(seconds=3)

        with patch.object(control_loop, '_CONTROL_STATE', state):
            self.assertAlmostEqual(control_loop.loop_check_overdue(), 3.0, delta=0.5)

    def test_overdue_is_never_negative(self) -> None:
        # Clamp early heartbeat readings to zero overdue time.
        state = control_loop._ControlState()
        state.last_control_step = now() + timedelta(seconds=30)

        with patch.object(control_loop, '_CONTROL_STATE', state):
            self.assertEqual(control_loop.loop_check_overdue(), 0.0)

    def test_overdue_threshold_precedes_control_duration(self) -> None:
        # Verify heartbeat detection precedes device command reversion.
        self.assertLess(
            Constants.LOOP_TIME + Constants.OVERDUE_THRESHOLD,
            timedelta(seconds=control_loop._control_duration()),
        )

    def test_fractional_control_duration_is_rejected(self) -> None:
        # Reject a reversion duration that cannot be sent as whole seconds.
        with patch.object(Constants, 'CONTROL_DURATION', timedelta(seconds=10, milliseconds=900)):
            with self.assertRaisesRegex(ControlLoopError, 'whole number of seconds'):
                control_loop._control_duration()


if __name__ == '__main__':
    unittest.main()
