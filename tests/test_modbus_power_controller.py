import logging
import math
import unittest

from collections.abc import Callable
from unittest.mock import AsyncMock, Mock, call, patch

from solala.delegates.power_controller.modbus_power_controller.modbus import WritableModbusRegister
from solala.delegates.power_controller.modbus_power_controller.modbus_power_controller import ModbusPowerController
from solala.delegates.power_controller.modbus_power_controller.modbus_register_access import (
    RegisterContext, scaled_uint16, uint16,
)

from solala.registers.register import CallRegister, Register
from solala.registers.register_bank import RegisterBank
from solala.registers.register_constraint import NON_NEGATIVE_INTEGER, PERCENTAGE
from solala.registers.types import RegisterValue
from solala.logger import LOGGER


class _WritableRegister(WritableModbusRegister):
    def __init__(
            self,
            read: Callable[[], RegisterValue],
            write: Callable[[RegisterValue], None],
    ) -> None:
        access = uint16(addr=10, writable=(NON_NEGATIVE_INTEGER,))
        access.get = Mock(side_effect=lambda context: read())
        access.set = Mock(side_effect=lambda context, value: write(value))
        super().__init__(access, Mock(spec=RegisterContext))


class ModbusPowerControllerTestCase(unittest.IsolatedAsyncioTestCase):
    """
    Test Modbus control safety without connecting to physical hardware.
    """

    def setUp(self) -> None:
        """
        Suppress routine Solala logging without changing other test output.
        """
        handlers = patch.object(LOGGER, 'handlers', [logging.NullHandler()])
        propagation = patch.object(LOGGER, 'propagate', False)
        handlers.start()
        propagation.start()
        self.addCleanup(propagation.stop)
        self.addCleanup(handlers.stop)

    @staticmethod
    def make_controller(registers: dict[str, Register]) -> ModbusPowerController:
        # These tests exercise register operations without the hardware-dependent
        # constructor, which normally discovers devices and their Modbus models.
        controller = object.__new__(ModbusPowerController)
        controller._modbus = RegisterBank(registers)
        return controller

    async def test_set_rejects_nonfinite_requests_before_read_or_write(self) -> None:
        calls: list[str] = []

        def read() -> float:
            calls.append('read')
            return 5

        def write(value: RegisterValue) -> None:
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

        def write(value: RegisterValue) -> None:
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

                def write(value: RegisterValue) -> None:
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

        def write(value: RegisterValue) -> None:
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

    @staticmethod
    def make_zero_export_controller(
            *, grid_power: float, inverter_power: float = 4000.0,
            limit_pct: float = 50.0, capacity: float = 8000.0,
            discharge_power: float = 0.0,
    ) -> ModbusPowerController:
        controller = object.__new__(ModbusPowerController)
        controller._hunt_history = []
        controller._power_controllers = ['master']
        controller._W = ['master/W']
        controller._grid_power = 'meter/W'
        controller._discharge_power = 'master/module/4/DCW'
        controller._get_power_limit = AsyncMock(return_value=limit_pct)
        controller._get_inverter_limit_array = AsyncMock(return_value=[capacity])
        controller._get_sum = AsyncMock(return_value=inverter_power)
        controller._is_force_discharge_enabled = AsyncMock(return_value=False)
        controller._set_power_pct = AsyncMock()

        async def get_register(name: str) -> float:
            if name == controller._grid_power:
                return grid_power
            if name == controller._discharge_power:
                return discharge_power
            raise AssertionError(f'unexpected register: {name}')

        controller._get = AsyncMock(side_effect=get_register)
        return controller

    async def test_zero_export_exact_method_reduces_limit_on_export(self) -> None:
        controller = self.make_zero_export_controller(grid_power=-3000.0)
        await controller.zero_export(change_duration=11)
        controller._set_power_pct.assert_awaited_once_with(12.5, 11)
        self.assertEqual(controller._hunt_history, [])

    async def test_zero_export_exact_method_increases_limit_on_import(self) -> None:
        controller = self.make_zero_export_controller(grid_power=3000.0)
        await controller.zero_export(change_duration=11)
        controller._set_power_pct.assert_awaited_once_with(87.5, 11)

    async def test_zero_export_hunting_method(self) -> None:
        controller = self.make_zero_export_controller(grid_power=-800.0)
        await controller.zero_export(change_duration=11)
        controller._set_power_pct.assert_awaited_once_with(49.0, 11)
        self.assertEqual(controller._hunt_history, [-800.0])

    async def test_zero_export_deadband(self) -> None:
        controller = self.make_zero_export_controller(grid_power=-50.0)
        controller._hunt_history = [100.0]
        await controller.zero_export(change_duration=11)
        controller._set_power_pct.assert_awaited_once_with(50.0, 11)
        self.assertEqual(controller._hunt_history, [])

    async def test_zero_export_accounts_for_battery_discharge(self) -> None:
        controller = self.make_zero_export_controller(
            grid_power=-3000.0, inverter_power=3000.0, discharge_power=1000.0,
        )
        await controller.zero_export(change_duration=11)
        controller._set_power_pct.assert_awaited_once_with(12.5, 11)

    async def test_zero_export_rejects_unavailable_limit_without_writes(self) -> None:
        controller = self.make_zero_export_controller(grid_power=-3000.0, limit_pct=math.nan)
        with self.assertRaises(ValueError):
            await controller.zero_export(change_duration=11)
        controller._set_power_pct.assert_not_awaited()
        controller._get.assert_not_awaited()

    async def test_zero_export_propagates_meter_failure_without_writes(self) -> None:
        controller = self.make_zero_export_controller(grid_power=-3000.0)
        failure = OSError('meter unavailable')
        controller._get = AsyncMock(side_effect=failure)
        with self.assertRaises(OSError) as caught:
            await controller.zero_export(change_duration=11)
        self.assertIs(caught.exception, failure)
        controller._set_power_pct.assert_not_awaited()

    async def test_zero_export_propagates_command_failure(self) -> None:
        controller = self.make_zero_export_controller(grid_power=-3000.0)
        failure = OSError('write failed')
        controller._set_power_pct.side_effect = failure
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
        client = Mock()
        registers = {10: 1000, 11: 0xFFFE}

        def read(address: int, *, count: int, device_id: int) -> Mock:
            return Mock(isError=Mock(return_value=False), registers=[
                registers[index] for index in range(address, address + count)
            ])

        def write(address: int, *, values: list[int], device_id: int) -> Mock:
            registers[address] = values[0]
            return Mock(isError=Mock(return_value=False))

        client.read_holding_registers.side_effect = read
        client.write_registers.side_effect = write
        context = RegisterContext(client=client, device_id=1, modbus_model=123, address_offset=0)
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

        for _ in range(2):
            await controller.fixed_limit(37.126, change_duration=11)

        client.write_registers.assert_called_once_with(10, values=[3713], device_id=1)
        self.assertEqual(client.read_holding_registers.call_args_list, [
            call(10, count=2, device_id=1),  # Initial value and scale
            call(10, count=2, device_id=1),  # Verification after the write
            call(10, count=2, device_id=1),  # Unchanged on the next keep-alive
        ])
        self.assertEqual(controller._set.await_count, 6)
        controller._set.assert_awaited_with('enabled', 1, force=True)

    async def test_set_power_pct_stops_after_partial_failure(self) -> None:
        controller = self.make_controller({})
        controller._WMaxLimPct = ['master/pct', 'slave/pct']
        controller._WMaxLimPct_RvrtTms = ['master/revert', 'slave/revert']
        controller._WMaxLim_Ena = ['master/enabled', 'slave/enabled']
        failure = OSError('slave write failed')
        calls: list[str] = []

        async def set_register(name: str, value: int | float, *, force: bool = False) -> None:
            calls.append(name)
            if name == 'slave/pct':
                raise failure

        controller._set = AsyncMock(side_effect=set_register)
        with self.assertRaises(OSError) as caught:
            await controller._set_power_pct(35.0, 11)
        self.assertIs(caught.exception, failure)
        self.assertEqual(calls, ['master/pct', 'slave/pct'])

    async def test_zero_export_two_inverters_uses_combined_capacity(self) -> None:
        controller = self.make_zero_export_controller(
            grid_power=-3000.0, inverter_power=4000.0, capacity=5000.0,
        )
        controller._power_controllers = ['master', 'slave']
        controller._get_inverter_limit_array = AsyncMock(return_value=[5000.0, 3000.0])
        await controller.zero_export(change_duration=11)
        controller._set_power_pct.assert_awaited_once_with(12.5, 11)

    @staticmethod
    def make_battery_controller() -> ModbusPowerController:
        controller = object.__new__(ModbusPowerController)
        controller._StorCtl_Mod = 'master/StorCtl_Mod'
        controller._InWRte = 'master/InWRte'
        controller._OutWRte = 'master/OutWRte'
        controller._ChaGriSet = 'master/ChaGriSet'
        controller._MinRsvPct = 'master/MinRsvPct'
        controller._set = AsyncMock()
        controller._default_MinRsvPct = 13.0
        return controller

    async def test_battery_mode_register_sequences(self) -> None:
        controller = self.make_battery_controller()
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
                controller._set.reset_mock()
                await getattr(controller, method)()
                actual = [(call.args[0].split('/')[-1], call.args[1])
                          for call in controller._set.await_args_list]
                self.assertEqual(actual[:-1], sequence)
                self.assertEqual(actual[-1], ('MinRsvPct', 13.0))
                self.assertEqual(len(actual), len(sequence) + 1)

    async def test_enable_inverter_uses_configured_reversion_time(self) -> None:
        controller = self.make_controller({})
        controller._default_WMaxLimPct_RvrtTms = 23
        controller._set_power_pct = AsyncMock()
        await controller.enable_inverter()
        controller._set_power_pct.assert_awaited_once_with(100, 23)

    async def test_battery_mode_stops_after_failed_intermediate_write(self) -> None:
        controller = self.make_battery_controller()
        failure = OSError('battery register write failed')
        calls: list[str] = []

        async def write(name: str, value: int | float) -> None:
            calls.append(name)
            if name == 'master/OutWRte':
                raise failure

        controller._set.side_effect = write
        with self.assertRaises(OSError) as caught:
            await controller.force_charge()
        self.assertIs(caught.exception, failure)
        self.assertEqual(calls, [
            'master/StorCtl_Mod', 'master/InWRte', 'master/OutWRte',
        ])

    async def test_battery_mode_propagates_verification_failure(self) -> None:
        controller = self.make_battery_controller()
        failure = ValueError('register readback mismatch')
        controller._set.side_effect = failure
        with self.assertRaises(ValueError) as caught:
            await controller.disable_battery()
        self.assertIs(caught.exception, failure)
        controller._set.assert_awaited_once_with('master/StorCtl_Mod', 0)
