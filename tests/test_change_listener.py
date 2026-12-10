"""
Verify shared change notification dispatch.
"""

import unittest
from unittest.mock import create_autospec

from solala.utils.change_listener import ChangeListener, dispatch_change


class ChangeListenerDispatchTests(unittest.TestCase):
    def test_registration_changes_during_scheduling_apply_to_next_dispatch(self) -> None:
        # Schedule every listener in the snapshot even if scheduling changes registrations.
        first = create_autospec(ChangeListener, instance=True)
        second = create_autospec(ChangeListener, instance=True)
        added = create_autospec(ChangeListener, instance=True)
        listeners: list[ChangeListener] = [first, second]
        scheduled: list[ChangeListener] = []

        def schedule(listener: ChangeListener) -> None:
            scheduled.append(listener)
            if listener is first:
                listeners.remove(first)
                listeners.append(added)

        dispatch_change(listeners, schedule)
        self.assertEqual(scheduled, [first, second])

        scheduled.clear()
        dispatch_change(listeners, schedule)
        self.assertEqual(scheduled, [second, added])
