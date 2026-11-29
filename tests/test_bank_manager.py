import asyncio
import unittest
from contextlib import aclosing
from unittest.mock import AsyncMock, patch

from solala.control import control_loop
from solala.control.control_loop_error import ControlLoopError
from solala.control.control_register import build_control_registers
from solala.control.register_manager import RegisterManager
from solala.delegates.power_consumer.dummy_power_consumer.dummy_power_consumer import DummyPowerConsumer
from solala.delegates.power_controller.dummy_power_controller.dummy_power_controller import DummyPowerController
from solala.registers.bank_manager import BankManager
from solala.registers.errors import RegisterConstraintError, RegisterValueUnavailable, RegisterWriteError
from solala.registers.register import CallRegister, WritableRegister
from solala.registers.register_bank import RegisterBank
from solala.registers.register_constraint import PERCENTAGE, enum_ints_coded
from solala.registers.types import RegisterValue
from solala.settings import DummyConsumerConnection, DummyControllerConnection, DummyPricerConnection, Settings
from tests.unittest_fixture import temporary_fixture_directory


class _WritableRegister(WritableRegister):
    def __init__(self) -> None:
        super().__init__(int, constraints=(enum_ints_coded({'Off': 0, 'On': 1, 'Invalid': 101}), PERCENTAGE))
        self.value: RegisterValue = 0

    async def get(self) -> RegisterValue:
        return self.value

    async def _set(self, value: RegisterValue) -> None:
        self.value = value


class BankManagerTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_catalog_hides_live_registers_and_rejects_replaced_references(self) -> None:
        manager = BankManager()
        original = _WritableRegister()
        manager.publish(RegisterBank({'mode': original}))
        entry, = manager.catalog()
        self.assertTrue(entry.writable)
        self.assertIs(entry.register_type, int)
        self.assertEqual(entry.constraints, original.constraints)
        with self.assertRaises(RegisterConstraintError):
            manager.validate_write(entry.reference, 101)
        self.assertEqual(original.value, 0)

        manager.publish(RegisterBank({'mode': original}))
        self.assertIs(manager.catalog()[0].reference, entry.reference)
        replacement = _WritableRegister()
        manager.publish(RegisterBank({'mode': replacement}))
        with self.assertRaises(RegisterValueUnavailable):
            await manager.write(entry.reference, 1)
        readings = [reading async for reading in manager.read_many((entry.reference,))]
        self.assertIsNotNone(readings[0].error)
        self.assertFalse(manager.is_current(readings[0]))
        self.assertEqual(replacement.value, 0)

    async def test_slow_aliases_share_a_read_across_cancelled_batches(self) -> None:
        release = asyncio.Event()
        calls = 0

        async def slow_read() -> int:
            nonlocal calls
            calls += 1
            await release.wait()
            return 7

        manager = BankManager()
        owner = manager.open_connection()
        self.addAsyncCleanup(manager.close_connection, owner, AsyncMock())
        self.addCleanup(release.set)
        slow = CallRegister(slow_read, int)
        manager.publish(RegisterBank({'slow': slow, 'alias': slow, 'fast': 2}), owners={'slow': owner})
        slow_entry, alias, fast = manager.catalog()

        async with aclosing(manager.read_many((slow_entry.reference, fast.reference))) as batch:
            self.assertEqual((await asyncio.wait_for(anext(batch), 1)).value, 2)
        async with aclosing(manager.read_many((alias.reference, fast.reference))) as next_batch:
            self.assertEqual((await asyncio.wait_for(anext(next_batch), 1)).value, 2)
            self.assertEqual(calls, 1)
            release.set()
            result = await asyncio.wait_for(anext(next_batch), 1)
            self.assertIs(result.reference, alias.reference)
            self.assertEqual(result.value, 7)
        self.assertEqual(calls, 1)

    async def test_unconfirmed_write_invalidates_an_earlier_reading(self) -> None:
        manager = BankManager()
        register = _WritableRegister()
        manager.publish(RegisterBank({'mode': register}))
        reference = manager.catalog()[0].reference
        before, = [reading async for reading in manager.read_many((reference,))]
        self.assertTrue(manager.is_current(before))
        failure = RegisterWriteError('Write not confirmed', ('Readback timed out',))

        async def apply_without_confirmation(value: RegisterValue) -> None:
            register.value = value
            raise failure

        with patch.object(register, '_set', side_effect=apply_without_confirmation) as write:
            with self.assertRaises(RegisterWriteError) as error:
                await manager.write(reference, 1)
            self.assertIs(error.exception, failure)
            self.assertFalse(manager.is_current(before))
            after, = [reading async for reading in manager.read_many((reference,))]
            self.assertEqual(after.value, 1)
            self.assertTrue(manager.is_current(after))
            write.assert_awaited_once_with(1)

    async def test_write_retries_a_shared_pre_write_read(self) -> None:
        manager = BankManager()
        register = _WritableRegister()
        manager.publish(RegisterBank({'mode': register, 'alias': register}))
        mode, alias = (entry.reference for entry in manager.catalog())
        before, = [reading async for reading in manager.read_many((mode,))]
        self.assertTrue(manager.is_current(before))
        started = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def read() -> RegisterValue:
            nonlocal calls
            calls += 1
            value = register.value
            started.set()
            await release.wait()
            return value

        with patch.object(register, 'get', side_effect=read):
            async with aclosing(manager.read_many((mode, alias))) as batch:
                first = asyncio.create_task(anext(batch))
                try:
                    await asyncio.wait_for(started.wait(), 1)
                    await manager.write(mode, 1)
                    self.assertFalse(manager.is_current(before))
                finally:
                    release.set()
                    reading = await asyncio.wait_for(first, 1)
                self.assertEqual(reading.value, 1)
                self.assertEqual((await asyncio.wait_for(anext(batch), 1)).value, 1)
        self.assertEqual(calls, 2)

    async def test_connection_close_drains_a_cancelled_write_waiter(self) -> None:
        manager = BankManager()
        owner = manager.open_connection()
        register = _WritableRegister()
        manager.publish(RegisterBank({'mode': register}), owners={'mode': owner})
        reference = manager.catalog()[0].reference
        started = asyncio.Event()
        release = asyncio.Event()
        close_transport = AsyncMock()

        async def write(value: RegisterValue) -> None:
            started.set()
            await release.wait()
            register.value = value

        with patch.object(register, '_set', side_effect=write):
            request = asyncio.create_task(manager.write(reference, 1))
            try:
                await asyncio.wait_for(started.wait(), 1)
                request.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await request
                close = asyncio.create_task(manager.close_connection(owner, close_transport))
                await asyncio.sleep(0)
                self.assertEqual(manager.catalog(), ())
                with self.assertRaises(RegisterValueUnavailable):
                    await manager.write(reference, 1)
                close.cancel()
                close_transport.assert_not_awaited()
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(close, 1)
        self.assertEqual(register.value, 1)
        close_transport.assert_awaited_once()


class BankManagerControlLoopTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        state = control_loop._ControlState()
        self.state = state
        self.enterContext(patch.object(control_loop, '_CONTROL_STATE', state))
        self.enterContext(patch.object(control_loop, '_BANK_MANAGER', BankManager()))
        registers = RegisterManager(
            control_registers=build_control_registers(state.control),
            get_power_status=control_loop.get_power_status,
            get_price_now=control_loop.get_price_now,
            publish=control_loop._publish_register_bank,
        )
        self.enterContext(patch.object(control_loop, '_REGISTERS', registers))

    async def test_consumer_discovery_and_replacement_preserve_unrelated_status_readings(self) -> None:
        await control_loop.connect_controller(DummyControllerConnection())
        self.addAsyncCleanup(control_loop.disconnect_controller)
        await control_loop.connect_pricer(DummyPricerConnection())
        self.addAsyncCleanup(control_loop.disconnect_pricer)
        for name in ('stable', 'plug'):
            await control_loop.connect_consumer(name, DummyConsumerConnection())
            self.addAsyncCleanup(control_loop.disconnect_consumer, name)

        async with asyncio.timeout(2):
            for consumer in self.state.connections.consumers.values():
                while consumer.try_get_status() is None:
                    await asyncio.sleep(0)

        access = control_loop.get_register_bank_access()
        unchanged = {'status/power/grid_power', 'status/power/buy_price', 'status/power/consumer/stable/power'}
        replaced = 'status/power/consumer/plug/power'
        names = unchanged | {replaced}
        references = {
            entry.reference.name: entry.reference for entry in access.catalog()
            if entry.reference.name in names
        }
        self.assertEqual(set(references), names)
        async with aclosing(access.read_many(references.values())) as pending:
            readings = {reading.reference.name: reading async for reading in pending}
        self.assertTrue(all(readings[name].value is not None for name in names))

        self.state.connections.consumers['plug'].request_register_discovery()
        async with asyncio.timeout(2):
            while not any(entry.reference.name == 'consumer/plug/switch' for entry in access.catalog()):
                await asyncio.sleep(0)
        discovered = {entry.reference.name: entry.reference for entry in access.catalog()}
        for name in names:
            self.assertIs(discovered[name], references[name])
            self.assertTrue(access.is_current(readings[name]))

        await control_loop.disconnect_consumer('plug')
        await control_loop.connect_consumer('plug', DummyConsumerConnection())
        current = {entry.reference.name: entry.reference for entry in access.catalog()}
        self.assertIsNot(current[replaced], references[replaced])
        self.assertFalse(access.is_current(readings[replaced]))
        for name in unchanged:
            self.assertIs(current[name], references[name])
            self.assertTrue(access.is_current(readings[name]))

    async def test_status_readings_expire_only_when_their_own_source_changes(self) -> None:
        await control_loop.connect_controller(DummyControllerConnection())
        self.addAsyncCleanup(control_loop.disconnect_controller)
        await control_loop.connect_pricer(DummyPricerConnection())
        self.addAsyncCleanup(control_loop.disconnect_pricer)
        await control_loop.connect_consumer('plug', DummyConsumerConnection())
        self.addAsyncCleanup(control_loop.disconnect_consumer, 'plug')
        access = control_loop.get_register_bank_access()
        power = 'status/power/grid_power'
        price = 'status/power/buy_price'
        switch = 'status/power/consumer/plug/on'
        references = {entry.reference.name: entry.reference for entry in access.catalog()}
        readings = {
            reading.reference.name: reading
            async for reading in access.read_many(references[name] for name in (power, price, switch))
        }
        self.assertTrue(all(reading.value is not None and access.is_current(reading) for reading in readings.values()))

        await control_loop.connect_controller(DummyControllerConnection(inverter_limit=9000))
        self.assertFalse(access.is_current(readings[power]))
        self.assertTrue(access.is_current(readings[price]))
        self.assertTrue(access.is_current(readings[switch]))
        power_reference = next(entry.reference for entry in access.catalog() if entry.reference.name == power)
        self.assertIsNot(power_reference, references[power])
        new_power, = [reading async for reading in access.read_many((power_reference,))]

        await control_loop.disconnect_pricer()
        self.assertFalse(access.is_current(readings[price]))
        self.assertTrue(access.is_current(new_power))
        self.assertTrue(access.is_current(readings[switch]))
        price_reference = next(entry.reference for entry in access.catalog() if entry.reference.name == price)
        self.assertIsNot(price_reference, references[price])

    async def test_failed_controller_disconnect_persists_detach(self) -> None:
        await self._check_failed_controller_close(replace=False)

    async def test_failed_controller_close_during_replacement_persists_detach(self) -> None:
        await self._check_failed_controller_close(replace=True)

    async def _check_failed_controller_close(self, *, replace: bool) -> None:
        settings_path = self.enterContext(temporary_fixture_directory()) / 'settings.json'
        self.state.settings_persistence.path = settings_path
        connection = DummyControllerConnection()
        self.enterContext(patch.object(DummyPowerController, 'get_registers',
                                       return_value=RegisterBank({'test': 10})))
        await control_loop.connect_controller(connection)
        controller = self.state.connections.controller
        assert controller is not None
        access = control_loop.get_register_bank_access()
        self.assertIn('controller/test', {entry.reference.name for entry in access.catalog()})
        self.assertEqual(Settings.model_validate_json(settings_path.read_bytes()).controller, connection)

        failure = OSError('controller close failed')
        with patch.object(controller, 'close', side_effect=failure) as close:
            with self.assertRaises(ControlLoopError) as raised:
                if replace:
                    await control_loop.connect_controller(connection)
                else:
                    await control_loop.disconnect_controller()
            close.assert_awaited_once()

        self.assertIs(raised.exception.__cause__, failure)
        self.assertIsNone(self.state.connections.controller)
        self.assertIsNone(self.state.connections.controller_settings)
        self.assertIsNone(Settings.model_validate_json(settings_path.read_bytes()).controller)
        self.assertNotIn('controller/test', control_loop.get_register_bank())
        self.assertNotIn('controller/test', {entry.reference.name for entry in access.catalog()})

    async def test_controller_disconnect_drains_pending_managed_read(self) -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def read() -> int:
            started.set()
            await release.wait()
            return 10

        self.enterContext(patch.object(DummyPowerController, 'get_registers',
                                       return_value=RegisterBank({'slow': CallRegister(read, int)})))
        close_transport = self.enterContext(patch.object(DummyPowerController, 'close', autospec=True))
        access = control_loop.get_register_bank_access()
        self.assertIn('status/battery/mode', {item.reference.name for item in access.catalog()})
        await control_loop.connect_controller(DummyControllerConnection())
        self.addAsyncCleanup(control_loop.disconnect_controller)
        reference = next(item.reference for item in access.catalog() if item.reference.name == 'controller/slow')

        async with aclosing(access.read_many((reference,))) as readings:
            pending = asyncio.create_task(anext(readings))
            try:
                await asyncio.wait_for(started.wait(), 1)
                closing = asyncio.create_task(control_loop.disconnect_controller())
                async with asyncio.timeout(1):
                    while any(item.reference is reference for item in access.catalog()):
                        await asyncio.sleep(0)
                self.assertFalse(closing.done())
                close_transport.assert_not_awaited()
            finally:
                release.set()
                reading = await asyncio.wait_for(pending, 1)
            self.assertIsNone(reading.value)
            self.assertFalse(access.is_current(reading))
            await asyncio.wait_for(closing, 1)
        close_transport.assert_awaited_once()

    async def test_consumer_discovery_publishes_and_disconnect_drains_a_managed_write(self) -> None:
        access = control_loop.get_register_bank_access()
        started = asyncio.Event()
        release = asyncio.Event()

        async def write(_: DummyPowerConsumer, on: bool) -> None:
            self.assertFalse(on)
            started.set()
            await release.wait()

        self.enterContext(patch.object(DummyPowerConsumer, '_set_switch', autospec=True, side_effect=write))
        close_transport = self.enterContext(patch.object(DummyPowerConsumer, 'close', autospec=True))
        await control_loop.connect_consumer('plug', DummyConsumerConnection())
        self.addAsyncCleanup(control_loop.disconnect_consumer, 'plug')
        reference = next(item.reference for item in access.catalog()
                         if item.reference.name == 'status/power/consumer/plug/on')
        control_loop.request_consumer_register_discovery()
        async with asyncio.timeout(1):
            while not any(item.reference.name == 'consumer/plug/switch' for item in access.catalog()):
                await asyncio.sleep(0)

        pending = asyncio.create_task(access.write(reference, False))
        try:
            await asyncio.wait_for(started.wait(), 1)
            closing = asyncio.create_task(control_loop.disconnect_consumer('plug'))
            async with asyncio.timeout(1):
                while any(item.reference is reference for item in access.catalog()):
                    await asyncio.sleep(0)
            close_transport.assert_not_awaited()
            with self.assertRaises(RegisterValueUnavailable):
                await access.write(reference, True)
        finally:
            release.set()
            await asyncio.wait_for(pending, 1)
        await asyncio.wait_for(closing, 1)
        close_transport.assert_awaited_once()
