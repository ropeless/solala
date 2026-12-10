"""
Demonstrate the control package's power controller interface.
"""

import asyncio
import json
from contextlib import AsyncExitStack

from pymodbus.client import AsyncModbusTcpClient

from solala.utils.local_config_help import config
from solala.delegates.power_controller.modbus_power_controller.modbus import Modbus, ModbusDevice, ModbusDevices
from solala.delegates.power_controller.modbus_power_controller.modbus_power_controller import ModbusPowerController
from solala.delegates.power_controller.modbus_power_controller.modbus_register_access import ModbusConnection
from solala.delegates.power_controller.power_controller import PowerStatus
from solala_demo.log import configure_logger

MASTER_INVERTER_DEVICE_ID = 1
SLAVE_INVERTER_DEVICE_ID = 1
METER_INVERTER_DEVICE_ID = 200


async def main() -> None:
    """
    Exercise the configured sample controller operations.
    """
    configure_logger()
    master = ModbusConnection(AsyncModbusTcpClient(config.MASTER_INVERTER_ADDR))
    slave = ModbusConnection(AsyncModbusTcpClient(config.SLAVE_INVERTER_ADDR))

    devices: ModbusDevices = {
        'master': ModbusDevice(master, MASTER_INVERTER_DEVICE_ID),
        'slave': ModbusDevice(slave, SLAVE_INVERTER_DEVICE_ID),
        'meter': ModbusDevice(master, METER_INVERTER_DEVICE_ID),
    }

    async with AsyncExitStack() as stack:
        for connection in (master, slave):
            stack.push_async_callback(connection.close)
            if not await connection.connect():
                raise ConnectionError('Modbus TCP connection failed')
        modbus = await Modbus.create(devices)
        controller = ModbusPowerController(
            modbus,
            master='master',
            slaves=['slave'],
            meter='meter',
        )

        print()
        status: PowerStatus = await controller.get_status()
        print(json.dumps(status.to_json(), indent=4))

        # print()
        # controller.enable_battery()
        # controller.disable_battery()
        # controller.force_charge()
        # controller.force_discharge()

        # print()
        # while True:
        #     print()
        #     controller.disable_export(change_duration=10)
        #     time.sleep(5)
        # controller.enable_export()

        print()


if __name__ == '__main__':
    asyncio.run(main())
