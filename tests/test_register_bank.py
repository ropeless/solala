"""
Verify register publication, value access, and configuration writes.
"""

import asyncio
import re
import unittest
from collections.abc import Iterable, Mapping
from unittest.mock import AsyncMock, Mock, PropertyMock, patch

from solala.control import control_loop
from solala.control.control_register import build_control_registers
from solala.control.control_settings import ControlSettings, ControlUpdate
from solala.modes.modes import BatteryCommand, BatteryMode, FixedLimitInverterMode
from solala.control.power_consumer_manager import PowerConsumerManager
from solala.control.register_manager import RegisterManager
from solala.delegates.power_consumer.dummy_power_consumer.dummy_power_consumer import DummyPowerConsumer
from solala.registers.bank_manager import BankManager
from solala.registers.errors import ReadOnlyError, RegisterConstraintError
from solala.registers.register import CallRegister, ConstantRegister, Register, WritableRegister
from solala.registers.register_bank import EMPTY_REGISTER_BANK, RegisterBank


class RegisterBankTestCase(unittest.IsolatedAsyncioTestCase):
    """
    Verify register catalogue construction and delegate register access.
    """

    async def test_policy_register_read_uses_the_published_delegate_connection(self) -> None:
        # Read the named published registers and reserve a delegate turn for raw register I/O.
        bank = BankManager()
        connection = bank.open_connection('controller')
        price_source = AsyncMock()
        manager = RegisterManager(
            control_registers=RegisterBank({'status/control/parameter/test_value': 5}),
            get_power_status=AsyncMock(), get_price_now=price_source,
            publish=lambda registers, owners, check: bank.publish(registers, owners=owners, check_publication=check),
        )

        def read_controller() -> int:
            self.assertTrue(connection.in_transaction)
            return 42

        manager.publish_controller_registers(connection, RegisterBank({'test': CallRegister(read_controller, int)}))

        values = await manager.read_policy_registers(
            ('status/control/parameter/test_value', 'controller/test', 'controller/absent'), bank,
        )
        self.assertEqual(values, {'status/control/parameter/test_value': 5, 'controller/test': 42})
        price_source.assert_not_awaited()

    def test_catalogue_refresh_checks_deadline_before_publishing_rebuilt_bank(self) -> None:
        # Discard a candidate that finishes building at the configuration deadline.
        clock = Mock()
        clock.time.return_value = 100.0
        publish = Mock()
        manager = RegisterManager(
            control_registers=EMPTY_REGISTER_BANK, get_power_status=AsyncMock(),
            get_price_now=AsyncMock(), publish=publish,
        )
        manager.set_configuration_deadline(101.0)

        def build(entries: Iterable[tuple[str, Register]]) -> RegisterBank:
            """
            Move the clock to the deadline as construction ends.
            """
            bank = RegisterBank(entries)
            clock.time.return_value = 101.0
            return bank

        with (
            patch('solala.control.register_manager.get_running_loop', return_value=clock),
            patch('solala.control.register_manager.RegisterBank', side_effect=build) as build_bank,
        ):
            manager.refresh_catalogue()
            build_bank.assert_called_once()
            publish.assert_not_called()
            self.assertFalse(manager.catalogue_open)
            manager.resume_catalogue_rebuilds()
            manager.refresh_catalogue()
            publish.assert_called_once()

    def test_catalogue_refresh_checks_deadline_at_managed_publication(self) -> None:
        # Leave the live catalogue alone if preparing its metadata reaches the deadline.
        clock = Mock()
        clock.time.return_value = 100.0
        bank = BankManager()
        manager = RegisterManager(
            control_registers=build_control_registers(ControlSettings(), read_believed_modes=lambda: (None, None)),
            get_power_status=AsyncMock(), get_price_now=AsyncMock(), publish=control_loop._publish_register_bank,
        )
        manager.set_configuration_deadline(101.0)

        def prepare_constraints() -> tuple[()]:
            """
            Advance the clock during managed catalogue preparation.
            """
            clock.time.return_value = 101.0
            return ()

        with (
            patch.object(control_loop, '_BANK_MANAGER', bank),
            patch('solala.control.register_manager.get_running_loop', return_value=clock),
            patch.object(WritableRegister, 'constraints', new_callable=PropertyMock, side_effect=prepare_constraints),
        ):
            manager.refresh_catalogue()
            self.assertFalse(bank.catalog())
            self.assertFalse(manager.catalogue_open)
            manager.resume_catalogue_rebuilds()
            manager.refresh_catalogue()
            self.assertTrue(bank.catalog())

    async def test_failed_publication_preserves_registers_for_consumers_and_price(self) -> None:
        # A failed catalogue publication leaves the previous register bank in place.
        consumer = PowerConsumerManager(
            consumer_name='meter', consumer=DummyPowerConsumer(),
            on_status_complete=Mock(), on_registers_complete=Mock(),
        )
        self.addAsyncCleanup(consumer.close)
        publish = Mock()
        manager = RegisterManager(control_registers=EMPTY_REGISTER_BANK, get_power_status=AsyncMock(),
                                  get_price_now=AsyncMock(), publish=publish)
        manager.publish_consumer_registers('meter', consumer, BankManager().open_connection('meter'))
        previous = manager.get_register_bank()
        for update in (lambda: manager.remove_consumer_registers('meter'), manager.invalidate_price_status):
            with self.subTest(update=update):
                publish.side_effect = ValueError('publication failed')
                with self.assertRaisesRegex(ValueError, 'publication failed'):
                    update()
                publish.side_effect = None
                self.assertIs(manager.get_register_bank(), previous)

    async def test_consumer_on_register_uses_the_delegate_switch(self) -> None:
        # Publish the delegate's switch with its writable or read-only access.
        delegate = DummyPowerConsumer(on=False)
        switchable = PowerConsumerManager(
            consumer_name='switchable',
            consumer=delegate,
            on_status_complete=lambda *_: None,
            on_registers_complete=lambda *_: None,
        )
        read_only_delegate = DummyPowerConsumer(on=True, can_switch=False)
        read_only = PowerConsumerManager(
            consumer_name='read only',
            consumer=read_only_delegate,
            on_status_complete=lambda *_: None,
            on_registers_complete=lambda *_: None,
        )
        self.addAsyncCleanup(switchable.close)
        self.addAsyncCleanup(read_only.close)
        manager = RegisterManager(control_registers=RegisterBank({}), get_power_status=AsyncMock(),
                                  get_price_now=AsyncMock())
        connections = BankManager()
        manager.publish_consumer_registers('switchable', switchable, connections.open_connection('switchable'))
        manager.publish_consumer_registers('read_only', read_only, connections.open_connection('read only'))
        bank = manager.get_register_bank()

        switch = bank['status/power/consumer/switchable/on'].as_writable()
        self.assertIs(switch, delegate.switch_register)
        self.assertIs(switch, (await delegate.get_registers())['switch'])
        self.assertIs(await switch.get(), False)
        await switch.set(True)
        self.assertIs(await switch.get(), True)
        self.assertFalse(bank['status/power/consumer/switchable/power'].writable)
        read_only_switch = bank['status/power/consumer/read_only/on']
        self.assertFalse(read_only_switch.writable)
        self.assertIs(await read_only_switch.get(), True)

    async def test_republishing_same_consumer_preserves_status_references(self) -> None:
        # Keep managed status references valid for the same consumer connection.
        consumer = PowerConsumerManager(
            consumer_name='meter', consumer=DummyPowerConsumer(),
            on_status_complete=Mock(), on_registers_complete=Mock(),
        )
        self.addAsyncCleanup(consumer.close)
        bank = BankManager()
        connection = bank.open_connection('meter')
        manager = RegisterManager(
            control_registers=EMPTY_REGISTER_BANK,
            get_power_status=AsyncMock(),
            get_price_now=AsyncMock(),
            publish=lambda registers, owners, check: bank.publish(registers, owners=owners, check_publication=check),
        )
        name = 'status/power/consumer/meter/power'
        manager.publish_consumer_registers('meter', consumer, connection)
        before = next(entry.reference for entry in bank.catalog() if entry.reference.name == name)

        manager.publish_consumer_registers('meter', consumer, connection)
        after = next(entry.reference for entry in bank.catalog() if entry.reference.name == name)

        self.assertIs(after, before)

    async def test_charge_price_threshold_registers_keep_their_float_type(self) -> None:
        controls = ControlSettings()
        manager = RegisterManager(
            control_registers=build_control_registers(controls, read_believed_modes=lambda: (None, None)),
            get_power_status=AsyncMock(), get_price_now=AsyncMock(),
        )
        bank = manager.get_register_bank()
        start = bank['status/control/parameter/start_charge_price_threshold']
        stop = bank['status/control/parameter/stop_charge_price_threshold']
        self.assertIs(type(await start.get()), float)
        self.assertIs(type(await stop.get()), float)
        self.assertIs(start.reg_type, float)
        self.assertIs(stop.reg_type, float)

        await controls.update(ControlUpdate(start_charge_price_threshold=10.25, stop_charge_price_threshold=11.5))

        self.assertIs(manager.get_register_bank(), bank)
        self.assertEqual(await start.get(), 10.25)
        self.assertEqual(await stop.get(), 11.5)
        manager.publish_controller_registers(None, EMPTY_REGISTER_BANK)
        self.assertIs(manager.get_register_bank()['status/control/parameter/start_charge_price_threshold'], start)

    async def test_control_register_writes_submit_the_matching_update(self) -> None:
        controls = ControlSettings()
        await controls.update(ControlUpdate(
            battery_policy='CHEAP_CHARGE',
            inverter_policy='NEG_FEED_IN_ZERO_EXPORT',
        ))
        manager = RegisterManager(
            control_registers=build_control_registers(controls, read_believed_modes=lambda: (None, None)),
            get_power_status=AsyncMock(), get_price_now=AsyncMock(),
        )
        bank = manager.get_register_bank()
        cases = (
            ('battery/policy', 'MANUAL(ENABLE)', dict(
                battery_mode=BatteryMode(command=BatteryCommand.ENABLE), battery_policy='MANUAL(ENABLE)',
            )),
            ('battery/policy', 'CHEAP_CHARGE', dict(battery_policy='CHEAP_CHARGE')),
            ('inverter/policy', 'MANUAL(FIXED_LIMIT)', dict(
                inverter_mode=FixedLimitInverterMode(limit_pct=10), inverter_policy='MANUAL(FIXED_LIMIT)',
            )),
            ('inverter/policy', 'NEG_FEED_IN_ZERO_EXPORT', dict(inverter_policy='NEG_FEED_IN_ZERO_EXPORT')),
            ('parameter/fixed_limit_pct', 23.5, dict(fixed_limit_pct=23.5)),
            ('parameter/start_charge_price_threshold', -2.5, dict(start_charge_price_threshold=-2.5)),
            ('parameter/stop_charge_price_threshold', 11, dict(stop_charge_price_threshold=11)),
            ('parameter/enable_export_price_threshold', 0.5, dict(enable_export_price_threshold=0.5)),
            ('parameter/disable_export_price_threshold', -1, dict(disable_export_price_threshold=-1)),
        )
        for name, value, expected in cases:
            with self.subTest(name=name):
                await bank[f'status/control/{name}'].as_writable().set(value)
                requested = await controls.snapshot()
                self.assertEqual({field: getattr(requested, field) for field in expected}, expected)
        self.assertTrue(all(
            not register.writable for name, register in bank.items()
            if name.startswith(('status/power/', 'status/price/'))
        ))

    async def test_control_registers_reject_invalid_values_before_submitting_updates(self) -> None:
        controls = ControlSettings()
        bank = build_control_registers(controls, read_believed_modes=lambda: (None, None))
        before = await controls.snapshot()
        for name, value in (
                ('battery/policy', 'manual'),
                ('inverter/policy', 'MANUAL(UNKNOWN)'),
                ('parameter/fixed_limit_pct', 101),
                ('parameter/start_charge_price_threshold', float('nan')),
                ('parameter/disable_export_price_threshold', float('-inf')),
        ):
            with self.subTest(name=name, value=value):
                with self.assertRaises(RegisterConstraintError):
                    await bank[f'status/control/{name}'].as_writable().set(value)
        with self.assertRaises(TypeError):
            await bank['status/control/parameter/fixed_limit_pct'].as_writable().set(True)
        self.assertEqual(await controls.snapshot(), before)

    async def test_mode_registers_are_read_only_and_policy_views_show_complete_keys(self) -> None:
        controls = ControlSettings()
        bank = build_control_registers(controls, read_believed_modes=lambda: (None, None))
        for device, command, requested in (('battery', 'ENABLE', 'ENABLE'), ('inverter', 'FIXED_LIMIT', 'FIXED_LIMIT(10)')):
            with self.subTest(device=device):
                mode = bank[f'status/control/{device}/mode']
                policy = bank[f'status/control/{device}/policy'].as_writable()
                key = f'MANUAL({command})'
                self.assertFalse(mode.writable)
                with self.assertRaises(ReadOnlyError):
                    mode.as_writable()
                await policy.set(key)
                self.assertEqual(await mode.get(), 'UNKNOWN')
                self.assertEqual(await policy.get(), key)
                status = (await controls.status_snapshot()).to_json()
                self.assertEqual(status[device], {'mode': requested, 'policy': key})

    async def test_boolean_and_numeric_register_values_are_distinct(self) -> None:
        for value, register_type in ((True, int), (False, float), (1, bool), (0, bool)):
            with self.subTest(value=value, register_type=register_type):
                with self.assertRaises(TypeError):
                    ConstantRegister(value, register_type)
                with self.assertRaises(TypeError):
                    await CallRegister(lambda: value, register_type).get()

        self.assertIs(await CallRegister(lambda: True, bool).get(), True)
        self.assertEqual(await CallRegister(lambda: 1, float).get(), 1)

    async def test_mapping_contains_registers(self) -> None:
        register = ConstantRegister(42)
        bank = RegisterBank({'a': register, 'b': 3})

        self.assertIsInstance(bank, Mapping)
        self.assertIs(bank['a'], register)
        self.assertEqual(set(bank), {'a', 'b'})
        self.assertEqual(len(bank), 2)
        self.assertEqual(await bank['b'].get(), 3)
        with self.assertRaises(TypeError):
            bank['c'] = register  # type: ignore[index]

    async def test_bulk_read_captures_errors_and_continues(self) -> None:
        error = OSError('device unavailable')
        calls: list[str] = []

        async def failed() -> int:
            calls.append('failed')
            raise error

        async def succeeded() -> int:
            calls.append('succeeded')
            return 7

        bank = RegisterBank({
            'failed': CallRegister(failed, int),
            'succeeded': CallRegister(succeeded, int),
        })
        results = await bank.get_register_values()
        self.assertIs(results['failed'], error)
        self.assertEqual(results['succeeded'], 7)
        self.assertEqual(calls, ['failed', 'succeeded'])

    async def test_bulk_read_pattern(self) -> None:
        bank = RegisterBank({'a/one': 1, 'b/two': 2})
        self.assertEqual(
            await bank.get_register_values(re.compile('a/')),
            {'a/one': 1},
        )

    async def test_cancellation_propagates(self) -> None:
        async def cancelled() -> int:
            raise asyncio.CancelledError()

        bank = RegisterBank({'a': CallRegister(cancelled, int)})
        with self.assertRaises(asyncio.CancelledError):
            await bank.get_register_values()
