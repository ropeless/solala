"""
Verify constraints and validation for Modbus register writes.
"""

import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, call

# noinspection PyProtectedMember
from solala.delegates.power_controller.modbus_power_controller.modbus import (
    WritableModbusRegister, _create_modbus_register,
)
from solala.delegates.power_controller.modbus_power_controller.modbus_register_access import (
    ModbusConnection, RegisterContext, scaled_uint16, uint16,
)
from solala.delegates.power_controller.modbus_power_controller.modbus_registers import MODELS
from solala.registers.errors import ReadOnlyError, RegisterConstraintError, RegisterWriteError
from solala.registers.register_constraint import NON_NEGATIVE_NUMBER, PERCENTAGE
from solala.registers.types import RegisterValue


class ModbusRegisterConstraintsTestCase(unittest.IsolatedAsyncioTestCase):

    def setUp(self) -> None:
        self.client = Mock(read_holding_registers=AsyncMock(), write_registers=AsyncMock())
        self.connection = ModbusConnection(self.client)
        self.context = RegisterContext(
            connection=self.connection, device_id=1, modbus_model=123, address_offset=0,
        )

    async def test_empty_constraints_make_access_read_only(self) -> None:
        for access in (uint16(1), uint16(1, writable=iter(()))):
            with self.subTest(access=access):
                self.assertEqual(access.writable, ())
                register = _create_modbus_register(access, self.context)
                self.assertFalse(register.writable)
                with self.assertRaises(ReadOnlyError):
                    register.as_writable()
                with self.assertRaises(ReadOnlyError):
                    WritableModbusRegister(access, self.context)
                with self.assertRaises(ReadOnlyError):
                    await access.set(self.context, 1)
        self.assertEqual(self.client.mock_calls, [])

    def test_discovery_preserves_the_ordered_constraint_snapshot(self) -> None:
        constraints = [NON_NEGATIVE_NUMBER, PERCENTAGE]
        access = scaled_uint16(1, 2, writable=iter(constraints))
        constraints.clear()

        register = _create_modbus_register(access, self.context).as_writable()
        self.assertEqual(access.writable, (NON_NEGATIVE_NUMBER, PERCENTAGE))
        self.assertEqual(register.constraints, (NON_NEGATIVE_NUMBER, PERCENTAGE))

    async def test_set_writes_and_verifies_even_when_value_is_unchanged(self) -> None:
        register = WritableModbusRegister(uint16(1, writable=(PERCENTAGE,)), self.context)
        response = Mock(registers=[25])
        response.isError.return_value = False
        self.client.read_holding_registers.return_value = response
        self.client.write_registers.return_value = response

        with self.assertLogs('solala', level='INFO') as logs:
            await register.set(25)

        self.client.write_registers.assert_called_once_with(1, values=[25], device_id=1)
        self.assertEqual(self.client.read_holding_registers.call_count, 2)
        self.assertTrue(any('OK FORCED' in entry for entry in logs.output))

    async def test_set_reports_and_logs_a_readback_mismatch_without_retrying(self) -> None:
        register = WritableModbusRegister(uint16(1, writable=(PERCENTAGE,)), self.context)
        response = Mock(registers=[10])
        response.isError.return_value = False
        self.client.read_holding_registers.return_value = response
        self.client.write_registers.return_value = response

        with self.assertLogs('solala', level='ERROR') as logs, self.assertRaises(RegisterWriteError) as failure:
            await register.set(25)

        self.assertIsInstance(failure.exception.__cause__, ValueError)
        self.assertEqual(failure.exception.diagnostics, ('10 -> 25 checked 10 FAILED',))
        self.assertIn(failure.exception.diagnostics[0], logs.output[0])
        self.client.write_registers.assert_called_once_with(1, values=[25], device_id=1)
        self.assertEqual(self.client.read_holding_registers.call_count, 2)

    async def test_set_captures_read_errors_before_and_after_the_write(self) -> None:
        register = WritableModbusRegister(uint16(1, writable=(PERCENTAGE,)), self.context)
        response = Mock(registers=[10])
        response.isError.return_value = False
        self.client.write_registers.return_value = response
        for read_responses, write_count in (([TimeoutError('initial read timed out')], 0),
                                            ([response, TimeoutError('readback timed out')], 1)):
            with self.subTest(write_count=write_count):
                self.client.reset_mock()
                self.client.read_holding_registers.side_effect = read_responses
                with self.assertLogs('solala', level='ERROR'), self.assertRaises(RegisterWriteError) as failure:
                    await register.set(25)
                self.assertIs(failure.exception.__cause__, read_responses[-1])
                self.assertEqual(failure.exception.diagnostics, (str(read_responses[-1]),))
                self.assertEqual(self.client.write_registers.call_count, write_count)

    async def test_set_verifies_the_encoded_value_of_a_scaled_register(self) -> None:
        register = WritableModbusRegister(scaled_uint16(1, 2, writable=(PERCENTAGE,)), self.context)
        initial = Mock(registers=[100, 0xFFFF])
        readback = Mock(registers=[253, 0xFFFF])
        initial.isError.return_value = readback.isError.return_value = False
        self.client.read_holding_registers.side_effect = [initial, readback]
        self.client.write_registers.return_value = initial

        with self.assertLogs('solala', level='INFO'):
            await register.set(25.34)

        self.client.write_registers.assert_called_once_with(1, values=[253], device_id=1)
        self.assertEqual(self.client.read_holding_registers.call_count, 2)

    async def test_numeric_registers_reject_boolean_writes(self) -> None:
        for access in (MODELS[123]['Conn'], MODELS[123]['WMaxLimPct']):
            register = WritableModbusRegister(access, self.context)
            for value in (False, True):
                with self.subTest(register_type=access.register_type, value=value):
                    with self.assertRaises(TypeError):
                        await register.set(value)
                    with self.assertRaises(TypeError):
                        await anext(register.set_verified(value, force=True))
                    with self.assertRaises(TypeError):
                        await access.set(self.context, value)
                    with self.assertRaises(TypeError):
                        await anext(access.set_verified(self.context, value, force=True))
        self.assertEqual(self.client.mock_calls, [])

    async def test_discovered_constraints_reject_writes_before_device_io(self) -> None:
        access = MODELS[123]['WMaxLimPct']
        register = _create_modbus_register(access, self.context)
        assert isinstance(register, WritableModbusRegister)

        with self.assertRaises(RegisterConstraintError) as ordinary:
            await register.set(101)
        with self.assertRaises(RegisterConstraintError) as verified:
            await anext(register.set_verified(101, force=True))

        self.assertIs(ordinary.exception.constraint, PERCENTAGE)
        self.assertIs(verified.exception.constraint, PERCENTAGE)
        self.assertEqual(self.client.mock_calls, [])

    async def test_verified_write_holds_client_lock_through_readback_across_device_ids(self) -> None:
        write_started = asyncio.Event()
        release_write = asyncio.Event()
        response = Mock(registers=[25], isError=Mock(return_value=False))
        self.client.read_holding_registers.return_value = response

        async def write_registers(_address: int, *, values: list[int], device_id: int) -> Mock:
            self.assertEqual((values, device_id), ([25], 1))
            write_started.set()
            await release_write.wait()
            return response

        self.client.write_registers.side_effect = write_registers
        register = WritableModbusRegister(uint16(1, writable=(PERCENTAGE,)), self.context)
        other_context = RegisterContext(self.connection, device_id=2, modbus_model=123, address_offset=0)
        other_register = _create_modbus_register(uint16(2), other_context)
        read_started = asyncio.Event()

        async def read_other() -> RegisterValue:
            read_started.set()
            return await other_register.get()

        async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
            writing = tasks.create_task(register.set(25))
            try:
                await write_started.wait()
                reading = tasks.create_task(read_other())
                await read_started.wait()
                closing = tasks.create_task(self.connection.close())
                self.assertFalse(writing.done())
                self.assertFalse(reading.done())
                self.client.read_holding_registers.assert_awaited_once_with(1, count=1, device_id=1)
                self.client.close.assert_not_called()
            finally:
                release_write.set()
        self.assertEqual(reading.result(), 25)
        self.assertIsNone(closing.result())
        self.assertEqual([entry for entry in self.client.mock_calls if '()' not in entry[0]], [
            call.read_holding_registers(1, count=1, device_id=1),
            call.write_registers(1, values=[25], device_id=1),
            call.read_holding_registers(1, count=1, device_id=1),
            call.read_holding_registers(2, count=1, device_id=2),
            call.close(),
        ])
        with self.assertRaises(ConnectionError):
            await other_register.get()
