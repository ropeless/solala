"""
Demonstrate how the GUI reports an unconfirmed Modbus write.
"""

from unittest.mock import AsyncMock, Mock, patch

from nicegui import ui

from solala.control import control_loop
from solala.delegates.power_controller.modbus_power_controller.modbus import WritableModbusRegister
from solala.delegates.power_controller.modbus_power_controller.modbus_register_access import (
    ModbusConnection, RegisterContext, uint16,
)
from solala.registers.bank_manager import BankManager
from solala.registers.register_bank import RegisterBank
from solala.registers.register_constraint import PERCENTAGE
from solala.server.page_updaters import RegistersUpdater
from solala.utils.local_config_help import config
from solala_demo.log import configure_logger


def main() -> None:
    """
    Serve the register dialog against a Modbus device that ignores writes.
    """
    configure_logger(level=config.APP_LOG_LEVEL)

    readback = Mock(registers=[10])
    readback.isError.return_value = False
    acknowledgement = Mock()
    acknowledgement.isError.return_value = False
    client = Mock(
        read_holding_registers=AsyncMock(return_value=readback),
        write_registers=AsyncMock(return_value=acknowledgement),
    )

    context = RegisterContext(connection=ModbusConnection(client), device_id=1, modbus_model=123, address_offset=0)
    register = WritableModbusRegister(uint16(1, writable=(PERCENTAGE,)), context)
    access = BankManager()
    access.publish(RegisterBank({'controller/demo/WMaxLimPct': register}))

    @ui.page('/')
    async def demo() -> None:
        with ui.card().classes('w-full'):
            ui.label('Modbus write failure demo').classes('text-h5')
            updater = RegistersUpdater(Mock(closed=False))
            await updater.update()

    with (
        patch.object(control_loop, 'get_register_bank_access', return_value=access),
        patch.object(control_loop, 'request_consumer_register_discovery'),
    ):
        ui.run(host=config.SERVER_HOST, port=config.SERVER_PORT, reload=False, show=False)


if __name__ == '__main__':
    main()
