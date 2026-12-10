"""
Test settings snapshots and write ordering across configuration changes.
"""

import asyncio
import json
import unittest
from collections.abc import Mapping
from datetime import timedelta
from pathlib import Path
from threading import get_ident
from unittest.mock import ANY, PropertyMock, patch

from pydantic import ValidationError

import solala.control.control_loop as control_loop
from solala.control import configuration
from solala.control.control_loop_error import ControlLoopError
from solala.control.control_register import build_control_registers
from solala.control.control_settings import ControlUpdate
from solala.delegates.power_consumer.dummy_power_consumer.dummy_power_consumer import DummyPowerConsumer
from solala.delegates.power_pricer.price import Price
from solala.modes.modes import BatteryCommand, BatteryMode
from solala.policies.persistence import PortfolioSettings
from solala.registers.bank_manager import BankManager
from solala.registers.register import WritableRegister
from solala.runtime.supervisor import RuntimeSupervisor
from solala.runtime import supervisor
from solala.settings import (
    ConsumerConnection, DummyConsumerConnection, DummyControllerConnection, DummyPricerConnection,
    DummySolarForecasterConnection, Settings,
)
from solala.settings import codec, persistence
from tests.unittest_fixture import temporary_fixture_directory


class SettingsPersistenceTestCase(unittest.IsolatedAsyncioTestCase):
    """
    Verify how control captures and queues settings snapshots.
    """

    async def asyncSetUp(self) -> None:
        """
        Provide isolated control state and a temporary settings file for each test.
        """
        self.state = control_loop._ControlState()
        directory = self.enterContext(temporary_fixture_directory())
        self.settings_path = directory / 'settings.json'
        self.state.settings_writer = persistence.SettingsWriter(self.settings_path)
        self.state.settings_writer.enable_persistence()
        self.addAsyncCleanup(self._drain)
        state_patch = patch.object(control_loop, '_CONTROL_STATE', self.state)
        state_patch.start()
        self.addCleanup(state_patch.stop)
        bank_manager = self.enterContext(patch.object(control_loop, '_BANK_MANAGER', new_callable=BankManager))
        self.enterContext(patch.object(control_loop, '_REGISTERS', control_loop.RegisterManager(
            control_registers=build_control_registers(
                self.state.control, read_believed_modes=self.state.read_believed_modes,
            ),
            get_power_status=control_loop.get_power_status,
            get_price_now=control_loop.get_price_now,
            publish=lambda bank, owners, check: bank_manager.publish(bank, owners=owners, check_publication=check),
        )))

    async def _drain(self) -> None:
        """
        Wait for the current settings writer to complete its scheduled saves.
        """
        await self.state.settings_writer.drain()

    async def test_factory_selections_restore_and_round_trip(self) -> None:
        # Verify configured policy selections survive restoration and serialization.
        settings = Settings.model_validate_json(
            '{"battery_portfolio":{"type":"standard","selected":"CHEAP_CHARGE"},'
            '"inverter_portfolio":{"type":"standard","selected":"MANUAL(FIXED_LIMIT)"},"fixed_limit_pct":37}',
        )
        await control_loop.configure_from_settings(settings)
        state = await self.state.control.snapshot()
        self.assertEqual(state.battery_policy, 'CHEAP_CHARGE')
        self.assertEqual(state.inverter_policy, 'MANUAL(FIXED_LIMIT)')
        persisted = codec.encode_settings(await control_loop.get_settings())
        snapshot = json.loads(persisted)
        self.assertEqual(snapshot['format_version'], 'version 2')
        self.assertNotIn('inverter_mode', snapshot)
        self.settings_path.write_bytes(persisted)
        restored = codec.load_settings(self.settings_path)
        assert restored is not None
        self.assertEqual(restored.battery_portfolio, PortfolioSettings(selected='CHEAP_CHARGE'))
        self.assertEqual(restored.inverter_portfolio, PortfolioSettings(selected='MANUAL(FIXED_LIMIT)'))
        self.assertEqual(restored.fixed_limit_pct, 37)

    async def test_startup_rejects_settings_with_a_database_field(self) -> None:
        # Reject the whole document when database settings appear in a saved snapshot.
        self.state.settings_writer.seal()
        self.settings_path.write_text(
            '{"format_version":"version 2","fixed_limit_pct":77,"database":{"password":"fixture-password"}}',
            encoding='utf-8',
        )
        with self.assertLogs('solala', level='ERROR') as log:
            await control_loop._configure_startup(self.settings_path, Settings(fixed_limit_pct=35), force_settings=False)

        self.assertEqual(log.output, ['ERROR:solala:Error loading settings (ValidationError)'])
        self.assertFalse(self.state.startup_restored)
        self.assertEqual((await control_loop.get_settings()).fixed_limit_pct, 35)

    async def test_settings_reject_extra_fields_inside_connection_descriptions(self) -> None:
        # Reject misspelled options in delegate and simulated failure settings.
        for controller in (
            {'type': 'dummy', 'inveter_limit': 2_500},
            {'type': 'dummy', 'failure': {'location': 'get_status', 'sleep': 1, 'probablity': 0.5}},
        ):
            with self.subTest(controller=controller), self.assertRaises(ValidationError):
                Settings.model_validate_json(json.dumps({'controller': controller}))

    async def test_startup_rejects_an_older_settings_format_and_saves_the_fallback(self) -> None:
        # Use supplied settings when the saved document declares an older format.
        self.state.settings_writer.seal()
        self.settings_path.write_text('{"format_version":"version 1","fixed_limit_pct":77}', encoding='utf-8')

        with self.assertLogs('solala', level='ERROR') as log:
            await control_loop._configure_startup(self.settings_path, Settings(fixed_limit_pct=35), force_settings=False)

        self.assertEqual(log.output, ['ERROR:solala:Error loading settings (ValidationError)'])
        self.assertFalse(self.state.startup_restored)
        self.assertEqual((await control_loop.get_settings()).fixed_limit_pct, 35)
        await control_loop.complete_startup_checkpoint()
        await self._drain()

        snapshot = json.loads(self.settings_path.read_bytes())
        self.assertEqual(snapshot['format_version'], 'version 2')
        self.assertEqual(snapshot['fixed_limit_pct'], 35)

    async def test_settings_reject_unregistered_factory_and_wrong_device_policy(self) -> None:
        # Reject unknown factories and policies that target a different device.
        for portfolio in (
                {'type': 'unregistered', 'selected': 'IDLE'},
                {'type': 'standard', 'selected': 'CHEAP_CHARGE'},
        ):
            with self.subTest(portfolio=portfolio), self.assertRaises(ValidationError):
                Settings.model_validate({'inverter_portfolio': portfolio})

    async def test_startup_rejects_parameter_group_and_skips_both_policies(self) -> None:
        # Preserve all current parameters and IDLE policies when a threshold pair is invalid.
        before = await control_loop.get_settings()
        settings = Settings(
            fixed_limit_pct=35, start_charge_price_threshold=30, stop_charge_price_threshold=20,
            battery_portfolio=PortfolioSettings(selected='MANUAL(DISABLE)'),
            inverter_portfolio=PortfolioSettings(selected='MANUAL(FIXED_LIMIT)'),
        )
        with patch.object(control_loop, 'log_error') as log:
            await control_loop.configure_from_settings(settings)
        self.assertEqual(await control_loop.get_settings(), before)
        log.assert_called_once()
        self.assertIn('policy parameters', log.call_args.args[0])

    async def test_startup_applies_other_policy_when_one_policy_fails(self) -> None:
        # Attempt each device policy independently after applying the parameter group.
        settings = Settings.model_construct(
            fixed_limit_pct=35,
            battery_portfolio=PortfolioSettings(selected='invalid'),
            inverter_portfolio=PortfolioSettings(selected='MANUAL(FIXED_LIMIT)'),
        )
        with patch.object(control_loop, 'log_error') as log:
            await control_loop.configure_from_settings(settings)
        current = await control_loop.get_settings()
        self.assertEqual(current.fixed_limit_pct, 35)
        self.assertEqual(current.battery_portfolio, PortfolioSettings(selected='IDLE'))
        self.assertEqual(current.inverter_portfolio, settings.inverter_portfolio)
        log.assert_called_once()
        self.assertIn('battery policy', log.call_args.args[0])

    async def test_settings_reject_boolean_policy_parameters(self) -> None:
        # Reject booleans in numeric policy parameters.
        for parameter in ('fixed_limit_pct', 'start_charge_price_threshold'):
            with self.subTest(parameter=parameter), self.assertRaises(ValidationError):
                Settings.model_validate({parameter: True})

    async def test_invalid_policy_does_not_log_configuration_values(self) -> None:
        # Verify validation of an invalid policy does not expose configuration values.
        self.settings_path.write_text(
            '{"battery_portfolio":{"selected":"invalid"},"database":{"password":"fixture-password"}}',
            encoding='utf-8',
        )
        with self.assertLogs('solala', level='ERROR') as log:
            self.assertIsNone(codec.load_settings(self.settings_path))
        self.assertEqual(log.output, ['ERROR:solala:Error loading settings (ValidationError)'])

    async def test_control_register_write_updates_cached_bank_and_persists(self) -> None:
        # Verify a register write updates the published value and persists settings.
        manager = control_loop.RegisterManager(
            control_registers=build_control_registers(
                self.state.control, read_believed_modes=self.state.read_believed_modes,
            ),
            get_power_status=control_loop.get_power_status,
            get_price_now=control_loop.get_price_now,
        )
        with patch.object(control_loop, '_REGISTERS', manager), patch.object(control_loop, 'log_info'):
            bank = control_loop.get_register_bank()
            start = bank['status/control/parameter/start_charge_price_threshold'].as_writable()
            stop = await bank['status/control/parameter/stop_charge_price_threshold'].get()

            with self.assertRaisesRegex(ControlLoopError, 'start must be less than stop'):
                await start.set(stop)
            self.assertFalse(self.settings_path.exists())
            self.assertFalse(self.state.control_changed.is_set())

            await start.set(-2.5)
            await self._drain()
            self.assertTrue(self.state.control_changed.is_set())
            self.assertIs(control_loop.get_register_bank(), bank)
            self.assertEqual(await start.get(), -2.5)

        saved_settings = Settings.model_validate_json(self.settings_path.read_bytes())
        self.assertEqual(saved_settings.start_charge_price_threshold, -2.5)
        self.assertEqual(saved_settings.stop_charge_price_threshold, stop)

    async def test_later_save_preserves_manual_policy_after_failed_mode(self) -> None:
        # Verify a failed mode does not replace the requested policy in later saves.
        controls = self.state.control
        with patch.object(control_loop, 'log_info'):
            await controls.request_battery_mode(BatteryCommand.DISABLE)
            await self._drain()
            step = await controls.take_for_step()
            await controls.report_failed_modes(step, battery=True, inverter=False)
            self.assertEqual((await controls.snapshot()).battery_mode, BatteryMode(command=BatteryCommand.DISABLE))
            saved_before = Settings.model_validate_json(self.settings_path.read_bytes())
            self.assertEqual(saved_before.battery_portfolio, PortfolioSettings(selected='MANUAL(DISABLE)'))

            await controls.update(ControlUpdate(fixed_limit_pct=30))
            await self._drain()

        saved_after = Settings.model_validate_json(self.settings_path.read_bytes())
        self.assertEqual(saved_after.battery_portfolio, PortfolioSettings(selected='MANUAL(DISABLE)'))
        self.assertEqual(saved_after.fixed_limit_pct, 30)

    async def test_concurrent_saves_write_latest_snapshot(self) -> None:
        # Verify concurrent changes persist the newest settings snapshot.
        first_started = asyncio.Event()
        release_first = asyncio.Event()
        written: list[float | None] = []
        original_write = persistence._write_file

        async def pause_first_write(path: Path, settings: Settings) -> None:
            """
            Block the first save while later updates queue their snapshots.
            """
            limit = settings.fixed_limit_pct
            if limit == 25:
                first_started.set()
                await release_first.wait()
            original_write(path, settings)
            written.append(limit)

        with (
            patch.object(persistence, '_save_settings', side_effect=pause_first_write),
            patch.object(control_loop, 'log_info'),
        ):
            async with asyncio.timeout(5), asyncio.TaskGroup() as saves:
                saves.create_task(self.state.control.update(ControlUpdate(fixed_limit_pct=25)))
                try:
                    await first_started.wait()
                    self.state.control_changed.clear()
                    second = saves.create_task(self.state.control.update(ControlUpdate(fixed_limit_pct=35)))
                    await self.state.control_changed.wait()
                    self.assertEqual((await control_loop.get_settings()).fixed_limit_pct, 35)
                    await asyncio.wait_for(asyncio.shield(second), 1)
                    await self.state.control.update(ControlUpdate(fixed_limit_pct=45))
                    self.assertFalse(self.settings_path.exists())
                finally:
                    release_first.set()

            await self.state.settings_writer.drain()

        self.assertEqual(written, [25, 45])
        self.assertEqual(Settings.model_validate_json(self.settings_path.read_bytes()).fixed_limit_pct, 45)

    async def test_overlapping_control_save_and_forecaster_replacement_persist_both_changes(self) -> None:
        # Verify overlapping control and forecaster changes both reach disk.
        first = DummySolarForecasterConnection(panel_capacity=7000)
        replacement = DummySolarForecasterConnection(panel_capacity=9000)
        control_write_started = asyncio.Event()
        release_control_write = asyncio.Event()
        written: list[Settings] = []
        original_write = persistence._write_file

        async def pause_control_write(path: Path, settings: Settings) -> None:
            """
            Hold the control-only snapshot while the forecaster is replaced.
            """
            if settings.forecaster == first:
                control_write_started.set()
                await release_control_write.wait()
            original_write(path, settings)
            written.append(Settings.model_validate_json(path.read_bytes()))

        self.enterContext(patch.object(control_loop, 'log_info'))
        await control_loop.connect_forecaster(first)
        await self._drain()
        self.addAsyncCleanup(control_loop.disconnect_forecaster)
        bank = build_control_registers(self.state.control, read_believed_modes=self.state.read_believed_modes)
        limit = bank['status/control/parameter/fixed_limit_pct'].as_writable()

        with (
            patch.object(persistence, '_save_settings', side_effect=pause_control_write),
        ):
            async with asyncio.timeout(5), asyncio.TaskGroup() as saves:
                saves.create_task(limit.set(35))
                try:
                    await control_write_started.wait()
                    await control_loop.connect_forecaster(replacement)
                    current = await control_loop.get_settings()
                    self.assertEqual(current.fixed_limit_pct, 35)
                    self.assertEqual(current.forecaster, replacement)
                    self.assertEqual(written, [])
                finally:
                    release_control_write.set()

            await self.state.settings_writer.drain()

        self.assertEqual([(settings.fixed_limit_pct, settings.forecaster) for settings in written], [
            (35, first),
            (35, replacement),
        ])
        self.assertEqual(Settings.model_validate_json(self.settings_path.read_bytes()), written[-1])

    async def test_controller_replacement_writes_once(self) -> None:
        # Verify a controller replacement queues one settings write.
        first = DummyControllerConnection(inverter_limit=7000)
        replacement = DummyControllerConnection(inverter_limit=9000)
        self.enterContext(patch.object(control_loop, 'log_info'))
        registers = self.enterContext(patch.object(control_loop, '_REGISTERS'))
        write_settings = self.enterContext(
            patch.object(persistence, '_write_file', wraps=persistence._write_file)
        )

        async with asyncio.timeout(5):
            await control_loop.connect_controller(first)
            await self._drain()
            self.addAsyncCleanup(control_loop.disconnect_controller)
            write_settings.reset_mock()
            await control_loop.connect_controller(replacement)
            await self._drain()

        self.assertEqual(Settings.model_validate_json(self.settings_path.read_bytes()).controller, replacement)
        write_settings.assert_called_once()
        registers.publish_controller_registers.assert_called_with(ANY, ANY)
        published_connection = registers.publish_controller_registers.call_args.args[0]
        self.assertTrue(published_connection.belongs_to(control_loop._BANK_MANAGER))

    async def test_failed_controller_registration_preserves_committed_vacancy(self) -> None:
        # Verify failed replacement registration leaves the persisted slot vacant.
        first = DummyControllerConnection(inverter_limit=7000)
        replacement = DummyControllerConnection(inverter_limit=9000)
        self.enterContext(patch.object(control_loop, 'log_info'))
        self.enterContext(patch.object(control_loop, 'log_error'))
        registers = self.enterContext(patch.object(control_loop, '_REGISTERS'))

        async with asyncio.timeout(5):
            await control_loop.connect_controller(first)
            await self._drain()
            self.addAsyncCleanup(control_loop.disconnect_controller)
            registers.publish_controller_registers.side_effect = OSError('register publication failed')
            revision = self.state.configuration_revision
            with (
                patch.object(persistence, '_write_file', wraps=persistence._write_file) as write_settings,
            ):
                with self.assertRaises(control_loop.ControlLoopError):
                    await control_loop.connect_controller(replacement)
                await self._drain()

        write_settings.assert_called_once()
        registers.discard_controller_registers.assert_called_once()
        self.assertIsNone(self.state.connections.controller_slot.occupant)
        self.assertEqual(self.state.configuration_revision, revision + 1)
        self.assertIsNone(self.state.connections.controller_settings)
        self.assertIsNone(Settings.model_validate_json(self.settings_path.read_bytes()).controller)

    async def test_controller_registration_is_cancelled_when_catalogue_publication_expires(self) -> None:
        # Cancel a controller installation if managed register preparation reaches the deadline.
        loop = asyncio.get_running_loop()

        def expire_during_metadata() -> tuple[()]:
            """
            Establish an elapsed configuration deadline before the catalogue is installed.
            """
            control_loop.close_shutdown_admission(configuration_deadline=loop.time())
            return ()

        self.addAsyncCleanup(self._close_delegates)
        with patch.object(WritableRegister, 'constraints', new_callable=PropertyMock, side_effect=expire_during_metadata):
            with self.assertRaises(asyncio.CancelledError):
                await control_loop.connect_controller(DummyControllerConnection())
        await self._drain()

        self.assertIsNone(self.state.connections.controller)
        self.assertEqual(self.state.configuration_revision, 0)
        self.assertFalse(self.settings_path.exists())

    async def test_consumer_registration_writes_outside_connections_lock(self) -> None:
        # Verify saving a new consumer does not hold the connections lock.
        connection = DummyConsumerConnection()
        loop = asyncio.get_running_loop()
        event_loop_thread = get_ident()
        original_write = persistence._write_file
        self.enterContext(patch.object(control_loop, '_REGISTERS'))
        self.enterContext(patch.object(control_loop, 'log_info'))
        log_error = self.enterContext(patch.object(control_loop, 'log_error'))
        self.addAsyncCleanup(control_loop.disconnect_consumer, 'meter')

        def check_write(path: Path, settings: Settings) -> None:
            self.assertNotEqual(get_ident(), event_loop_thread)
            concurrent_read = asyncio.run_coroutine_threadsafe(control_loop.get_settings(), loop)
            try:
                self.assertEqual(concurrent_read.result(timeout=5).consumers, {'meter': connection})
            finally:
                concurrent_read.cancel()
            original_write(path, settings)

        with patch.object(persistence, '_write_file', side_effect=check_write) as write:
            await control_loop.connect_consumer('meter', connection)
            await self._drain()
            write.assert_called_once()
            log_error.assert_not_called()

        self.assertEqual(Settings.model_validate_json(self.settings_path.read_bytes()).consumers, {'meter': connection})

    async def test_failed_consumer_snapshot_does_not_publish_connection(self) -> None:
        # Leave the slot vacant if preparing its settings snapshot fails.
        with (
            patch.object(configuration, 'take_settings_snapshot', side_effect=ValueError('snapshot failed')),
            patch.object(control_loop, '_REGISTERS') as registers,
            patch.object(control_loop, 'log_error'),
        ):
            with self.assertRaises(ControlLoopError):
                await control_loop.connect_consumer('meter', DummyConsumerConnection())

        registers.publish_consumer_registers.assert_not_called()
        self.assertNotIn('meter', self.state.connections.consumers)
        self.assertNotIn('meter', self.state.connections.consumers_settings)
        await self._drain()
        self.assertFalse(self.settings_path.exists())

    async def test_snapshot_owns_nested_connection_values(self) -> None:
        # Preserve the committed snapshot if the caller later mutates its connection description.
        connection = DummyConsumerConnection(current=5)
        self.enterContext(patch.object(control_loop, '_REGISTERS'))
        self.addAsyncCleanup(control_loop.disconnect_consumer, 'mètre')
        await control_loop.connect_consumer('mètre', connection)
        connection.current = 15
        await self._drain()

        expected = {'mètre': DummyConsumerConnection(current=5)}
        self.assertEqual(Settings.model_validate_json(self.settings_path.read_bytes()).consumers, expected)

    async def test_failed_save_keeps_live_configuration(self) -> None:
        # Leave the old file and the newly applied request in their respective states.
        await self.state.control.update(ControlUpdate(fixed_limit_pct=25))
        await self._drain()
        original = self.settings_path.read_bytes()
        with (
            patch.object(persistence.os, 'replace', side_effect=PermissionError('settings file unavailable')),
            self.assertLogs(persistence.LOGGER, level='ERROR'),
        ):
            await self.state.control.update(ControlUpdate(fixed_limit_pct=35))
            await self._drain()

        self.assertEqual(self.settings_path.read_bytes(), original)
        self.assertEqual((await control_loop.get_settings()).fixed_limit_pct, 35)

    async def test_consumer_disconnect_writes_outside_connections_lock(self) -> None:
        # Verify saving a consumer removal does not hold the connections lock.
        loop = asyncio.get_running_loop()
        event_loop_thread = get_ident()
        original_write = persistence._write_file
        self.enterContext(patch.object(control_loop, '_REGISTERS'))
        self.enterContext(patch.object(control_loop, 'log_info'))
        log_error = self.enterContext(patch.object(control_loop, 'log_error'))
        await control_loop.connect_consumer('meter', DummyConsumerConnection())
        await self._drain()
        self.addAsyncCleanup(control_loop.disconnect_consumer, 'meter')

        async def check_disconnected_settings() -> None:
            async with control_loop._connections_state() as connections:
                self.assertNotIn('meter', connections.consumers_settings)

        def check_write(path: Path, settings: Settings) -> None:
            self.assertNotEqual(get_ident(), event_loop_thread)
            concurrent_read = asyncio.run_coroutine_threadsafe(check_disconnected_settings(), loop)
            try:
                concurrent_read.result(timeout=5)
            finally:
                concurrent_read.cancel()
            original_write(path, settings)

        with patch.object(persistence, '_write_file', side_effect=check_write) as write:
            await control_loop.disconnect_consumer('meter')
            await self._drain()
            write.assert_called_once()
            log_error.assert_not_called()

        self.assertIsNone(self.state.connections.consumer_slots['meter'].occupant)
        self.assertEqual(Settings.model_validate_json(self.settings_path.read_bytes()).consumers, {})

    async def test_forecaster_replacement_persists_new_connection(self) -> None:
        # Verify replacement forecaster settings reach disk.
        first = DummySolarForecasterConnection(panel_capacity=7000)
        replacement = DummySolarForecasterConnection(panel_capacity=9000)
        self.enterContext(patch.object(control_loop, 'log_info'))
        log_error = self.enterContext(patch.object(control_loop, 'log_error'))
        write_settings = self.enterContext(
            patch.object(persistence, '_write_file', wraps=persistence._write_file)
        )

        async with asyncio.timeout(5):
            await control_loop.connect_forecaster(first)
            await self._drain()
            self.addAsyncCleanup(control_loop.disconnect_forecaster)
            self.assertEqual(Settings.model_validate_json(self.settings_path.read_bytes()).forecaster, first)

            write_settings.reset_mock()
            await control_loop.connect_forecaster(replacement)
            await self._drain()
            self.assertEqual(Settings.model_validate_json(self.settings_path.read_bytes()).forecaster, replacement)
            write_settings.assert_called_once()
            log_error.assert_not_called()

    async def test_pricer_replacement_and_disconnect_each_write_once(self) -> None:
        # Verify replacing and disconnecting a pricer each queue one write.
        first = DummyPricerConnection(buy_price_min=2)
        replacement = DummyPricerConnection(buy_price_min=3)
        self.enterContext(patch.object(control_loop, 'log_info'))
        log_error = self.enterContext(patch.object(control_loop, 'log_error'))
        write_settings = self.enterContext(
            patch.object(persistence, '_write_file', wraps=persistence._write_file)
        )

        async with asyncio.timeout(5):
            await control_loop.connect_pricer(first)
            await self._drain()
            try:
                write_settings.reset_mock()
                await control_loop.connect_pricer(replacement)
                await self._drain()
                self.assertEqual(Settings.model_validate_json(self.settings_path.read_bytes()).pricer, replacement)
                write_settings.assert_called_once()
            finally:
                write_settings.reset_mock()
                await control_loop.disconnect_pricer()
                await self._drain()

            self.assertIsNone(Settings.model_validate_json(self.settings_path.read_bytes()).pricer)
            write_settings.assert_called_once()
            log_error.assert_not_called()

    async def test_cutoff_preserves_pricer_vacancy_while_retired_refresh_drains(self) -> None:
        # Keep the committed vacancy when shutdown takes over a pricer retirement.
        first = DummyPricerConnection(buy_price_min=2)
        replacement = DummyPricerConnection(buy_price_min=3)
        delegate = await control_loop._prepare_dummy_pricer(first)
        with patch.object(control_loop, '_prepare_dummy_pricer', return_value=delegate):
            await control_loop.connect_pricer(first)
        await self._drain()
        self.addAsyncCleanup(self._close_delegates)
        previous = self.state.connections.pricer
        assert previous is not None
        started = asyncio.Event()
        release = asyncio.Event()

        async def blocked_price() -> Price:
            """
            Keep an active refresh open until the test releases it.
            """
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()
            return control_loop._NO_PRICE

        with patch.object(delegate, 'get_price', side_effect=blocked_price), patch.object(delegate, 'close') as close:
            reading = asyncio.create_task(control_loop.get_price_now())
            request = None
            try:
                async with asyncio.timeout(2):
                    await started.wait()
                    request = asyncio.create_task(control_loop.connect_pricer(replacement))
                    while self.state.connections.pricer_slot.occupant is not None:
                        await asyncio.sleep(0)
                    self.assertIsNone(self.state.connections.pricer_slot.available_manager)
                    control_loop.reach_configuration_cutoff()
                    await self._drain()
                    saved = Settings.model_validate_json(self.settings_path.read_bytes())
                    self.assertIsNone(saved.pricer)
                    self.assertIsNone(self.state.connections.pricer)
                    with self.assertRaises(asyncio.CancelledError):
                        await request
                    with self.assertRaises(asyncio.CancelledError):
                        await reading
                    close.assert_not_awaited()
            finally:
                release.set()
                tasks = (reading,) if request is None else (reading, request)
                await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 2)
            control_loop.reach_configuration_cutoff()
            await asyncio.wait_for(control_loop.close_delegates(), 2)
            close.assert_awaited_once()

    async def test_cutoff_waiting_for_forecaster_cache_lock_preserves_settings(self) -> None:
        # Preserve the live and saved configuration when cut-off wins before a forecaster update.
        first = DummySolarForecasterConnection(panel_capacity=7000)
        replacement = DummySolarForecasterConnection(panel_capacity=9000)
        await control_loop.connect_forecaster(first)
        await self._drain()
        self.addAsyncCleanup(self._close_delegates)
        original = self.settings_path.read_bytes()
        previous = self.state.connections.forecaster
        revision = self.state.configuration_revision

        async with self.state.cache.lock, asyncio.timeout(2):
            request = asyncio.create_task(control_loop.connect_forecaster(replacement))
            try:
                while not self.state.configuration_changes:
                    await asyncio.sleep(0)
            finally:
                control_loop.reach_configuration_cutoff()
                with self.assertRaises(asyncio.CancelledError):
                    await request
            self.assertIs(self.state.connections.forecaster, previous)
            self.assertEqual(self.state.connections.forecaster_settings, first)
            self.assertEqual(self.state.configuration_revision, revision)

        await self._drain()
        self.assertEqual(self.settings_path.read_bytes(), original)

    async def test_cutoff_during_forecaster_snapshot_prevents_vacancy(self) -> None:
        # Cancel a forecaster disconnect if the deadline arrives during snapshot preparation.
        connection = DummySolarForecasterConnection()
        await control_loop.connect_forecaster(connection)
        await self._drain()
        self.addAsyncCleanup(self._close_delegates)
        original = self.settings_path.read_bytes()
        previous = self.state.connections.forecaster
        revision = self.state.configuration_revision
        loop = asyncio.get_running_loop()
        take_snapshot = control_loop._take_settings_snapshot

        def prepare_snapshot(
                state: control_loop._ControlState,
                *,
                consumers: Mapping[str, ConsumerConnection] | None,
        ) -> Settings:
            """
            Move past the deadline before the prepared snapshot can be committed.
            """
            snapshot = take_snapshot(state, consumers=consumers)
            control_loop.close_shutdown_admission(configuration_deadline=loop.time())
            return snapshot

        with (
            patch.object(control_loop, '_take_settings_snapshot', side_effect=prepare_snapshot),
            self.assertRaises(asyncio.CancelledError),
        ):
            await control_loop.disconnect_forecaster()

        self.assertIs(self.state.connections.forecaster, previous)
        self.assertEqual(self.state.configuration_revision, revision)
        await self._drain()
        self.assertEqual(self.settings_path.read_bytes(), original)

    async def test_settings_snapshot_enforces_lock_order(self) -> None:
        # Verify settings snapshot acquisition respects lock ordering.
        with self.assertRaisesRegex(RuntimeError, 'Lock order violation'):
            async with self.state.control._lock:
                await control_loop.get_settings()

    async def test_forecaster_write_leaves_connections_lock_available(self) -> None:
        # Verify a forecaster settings write leaves the connections lock available.
        connection = DummySolarForecasterConnection()
        self.enterContext(patch.object(control_loop, 'log_info'))
        self.addAsyncCleanup(control_loop.disconnect_forecaster)

        loop = asyncio.get_running_loop()
        original_write = persistence._write_file

        def check_write(path: Path, settings: Settings) -> None:
            concurrent_read = asyncio.run_coroutine_threadsafe(control_loop.get_settings(), loop)
            try:
                self.assertEqual(concurrent_read.result(timeout=5).forecaster, connection)
            finally:
                concurrent_read.cancel()
            self.assertFalse(self.settings_path.exists())
            original_write(path, settings)

        with patch.object(persistence, '_write_file', side_effect=check_write) as write:
            await control_loop.connect_forecaster(connection)
            await self._drain()
            write.assert_called_once()

        self.assertEqual(Settings.model_validate_json(self.settings_path.read_bytes()).forecaster, connection)

    async def test_control_change_releases_connections_lock_before_write(self) -> None:
        # Verify a control change releases the connections lock before disk I/O.
        loop = asyncio.get_running_loop()
        event_loop_thread = get_ident()
        original_write = persistence._write_file

        def check_write(path: Path, settings: Settings) -> None:
            self.assertNotEqual(get_ident(), event_loop_thread)
            concurrent_read = asyncio.run_coroutine_threadsafe(control_loop.get_settings(), loop)
            try:
                self.assertEqual(concurrent_read.result(timeout=5).fixed_limit_pct, 35)
            finally:
                concurrent_read.cancel()
            original_write(path, settings)

        with (
            patch.object(persistence, '_write_file', side_effect=check_write),
            patch.object(control_loop, 'log_info'),
            patch.object(control_loop, 'log_error') as log_error,
        ):
            await self.state.control.update(ControlUpdate(fixed_limit_pct=35))
            await self._drain()
            log_error.assert_not_called()

        self.assertTrue(self.state.control_changed.is_set())
        self.assertEqual(Settings.model_validate_json(self.settings_path.read_bytes()).fixed_limit_pct, 35)

    async def test_startup_writes_applied_settings_once_outside_connections_lock(self) -> None:
        # Verify startup writes applied settings once with the connections lock released.
        self.state.settings_writer.seal()
        loop = asyncio.get_running_loop()
        event_loop_thread = get_ident()
        original_write = persistence._write_file

        def check_write(path: Path, settings: Settings) -> None:
            self.assertNotEqual(get_ident(), event_loop_thread)
            concurrent_read = asyncio.run_coroutine_threadsafe(control_loop.get_settings(), loop)
            try:
                self.assertEqual(concurrent_read.result(timeout=5).fixed_limit_pct, 35)
            finally:
                concurrent_read.cancel()
            original_write(path, settings)

        with (
            patch.object(persistence, '_write_file', side_effect=check_write) as write,
            patch.object(control_loop, 'log_info'),
            patch.object(control_loop, 'log_error') as log_error,
        ):
            await control_loop._configure_startup(
                self.settings_path, Settings(fixed_limit_pct=35), force_settings=True,
            )
            self.assertFalse(self.settings_path.exists())
            await control_loop.complete_startup_checkpoint()
            await self._drain()
            write.assert_called_once()
            log_error.assert_not_called()

        self.assertEqual(Settings.model_validate_json(self.settings_path.read_bytes()).fixed_limit_pct, 35)

    async def test_consumer_close_completes_independently_of_persistence(self) -> None:
        # Verify a consumer closes while its settings write remains pending.
        await control_loop.connect_consumer('removed', DummyConsumerConnection())
        await self._drain()
        write_started = asyncio.Event()
        release_write = asyncio.Event()

        async def pause_write(path: Path, settings: Settings) -> None:
            """
            Delay the settings write until the consumer manager has closed.
            """
            write_started.set()
            await release_write.wait()
            persistence._write_file(path, settings)

        with (
            patch.object(persistence, '_save_settings', side_effect=pause_write),
            patch.object(control_loop, 'log_info'),
            patch.object(control_loop, 'log_error') as log_error,
        ):
            disconnect = asyncio.create_task(control_loop.disconnect_consumer('removed'))
            try:
                await asyncio.wait_for(write_started.wait(), 2)
                control_loop.reach_configuration_cutoff()
                await asyncio.wait_for(control_loop.close_delegates(), 2)
                self.assertIsNone(self.state.connections.consumer_slots['removed'].occupant)
                await asyncio.wait_for(disconnect, 2)
                self.assertEqual(Settings.model_validate_json(self.settings_path.read_bytes()).consumers,
                                 {'removed': DummyConsumerConnection()})
            finally:
                release_write.set()
                await asyncio.wait_for(disconnect, 2)
                await self._drain()
            log_error.assert_not_called()
        self.assertEqual(Settings.model_validate_json(self.settings_path.read_bytes()).consumers, {})

    async def test_shutdown_waits_for_settings_after_cleanup_deadline(self) -> None:
        # Verify queued settings can finish after the clean-up deadline.
        retained = DummyConsumerConnection()
        consumers: dict[str, ConsumerConnection] = {'retained': retained}
        close_cancelled = asyncio.Event()
        write_started = asyncio.Event()
        release_write = asyncio.Event()
        deadline_expired = asyncio.Event()
        original_write = persistence._write_file

        async def stall_close(_: DummyPowerConsumer) -> None:
            """
            Keep the retired delegate closing until the clean-up deadline cancels it.
            """
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                close_cancelled.set()
                raise

        async def pause_write(path: Path, settings: Settings) -> None:
            write_started.set()
            await release_write.wait()
            original_write(path, settings)

        def record_error(message: str) -> None:
            if message == 'Delegate clean-up exceeded the shared clean-up deadline':
                deadline_expired.set()

        with (
            patch.object(DummyPowerConsumer, 'close', autospec=True, side_effect=stall_close),
            patch.object(control_loop, '_REGISTERS'),
            patch.object(persistence, '_save_settings', side_effect=pause_write),
            patch.object(control_loop, 'log_info'),
            patch.object(supervisor.LOGGER, 'error', side_effect=record_error),
        ):
            self.enterContext(patch.object(control_loop.Constants, 'SHUTDOWN_CONFIGURATION_TIMEOUT', timedelta(seconds=0.02)))
            self.enterContext(patch.object(control_loop.Constants, 'MAX_SHUTDOWN_TIMEOUT', timedelta(seconds=0.25)))
            runtime = RuntimeSupervisor()
            runtime.start(settings_path=self.settings_path, settings=Settings(consumers=consumers))
            await runtime.wait_started()
            shutdown = asyncio.create_task(runtime.close())
            try:
                async with asyncio.timeout(5):
                    await deadline_expired.wait()
                    self.assertTrue(write_started.is_set())
                    await close_cancelled.wait()
                    self.assertFalse(shutdown.done())
                    self.assertFalse(self.settings_path.exists())
            finally:
                release_write.set()
                await asyncio.wait_for(shutdown, 5)
                await asyncio.wait_for(control_loop.close_delegates(), 2)

        with self.assertRaisesRegex(asyncio.CancelledError, 'configuration cut-off reached'):
            await control_loop.connect_pricer(DummyPricerConnection())
        self.assertEqual(Settings.model_validate_json(self.settings_path.read_bytes()).consumers, {'retained': retained})

    @staticmethod
    async def _close_delegates() -> None:
        """
        Apply the configuration cut-off and close delegates on the control event loop.
        """
        control_loop.reach_configuration_cutoff()
        await control_loop.close_delegates()


if __name__ == '__main__':
    unittest.main()
