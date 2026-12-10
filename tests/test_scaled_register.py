"""
Verify encoding and decoding of scaled Modbus register values.
"""

import unittest
from unittest.mock import AsyncMock, Mock

from solala.delegates.power_controller.modbus_power_controller.modbus_register_access import (
    ModbusConnection, RegisterContext,
    scaled_uint16,
)
from solala.registers.register_constraint import NON_NEGATIVE_NUMBER


class TestRegisterAccessScaled(unittest.IsolatedAsyncioTestCase):

    def setUp(self) -> None:
        self.client = Mock(read_holding_registers=AsyncMock(), write_registers=AsyncMock())
        self.client.read_holding_registers.return_value = Mock(
            isError=Mock(return_value=False),
            registers=[2],
        )
        self.client.write_registers.return_value = Mock(isError=Mock(return_value=False))
        self.context = RegisterContext(
            connection=ModbusConnection(self.client),
            device_id=1,
            modbus_model=1,
            address_offset=0,
        )
        self.register = scaled_uint16(addr=10, scale_addr=11, writable=(NON_NEGATIVE_NUMBER,))

    async def test_set_integer_with_positive_scale(self) -> None:
        await self.register.set(self.context, 1200)

        self.client.write_registers.assert_awaited_once_with(
            10,
            values=[12],
            device_id=1,
        )

    async def test_set_integer_not_multiple_of_positive_scale_raises(self) -> None:
        with self.assertRaisesRegex(ValueError, 'not an integer multiple'):
            await self.register.set(self.context, 1234)

        self.client.write_registers.assert_not_called()


if __name__ == '__main__':
    unittest.main()
