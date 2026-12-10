"""
Exercise register reads and writes through the GUI updater.
"""

import asyncio
import re
import unittest
from itertools import count
from unittest.mock import AsyncMock, MagicMock, patch

from nicegui import Client, events, ui

from solala.constants import Constants
from solala.control.power_consumer_manager import PowerConsumerManager
from solala.control.consumer_register import ConsumerRegister
from solala.delegates.power_consumer.dummy_power_consumer.dummy_power_consumer import DummyPowerConsumer
from solala.delegates.power_consumer.matter_power_consumer.matter_power_consumer import MatterPowerConsumer
from solala.registers.bank_manager import BankManager
from solala.registers.errors import RegisterWriteError
from solala.registers.register import Register, WritableRegister
from solala.registers.register_bank import RegisterBank
from solala.registers.register_constraint import PERCENTAGE, RegisterConstraint, enum_ints_coded
from solala.registers.types import RegisterType, RegisterValue
from solala.server.page_session import PageSession
from solala.server.page_updaters import RegistersUpdater
from solala.server.register_filter import compile_register_filter


def _managed_bank(bank: RegisterBank) -> BankManager:
    access = BankManager()
    access.publish(bank)
    return access


class _Register(Register):
    def __init__(self, value: int) -> None:
        super().__init__(int)
        self.value = value
        self.calls = 0
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()

    async def get(self) -> int:
        self.calls += 1
        self.started.set()
        await self.release.wait()
        return self.value


class _WritableRegister(WritableRegister):
    def __init__(
            self,
            constraints: tuple[RegisterConstraint, ...] = (PERCENTAGE,),
            *,
            reg_type: RegisterType = int,
    ) -> None:
        super().__init__(reg_type, constraints=constraints)
        self.value: RegisterValue = False if reg_type is bool else 10
        self.writes: list[RegisterValue] = []

    async def get(self) -> RegisterValue:
        return self.value

    async def _set(self, value: RegisterValue) -> None:
        self.writes.append(value)


class RegisterWriteDialogTestCase(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _pencil_event(updater: RegistersUpdater) -> events.GenericEventArguments:
        sender = updater._registers_element
        match = re.search(r'<button[^>]* value="([^"]+)"', sender.content)
        assert match is not None
        return events.GenericEventArguments(sender=sender, client=sender.client, args=match[1])

    async def test_copy_button_reports_browser_clipboard_result(self) -> None:
        # Provide feedback when copying succeeds, has no rows, or is blocked by the browser.
        access = _managed_bank(RegisterBank({'limit': 10}))
        session = MagicMock(closed=False, controls_locked=False)
        with (
            patch('solala.server.page_updaters.control_loop.get_register_bank_access', return_value=access),
            patch('solala.server.page_updaters.control_loop.request_consumer_register_discovery'),
            patch('solala.server.page_updaters.ui.notify') as notify,
            Client(ui.page('/register-copy-test')) as client,
        ):
            self.addCleanup(client.delete)
            RegistersUpdater(session)
            button = next(
                element for element in client.elements.values() if element._props.get('aria-label') == 'Copy registers'
            )
            listener = next(iter(button._event_listeners))
            button._handle_event({'listener_id': listener, 'args': 'copied'})
            notify.assert_called_once_with('Registers copied', type='positive')

            notify.reset_mock()
            button._handle_event({'listener_id': listener, 'args': 'empty'})
            notify.assert_called_once_with('No registers to copy')

            notify.reset_mock()
            button._handle_event({'listener_id': listener, 'args': 'failed'})
            notify.assert_called_once_with(
                'Could not copy registers. Select the text and copy it manually.', type='warning',
            )

    async def test_session_cleanup_skips_dialog_deleted_with_client(self) -> None:
        # Leave the dialog alone when NiceGUI has already removed it with the client.
        access = _managed_bank(RegisterBank({}))
        session = PageSession(MagicMock(), AsyncMock())
        self.addAsyncCleanup(session.close)
        with (
            patch('solala.server.page_updaters.control_loop.get_register_bank_access', return_value=access),
            patch('solala.server.page_updaters.control_loop.request_consumer_register_discovery'),
            patch('solala.server.page_session.LOGGER') as logger,
        ):
            client = Client(ui.page('/register-write-test'))
            with client:
                updater = RegistersUpdater(session)

            client.delete()
            with self.assertNoLogs('nicegui', level='WARNING'):
                await session.close()

        self.assertTrue(updater._write_dialog.is_deleted)
        logger.exception.assert_not_called()

    async def test_stale_pencil_cannot_open_dialog_for_a_replacement(self) -> None:
        access = _managed_bank(RegisterBank({'limit': _WritableRegister()}))
        session = MagicMock(closed=False, controls_locked=False)
        with (patch('solala.server.page_updaters.control_loop.get_register_bank_access', return_value=access),
              patch('solala.server.page_updaters.control_loop.request_consumer_register_discovery'),
              patch('nicegui.core.loop', asyncio.get_running_loop()),
              Client(ui.page('/register-write-test')) as client):
            self.addCleanup(client.delete)
            updater = RegistersUpdater(session)
            old_click = self._pencil_event(updater)
            self.assertEqual(old_click.args, '1')
            await updater._read_values(0, reread_cached=False)
            updater._refresh_catalog()
            updater._render()
            self.assertEqual(self._pencil_event(updater).args, old_click.args)

            access.publish(RegisterBank({'limit': _WritableRegister((), reg_type=bool)}))
            updater._open_write_dialog(old_click)
            self.assertFalse(updater._write_dialog.value)
            updater._refresh_catalog()
            updater._render()
            updater._open_write_dialog(old_click)
            self.assertFalse(updater._write_dialog.value)

            replacement_click = self._pencil_event(updater)
            self.assertEqual(replacement_click.args, '2')
            updater._open_write_dialog(replacement_click)
            self.assertTrue(updater._write_dialog.value)
            self.assertTrue(any(isinstance(element, ui.radio) for element in updater._write_dialog.descendants()))

    async def test_catalogue_change_renders_before_pending_reads_finish(self) -> None:
        unchanged = _Register(20)
        access = _managed_bank(RegisterBank({'limit': _WritableRegister(), 'removed': 30, 'unchanged': unchanged}))
        session = MagicMock(closed=False, controls_locked=False)
        with (patch('solala.server.page_updaters.control_loop.get_register_bank_access', return_value=access),
              patch('solala.server.page_updaters.control_loop.request_consumer_register_discovery'),
              patch('nicegui.core.loop', asyncio.get_running_loop()),
              Client(ui.page('/register-write-test')) as client):
            self.addCleanup(client.delete)
            updater = RegistersUpdater(session)
            await updater._read_values(0, reread_cached=False)
            rows = updater._registers_element
            self.assertIn('limit = 10', rows.content)
            self.assertIn('removed = 30', rows.content)
            self.assertIn('<button', rows.content)

            replacement = _Register(15)
            unchanged.value = 25
            for register in (replacement, unchanged):
                register.release.clear()
            access.publish(RegisterBank({'limit': replacement, 'unchanged': unchanged, 'added': 40}))
            await updater.update()
            task = updater._read_task
            assert task is not None
            try:
                self.assertIn('>limit<', rows.content)
                self.assertNotIn('removed', rows.content)
                self.assertNotIn('<button', rows.content)
                self.assertIn('unchanged = 20', rows.content)
                async with asyncio.timeout(2):
                    while 'added = 40' not in rows.content:
                        await asyncio.sleep(0)
                self.assertFalse(task.done())
                self.assertIn('unchanged = 20', rows.content)
            finally:
                replacement.release.set()
                unchanged.release.set()
                await asyncio.wait_for(task, 2)
            self.assertIn('limit = 15', rows.content)
            self.assertIn('unchanged = 25', rows.content)

    async def test_dialog_cannot_write_to_a_replacement_under_the_same_name(self) -> None:
        register = _WritableRegister()
        access = _managed_bank(RegisterBank({'limit': register}))
        session = MagicMock(closed=False, controls_locked=False)
        with (patch('solala.server.page_updaters.control_loop.get_register_bank_access', return_value=access),
              patch('solala.server.page_updaters.control_loop.request_consumer_register_discovery'),
              patch('nicegui.core.loop', asyncio.get_running_loop()),
              Client(ui.page('/register-write-test')) as client):
            self.addCleanup(client.delete)
            updater = RegistersUpdater(session)
            updater._open_write_dialog(self._pencil_event(updater))
            dialog = updater._write_dialog
            field = next(element for element in dialog.descendants() if isinstance(element, ui.input))
            write = next(element for element in dialog.descendants()
                         if isinstance(element, ui.button) and element.text == 'Write')
            field.set_value('25')
            self.assertTrue(write.enabled)

            replacement = _WritableRegister()
            access.publish(RegisterBank({'limit': replacement}))
            write._handle_event({'listener_id': next(iter(write._event_listeners)), 'args': []})
            async with asyncio.timeout(1):
                while write.enabled:
                    await asyncio.sleep(0)

            labels = {element.text for element in dialog.descendants() if isinstance(element, ui.label)}
            self.assertIn('Register changed. Cancel and reopen the dialog.', labels)
            self.assertTrue(dialog.value)
            session.refresh.assert_not_called()
            self.assertEqual(register.writes, [])
            self.assertEqual(replacement.writes, [])

    async def test_control_lock_closes_dialog_and_blocks_queued_edit_actions(self) -> None:
        # Remove register editing on lock, including a click already queued for a dialog.
        register = _WritableRegister()
        access = _managed_bank(RegisterBank({'limit': register}))
        session = MagicMock(closed=False, controls_locked=True)
        with (patch('solala.server.page_updaters.control_loop.get_register_bank_access', return_value=access),
              patch('solala.server.page_updaters.control_loop.request_consumer_register_discovery'),
              patch('nicegui.core.loop', asyncio.get_running_loop()),
              Client(ui.page('/register-write-test')) as client):
            self.addCleanup(client.delete)
            updater = RegistersUpdater(session)
            self.assertNotIn('Write register', updater._registers_element.content)

            session.controls_locked = False
            updater._control_lock_changed(False)
            pencil = self._pencil_event(updater)
            updater._open_write_dialog(pencil)
            dialog = updater._write_dialog
            self.assertTrue(dialog.value)
            write = next(element for element in dialog.descendants()
                         if isinstance(element, ui.button) and element.text == 'Write')

            session.controls_locked = True
            updater._control_lock_changed(True)
            write._handle_event({'listener_id': next(iter(write._event_listeners)), 'args': []})
            updater._open_write_dialog(pencil)
            await asyncio.sleep(0)

            self.assertFalse(dialog.value)
            self.assertNotIn('Write register', updater._registers_element.content)
            session.accept_control_action.assert_not_called()
            self.assertEqual(register.writes, [])

    async def test_disabled_controls_hide_slider_and_keep_registers_read_only(self) -> None:
        # Keep register writes disabled even if a control lock reports unlocked.
        access = _managed_bank(RegisterBank({'limit': _WritableRegister()}))
        lock = MagicMock(locked=False)
        session = PageSession(MagicMock(), AsyncMock(), control_lock=lock)
        self.addAsyncCleanup(session.close)
        with (patch.object(Constants, 'CONTROLS_ENABLED', False),
              patch('solala.server.page_updaters.ControlLockSlider') as slider,
              patch('solala.server.page_updaters.control_loop.get_register_bank_access', return_value=access),
              patch('solala.server.page_updaters.control_loop.request_consumer_register_discovery'),
              Client(ui.page('/register-write-test')) as client):
            self.addCleanup(client.delete)
            updater = RegistersUpdater(session)
            slider.assert_not_called()
            self.assertNotIn('Write register', updater._registers_element.content)
            session.set_controls_locked(False)
            self.assertFalse(session.accept_control_action())
            lock.set_locked.assert_not_called()
            lock.accept_action.assert_not_called()

    async def test_boolean_preselects_false_and_writes_the_selected_boolean(self) -> None:
        register = _WritableRegister((), reg_type=bool)
        bank = RegisterBank({'switch': register})
        session = MagicMock(closed=False, controls_locked=False, accept_control_action=MagicMock(return_value=True))
        refreshed = asyncio.Event()
        session.refresh.side_effect = lambda _: refreshed.set()
        with (patch('solala.server.page_updaters.control_loop.get_register_bank_access',
                    return_value=_managed_bank(bank)),
              patch('solala.server.page_updaters.control_loop.request_consumer_register_discovery'),
              patch('nicegui.core.loop', asyncio.get_running_loop()),
              Client(ui.page('/register-write-test')) as client):
            self.addCleanup(client.delete)
            updater = RegistersUpdater(session)
            await updater._read_values(0, reread_cached=False)
            updater._open_write_dialog(self._pencil_event(updater))
            dialog = updater._write_dialog
            radio = next(element for element in dialog.descendants() if isinstance(element, ui.radio))
            write = next(element for element in dialog.descendants()
                         if isinstance(element, ui.button) and element.text == 'Write')
            options = radio.options
            assert isinstance(options, dict)
            self.assertEqual(set(options.values()), {'True', 'False'})
            self.assertEqual(options[radio.value], 'False')
            self.assertTrue(write.enabled)
            radio.set_value(next(key for key, label in options.items() if label == 'True'))
            labels = {element.text for element in dialog.descendants() if isinstance(element, ui.label)}
            self.assertIn('Current value: False', labels)
            self.assertEqual(register.writes, [])

            write._handle_event({'listener_id': next(iter(write._event_listeners)), 'args': []})
            await asyncio.wait_for(refreshed.wait(), 1)
            self.assertEqual(len(register.writes), 1)
            self.assertIs(register.writes[0], True)

    async def test_unconfirmed_switch_write_reads_fresh_state_without_retrying(self) -> None:
        consumer = MatterPowerConsumer('localhost', 5580, node_id=1, endpoint_id=1)
        access = _managed_bank(RegisterBank({'status/power/consumer/plug/on': consumer.switch_register}))
        session = MagicMock(closed=False, controls_locked=False, accept_control_action=MagicMock(return_value=True))
        commands: list[str] = []
        on = False

        async def request(command: str, **parameters: object) -> list[dict[str, object]]:
            nonlocal on
            commands.append(command)
            if command == 'device_command':
                self.assertEqual(parameters['command_name'], 'On')
                on = True
                raise TimeoutError('Switch response timed out')
            self.assertEqual(command, 'get_nodes')
            return [{'node_id': 1, 'available': True, 'attributes': {'1/6/0': on}}]

        with (patch.object(consumer, '_request', side_effect=request),
              patch('solala.server.page_updaters.control_loop.get_register_bank_access', return_value=access),
              patch('solala.server.page_updaters.control_loop.request_consumer_register_discovery'),
              patch('nicegui.core.loop', asyncio.get_running_loop()),
              Client(ui.page('/register-write-test')) as client):
            self.addCleanup(client.delete)
            updater = RegistersUpdater(session)
            await updater._read_values(0, reread_cached=False)
            reading, = updater._readings.values()
            self.assertIs(reading.value, False)
            updater._open_write_dialog(self._pencil_event(updater))
            dialog = updater._write_dialog
            current = next(element for element in dialog.descendants()
                           if isinstance(element, ui.label) and element.text == 'Current value: False')
            radio = next(element for element in dialog.descendants() if isinstance(element, ui.radio))
            write = next(element for element in dialog.descendants()
                         if isinstance(element, ui.button) and element.text == 'Write')
            options = radio.options
            assert isinstance(options, dict)
            proposed = next(key for key, label in options.items() if label == 'True')
            radio.set_value(proposed)
            with self.assertLogs('solala', level='ERROR'):
                write._handle_event({'listener_id': next(iter(write._event_listeners)), 'args': []})
                async with asyncio.timeout(1):
                    while current.text != 'Current value: True':
                        await asyncio.sleep(0)

            self.assertFalse(access.is_current(reading))
            self.assertTrue(dialog.value)
            self.assertEqual(radio.value, proposed)
            self.assertIn('Switch response timed out', {
                element.text for element in dialog.descendants() if isinstance(element, ui.label)
            })
            self.assertEqual(commands, ['get_nodes', 'device_command', 'get_nodes'])
            session.refresh.assert_not_called()

    async def test_enum_preselects_current_value_and_writes_selected_code(self) -> None:
        constraint = enum_ints_coded({'Off': 10, 'On': 20, 'Out of range': 101})
        register = _WritableRegister((constraint, PERCENTAGE))
        bank = RegisterBank({'mode': register})
        session = MagicMock(closed=False, controls_locked=False, accept_control_action=MagicMock(return_value=True))
        refreshed = asyncio.Event()
        session.refresh.side_effect = lambda _: refreshed.set()
        with (patch('solala.server.page_updaters.control_loop.get_register_bank_access',
                    return_value=_managed_bank(bank)),
              patch('solala.server.page_updaters.control_loop.request_consumer_register_discovery'),
              patch('nicegui.core.loop', asyncio.get_running_loop()),
              Client(ui.page('/register-write-test')) as client):
            self.addCleanup(client.delete)
            updater = RegistersUpdater(session)
            dialog = updater._write_dialog
            event = self._pencil_event(updater)
            updater._open_write_dialog(event)
            radio = next(element for element in dialog.descendants() if isinstance(element, ui.radio))
            write = next(element for element in dialog.descendants()
                         if isinstance(element, ui.button) and element.text == 'Write')
            self.assertIsNone(radio.value)
            self.assertFalse(write.enabled)
            labels = {element.text for element in dialog.descendants() if isinstance(element, ui.label)}
            self.assertIn('Current value: Unavailable', labels)
            dialog.value = False

            register.value = 20.0
            await updater._read_values(0, reread_cached=False)
            updater._open_write_dialog(event)
            radio = next(element for element in dialog.descendants() if isinstance(element, ui.radio))
            write = next(element for element in dialog.descendants()
                         if isinstance(element, ui.button) and element.text == 'Write')
            self.assertFalse(any(isinstance(element, ui.input) for element in dialog.descendants()))
            labels = {element.text for element in dialog.descendants() if isinstance(element, ui.label)}
            self.assertNotIn(constraint.description, labels)
            self.assertIn(PERCENTAGE.description, labels)
            options = radio.options
            assert isinstance(options, dict)
            self.assertEqual(list(options.values()), ['10: Off', '20: On', '101: Out of range'])
            self.assertEqual(radio.props[':option-disable'], 'option => [2].includes(option.value)')
            self.assertEqual(options[radio.value], '20: On')
            self.assertTrue(write.enabled)
            radio.set_value(next(key for key, label in options.items() if label == '101: Out of range'))
            self.assertFalse(write.enabled)
            radio.set_value(next(key for key, label in options.items() if label == '10: Off'))
            self.assertEqual(register.writes, [])

            write._handle_event({'listener_id': next(iter(write._event_listeners)), 'args': []})
            await asyncio.wait_for(refreshed.wait(), 1)
            self.assertEqual(register.writes, [10])
            self.assertFalse(dialog.value)

    async def test_validates_each_edit_and_writes_only_on_submit(self) -> None:
        register = _WritableRegister()
        bank = RegisterBank({'limit': register, 'read_only': 1})
        session = MagicMock(closed=False, controls_locked=False, accept_control_action=MagicMock(return_value=True))
        refreshed = asyncio.Event()
        session.refresh.side_effect = lambda _: refreshed.set()
        with (patch('solala.server.page_updaters.control_loop.get_register_bank_access',
                    return_value=_managed_bank(bank)),
              patch('solala.server.page_updaters.control_loop.request_consumer_register_discovery'),
              patch('nicegui.core.loop', asyncio.get_running_loop()),
              Client(ui.page('/register-write-test')) as client):
            self.addCleanup(client.delete)
            updater = RegistersUpdater(session)
            dialog = updater._write_dialog
            await updater._read_values(0, reread_cached=False)
            sender = updater._registers_element
            self.assertFalse(sender._props['sanitize'])
            self.assertEqual(sender.content.count('<button'), 1)
            self.assertEqual(sender.content.count('<svg'), 1)
            self.assertNotIn('>edit<', sender.content)
            updater._open_write_dialog(self._pencil_event(updater))

            field = next(element for element in dialog.descendants() if isinstance(element, ui.input))
            write = next(element for element in dialog.descendants()
                         if isinstance(element, ui.button) and element.text == 'Write')
            labels = {element.text: element for element in dialog.descendants() if isinstance(element, ui.label)}
            self.assertIn('limit', labels)
            self.assertIn('Type: int', labels)
            current = labels['Current value: 10']
            self.assertIn(PERCENTAGE.description, labels)
            error = labels['invalid input']
            field.set_value('25')
            self.assertTrue(error.visible)
            self.assertIn('invisible', error.classes)
            self.assertTrue(write.enabled)
            field.set_value('101')
            self.assertTrue(error.visible)
            self.assertNotIn('invisible', error.classes)
            self.assertFalse(write.enabled)
            field.set_value('25')
            self.assertTrue(error.visible)
            self.assertIn('invisible', error.classes)
            self.assertTrue(write.enabled)
            self.assertEqual(register.writes, [])
            session.accept_control_action.assert_not_called()

            click = {'listener_id': next(iter(write._event_listeners)), 'args': []}
            details = next(element for element in dialog.descendants() if isinstance(element, ui.expansion))
            self.assertFalse(details.visible)

            async def apply_without_confirmation(_: RegisterValue) -> None:
                register.value = 15
                raise RegisterWriteError('Write not confirmed', ('Expected 25, read 15',))

            with patch.object(register, '_set', side_effect=apply_without_confirmation) as failed_write:
                write._handle_event(click)
                async with asyncio.timeout(1):
                    while current.text != 'Current value: 15':
                        await asyncio.sleep(0)
                failed_write.assert_awaited_once_with(25)
            self.assertTrue(dialog.value)
            self.assertTrue(write.enabled)
            self.assertFalse(refreshed.is_set())
            self.assertTrue(details.visible)
            self.assertEqual(field.value, '25')
            failure_labels = {element.text for element in dialog.descendants() if isinstance(element, ui.label)}
            self.assertIn('Write not confirmed', failure_labels)
            self.assertIn('Expected 25, read 15', failure_labels)

            write._handle_event(click)
            await asyncio.wait_for(refreshed.wait(), 1)
            self.assertEqual(register.writes, [25])
            self.assertEqual(session.accept_control_action.call_count, 2)
            self.assertFalse(dialog.value)
            self.assertFalse(details.visible)


class RegistersUpdaterTestCase(unittest.IsolatedAsyncioTestCase):
    """
    Exercise register reads without creating NiceGUI elements.
    """

    def setUp(self) -> None:
        self.session = MagicMock()
        self.session.closed = False
        self.tasks: list[asyncio.Task[None]] = []
        self.session.add_task.side_effect = self.tasks.append
        self.bank = {'first': _Register(1), 'second': _Register(2)}
        self.access = BankManager()
        self.owner = self.access.open_connection('power controller')
        self.other_owner = self.access.open_connection('power consumer test')
        self.access.publish(RegisterBank(self.bank), owners={'first': self.owner, 'second': self.other_owner})
        self.updater = object.__new__(RegistersUpdater)
        self.updater._session = self.session
        self.updater._access = self.access
        self.updater._pencil_token_sequence = count(1)
        self.updater._pencil_tokens = {}
        self.updater._entries = {}
        self.updater._refresh_catalog()
        self.updater._readings = {}
        self.updater._read_generation = 0
        self.updater._read_task = None
        self.updater._filter = compile_register_filter('')
        self.updater._on_filter_change = None
        self.updater._error = MagicMock()
        self.updater._input = MagicMock()
        self.updater._render = MagicMock()

    async def asyncTearDown(self) -> None:
        for task in self.tasks:
            if not task.done():
                task.cancel()
        if self.tasks:
            await asyncio.gather(*self.tasks, return_exceptions=True)
        for register in self.bank.values():
            register.release.set()
        for owner in (self.owner, self.other_owner):
            owner.begin_drain()
            await owner.wait_drained()
            await owner.close()

    def _values(self) -> dict[str, RegisterValue | None]:
        return {name: reading.value for name, reading in self.updater._readings.items()}

    async def _wait_for_read(self) -> None:
        task = self.updater._read_task
        assert task is not None
        await asyncio.wait_for(task, 1)

    async def test_filter_limits_reads_and_reuses_values_in_iteration(self) -> None:
        self.updater.set_filter('first')
        await self._wait_for_read()
        self.assertEqual(self._values(), {'first': 1})
        self.assertEqual(self.bank['second'].calls, 0)

        self.updater.set_filter('')
        await self._wait_for_read()
        self.assertEqual(self._values(), {'first': 1, 'second': 2})
        self.assertEqual(self.bank['first'].calls, 1)

    async def test_new_iteration_invalidates_cached_values(self) -> None:
        self.updater.set_filter('')
        await self._wait_for_read()
        self.bank['first'].value = 3

        await self.updater.update()
        await self._wait_for_read()

        self.assertEqual(self._values()['first'], 3)
        self.assertEqual(self.bank['first'].calls, 2)

    async def test_cancelled_read_cannot_publish_stale_result(self) -> None:
        self.bank['first'].release.clear()
        self.updater.set_filter('')
        await self.bank['first'].started.wait()

        self.updater.set_filter('second')
        await self._wait_for_read()
        self.assertEqual(self._values(), {'second': 2})
        self.bank['first'].release.set()
        await asyncio.sleep(0)
        self.assertEqual(self._values(), {'second': 2})

    async def test_slow_register_does_not_delay_the_other_rows(self) -> None:
        self.bank['first'].release.clear()
        visible = asyncio.Event()

        def render() -> None:
            if self._values().get('second') == 2:
                visible.set()

        self.updater._render = render
        self.updater.set_filter('')
        await asyncio.wait_for(visible.wait(), 1)
        self.assertEqual(self._values(), {'second': 2})
        self.bank['first'].release.set()
        await self._wait_for_read()
        self.assertEqual(self._values(), {'first': 1, 'second': 2})

    async def test_superseded_read_cannot_publish_after_cancellation(self) -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def cancellation_resistant_get() -> int:
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()
            return 99

        self.bank['first'].get = cancellation_resistant_get
        self.updater.set_filter('first')
        old_task = self.updater._read_task
        try:
            await started.wait()
            self.updater.set_filter('second')
            await self._wait_for_read()
        finally:
            release.set()
        assert old_task is not None
        with self.assertRaises(asyncio.CancelledError):
            await old_task

        self.assertEqual(self._values(), {'second': 2})

    async def test_new_iteration_joins_in_flight_read(self) -> None:
        self.updater.set_filter('')
        await self._wait_for_read()
        self.bank['first'].started.clear()
        self.bank['first'].release.clear()
        self.bank['second'].value = 3
        await self.updater.update()
        try:
            async with asyncio.timeout(2):
                await self.bank['first'].started.wait()
                while self._values().get('second') != 3:
                    await asyncio.sleep(0)
            self.assertEqual(self._values(), {'first': 1, 'second': 3})

            self.bank['second'].value = 4
            await self.updater.update()
            self.assertEqual(self._values(), {'first': 1, 'second': 3})
            async with asyncio.timeout(2):
                while self._values().get('second') != 4:
                    await asyncio.sleep(0)
            self.assertEqual(self._values(), {'first': 1, 'second': 4})
            self.bank['first'].value = 7
        finally:
            self.bank['first'].release.set()
            await self._wait_for_read()
        self.assertEqual(self._values(), {'first': 7, 'second': 4})
        self.assertEqual(self.bank['first'].calls, 2)

    async def test_bank_replacement_discards_old_results(self) -> None:
        self.bank['first'].release.clear()
        self.updater.set_filter('first')
        await self.bank['first'].started.wait()

        self.access.publish(RegisterBank({'first': _Register(5)}), owners={'first': self.other_owner})
        await self.updater.update()
        await self._wait_for_read()
        self.assertEqual(self._values(), {'first': 5})

        self.bank['first'].release.set()
        await asyncio.sleep(0)
        self.assertEqual(self._values(), {'first': 5})

    async def test_close_cancels_pending_read(self) -> None:
        self.bank['first'].release.clear()
        self.updater.set_filter('first')
        await self.bank['first'].started.wait()
        self.session.closed = True
        task = self.updater._read_task
        assert task is not None
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self._values(), {})

    async def test_failed_read_remains_unknown(self) -> None:
        with (patch.object(self.bank['first'], 'get', side_effect=RuntimeError('unavailable')),
              self.assertLogs('solala', level='DEBUG') as logs):
            self.updater.set_filter('first')
            task = self.updater._read_task
            assert task is not None
            await task
        self.assertEqual(self._values(), {})
        self.assertEqual(logs.records[0].getMessage(), 'Failed to read register first')
        self.assertIsNotNone(logs.records[0].exc_info)

    async def test_pending_consumer_register_is_quiet_and_reads_after_refresh(self) -> None:
        # Leave pending discovery quiet and show the register after refresh.
        published = asyncio.Event()
        delegate = DummyPowerConsumer(power=120, current=1)
        consumer = PowerConsumerManager(
            consumer_name='meter',
            consumer=delegate,
            on_status_complete=lambda *_: published.set(),
            on_registers_complete=lambda *_: None,
        )
        self.addAsyncCleanup(consumer.close)
        name = 'status/power/consumer/plug/power'
        bank = RegisterBank({name: ConsumerRegister(consumer, 'power', float)})
        self.access.publish(bank, owners={name: self.owner})
        self.updater._refresh_catalog()

        with self.assertNoLogs('solala', level='DEBUG'):
            await self.updater._read_values(0, reread_cached=False)
            self.assertEqual(self._values(), {})
            await asyncio.wait_for(published.wait(), 1)
            await self.updater._read_values(0, reread_cached=False)

        self.assertEqual(self._values(), {name: 120})


if __name__ == '__main__':
    unittest.main()
