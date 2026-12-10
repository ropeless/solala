"""
Verify delivery of server log records to the GUI.
"""

import logging
import unittest
from contextlib import redirect_stderr
from io import StringIO
from unittest.mock import patch

from nicegui import Client, ui
from nicegui.elements.label import Label

from solala.logger import LOGGER

# noinspection PyProtectedMember
from solala.server.server_log import _GuiLogHandler


class GuiLogHandlerTestCase(unittest.TestCase):

    def test_deleted_console_does_not_block_live_console_or_history(self) -> None:
        # Deliver a record to a live console and replay it after an earlier console dies.
        handler = _GuiLogHandler()
        self.addCleanup(lambda: LOGGER.removeHandler(handler))
        closed_client = Client(ui.page('/'))
        with closed_client:
            closed_console = ui.column()

        live_client = Client(ui.page('/'))
        self.addCleanup(live_client.delete)
        with live_client:
            live_console = ui.column()
            reopened_console = ui.column()

        handler.add(closed_console)
        handler.add(live_console)
        closed_client.delete()
        del closed_client

        record = logging.LogRecord('solala', logging.INFO, '', 0, 'Price forecast updated', (), None)
        errors = StringIO()
        with redirect_stderr(errors):
            handler.emit(record)
        self.assertEqual(errors.getvalue(), '')

        handler.add(reopened_console)
        for console in (live_console, reopened_console):
            with self.subTest(console=console.id):
                lines = [child for child in console if isinstance(child, ui.label)]
                self.assertEqual([line.text for line in lines], [handler.format(record)])

    def test_render_error_does_not_block_other_console(self) -> None:
        # Report a render failure while delivering the record to other consoles.
        handler = _GuiLogHandler()
        self.addCleanup(lambda: LOGGER.removeHandler(handler))
        client = Client(ui.page('/'))
        self.addCleanup(client.delete)
        with client:
            failing_console = ui.column()
            live_console = ui.column()
        handler.add(failing_console)
        handler.add(live_console)

        def render_label(text: str) -> Label:
            if ui.context.slot.parent is failing_console:
                raise RuntimeError('console render failed')
            return Label(text)

        record = logging.LogRecord('solala', logging.INFO, '', 0, 'Price forecast updated', (), None)
        errors = StringIO()
        with (
            redirect_stderr(errors),
            patch('logging.raiseExceptions', True),
            patch('solala.server.server_log.ui.label', side_effect=render_label),
        ):
            handler.emit(record)

        self.assertIn('RuntimeError: console render failed', errors.getvalue())
        lines = [child for child in live_console if isinstance(child, Label)]
        self.assertEqual([line.text for line in lines], [handler.format(record)])
