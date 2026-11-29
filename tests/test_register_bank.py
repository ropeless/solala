import asyncio
import re
import unittest
from collections.abc import Mapping
from unittest.mock import AsyncMock

from solala.control.control_register import build_control_registers
from solala.control.control_settings import ControlSettings, ControlUpdate
from solala.control.control_mode import BatteryMode, BatteryPolicy, InverterMode, InverterPolicy
from solala.control.power_consumer_manager import PowerConsumerManager
from solala.control.register_manager import RegisterManager
from solala.delegates.power_consumer.dummy_power_consumer.dummy_power_consumer import DummyPowerConsumer
from solala.registers.errors import RegisterConstraintError
from solala.registers.register import CallRegister, ConstantRegister
from solala.registers.register_bank import RegisterBank


class RegisterBankTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_consumer_on_register_uses_the_delegate_switch(self) -> None:
        delegate = DummyPowerConsumer(on=False)
        switchable = PowerConsumerManager(consumer=delegate)
        read_only = PowerConsumerManager(consumer=DummyPowerConsumer(on=True, can_switch=False))
        self.addAsyncCleanup(switchable.close)
        self.addAsyncCleanup(read_only.close)
        manager = RegisterManager(control_registers=RegisterBank({}), get_power_status=AsyncMock(),
                                  get_price_now=AsyncMock())
        manager.update_consumers({'switchable': switchable, 'read_only': read_only})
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

    async def test_charge_price_threshold_registers_keep_their_float_type(self) -> None:
        controls = ControlSettings()
        manager = RegisterManager(control_registers=build_control_registers(controls), get_power_status=AsyncMock(),
                                  get_price_now=AsyncMock())
        bank = manager.get_register_bank()
        start = bank['status/parameter/start_charge_price_threshold']
        stop = bank['status/parameter/stop_charge_price_threshold']
        self.assertIs(type(await start.get()), float)
        self.assertIs(type(await stop.get()), float)
        self.assertIs(start.reg_type, float)
        self.assertIs(stop.reg_type, float)

        await controls.update(ControlUpdate(start_charge_price_threshold=10.25, stop_charge_price_threshold=11.5))

        self.assertIs(manager.get_register_bank(), bank)
        self.assertEqual(await start.get(), 10.25)
        self.assertEqual(await stop.get(), 11.5)
        await manager.update_controller(None)
        self.assertIs(manager.get_register_bank()['status/parameter/start_charge_price_threshold'], start)

    async def test_control_register_writes_submit_the_matching_update(self) -> None:
        controls = ControlSettings()
        await controls.update(ControlUpdate(
            battery_policy=BatteryPolicy.CHEAP_CHARGE,
            inverter_policy=InverterPolicy.NEG_FEED_IN_ZERO_EXPORT,
        ))
        manager = RegisterManager(control_registers=build_control_registers(controls), get_power_status=AsyncMock(),
                                  get_price_now=AsyncMock())
        bank = manager.get_register_bank()
        cases = (
            ('battery/mode', 'ENABLE', dict(battery_mode=BatteryMode.ENABLE, battery_policy=BatteryPolicy.MANUAL)),
            ('battery/policy', 'CHEAP_CHARGE', dict(battery_policy=BatteryPolicy.CHEAP_CHARGE)),
            ('inverter/mode', 'FIXED_LIMIT', dict(
                inverter_mode=InverterMode.FIXED_LIMIT, inverter_policy=InverterPolicy.MANUAL,
            )),
            ('inverter/policy', 'NEG_FEED_IN_ZERO_EXPORT', dict(inverter_policy=InverterPolicy.NEG_FEED_IN_ZERO_EXPORT)),
            ('parameter/fixed_limit_pct', 23.5, dict(fixed_limit_pct=23.5)),
            ('parameter/start_charge_price_threshold', -2.5, dict(start_charge_price_threshold=-2.5)),
            ('parameter/stop_charge_price_threshold', 11, dict(stop_charge_price_threshold=11)),
            ('parameter/enable_export_price_threshold', 0.5, dict(enable_export_price_threshold=0.5)),
            ('parameter/disable_export_price_threshold', -1, dict(disable_export_price_threshold=-1)),
        )
        for name, value, expected in cases:
            with self.subTest(name=name):
                await bank[f'status/{name}'].as_writable().set(value)
                requested = await controls.snapshot()
                self.assertEqual({field: getattr(requested, field) for field in expected}, expected)
        self.assertTrue(all(not register.writable for name, register in bank.items() if name.startswith('status/power/')))

    async def test_control_registers_reject_invalid_values_before_submitting_updates(self) -> None:
        controls = ControlSettings()
        bank = build_control_registers(controls)
        before = await controls.snapshot()
        for name, value in (
                ('battery/mode', 'UNKNOWN'),
                ('battery/policy', 'manual'),
                ('inverter/mode', 'UNKNOWN'),
                ('parameter/fixed_limit_pct', 101),
                ('parameter/start_charge_price_threshold', float('nan')),
                ('parameter/disable_export_price_threshold', float('-inf')),
        ):
            with self.subTest(name=name, value=value):
                with self.assertRaises(RegisterConstraintError):
                    await bank[f'status/{name}'].as_writable().set(value)
        with self.assertRaises(TypeError):
            await bank['status/parameter/fixed_limit_pct'].as_writable().set(True)
        self.assertEqual(await controls.snapshot(), before)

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
