"""
Demonstrate discovery and telemetry reads on a configured Modbus controller.
"""

import asyncio
from contextlib import AsyncExitStack

from pymodbus.client import AsyncModbusTcpClient

from solala.utils.local_config_help import config
from solala.delegates.power_controller.modbus_power_controller.modbus import Modbus, ModbusDevice, ModbusDevices
from solala.delegates.power_controller.modbus_power_controller.modbus_register_access import ModbusConnection


async def main() -> None:
    """
    Open the configured Modbus devices and display their available data.
    """
    master = ModbusConnection(AsyncModbusTcpClient(config.MASTER_INVERTER_ADDR))
    slave = ModbusConnection(AsyncModbusTcpClient(config.SLAVE_INVERTER_ADDR))

    devices: ModbusDevices = {
        'master': ModbusDevice(master, 1),
        'slave': ModbusDevice(slave, 1),
        'meter': ModbusDevice(master, 200),
    }

    async with AsyncExitStack() as stack:
        for connection in (master, slave):
            stack.push_async_callback(connection.close)
            if not await connection.connect():
                raise ConnectionError('Modbus TCP connection failed')
        modbus = await Modbus.create(devices)
        await show_all(modbus)
        # await sum_power(modbus)
        # await show_one(modbus, 'master/W')


async def show_all(modbus: Modbus) -> None:
    for register, entry in modbus.items():
        value = await entry.get()
        print(f'{register}: {value!r}')


async def show_one(modbus: Modbus, param: str) -> None:
    print(param, await modbus[param].get())


async def sum_power(modbus: Modbus) -> None:
    x = 0
    y = 0
    z = 0
    a = 0
    for register, entry in modbus.items():
        value = await entry.get()
        if not isinstance(value, (float, int)):
            continue
        if register.endswith('1/DCW') or register.endswith('2/DCW'):
            print(f'{register} = {value!r}')
            x += value
        elif register.endswith('/DCW'):
            print(f'{register} = {value!r}')
            y += value
        elif register.endswith('/W'):
            print(f'{register} = {value!r}')
            z += value
        elif register.endswith('/WMax'):
            print(f'{register} = {value!r}')
            a += value
    print()
    print('sum 1/DCW 2/DCW', x)
    print('sum /DCW', y)
    print('sum /W', z)
    print('sum /WMax', a)


if __name__ == '__main__':
    asyncio.run(main())
