import unittest
from unittest.mock import Mock

# noinspection PyProtectedMember
from solala.delegates.power_controller.modbus_power_controller.modbus import (
    WritableModbusRegister, _create_modbus_register,
)
from solala.delegates.power_controller.modbus_power_controller.modbus_register_access import (
    RegisterContext, scaled_uint16, uint16,
)
from solala.delegates.power_controller.modbus_power_controller.modbus_registers import MODELS
from solala.registers.errors import ReadOnlyError, RegisterConstraintError
from solala.registers.register_constraint import NON_NEGATIVE_NUMBER, PERCENTAGE


class ModbusRegisterConstraintsTestCase(unittest.IsolatedAsyncioTestCase):

    def setUp(self) -> None:
        self.client = Mock()
        self.context = RegisterContext(
            client=self.client, device_id=1, modbus_model=123, address_offset=0,
        )

    def test_empty_constraints_make_access_read_only(self) -> None:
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
                    access.set(self.context, 1)
        self.assertEqual(self.client.mock_calls, [])

    def test_discovery_preserves_the_ordered_constraint_snapshot(self) -> None:
        constraints = [NON_NEGATIVE_NUMBER, PERCENTAGE]
        access = scaled_uint16(1, 2, writable=iter(constraints))
        constraints.clear()

        register = _create_modbus_register(access, self.context).as_writable()
        self.assertEqual(access.writable, (NON_NEGATIVE_NUMBER, PERCENTAGE))
        self.assertEqual(register.constraints, (NON_NEGATIVE_NUMBER, PERCENTAGE))

    async def test_numeric_registers_reject_boolean_writes(self) -> None:
        for access in (MODELS[123]['Conn'], MODELS[123]['WMaxLimPct']):
            register = WritableModbusRegister(access, self.context)
            for value in (False, True):
                with self.subTest(register_type=access.register_type, value=value):
                    with self.assertRaises(TypeError):
                        await register.set(value)
                    with self.assertRaises(TypeError):
                        list(register.set_verified(value, force=True))
                    with self.assertRaises(TypeError):
                        access.set(self.context, value)
                    with self.assertRaises(TypeError):
                        list(access.set_verified(self.context, value, force=True))
        self.assertEqual(self.client.mock_calls, [])

    async def test_discovered_constraints_reject_writes_before_device_io(self) -> None:
        access = MODELS[123]['WMaxLimPct']
        register = _create_modbus_register(access, self.context)
        assert isinstance(register, WritableModbusRegister)

        with self.assertRaises(RegisterConstraintError) as ordinary:
            await register.set(101)
        with self.assertRaises(RegisterConstraintError) as verified:
            list(register.set_verified(101, force=True))

        self.assertIs(ordinary.exception.constraint, PERCENTAGE)
        self.assertIs(verified.exception.constraint, PERCENTAGE)
        self.assertEqual(self.client.mock_calls, [])
