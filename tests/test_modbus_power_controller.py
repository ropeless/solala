"""
Exercise controller commands and verified writes against simulated Modbus devices.
"""

import asyncio
import logging
import math
import unittest

from collections.abc import Callable
from unittest.mock import AsyncMock, Mock, call, patch

from solala.constants import Constants
from solala.control import control_loop
from solala.control.control_health import Severity
from solala.control.control_settings import ControlUpdate
from solala.delegates.power_controller.modbus_power_controller.modbus import Modbus, ModbusDevice, WritableModbusRegister
from solala.delegates.power_controller.modbus_power_controller.modbus_power_controller import ModbusPowerController
from solala.delegates.power_controller.modbus_power_controller.modbus_register_access import (
    ModbusConnection, RegisterContext, scaled_uint16, uint16,
)
from solala.delegates.power_controller.modbus_power_controller.modbus_registers import MODELS
from solala.modes.modes import BatteryCommand, BatteryMode, FixedLimitInverterMode, InverterCommand, SimpleInverterMode

from solala.registers.register import CallRegister, ConstantRegister, Register
from solala.registers.bank_manager import BankManager
from solala.registers.register_constraint import NON_NEGATIVE_INTEGER, PERCENTAGE
from solala.registers.types import RegisterValue
from solala.logger import SOLALA_LOG_NAME


class _WritableRegister(WritableModbusRegister):
    def __init__(
            self,
            read: Callable[[], RegisterValue],
            write: Callable[[RegisterValue], None],
    ) -> None:
        access = uint16(addr=10, writable=(NON_NEGATIVE_INTEGER,))
        access._get = AsyncMock(side_effect=lambda context: read())
        access._set = AsyncMock(side_effect=lambda context, value: write(value))
        super().__init__(access, RegisterContext(ModbusConnection(Mock()), 1, 123, 0))


class _SimulatedCommandTransport:
    """
    Back real SunSpec register access with a simulated master and slave inverter.
    """

    def __init__(self, failure_address: tuple[int, int], *, fail_readback: bool) -> None:
        """
        Seed the simulated devices and configure the address where a write should fail.
        """
        self._failure_address: tuple[int, int] | None = failure_address
        self._fail_readback = fail_readback
        self.grid_power = -2000
        self.values: dict[tuple[int, int], int] = {
            (device, address): value
            for device in (1, 2)
            for address, value in ((6, 600), (8, 5), (10, 1), (24, 0xFFFF))
        }
        self.values.update({
            (1, 106): 3, (1, 108): 5, (1, 113): 25, (1, 114): 35, (1, 118): 1, (1, 122): 0, (1, 126): 0,
        })
        self.client = Mock(
            read_holding_registers=AsyncMock(side_effect=self._read),
            write_registers=AsyncMock(side_effect=self._write),
        )
        connection = ModbusConnection(self.client)
        registers: dict[str, Register] = {
            'meter/W': CallRegister(lambda: self.grid_power, int),
            'master/module/4/DCW': ConstantRegister(0),
        }
        for device, name in ((1, 'master'), (2, 'slave')):
            for field in ('WMaxLimPct', 'WMaxLimPct_RvrtTms', 'WMaxLim_Ena'):
                registers[f'{name}/{field}'] = WritableModbusRegister(
                    MODELS[123][field], RegisterContext(connection, device, 123, 0),
                )
            registers[f'{name}/W'] = ConstantRegister(2000)
            registers[f'{name}/WMax'] = ConstantRegister(4000)
            registers[f'{name}/WRtg'] = ConstantRegister(4000)
        for field in ('StorCtl_Mod', 'MinRsvPct', 'OutWRte', 'InWRte', 'ChaGriSet'):
            registers[f'master/{field}'] = WritableModbusRegister(
                MODELS[124][field], RegisterContext(connection, 1, 124, 100),
            )
        self.controller = ModbusPowerController(
            Modbus({}, registers, (connection,)), slaves=('slave',), power_control_slaves=True,
            default_MinRsvPct=13, default_WMaxLimPct_RvrtTms=23,
        )

    def _read(self, address: int, *, count: int, device_id: int) -> Mock:
        return Mock(isError=Mock(return_value=False), registers=[
            self.values.get((device_id, index), 0) for index in range(address, address + count)
        ])

    def _write(self, address: int, *, values: list[int], device_id: int) -> Mock:
        """
        Apply a simulated write or inject the configured failure at the target address.
        """
        key = (device_id, address)
        if key == self._failure_address:
            self._failure_address = None
            if not self._fail_readback:
                raise OSError('simulated Modbus write failure')
            # Acknowledgement without applying the value causes a readback mismatch.
        else:
            self.values[key] = values[0]
        return Mock(isError=Mock(return_value=False))


class ModbusPowerControllerTestCase(unittest.IsolatedAsyncioTestCase):
    """
    Test Modbus control safety without connecting to physical hardware.
    """

    def setUp(self) -> None:
        """
        Suppress routine Solala logging without changing other test output.
        """
        logger = logging.getLogger(SOLALA_LOG_NAME)
        self.enterContext(patch.object(logger, 'handlers', [logging.NullHandler()]))
        self.enterContext(patch.object(logger, 'propagate', False))

    @staticmethod
    def make_controller(registers: dict[str, Register]) -> ModbusPowerController:
        # These tests exercise register operations without the hardware-dependent
        # constructor, which normally discovers devices and their Modbus models.
        controller = object.__new__(ModbusPowerController)
        controller._modbus = Modbus({}, registers, ())
        return controller

    async def test_set_rejects_nonfinite_requests_before_read_or_write(self) -> None:
        calls: list[str] = []

        def read() -> float:
            calls.append('read')
            return 5

        def write(_value: RegisterValue) -> None:
            calls.append('write')

        controller = self.make_controller({'r': _WritableRegister(read, write)})
        for invalid in (math.nan, math.inf, -math.inf):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    await controller._set('r', invalid)
        self.assertEqual(calls, [])

    async def test_set_skips_unchanged_value_unless_forced(self) -> None:
        calls: list[RegisterValue] = []

        def read() -> float:
            return 12

        def write(value: RegisterValue) -> None:
            calls.append(value)

        controller = self.make_controller({'r': _WritableRegister(read, write)})
        await controller._set('r', 12)
        self.assertEqual(calls, [])
        await controller._set('r', 12, force=True)
        self.assertEqual(calls, [12])

    async def test_set_propagates_write_failure(self) -> None:
        failure = OSError('write failed')

        def read() -> float:
            return 1

        def write(_value: RegisterValue) -> None:
            raise failure

        controller = self.make_controller({'r': _WritableRegister(read, write)})
        with self.assertRaises(OSError) as caught:
            await controller._set('r', 2)
        self.assertIs(caught.exception, failure)

    async def test_set_rejects_bad_readback(self) -> None:
        for returned in (3, math.nan, math.inf, -math.inf):
            with self.subTest(returned=returned):
                reads = 0

                def read() -> float:
                    nonlocal reads
                    reads += 1
                    return 1 if reads == 1 else returned

                def write(_value: RegisterValue) -> None:
                    pass

                controller = self.make_controller({'r': _WritableRegister(read, write)})
                with self.assertRaises(ValueError):
                    await controller._set('r', 2)
                self.assertEqual(reads, 2)

    async def test_set_propagates_readback_exception(self) -> None:
        failure = OSError('readback failed')
        reads = 0

        def read() -> float:
            nonlocal reads
            reads += 1
            if reads == 2:
                raise failure
            return 1

        def write(_value: RegisterValue) -> None:
            pass

        controller = self.make_controller({'r': _WritableRegister(read, write)})
        with self.assertRaises(OSError) as caught:
            await controller._set('r', 2)
        self.assertIs(caught.exception, failure)

    async def test_status_read_failure_returns_nan(self) -> None:
        failure = OSError('read failed')

        async def read() -> float:
            raise failure

        controller = self.make_controller({'r': CallRegister(read, float)})
        self.assertTrue(math.isnan(await controller._get_for_status('r')))

    async def test_status_sum_preserves_other_reads_and_returns_nan(self) -> None:
        calls: list[str] = []

        async def failed() -> float:
            calls.append('bad')
            raise OSError('offline')

        async def good() -> float:
            calls.append('good')
            return 10.0

        controller = self.make_controller({
            'bad': CallRegister(failed, float),
            'good': CallRegister(good, float),
        })
        self.assertTrue(math.isnan(await controller._get_sum_for_status(['bad', 'good'])))
        self.assertEqual(calls, ['bad', 'good'])

    async def test_control_get_propagates_failure(self) -> None:
        failure = OSError('read failed')

        async def read() -> float:
            raise failure

        controller = self.make_controller({'r': CallRegister(read, float)})
        with self.assertRaises(OSError) as caught:
            await controller._get('r')
        self.assertIs(caught.exception, failure)

    async def test_power_limit_single_inverter(self) -> None:
        async def read_limit() -> float:
            return 40.0

        enabled = 1.0

        async def read_enabled() -> float:
            return enabled

        controller = self.make_controller({
            'limit': CallRegister(read_limit, float),
            'enabled': CallRegister(read_enabled, float),
        })
        controller._WMaxLimPct = ['limit']
        controller._WMaxLim_Ena = ['enabled']
        self.assertEqual(await controller._get_power_limit(), 40.0)
        enabled = 0.0
        self.assertEqual(await controller._get_power_limit(), 100.0)

    @classmethod
    def make_zero_export_controller(
            cls,
            *,
            grid_power: float,
            inverter_power: float = 4000.0,
            limit_pct: float = 50.0,
            capacity: float = 8000.0,
            discharge_power: float = 0.0,
    ) -> tuple[ModbusPowerController, AsyncMock, AsyncMock]:
        controller = cls.make_controller({})
        controller._hunt_history = []
        controller._power_controllers = ['master']
        controller._W = ['master/W']
        controller._grid_power = 'meter/W'
        controller._discharge_power = 'master/module/4/DCW'
        controller._get_power_limit = AsyncMock(return_value=limit_pct)
        controller._get_inverter_limit_array = AsyncMock(return_value=[capacity])
        controller._get_sum = AsyncMock(return_value=inverter_power)
        controller._is_force_discharge_enabled = AsyncMock(return_value=False)
        set_power_pct = AsyncMock()
        controller._set_power_pct = set_power_pct

        async def get_register(name: str) -> float:
            if name == controller._grid_power:
                return grid_power
            if name == controller._discharge_power:
                return discharge_power
            raise AssertionError(f'unexpected register: {name}')

        get = AsyncMock(side_effect=get_register)
        controller._get = get
        return controller, set_power_pct, get

    async def test_zero_export_exact_method_reduces_limit_on_export(self) -> None:
        controller, set_power_pct, _ = self.make_zero_export_controller(grid_power=-3000.0)
        await controller.zero_export(change_duration=11)
        set_power_pct.assert_awaited_once_with(12.5, 11)
        self.assertEqual(controller._hunt_history, [])

    async def test_zero_export_exact_method_increases_limit_on_import(self) -> None:
        controller, set_power_pct, _ = self.make_zero_export_controller(grid_power=3000.0)
        await controller.zero_export(change_duration=11)
        set_power_pct.assert_awaited_once_with(87.5, 11)

    async def test_zero_export_hunting_method(self) -> None:
        controller, set_power_pct, _ = self.make_zero_export_controller(grid_power=-800.0)
        await controller.zero_export(change_duration=11)
        set_power_pct.assert_awaited_once_with(49.0, 11)
        self.assertEqual(controller._hunt_history, [-800.0])

    async def test_zero_export_deadband(self) -> None:
        controller, set_power_pct, _ = self.make_zero_export_controller(grid_power=-50.0)
        controller._hunt_history = [100.0]
        await controller.zero_export(change_duration=11)
        set_power_pct.assert_awaited_once_with(50.0, 11)
        self.assertEqual(controller._hunt_history, [])

    async def test_zero_export_accounts_for_battery_discharge(self) -> None:
        controller, set_power_pct, _ = self.make_zero_export_controller(
            grid_power=-3000.0, inverter_power=3000.0, discharge_power=1000.0,
        )
        await controller.zero_export(change_duration=11)
        set_power_pct.assert_awaited_once_with(12.5, 11)

    async def test_zero_export_rejects_unavailable_limit_without_writes(self) -> None:
        controller, set_power_pct, get = self.make_zero_export_controller(grid_power=-3000.0, limit_pct=math.nan)
        with self.assertRaises(ValueError):
            await controller.zero_export(change_duration=11)
        set_power_pct.assert_not_awaited()
        get.assert_not_awaited()

    async def test_zero_export_propagates_meter_failure_without_writes(self) -> None:
        controller, set_power_pct, _ = self.make_zero_export_controller(grid_power=-3000.0)
        failure = OSError('meter unavailable')
        controller._get = AsyncMock(side_effect=failure)
        with self.assertRaises(OSError) as caught:
            await controller.zero_export(change_duration=11)
        self.assertIs(caught.exception, failure)
        set_power_pct.assert_not_awaited()

    async def test_zero_export_propagates_command_failure(self) -> None:
        controller, set_power_pct, _ = self.make_zero_export_controller(grid_power=-3000.0)
        failure = OSError('write failed')
        set_power_pct.side_effect = failure
        with self.assertRaises(OSError) as caught:
            await controller.zero_export(change_duration=11)
        self.assertIs(caught.exception, failure)

    async def test_power_limit_two_inverters_weighted_by_capacity(self) -> None:
        values = {
            'master/limit': 40.0, 'slave/limit': 80.0,
            'master/enabled': 1.0, 'slave/enabled': 1.0,
            'master/WMax': 6000.0, 'master/WRtg': 5000.0,
            'slave/WMax': 4000.0, 'slave/WRtg': 3000.0,
        }

        async def read(name: str) -> float:
            return values[name]

        controller = self.make_controller({})
        controller._WMaxLimPct = ['master/limit', 'slave/limit']
        controller._WMaxLim_Ena = ['master/enabled', 'slave/enabled']
        controller._power_controllers = ['master', 'slave']
        controller._get_for_status = AsyncMock(side_effect=read)
        self.assertAlmostEqual(await controller._get_power_limit(), 55.0)

        values['slave/enabled'] = 0.0
        self.assertAlmostEqual(await controller._get_power_limit(), 62.5)

    async def test_power_limit_two_inverters_unavailable_capacity(self) -> None:
        controller = self.make_controller({})
        controller._WMaxLimPct = ['master/limit', 'slave/limit']
        controller._WMaxLim_Ena = ['master/enabled', 'slave/enabled']
        controller._power_controllers = ['master', 'slave']
        values = {
            'master/limit': 40.0, 'slave/limit': 80.0,
            'master/enabled': 1.0, 'slave/enabled': 1.0,
            'master/WMax': 6000.0, 'master/WRtg': 5000.0,
            'slave/WMax': math.nan, 'slave/WRtg': 3000.0,
        }
        controller._get_for_status = AsyncMock(side_effect=lambda name: values[name])
        self.assertTrue(math.isnan(await controller._get_power_limit()))

    async def test_set_power_pct_two_inverters_register_order(self) -> None:
        controller = self.make_controller({})
        controller._WMaxLimPct = ['master/pct', 'slave/pct']
        controller._WMaxLimPct_RvrtTms = ['master/revert', 'slave/revert']
        controller._WMaxLim_Ena = ['master/enabled', 'slave/enabled']
        calls: list[tuple[str, float, bool]] = []

        async def set_register(name: str, value: int | float, *, force: bool = False) -> None:
            calls.append((name, value, force))

        controller._set = AsyncMock(side_effect=set_register)
        await controller._set_power_pct(35.0, 11)
        self.assertEqual(calls, [
            ('master/pct', 35.0, False), ('slave/pct', 35.0, False),
            ('master/revert', 11, False), ('slave/revert', 11, False),
            ('master/enabled', 1, True), ('slave/enabled', 1, True),
        ])

        calls.clear()
        await controller._set_power_pct(100.0, 11)
        self.assertEqual(calls, [
            ('master/pct', 100, False), ('slave/pct', 100, False),
            ('master/revert', 11, False), ('slave/revert', 11, False),
            ('master/enabled', 0, False), ('slave/enabled', 0, False),
        ])

    async def test_fixed_limit_verifies_device_rounded_percentage(self) -> None:
        client = Mock(read_holding_registers=AsyncMock(), write_registers=AsyncMock())
        registers = {10: 1000, 11: 0xFFFE}
        readback_started = asyncio.Event()
        release_readback = asyncio.Event()

        async def read(address: int, *, count: int, device_id: int) -> Mock:
            self.assertEqual(device_id, 1)
            if client.read_holding_registers.await_count == 2:
                readback_started.set()
                await release_readback.wait()
            return Mock(isError=Mock(return_value=False), registers=[
                registers[index] for index in range(address, address + count)
            ])

        def write(address: int, *, values: list[int], device_id: int) -> Mock:
            self.assertEqual(device_id, 1)
            registers[address] = values[0]
            return Mock(isError=Mock(return_value=False))

        client.read_holding_registers.side_effect = read
        client.write_registers.side_effect = write
        context = RegisterContext(ModbusConnection(client), device_id=1, modbus_model=123, address_offset=0)
        register = WritableModbusRegister(scaled_uint16(10, 11, writable=(PERCENTAGE,)), context)
        controller = self.make_controller({'pct': register})
        controller._WMaxLimPct = ['pct']
        controller._WMaxLimPct_RvrtTms = ['revert']
        controller._WMaxLim_Ena = ['enabled']
        set_register = controller._set

        async def set_percentage_only(name: str, value: int | float, *, force: bool = False) -> None:
            if name == 'pct':
                await set_register(name, value, force=force)

        controller._set = AsyncMock(side_effect=set_percentage_only)

        async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
            command = tasks.create_task(controller.fixed_limit(37.126, change_duration=11))
            try:
                await readback_started.wait()
                self.assertFalse(command.done())
                controller._set.assert_awaited_once()
            finally:
                release_readback.set()
        await controller.fixed_limit(37.126, change_duration=11)

        client.write_registers.assert_called_once_with(10, values=[3713], device_id=1)
        self.assertEqual(client.read_holding_registers.call_args_list, [
            call(10, count=2, device_id=1),  # Initial value and scale
            call(10, count=2, device_id=1),  # Verification after the write
            call(10, count=2, device_id=1),  # Unchanged on the next keep-alive
        ])
        self.assertEqual(controller._set.await_count, 6)
        controller._set.assert_awaited_with('enabled', 1, force=True)

    async def test_gui_write_waits_for_controller_command_readback(self) -> None:
        register_values = {1: 100, 2: 0, 3: 0}
        writes: list[tuple[int, int]] = []
        between_operations = asyncio.Event()
        resume_command = asyncio.Event()
        final_readback = asyncio.Event()
        resume_readback = asyncio.Event()
        gui_started = asyncio.Event()

        async def read(address: int, *, count: int, device_id: int) -> Mock:
            self.assertEqual((count, device_id), (1, 1))
            if address == 3 and register_values[3] == 1:
                final_readback.set()
                await resume_readback.wait()
            return Mock(registers=[register_values[address]], isError=Mock(return_value=False))

        async def write(address: int, *, values: list[int], device_id: int) -> Mock:
            self.assertEqual(device_id, 1)
            writes.append((address, values[0]))
            register_values[address] = values[0]
            return Mock(isError=Mock(return_value=False))

        client = Mock(read_holding_registers=read, write_registers=write)
        models = {123: {name: uint16(addr, writable=(PERCENTAGE,))
                        for addr, name in enumerate(('limit', 'timer', 'enable'), 1)}}
        with (patch('solala.delegates.power_controller.modbus_power_controller.modbus.MODELS', models),
              patch('solala.delegates.power_controller.modbus_power_controller.modbus._find_model_offsets',
                    return_value={123: 0})):
            modbus = await Modbus.create(ModbusDevice(ModbusConnection(client), 1))

        controller = self.make_controller({})
        controller._modbus = modbus
        controller._WMaxLimPct = ['limit']
        controller._WMaxLimPct_RvrtTms = ['timer']
        controller._WMaxLim_Ena = ['enable']
        set_register = controller._set
        register = modbus['limit'].as_writable()
        write_register = register.set
        bank = BankManager()
        bank.publish(modbus)
        reference = next(entry.reference for entry in bank.catalog() if entry.reference.name == 'limit')

        async def pause_before_timer(name: str, value: int | float, *, force: bool = False) -> None:
            if name == 'timer':
                between_operations.set()
                await resume_command.wait()
            await set_register(name, value, force=force)

        async def observe_gui_write(value: RegisterValue) -> None:
            gui_started.set()
            await write_register(value)

        with (patch.object(controller, '_set', side_effect=pause_before_timer),
              patch.object(register, 'set', side_effect=observe_gui_write)):
            async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
                tasks.create_task(controller.fixed_limit(30, change_duration=10))
                try:
                    await between_operations.wait()
                    gui_write = tasks.create_task(bank.write(reference, 80))
                    await gui_started.wait()
                    self.assertEqual(writes, [(1, 30)])
                    resume_command.set()
                    await final_readback.wait()
                    self.assertFalse(gui_write.done())
                    self.assertEqual(writes, [(1, 30), (2, 10), (3, 1)])
                finally:
                    resume_command.set()
                    resume_readback.set()
        self.assertEqual(writes, [(1, 30), (2, 10), (3, 1), (1, 80)])

    async def test_cancelled_command_releases_all_connections(self) -> None:
        connections = [ModbusConnection(Mock()), ModbusConnection(Mock())]
        modbus = Modbus({}, {}, connections)
        started = asyncio.Event()

        async def command() -> None:
            async with modbus.command():
                for connection in connections:
                    async with connection.transaction():
                        pass
                started.set()
                await asyncio.Future()

        task = asyncio.create_task(command())
        try:
            await asyncio.wait_for(started.wait(), 2)
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        async with asyncio.timeout(2):
            for released_connection in connections:
                async with released_connection.transaction():
                    pass

    async def test_set_power_pct_stops_after_partial_failure(self) -> None:
        controller = self.make_controller({})
        controller._WMaxLimPct = ['master/pct', 'slave/pct']
        controller._WMaxLimPct_RvrtTms = ['master/revert', 'slave/revert']
        controller._WMaxLim_Ena = ['master/enabled', 'slave/enabled']
        failure = OSError('slave write failed')
        calls: list[tuple[str, int | float, bool]] = []

        async def set_register(name: str, value: int | float, *, force: bool = False) -> None:
            calls.append((name, value, force))
            if name == 'slave/pct':
                raise failure

        controller._set = AsyncMock(side_effect=set_register)
        with self.assertRaises(OSError) as caught:
            await controller._set_power_pct(35.0, 11)
        self.assertIs(caught.exception, failure)
        self.assertEqual(calls, [('master/pct', 35.0, False), ('slave/pct', 35.0, False)])

    async def test_zero_export_two_inverters_uses_combined_capacity(self) -> None:
        controller, set_power_pct, _ = self.make_zero_export_controller(
            grid_power=-3000.0, inverter_power=4000.0, capacity=5000.0,
        )
        controller._power_controllers = ['master', 'slave']
        controller._get_inverter_limit_array = AsyncMock(return_value=[5000.0, 3000.0])
        await controller.zero_export(change_duration=11)
        set_power_pct.assert_awaited_once_with(12.5, 11)

    @classmethod
    def make_battery_controller(cls) -> tuple[ModbusPowerController, AsyncMock]:
        controller = cls.make_controller({})
        controller._StorCtl_Mod = 'master/StorCtl_Mod'
        controller._InWRte = 'master/InWRte'
        controller._OutWRte = 'master/OutWRte'
        controller._ChaGriSet = 'master/ChaGriSet'
        controller._MinRsvPct = 'master/MinRsvPct'
        set_register = AsyncMock()
        controller._set = set_register
        controller._default_MinRsvPct = 13.0
        return controller, set_register

    async def test_battery_mode_register_sequences(self) -> None:
        controller, set_register = self.make_battery_controller()
        expected = {
            'enable_battery': [
                ('StorCtl_Mod', 0), ('InWRte', 100), ('OutWRte', 100),
                ('ChaGriSet', 0),
            ],
            'disable_battery': [
                ('StorCtl_Mod', 0), ('InWRte', 0), ('OutWRte', 0),
                ('StorCtl_Mod', 3), ('ChaGriSet', 0),
            ],
            'force_charge': [
                ('StorCtl_Mod', 0), ('InWRte', 100), ('OutWRte', -100),
                ('StorCtl_Mod', 2), ('ChaGriSet', 1),
            ],
            'force_discharge': [
                ('StorCtl_Mod', 0), ('InWRte', -100), ('OutWRte', 100),
                ('StorCtl_Mod', 1), ('ChaGriSet', 0),
            ],
            'charge_only': [
                ('StorCtl_Mod', 0), ('InWRte', 100), ('OutWRte', 0),
                ('StorCtl_Mod', 3), ('ChaGriSet', 0),
            ],
            'discharge_only': [
                ('StorCtl_Mod', 0), ('InWRte', 0), ('OutWRte', 100),
                ('StorCtl_Mod', 3), ('ChaGriSet', 0),
            ],
        }
        for method, sequence in expected.items():
            with self.subTest(method=method):
                set_register.reset_mock()
                await getattr(controller, method)()
                actual = [(entry.args[0].split('/')[-1], entry.args[1])
                          for entry in set_register.await_args_list]
                self.assertEqual(actual[:-1], sequence)
                self.assertEqual(actual[-1], ('MinRsvPct', 13.0))
                self.assertEqual(len(actual), len(sequence) + 1)

    async def test_enable_inverter_uses_configured_reversion_time(self) -> None:
        controller = self.make_controller({})
        controller._default_WMaxLimPct_RvrtTms = 23
        set_power_pct = AsyncMock()
        controller._set_power_pct = set_power_pct
        await controller.enable_inverter()
        set_power_pct.assert_awaited_once_with(100, 23)

    async def test_battery_mode_stops_after_failed_intermediate_write(self) -> None:
        controller, set_register = self.make_battery_controller()
        failure = OSError('battery register write failed')
        calls: list[str] = []

        async def write(name: str, _value: int | float) -> None:
            calls.append(name)
            if name == 'master/OutWRte':
                raise failure

        set_register.side_effect = write
        with self.assertRaises(OSError) as caught:
            await controller.force_charge()
        self.assertIs(caught.exception, failure)
        self.assertEqual(calls, [
            'master/StorCtl_Mod', 'master/InWRte', 'master/OutWRte',
        ])

    async def test_battery_mode_propagates_verification_failure(self) -> None:
        controller, set_register = self.make_battery_controller()
        failure = ValueError('register readback mismatch')
        set_register.side_effect = failure
        with self.assertRaises(ValueError) as caught:
            await controller.disable_battery()
        self.assertIs(caught.exception, failure)
        set_register.assert_awaited_once_with('master/StorCtl_Mod', 0)

    def _manage_test_controller(self, controller: ModbusPowerController) -> control_loop._ControlState:
        """
        Install the simulated controller through the control loop's normal command manager.
        """
        state = control_loop._ControlState()
        manager = state.manage_controller(controller, None)
        state.connections.controller_slot.set_occupant(manager)
        self.addAsyncCleanup(manager.close)
        return state

    async def test_battery_retries_reread_partial_writes_for_every_mode(self) -> None:
        # Verify failed writes and readbacks, then retry against the simulated battery's actual register state.
        modes = {
            BatteryCommand.ENABLE: (0, 100, 100, 0),
            BatteryCommand.DISABLE: (3, 0, 0, 0),
            BatteryCommand.FORCE_CHARGE: (2, 100, -100, 1),
            BatteryCommand.FORCE_DISCHARGE: (1, -100, 100, 0),
            BatteryCommand.CHARGE_ONLY: (3, 100, 0, 0),
            BatteryCommand.DISCHARGE_ONLY: (3, 0, 100, 0),
        }
        for command, (storage_mode, charge_rate, discharge_rate, grid_charge) in modes.items():
            for fail_readback in (False, True):
                with self.subTest(command=command, fail_readback=fail_readback):
                    device = _SimulatedCommandTransport((1, 113), fail_readback=fail_readback)
                    state = self._manage_test_controller(device.controller)
                    requested = BatteryMode(command=command)
                    await state.control.request_battery_mode(command)

                    async with state.connections.lock:
                        await control_loop._control_step(state)
                    self.assertEqual(state.prev_control.control_mode.battery_mode, requested)
                    self.assertIsNone(state.prev_control.battery_commanded_mode)
                    self.assertEqual(state.health.severity, Severity.WARNING)
                    self.assertEqual(device.values[1, 106], 0)
                    self.assertEqual(device.values[1, 114], charge_rate & 0xFFFF)
                    self.assertEqual(device.values[1, 113], 25)
                    self.assertEqual(device.values[1, 108], 5)
                    device.client.write_registers.assert_awaited_with(
                        113, values=[discharge_rate & 0xFFFF], device_id=1,
                    )

                    device.client.read_holding_registers.reset_mock()
                    device.client.write_registers.reset_mock()
                    async with state.connections.lock:
                        await control_loop._control_step(state)

                    self.assertEqual(device.client.read_holding_registers.call_args_list[0],
                                     call(106, count=1, device_id=1))
                    self.assertNotIn(call(114, values=[charge_rate & 0xFFFF], device_id=1),
                                     device.client.write_registers.call_args_list)
                    self.assertEqual(device.values[1, 106], storage_mode)
                    self.assertEqual(device.values[1, 114], charge_rate & 0xFFFF)
                    self.assertEqual(device.values[1, 113], discharge_rate & 0xFFFF)
                    self.assertEqual(device.values[1, 118], grid_charge)
                    self.assertEqual(device.values[1, 108], 13)
                    self.assertEqual(state.prev_control.battery_commanded_mode, requested)
                    self.assertEqual(state.health.severity, Severity.LIVE)

    async def test_inverter_retries_after_partial_writes_across_devices(self) -> None:
        # Exercise all inverter modes across two devices and recompute ZERO_EXPORT from fresh telemetry.
        duration = int(Constants.CONTROL_DURATION.total_seconds())
        modes = {
            InverterCommand.ENABLE: (1000, 1000, 0, 23),
            InverterCommand.DISABLE: (0, 0, 1, duration),
            InverterCommand.FIXED_LIMIT: (350, 350, 1, duration),
            InverterCommand.ZERO_EXPORT: (250, 410, 1, duration),
        }
        for command, (first_limit, retry_limit, enabled, reversion) in modes.items():
            for fail_readback in (False, True):
                with self.subTest(command=command, fail_readback=fail_readback):
                    device = _SimulatedCommandTransport((2, 6), fail_readback=fail_readback)
                    state = self._manage_test_controller(device.controller)
                    requested = (
                        FixedLimitInverterMode(limit_pct=35) if command is InverterCommand.FIXED_LIMIT
                        else SimpleInverterMode(command=command)
                    )
                    await state.control.update(ControlUpdate(inverter_mode=requested))

                    async with state.connections.lock:
                        await control_loop._control_step(state)
                    self.assertEqual(state.prev_control.control_mode.inverter_mode, requested)
                    self.assertIsNone(state.prev_control.inverter_commanded_mode)
                    self.assertEqual(state.health.severity, Severity.WARNING)
                    self.assertEqual(device.values[1, 6], first_limit)
                    self.assertEqual(device.values[2, 6], 600)
                    self.assertEqual(device.values[1, 8], 5)
                    self.assertEqual(device.values[2, 8], 5)
                    device.client.write_registers.assert_awaited_with(6, values=[first_limit], device_id=2)

                    # ZERO_EXPORT starts from the mixed 25% and 60% limits and fresh grid power.
                    device.grid_power = -1200
                    device.client.read_holding_registers.reset_mock()
                    device.client.write_registers.reset_mock()
                    async with state.connections.lock:
                        await control_loop._control_step(state)

                    self.assertEqual(device.client.read_holding_registers.call_args_list[0],
                                     call(6, count=19, device_id=1))
                    if command is not InverterCommand.ZERO_EXPORT:
                        self.assertNotIn(call(6, values=[retry_limit], device_id=1),
                                         device.client.write_registers.call_args_list)
                    for inverter in (1, 2):
                        self.assertEqual(device.values[inverter, 6], retry_limit)
                        self.assertEqual(device.values[inverter, 8], reversion)
                        self.assertEqual(device.values[inverter, 10], enabled)
                    self.assertEqual(state.prev_control.inverter_commanded_mode, requested)
                    self.assertEqual(state.health.severity, Severity.LIVE)
