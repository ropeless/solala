"""
Demonstrate direct requests with the pymodbus client.
"""

from pymodbus.client import ModbusTcpClient
from pymodbus.pdu import ModbusPDU

from solala.utils.local_config_help import config


def main() -> None:
    """
    Run the sample Modbus requests against the configured device.
    """
    client = ModbusTcpClient(config.MASTER_INVERTER_ADDR)
    client.connect()
    print()

    # Find all modbus model blocks
    address_offset = 1
    for device_id in range(1, 256):
        current_address = 40002
        while current_address < 45000:
            # Read the Model ID and Length (2 registers)
            result: ModbusPDU = client.read_holding_registers(address=current_address, count=2, device_id=device_id)

            if result.isError():
                break

            model_id = result.registers[0]
            block_length = result.registers[1]

            if model_id == 65535:
                break

            print(f'device_id={device_id}, address={current_address + address_offset}, model_id={model_id}')

            # Move to the next block identifier
            current_address += 2 + block_length


if __name__ == '__main__':
    main()
