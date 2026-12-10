"""
Test register publication, managed operations, and delegate retirement.
"""

import asyncio
import subprocess
import sys
import unittest
from contextlib import aclosing
from unittest.mock import AsyncMock, patch

from solala.control import control_loop
from solala.control.control_health import ControlHealth
from solala.control.control_register import build_control_registers
from solala.control.register_manager import RegisterManager
from solala.delegates.power_consumer.dummy_power_consumer.dummy_power_consumer import DummyPowerConsumer
from solala.delegates.power_controller.dummy_power_controller.dummy_power_controller import DummyPowerController
from solala.registers.bank_manager import BankManager
from solala.registers.errors import RegisterConstraintError, RegisterValueUnavailable, RegisterWriteError
from solala.registers.register import CallRegister, WritableRegister
from solala.registers.register_bank import RegisterBank
from solala.registers.register_bank_access import RegisterReading, RegisterReference
from solala.registers.register_constraint import PERCENTAGE, enum_ints_coded
from solala.registers.types import RegisterValue
from solala.runtime.request_deadline import RequestTimeout
from solala.settings import DummyConsumerConnection, DummyControllerConnection, DummyPricerConnection, Settings
from solala.settings.persistence import SettingsWriter
from tests.unittest_fixture import temporary_fixture_directory


class RegisterImportTestCase(unittest.TestCase):
    """
    Verify register and delegate timeout imports without prior package initialization.
    """

    def test_modules_import_in_a_fresh_process(self) -> None:
        # Load each module before any other Solala module in its process.
        for module in ('solala.registers.bank_manager', 'solala.control.delegate_timeouts'):
            with self.subTest(module=module):
                result = subprocess.run(
                    [sys.executable, '-c', f'import {module}'],
                    capture_output=True, text=True, timeout=15, check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)


class _WritableRegister(WritableRegister):
    """
    Provide a writable in-memory register with production validation.
    """
    def __init__(self) -> None:
        """
        Initialise an off register with enumerated values and a percentage constraint.
        """
        super().__init__(int, constraints=(enum_ints_coded({'Off': 0, 'On': 1, 'Invalid': 101}), PERCENTAGE))
        self.value: RegisterValue = 0

    async def get(self) -> RegisterValue:
        """
        Return the value last written to the test register.
        """
        return self.value

    async def _set(self, value: RegisterValue) -> None:
        self.value = value


class BankManagerTestCase(unittest.IsolatedAsyncioTestCase):
    """
    Exercise managed register operations independently of the control loop.
    """
    async def test_retirement_discards_late_read_and_waits_to_close_connection(self) -> None:
        # Discard a late value while retaining the connection until issued I/O stops.
        manager = BankManager()
        owner = manager.open_connection('power controller')
        started = asyncio.Event()
        read_cancelled = asyncio.Event()
        release = asyncio.Event()

        async def read() -> int:
            """
            Return a value after handling cancellation and releasing the connection.
            """
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                read_cancelled.set()
                await release.wait()
            return 10

        manager.publish(RegisterBank({'slow': CallRegister(read, int)}), owners={'slow': owner})
        with self.assertRaisesRegex(RuntimeError, 'Register connection must drain before close'):
            await owner.close()
        entry, = manager.catalog()
        async with aclosing(manager.read_many((entry.reference,))) as batch, asyncio.timeout(2):
            pending = asyncio.create_task(anext(batch))
            try:
                await started.wait()
                owner.begin_drain()
                await read_cancelled.wait()
                with self.assertRaises(StopAsyncIteration):
                    await pending
                with self.assertRaisesRegex(RuntimeError, 'Register connection must drain before close'):
                    await owner.close()
                self.assertTrue(owner.belongs_to(manager))
            finally:
                release.set()
            await owner.wait_drained()
            await owner.close()
        self.assertFalse(owner.belongs_to(manager))

    async def test_buffered_register_read_is_discarded_at_the_cutoff(self) -> None:
        # Enforce the absolute configuration cut-off between yields of a shared read.
        state = control_loop._ControlState()
        bank = BankManager()
        owner = bank.open_connection('power controller', requests_allowed=state.delegate_requests_allowed)
        read = AsyncMock(return_value=7)
        register = CallRegister(read, int)
        bank.publish(RegisterBank({'meter': register, 'alias': register}), owners={'meter': owner})
        references = tuple(entry.reference for entry in bank.catalog())

        try:
            async with aclosing(bank.read_many(references)) as stream:
                first = await asyncio.wait_for(anext(stream), 1)
                self.assertEqual(first.value, 7)
                state.configuration_deadline = asyncio.get_running_loop().time()
                self.assertFalse(state.configuration_closed)
                with self.assertRaises(StopAsyncIteration):
                    await asyncio.wait_for(anext(stream), 1)
            read.assert_awaited_once()
        finally:
            owner.begin_drain()
            await owner.wait_drained()
            await owner.close()

    async def test_delegate_transaction_checks_the_cutoff_at_start_and_result(self) -> None:
        # Block queued access and late results at the manager boundary before revocation.
        state = control_loop._ControlState()
        bank = BankManager()
        connection = bank.open_connection('power controller', requests_allowed=state.delegate_requests_allowed)
        entered = asyncio.Event()
        queued = asyncio.Event()
        release = asyncio.Event()
        next_operation = asyncio.Event()
        self.addCleanup(release.set)

        async def active_operation() -> int:
            """
            Finish an existing transaction without checking the application lifecycle.
            """
            entered.set()
            await release.wait()
            return 7

        async def queued_transaction() -> None:
            """
            Wait for a turn while the original operation is active.
            """
            queued.set()
            async with connection.transaction():
                next_operation.set()

        async with asyncio.timeout(2):
            reading = asyncio.create_task(connection.run(active_operation))
            await entered.wait()
            pending = asyncio.create_task(queued_transaction())
            await queued.wait()
            state.configuration_deadline = asyncio.get_running_loop().time()
            self.assertFalse(state.configuration_closed)
            try:
                with self.assertRaises(asyncio.CancelledError):
                    async with connection.transaction():
                        self.fail('A transaction started after the cut-off')
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await reading
            with self.assertRaises(asyncio.CancelledError):
                await pending
            self.assertFalse(next_operation.is_set())
            connection.begin_drain()
            await connection.wait_drained()
            await connection.close()

    async def test_retirement_cancels_queued_and_active_write_waiters(self) -> None:
        # End both waits while allowing an issued write to release its connection.
        manager = BankManager()
        owner = manager.open_connection('power controller')
        register = _WritableRegister()
        manager.publish(RegisterBank({'mode': register}), owners={'mode': owner})
        reference = manager.catalog()[0].reference
        started = asyncio.Event()
        release = asyncio.Event()

        async def write(value: RegisterValue) -> None:
            """
            Simulate an issued write that can still take effect after cancellation.
            """
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()
            register.value = value

        with patch.object(register, '_set', side_effect=write):
            async with asyncio.TaskGroup() as tasks, asyncio.timeout(2):
                active = tasks.create_task(manager.write(reference, 1))
                try:
                    await started.wait()
                    queued = tasks.create_task(manager.write(reference, 2))
                    await asyncio.sleep(0)
                    owner.begin_drain()
                    done, _ = await asyncio.wait((queued,), timeout=1)
                    self.assertIn(queued, done)
                    with self.assertRaises(asyncio.CancelledError):
                        await queued
                    with self.assertRaises(asyncio.CancelledError):
                        await active
                    self.assertEqual(register.value, 0)
                finally:
                    release.set()
        await owner.wait_drained()
        await owner.close()
        self.assertEqual(register.value, 1)

    async def test_catalog_hides_live_registers_and_rejects_replaced_references(self) -> None:
        # Verify catalogue entries expose metadata and reject obsolete references.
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

    async def test_active_transaction_cannot_use_another_register_after_retirement(self) -> None:
        # Prevent further register writes even if the transaction handles cancellation.
        accepting_writes = True
        bank = BankManager(accept_writes=lambda: accepting_writes)
        owner = bank.open_connection('power controller')
        first = _WritableRegister()
        second = _WritableRegister()
        bank.publish(RegisterBank({'first': first, 'second': second}), owners={'first': owner, 'second': owner})
        first_reference, second_reference = (entry.reference for entry in bank.catalog())
        first_written = asyncio.Event()
        release = asyncio.Event()

        async def transaction() -> None:
            """
            Write two registers and read back the second inside one turn.
            """
            async with bank.transaction(first_reference):
                await bank.write(first_reference, 1)
                first_written.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    with self.assertRaises(RegisterValueUnavailable):
                        await bank.write(second_reference, 1)
                    raise

        async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
            active = tasks.create_task(transaction())
            try:
                await first_written.wait()
                queued = tasks.create_task(bank.write(second_reference, 0))
                await asyncio.sleep(0)
                self.assertFalse(queued.done())
                accepting_writes = False
                owner.begin_drain()
                self.assertEqual(bank.catalog(), ())
                with self.assertRaises(asyncio.CancelledError):
                    await queued
                with self.assertRaises(asyncio.CancelledError):
                    await active
            finally:
                release.set()
        await owner.wait_drained()
        await owner.close()
        self.assertEqual((first.value, second.value), (1, 0))

    async def test_shared_register_read_expires_at_the_first_acceptance_deadline(self) -> None:
        # Give later readers the same expiry, retain the transaction, and clear health on recovery.
        started = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def read_value() -> int:
            """
            Hold the shared register read open until the test releases it.
            """
            nonlocal calls
            calls += 1
            started.set()
            await release.wait()
            return 7

        async def read_one(reference: RegisterReference) -> RegisterReading:
            """
            Collect the reading from a stream containing one register.
            """
            reading, = [reading async for reading in manager.read_many((reference,))]
            return reading

        manager = BankManager()
        health = ControlHealth()
        owner = manager.open_connection('power controller', health=health)
        register = CallRegister(read_value, int)
        manager.publish(RegisterBank({'first': register, 'alias': register}), owners={'first': owner})
        first, alias = manager.catalog()
        loop = asyncio.get_running_loop()
        real_time = loop.time
        offset = 0.0

        try:
            # The simulated clock advance also affects asyncio's callback timing.
            with (
                patch.object(loop, 'time', lambda: real_time() + offset),
                patch.object(loop, 'slow_callback_duration', float('inf')),
            ):
                original = asyncio.create_task(read_one(first.reference))
                await asyncio.wait_for(started.wait(), 1)
                offset = 3.0
                later = asyncio.create_task(read_one(alias.reference))
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                offset = 6.0

                for reading in await asyncio.wait_for(asyncio.gather(original, later), 1):
                    self.assertIsNone(reading.value)
                    self.assertEqual(reading.error, 'Request timed out during execution')
                self.assertEqual(calls, 1)
                issue, = health.get_issues()
                self.assertEqual(issue.occurrences, 1)
                release.set()
                await owner.wait_drained()
                self.assertEqual((await read_one(first.reference)).value, 7)
                self.assertEqual(health.get_issues(), ())
        finally:
            release.set()
            owner.begin_drain()
            await owner.wait_drained()
            await owner.close()

    async def test_slow_aliases_share_a_read_across_cancelled_batches(self) -> None:
        # Verify a new batch can join a read shared by aliases after cancellation.
        release = asyncio.Event()
        calls = 0

        async def slow_read() -> int:
            nonlocal calls
            calls += 1
            await release.wait()
            return 7

        manager = BankManager()
        owner = manager.open_connection('power controller')

        async def close_owner() -> None:
            """
            Release the test's managed register connection.
            """
            owner.begin_drain()
            await owner.wait_drained()
            await owner.close()

        self.addAsyncCleanup(close_owner)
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

    async def test_dispatched_write_timeout_invalidates_reading_before_release(self) -> None:
        # Return an unconfirmed outcome and make the old value stale while I/O continues.
        await self._check_write_timeout(queued=False)

    async def test_queued_write_timeout_keeps_previous_reading_current(self) -> None:
        # Preserve the reading when the write expires before touching the device.
        await self._check_write_timeout(queued=True)

    async def _check_write_timeout(self, *, queued: bool) -> None:
        """
        Control the device transaction and advance the clock past request acceptance.
        """
        manager = BankManager()
        owner = manager.open_connection('power controller')
        register = _WritableRegister()
        manager.publish(RegisterBank({'mode': register}), owners={'mode': owner})
        reference = manager.catalog()[0].reference
        before, = [reading async for reading in manager.read_many((reference,))]
        started = asyncio.Event()
        release = asyncio.Event()
        loop = asyncio.get_running_loop()
        real_time = loop.time
        offset = 0.0

        async def hold_turn() -> None:
            """
            Occupy the connection so a write remains queued.
            """
            async with owner.transaction():
                started.set()
                await release.wait()

        async def hold_readback(value: RegisterValue) -> None:
            """
            Apply the write and pause before returning its outcome.
            """
            register.value = value
            started.set()
            await release.wait()

        blocker = None
        try:
            # The simulated clock advance also affects asyncio's callback timing.
            with (
                patch.object(loop, 'time', lambda: real_time() + offset),
                patch.object(loop, 'slow_callback_duration', float('inf')),
            ):
                with patch.object(register, '_set', side_effect=hold_readback) as write:
                    if queued:
                        blocker = asyncio.create_task(hold_turn())
                        await asyncio.wait_for(started.wait(), 1)
                    request = asyncio.create_task(manager.write(reference, 1))
                    if queued:
                        await asyncio.sleep(0)
                    else:
                        await asyncio.wait_for(started.wait(), 1)
                    offset = 6.0

                    if queued:
                        with self.assertRaises(RequestTimeout) as expired:
                            await asyncio.wait_for(request, 1)
                        self.assertTrue(expired.exception.queued)
                        self.assertTrue(manager.is_current(before))
                        write.assert_not_awaited()
                    else:
                        with self.assertRaisesRegex(RegisterWriteError, 'outcome is unconfirmed'):
                            await asyncio.wait_for(request, 1)
                        self.assertFalse(manager.is_current(before))
                        write.assert_awaited_once_with(1)

                    release.set()
                    if blocker is not None:
                        await blocker
                    await asyncio.wait_for(owner.wait_drained(), 1)
                    after, = [reading async for reading in manager.read_many((reference,))]
                    self.assertEqual(after.value, 0 if queued else 1)
                    self.assertTrue(manager.is_current(after))
        finally:
            release.set()
            owner.begin_drain()
            await asyncio.wait_for(owner.wait_drained(), 1)
            await owner.close()

    async def test_unconfirmed_write_invalidates_an_earlier_reading(self) -> None:
        # Verify an unconfirmed write expires a previously cached reading.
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
        # Verify clients retry a shared read invalidated by a concurrent write.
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
        # Verify connection closure drains a write after its caller stops waiting.
        manager = BankManager()
        owner = manager.open_connection('power controller')
        register = _WritableRegister()
        manager.publish(RegisterBank({'mode': register}), owners={'mode': owner})
        reference = manager.catalog()[0].reference
        started = asyncio.Event()
        release = asyncio.Event()

        async def write(value: RegisterValue) -> None:
            """
            Defer the issued write until the test releases the transport.
            """
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()
            register.value = value

        with patch.object(register, '_set', side_effect=write):
            request = asyncio.create_task(manager.write(reference, 1))
            try:
                await asyncio.wait_for(started.wait(), 1)
                request.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await request
                owner.begin_drain()
                drain_wait = asyncio.create_task(owner.wait_drained())
                await asyncio.sleep(0)
                self.assertEqual(manager.catalog(), ())
                with self.assertRaises(RegisterValueUnavailable):
                    await manager.write(reference, 1)
                drain_wait.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(drain_wait, 1)
                self.assertEqual(register.value, 0)
            finally:
                release.set()
            await asyncio.wait_for(owner.wait_drained(), 1)
            await owner.close()
        self.assertEqual(register.value, 1)
        self.assertFalse(owner.belongs_to(manager))


class BankManagerControlLoopTestCase(unittest.IsolatedAsyncioTestCase):
    """
    Exercise the managed register bank through control-loop delegate changes.
    """
    def setUp(self) -> None:
        """
        Install isolated control state, register management, and bank fixtures.
        """
        state = control_loop._ControlState()
        self.state = state
        self.enterContext(patch.object(control_loop, '_CONTROL_STATE', state))
        self.enterContext(patch.object(control_loop, '_BANK_MANAGER', BankManager()))
        registers = RegisterManager(
            control_registers=build_control_registers(state.control, read_believed_modes=state.read_believed_modes),
            get_power_status=control_loop.get_power_status,
            get_price_now=control_loop.get_price_now,
            publish=control_loop._publish_register_bank,
        )
        self.enterContext(patch.object(control_loop, '_REGISTERS', registers))

    async def test_consumer_discovery_and_replacement_preserve_unrelated_status_readings(self) -> None:
        # Verify consumer catalogue changes preserve unrelated readings.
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
        unchanged = {'status/power/grid_power', 'status/price/buy_price', 'status/power/consumer/stable/power'}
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
        # Verify replacing one delegate expires only its dependent status readings.
        await control_loop.connect_controller(DummyControllerConnection())
        self.addAsyncCleanup(control_loop.disconnect_controller)
        await control_loop.connect_pricer(DummyPricerConnection())
        self.addAsyncCleanup(control_loop.disconnect_pricer)
        await control_loop.connect_consumer('plug', DummyConsumerConnection())
        self.addAsyncCleanup(control_loop.disconnect_consumer, 'plug')
        access = control_loop.get_register_bank_access()
        power = 'status/power/grid_power'
        price = 'status/price/buy_price'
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
        # Verify a failed transport close still persists removal of the controller.
        await self._check_failed_controller_close(replace=False)

    async def test_failed_controller_close_preserves_committed_replacement(self) -> None:
        # Keep the replacement and its settings if the old controller fails to close.
        await self._check_failed_controller_close(replace=True)

    async def _check_failed_controller_close(self, *, replace: bool) -> None:
        """
        Assert that a controller close failure leaves the committed slot state in effect.
        """
        settings_path = self.enterContext(temporary_fixture_directory()) / 'settings.json'
        self.state.settings_writer = SettingsWriter(settings_path)
        self.state.settings_writer.enable_persistence()
        connection = DummyControllerConnection()
        self.enterContext(patch.object(DummyPowerController, 'get_registers',
                                       return_value=RegisterBank({'test': 10})))
        await control_loop.connect_controller(connection)
        controller = self.state.connections.controller
        assert controller is not None
        access = control_loop.get_register_bank_access()
        self.assertIn('controller/test', {entry.reference.name for entry in access.catalog()})
        await control_loop.drain_shutdown_settings()
        self.assertEqual(Settings.model_validate_json(settings_path.read_bytes()).controller, connection)

        replacement = DummyControllerConnection(inverter_limit=9000) if replace else None
        with (
            patch.object(controller, 'close', side_effect=OSError('controller close failed')) as close,
            patch('solala.runtime.resource_lifecycle.LOGGER') as lifecycle_logger,
        ):
            if replacement is not None:
                await control_loop.connect_controller(replacement)
            else:
                await control_loop.disconnect_controller()
            cleanup = tuple(self.state.retired_service_closes)
            if cleanup:
                await asyncio.wait(cleanup)
            close.assert_awaited_once()
            lifecycle_logger.error.assert_called_once_with(
                'power controller clean-up failed', exc_info=close.side_effect,
            )

        self.assertIsNot(self.state.connections.controller, controller)
        self.assertEqual(self.state.connections.controller_settings, replacement)
        await control_loop.drain_shutdown_settings()
        self.assertEqual(Settings.model_validate_json(settings_path.read_bytes()).controller, replacement)
        self.assertEqual('controller/test' in control_loop.get_register_bank(), replace)
        self.assertEqual('controller/test' in {entry.reference.name for entry in access.catalog()}, replace)

    async def test_controller_disconnect_drains_pending_managed_read(self) -> None:
        # Verify disconnect revokes register access and waits for an active managed read.
        started = asyncio.Event()
        release = asyncio.Event()

        async def read() -> int:
            """
            Retain the issued controller read while its transaction is draining.
            """
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()
            return 10

        self.enterContext(patch.object(DummyPowerController, 'get_registers',
                                       return_value=RegisterBank({'slow': CallRegister(read, int)})))
        close_transport = self.enterContext(patch.object(DummyPowerController, 'close', autospec=True))
        access = control_loop.get_register_bank_access()
        self.assertIn('status/control/battery/mode', {item.reference.name for item in access.catalog()})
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
                control_loop._REGISTERS.invalidate_price_status()
                self.assertNotIn(reference.name, {item.reference.name for item in access.catalog()})
                self.assertFalse(closing.done())
                close_transport.assert_not_awaited()
                with self.assertRaises(StopAsyncIteration):
                    await asyncio.wait_for(pending, 1)
                close_transport.assert_not_awaited()
            finally:
                release.set()
            await asyncio.wait_for(closing, 1)
        close_transport.assert_awaited_once()

    async def test_consumer_discovery_publishes_and_disconnect_drains_a_managed_write(self) -> None:
        # Verify consumer discovery publishes registers and retirement drains an active write.
        access = control_loop.get_register_bank_access()
        started = asyncio.Event()
        release = asyncio.Event()

        async def write(_: DummyPowerConsumer, on: bool) -> None:
            """
            Keep the issued consumer write active through retirement.
            """
            self.assertFalse(on)
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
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
            control_loop._REGISTERS.invalidate_price_status()
            names = {item.reference.name for item in access.catalog()}
            self.assertNotIn(reference.name, names)
            self.assertNotIn('consumer/plug/switch', names)
            close_transport.assert_not_awaited()
            with self.assertRaises(RegisterValueUnavailable):
                await access.write(reference, True)
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(pending, 1)
            close_transport.assert_not_awaited()
        finally:
            release.set()
        await asyncio.wait_for(closing, 1)
        cleanup = tuple(self.state.retired_service_closes)
        if cleanup:
            await asyncio.wait(cleanup)
        close_transport.assert_awaited_once()
