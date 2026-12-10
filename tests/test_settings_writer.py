"""
Test settings storage independently of the control and server packages.
"""

import asyncio
import unittest
from pathlib import Path
from unittest.mock import patch

from solala.settings import Settings
from solala.settings.persistence import SettingsWriter
from solala.settings import persistence
from tests.unittest_fixture import temporary_fixture_directory


class SettingsWriterTestCase(unittest.IsolatedAsyncioTestCase):
    """
    Verify the startup gate, revision ordering and atomic replacement.
    """

    async def test_checkpoint_keeps_only_newest_supplied_snapshot(self) -> None:
        # Save the newest startup snapshot after enabling writes.
        path = self.enterContext(temporary_fixture_directory()) / 'settings.json'
        writer = SettingsWriter(path)
        writer.offer(1, Settings(fixed_limit_pct=20))
        writer.offer(2, Settings(fixed_limit_pct=30))
        writer.offer(1, Settings(fixed_limit_pct=40))
        await writer.drain()
        self.assertFalse(path.exists())

        with patch.object(persistence, '_write_file', wraps=persistence._write_file) as write:
            writer.enable_persistence()
            writer.seal()
            writer.offer(3, Settings(fixed_limit_pct=40))
            await writer.drain()

        write.assert_called_once()
        self.assertEqual(Settings.model_validate_json(path.read_bytes()).fixed_limit_pct, 30)

    async def test_restore_checkpoint_discards_pending_without_rewriting_file(self) -> None:
        # Preserve the original file bytes and accept later operator changes.
        path = self.enterContext(temporary_fixture_directory()) / 'settings.json'
        original = b'{ "fixed_limit_pct": 20 }'
        path.write_bytes(original)
        writer = SettingsWriter(path)
        writer.offer(1, Settings(fixed_limit_pct=30))
        writer.discard_pending_startup_snapshot()
        writer.enable_persistence()
        await writer.drain()
        self.assertEqual(path.read_bytes(), original)

        writer.offer(2, Settings(fixed_limit_pct=40))
        await writer.drain()
        self.assertEqual(Settings.model_validate_json(path.read_bytes()).fixed_limit_pct, 40)

    async def test_seal_before_checkpoint_discards_pending(self) -> None:
        # Leave a paused startup snapshot unsaved after cut-off.
        path = self.enterContext(temporary_fixture_directory()) / 'settings.json'
        writer = SettingsWriter(path)
        writer.offer(1, Settings(fixed_limit_pct=30))
        writer.seal()
        writer.enable_persistence()
        writer.offer(2, Settings(fixed_limit_pct=40))
        await writer.drain()
        self.assertFalse(path.exists())

    async def test_failed_replace_preserves_previous_file_and_allows_later_save(self) -> None:
        # Keep the last good bytes and redact the save error when replacement fails.
        directory = self.enterContext(temporary_fixture_directory())
        path = directory / 'settings.json'
        original = b'{ "fixed_limit_pct": 20 }'
        path.write_bytes(original)
        writer = SettingsWriter(path)
        writer.enable_persistence()
        with (
            patch.object(persistence.os, 'replace', side_effect=PermissionError('private file details')),
            self.assertLogs(persistence.LOGGER, level='ERROR') as logs,
        ):
            writer.offer(1, Settings(fixed_limit_pct=30))
            await writer.drain()

        self.assertEqual(logs.output, ['ERROR:solala:Error saving settings revision 1 (PermissionError)'])
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(list(directory.iterdir()), [path])
        writer.offer(2, Settings(fixed_limit_pct=40))
        await writer.drain()
        self.assertEqual(Settings.model_validate_json(path.read_bytes()).fixed_limit_pct, 40)

    async def test_cancelling_drain_leaves_active_and_pending_saves_owned_by_writer(self) -> None:
        # Drain the last pending snapshot after a waiter stops waiting.
        path = self.enterContext(temporary_fixture_directory()) / 'settings.json'
        writer = SettingsWriter(path)
        writer.enable_persistence()
        started = asyncio.Event()
        release = asyncio.Event()
        save_settings = persistence._save_settings

        async def pause_save(destination: Path, settings: Settings) -> None:
            """
            Hold persistence until the caller has cancelled its drain request.
            """
            started.set()
            await release.wait()
            await save_settings(destination, settings)

        with patch.object(persistence, '_save_settings', side_effect=pause_save):
            writer.offer(1, Settings(fixed_limit_pct=20))
            try:
                await asyncio.wait_for(started.wait(), 2)
                writer.offer(2, Settings(fixed_limit_pct=30))
                writer.discard_pending_startup_snapshot()
                writer.seal()
                waiting = asyncio.create_task(writer.drain())
                await asyncio.sleep(0)
                waiting.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await waiting
                self.assertFalse(path.exists())
            finally:
                release.set()
                await writer.drain()
        self.assertEqual(Settings.model_validate_json(path.read_bytes()).fixed_limit_pct, 30)
