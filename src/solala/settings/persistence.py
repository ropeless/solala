"""
Persist the newest committed settings through one asynchronous writer.
"""

import asyncio
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from solala.logger import LOGGER
from solala.settings.codec import encode_settings
from solala.settings.models import Settings


class SettingsWriter:
    """
    Persist settings snapshots in accordance with the control runtime design.

    Use one writer per settings path, with all calls on its owning event loop.
    The writer keeps at most one pending snapshot. A single worker takes
    that snapshot and completes its save before taking another. Start paused,
    so offers replace the pending snapshot without scheduling a save.
    """

    def __init__(self, path: Path | None = None) -> None:
        """
        Create a paused writer for the given path, or a disabled writer without one.
        """
        self._path = path
        self._paused = True
        self._sealed = False
        self._latest_revision = 0
        self._pending: tuple[int, Settings] | None = None
        self._worker: asyncio.Task[None] | None = None

    @property
    def accepting(self) -> bool:
        """
        Return whether persistence can accept offers, including while paused.

        The writer checks revision ordering when it receives an offer.
        """
        return self._path is not None and not self._sealed

    def offer(self, revision: int, snapshot: Settings) -> None:
        """
        Queue a settings snapshot for persistence without suspension.

        Replace any older pending snapshot and leave an active save running.
        Ignore offers when persistence is disabled or sealed, or when the
        revision is no newer than the last accepted revision.

        Args:
            revision: Positive configuration revision assigned by control.
            snapshot: Complete, detached settings snapshot. The caller
                transfers ownership of the snapshot and its nested values.
        """
        if not self.accepting or revision <= self._latest_revision:
            return
        self._latest_revision = revision
        self._pending = revision, snapshot
        if not self._paused:
            self._start_worker()

    def discard_pending_startup_snapshot(self) -> None:
        """
        Discard the pending snapshot while persistence is paused for startup.

        Once persistence is enabled, leave accepted snapshots with the worker.
        """
        if self._paused:
            self._pending = None

    def enable_persistence(self) -> None:
        """
        Enable persistence at the startup checkpoint and schedule any pending save.

        A sealed writer stays sealed. The caller owns any decision to discard
        the startup snapshot before enabling persistence.
        """
        if self._sealed or not self._paused:
            return
        self._paused = False
        self._start_worker()

    def seal(self) -> None:
        """
        Stop accepting offers at cut-off and discard a snapshot still paused for startup.
        """
        self._sealed = True
        self.discard_pending_startup_snapshot()

    async def drain(self) -> None:
        """
        Wait for the worker scheduled at entry without cancelling it.

        Seal the writer first for shutdown so no new save can be scheduled
        after the drain. The worker can continue saving after a caller
        cancels its wait.
        """
        if self._worker is not None:
            await asyncio.shield(self._worker)

    def _start_worker(self) -> None:
        """
        Schedule a worker if a snapshot is pending and no worker is active.
        """
        if self._pending is not None and (self._worker is None or self._worker.done()):
            self._worker = asyncio.create_task(self._save_pending())

    async def _save_pending(self) -> None:
        """
        Save snapshots in revision order, continuing after a failed attempt.
        """
        path = self._path
        assert path is not None
        # Yield out of the commit even when the runtime uses eager tasks.
        await asyncio.sleep(0)
        while self._pending is not None:
            revision, settings = self._pending
            self._pending = None
            try:
                await _save_settings(path, settings)
            except Exception as error:
                LOGGER.error(f'Error saving settings revision {revision} ({type(error).__name__})')
            else:
                LOGGER.info(f'Settings revision {revision} written')


async def _save_settings(path: Path, settings: Settings) -> None:
    """
    Run settings encoding and atomic file replacement off the event loop.
    """
    await asyncio.to_thread(_write_file, path, settings)


def _write_file(path: Path, settings: Settings) -> None:
    """
    Flush a private sibling file and atomically install it at the settings path.

    Flush and close the temporary file before replacement so a failure
    before replacement preserves the previous settings snapshot. Report a
    directory sync failure separately because replacement has already occurred.
    """
    temporary_path = None
    try:
        with NamedTemporaryFile(mode='wb', dir=path.parent, prefix='.solala-settings-', delete=False) as temporary:
            temporary_path = Path(temporary.name)
            temporary.write(encode_settings(settings))
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary_path, path)
        temporary_path = None
    finally:
        if temporary_path is not None:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError as error:
                LOGGER.warning(f'Error removing temporary settings file ({type(error).__name__})')
    if os.name == 'posix':
        _sync_directory(path.parent)


def _sync_directory(directory: Path) -> None:
    """
    Flush the installed directory entry and report uncertain durability separately.
    """
    try:
        descriptor = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    except OSError as error:
        LOGGER.warning(f'Settings file replaced but its directory could not be synced ({type(error).__name__})')
