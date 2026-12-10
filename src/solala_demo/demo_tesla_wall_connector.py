"""
Demonstrate loading vitals from a configured Tesla Wall Connector.
"""

import asyncio

from solala.delegates.power_consumer.tesla_wall_connector.tesla_wall_connector import TeslaWallConnector
from solala.registers.register_bank import RegisterBank
from solala.utils.local_config_help import config


async def main() -> None:
    """
    Read the configured wall connector and print its reported measurements.
    """
    async with TeslaWallConnector(config.TESLA_WALL_CONNECTOR_ADDR) as device:
        register_bank: RegisterBank = await device.get_registers()
        for name, register in register_bank.items():
            value = await register.get()
            print(f'{name} =  {value!r}')


if __name__ == '__main__':
    asyncio.run(main())
