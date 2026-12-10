"""
Manage LAN status reads and switching for a Tuya consumer.
"""

import asyncio
import math
from functools import partial

import tinytuya

from solala.delegates.power_consumer.consumer_status import ConsumerStatus
from solala.delegates.power_consumer.power_consumer import PowerConsumer
from solala.registers.register import CallRegister, Register
from solala.registers.register_bank import RegisterBank
from solala.registers.types import RegisterType, RegisterValue, check_value, resolve_register_type
from solala.utils.json_extras import JSONDict
from solala.utils.micro_cache import AsyncMicroCache
from solala.utils.type_extras import check_bool, check_non_negative, check_num

# Tuya's smart metering socket profile. Numeric values are exposed as raw DP integers.
_REGISTER_TYPES: dict[str, RegisterType] = {
    '1': bool,  # switch_1
    '9': int,  # countdown_1
    '17': int,  # add_ele
    '18': int,  # cur_current
    '19': int,  # cur_power
    '20': int,  # cur_voltage
}


class TuyaLocalPowerConsumer(PowerConsumer):
    """
    Access a Tuya smart plug directly using TinyTuya.

    Each operation uses a fresh socket. Blocking network operations run in a
    worker thread, and a lock serializes operations on the same device.
    """

    def __init__(
            self,
            host: str,
            device_id: str,
            local_key: str,
            *,
            version: float = 3.5,
            calibration_factor: float = 1.0,
            timeout: float = 5.0,
            cache_duration: float = 0.1,
    ) -> None:
        """
        Configure the device without opening a connection.

        Args:
            host: Device IP address or hostname.
            device_id: Tuya device identifier.
            local_key: Device's local encryption key.
            version: Tuya LAN protocol version. This can be inferred using
                tinytuya.deviceScan(), but is configured explicitly to avoid
                depending on UDP discovery.
            calibration_factor: Multiplier for current and power readings.
            timeout: Socket timeout in seconds.
            cache_duration: How long to cache LAN status responses, in seconds.
                Defaults to 0.1 seconds.
        """
        if not math.isfinite(calibration_factor) or calibration_factor <= 0:
            raise ValueError('calibration_factor must be positive and finite')
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError('timeout must be positive and finite')
        super().__init__(can_switch=True)
        self._host = host
        self._device_id = device_id
        self._local_key = local_key
        self._version = version
        self._calibration_factor = calibration_factor
        self._timeout = timeout
        self._lock = asyncio.Lock()
        self._switch_lock = asyncio.Lock()
        self._cache = AsyncMicroCache(self._read_status, cache_duration)
        self._register_bank: RegisterBank | None = None
        self._register_bank_lock = asyncio.Lock()

    def _request(self, switch: bool | None) -> JSONDict:
        """
        Perform a blocking LAN operation and close the socket afterwards.

        Supply None to read status, or a boolean to set the switch.
        """
        device = tinytuya.OutletDevice(self._device_id, self._host, self._local_key)
        device.set_version(self._version)
        device.set_socketTimeout(self._timeout)
        # Let later client demand retry a failed request. SDK retries can keep
        # the blocking worker alive well past the app's shutdown deadline.
        device.set_socketRetryLimit(1)
        device.set_sendRetryLimit(0)
        device.set_socketPersistent(False)
        try:
            if switch is None:
                response = device.status()
            else:
                response = device.set_status(switch, 1)
            if not isinstance(response, dict) or 'Error' in response or 'Err' in response:
                raise ConnectionError(f'Tuya LAN operation failed: {response!r}')
            return response
        finally:
            device.close()

    async def _request_async(self, switch: bool | None) -> JSONDict:
        """
        Keep the device lock until the blocking request finishes, even if cancelled.
        """
        async def request() -> JSONDict | Exception:
            try:
                return await asyncio.to_thread(self._request, switch)
            except Exception as error:
                return error

        async with self._lock:
            task = asyncio.create_task(request())
            try:
                result = await asyncio.shield(task)
            except asyncio.CancelledError:
                # Repeated cancellation must not release the lock before the thread exits.
                while not task.done():
                    try:
                        await asyncio.shield(task)
                    except asyncio.CancelledError:
                        continue
                raise
            if isinstance(result, Exception):
                raise result
            return result

    async def _read_status(self) -> JSONDict:
        response = await self._request_async(None)
        dps = response.get('dps')
        if not isinstance(dps, dict):
            raise ConnectionError('Tuya LAN status response has no DPS dictionary')
        return dps

    async def get_status(self) -> ConsumerStatus:
        dps = await self._cache()
        return ConsumerStatus(
            on=check_bool(dps['1']),
            current=check_non_negative(check_num(dps['18']) * 0.001 * self._calibration_factor),
            power=check_non_negative(check_num(dps['19']) * 0.1 * self._calibration_factor),
            voltage=check_non_negative(check_num(dps['20']) * 0.1),
            # TODO #38: Verify whether DPS 17 reports accumulated energy and its scaling to Wh.
            accumulated_energy=None,
        )

    async def _get_switch(self) -> bool:
        return check_bool((await self._cache())['1'])

    async def _set_switch(self, on: bool) -> None:
        async with self._switch_lock:
            try:
                await self._request_async(on)
            finally:
                # The command may have succeeded even if its response failed.
                await self._cache.invalidate()

    async def get_registers(self) -> RegisterBank:
        """
        Discover local data-point registers and cache the resulting bank for this connection.
        """
        async with self._register_bank_lock:
            bank = self._register_bank
            if bank is None:
                dps = await self._cache()
                registers: dict[str, Register] = {}
                for key, value in dps.items():
                    try:
                        sample = check_value(value)
                        reg_type = resolve_register_type(key, sample, _REGISTER_TYPES)
                    except TypeError:
                        continue
                    registers[key] = self.switch_register if key == '1' else CallRegister(
                        partial(self._get_register_value, key), reg_type,
                    )
                bank = RegisterBank(registers)
                self._register_bank = bank
            return bank

    async def _get_register_value(self, key: str) -> RegisterValue:
        return check_value((await self._cache())[key])

    def get_connection_info(self) -> JSONDict:
        return {
            'connection': 'Tuya LAN',
            'host': self._host,
            'device_id': self._device_id,
            'version': self._version,
            'calibration_factor': self._calibration_factor,
            'timeout': self._timeout,
            'cache_duration': self._cache.cache_duration,
        }

    async def close(self) -> None:
        # Each operation closes its socket; wait for any in-flight operation.
        async with self._lock:
            pass
