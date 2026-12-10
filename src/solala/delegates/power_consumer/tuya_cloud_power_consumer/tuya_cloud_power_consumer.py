"""
Manage status reads and switching through the Tuya cloud API.
"""

import asyncio
import math
from collections.abc import AsyncIterator, Callable
from functools import partial
from threading import Event, Lock

from tuya_connector import TuyaOpenAPI

from solala.delegates.power_consumer.power_consumer import PowerConsumer, ConsumerStatus
from solala.logger import LOGGER
from solala.registers.register import CallRegister, Register
from solala.registers.register_bank import RegisterBank
from solala.registers.types import RegisterType, RegisterValue, check_value, resolve_register_type
from solala.utils.json_extras import JSONDict
from solala.utils.micro_cache import AsyncMicroCache
from solala.utils.type_extras import check_num, check_bool, check_non_negative

API_ENDPOINT = 'https://openapi.tuyaeu.com'

# Tuya's standard socket status set and smart metering socket profile.
_REGISTER_TYPES: dict[str, RegisterType] = {
    'switch_1': bool,
    'countdown_1': int,
    'add_ele': int,
    'cur_current': int,
    'cur_power': int,
    'cur_voltage': int,
    'child_lock': bool,
    'relay_status': str,
    'light_mode': str,
    'switch_backlight': bool,
}


class TuyaCloudPowerConsumer(PowerConsumer):
    """
    Power consumer implementation for a device connected through the Tuya Cloud IoT API.

    Retrieves device status and exposes supported status fields as registers.

    API failures propagate to callers without caching synthetic measurements.
    A failed request can be retried on the next access.
    """

    def __init__(
            self,
            access_id: str,
            access_secret: str,
            device_id: str,
            *,
            voltage_scale_factor: float = 0.1,
            current_scale_factor: float = 0.001,
            power_scale_factor: float = 0.1,
            calibration_factor: float = 1.0,
            cache_duration: float = 300,
            include_accumulated_energy: bool = False,
            connect_timeout: float = 5.0,
            read_timeout: float = 10.0,
    ) -> None:
        """
        Configure the Tuya API client and device measurements.

        Args:
            access_id: Tuya project access ID.
            access_secret: Tuya project access secret.
            device_id: Identifier of the Tuya device.
            voltage_scale_factor: Multiplier converting the device's
                'cur_voltage' value to volts.
            current_scale_factor: Multiplier converting the device's
                'cur_current' value to amperes.
            power_scale_factor: Multiplier converting the device's
                'cur_power' value to watts.
            calibration_factor: Multiplier correcting measured current and power.
            cache_duration: How long to cache the device status. Use this to reduce how often the
                API is called. The default value is 300 seconds (5 minutes).
            include_accumulated_energy: Whether to report Tuya's 'add_ele' value as Wh.
            connect_timeout: Seconds to allow for establishing an HTTP connection.
            read_timeout: Seconds to wait for incoming data before timing out.

        Raises:
            ValueError: If the calibration factor or either timeout is invalid.
        """
        if not math.isfinite(calibration_factor) or calibration_factor <= 0:
            raise ValueError('calibration_factor must be positive and finite')
        if not math.isfinite(connect_timeout) or connect_timeout <= 0:
            raise ValueError('connect_timeout must be positive and finite')
        if not math.isfinite(read_timeout) or read_timeout <= 0:
            raise ValueError('read_timeout must be positive and finite')
        super().__init__(can_switch=True)
        self._calibration_factor = calibration_factor
        self._include_accumulated_energy = include_accumulated_energy
        self._command_url: str = f'/v1.0/iot-03/devices/{device_id}/commands'
        self._voltage_scale_factor: float = voltage_scale_factor
        self._current_scale_factor: float = current_scale_factor
        self._power_scale_factor: float = power_scale_factor
        self._tuya = TuyaOpenAPI(
            API_ENDPOINT,
            access_id,
            access_secret,
        )
        # The SDK's shared HTTP path supplies no timeout, including for authentication.
        session = self._tuya.session
        session.request = partial(session.request, timeout=(connect_timeout, read_timeout))
        self._connected: bool = False
        self._connect_lock = asyncio.Lock()
        self._session_lock = Lock()
        self._closing = Event()
        self._close_task: asyncio.Task[None] | None = None
        self._status_url: str = f'/v1.0/iot-03/devices/{device_id}/status'
        self._connection_info: JSONDict = {
            'connection': 'Tuya',
            'access_id': access_id,
            'device_id': device_id,
            'voltage_scale_factor': self._voltage_scale_factor,
            'current_scale_factor': self._current_scale_factor,
            'power_scale_factor': self._power_scale_factor,
            'include_accumulated_energy': include_accumulated_energy,
            'calibration_factor': calibration_factor,
            'cache_duration': cache_duration,
            'connect_timeout': connect_timeout,
            'read_timeout': read_timeout,
        }

        # Cache Tuya device status for the requested duration to limit cloud API usage.
        self._cache = AsyncMicroCache(self.__get_device_status, cache_duration)

        # Created on first call to `get_registers`
        self._register_bank: RegisterBank | None = None
        self._register_bank_lock = asyncio.Lock()

    async def _connect(self) -> None:
        """
        Establish the Tuya API connection without blocking the event loop.
        """
        if not self._connected:
            async with self._connect_lock:
                if not self._connected:
                    response = await self._request(self._tuya.connect)
                    if not response.get('success', False):
                        raise ConnectionError(response)
                    self._connected = True

    async def get_registers(self) -> RegisterBank:
        reg_bank = self._register_bank
        if reg_bank is None:
            async with self._register_bank_lock:
                reg_bank = self._register_bank
                if reg_bank is None:
                    registers: dict[str, Register] = {}
                    async for key, reg_type in self._get_register_keys():
                        registers[key] = CallRegister(partial(self._get_register_value, key), reg_type)
                    registers['switch_1'] = self.switch_register
                    reg_bank = RegisterBank(registers)
                    self._register_bank = reg_bank
        return reg_bank

    async def get_status(self) -> ConsumerStatus:
        """
        Scale the device's reported electrical values and include accumulated energy when available.
        """
        device_status: JSONDict = await self._cache()
        voltage: float = check_num(device_status['cur_voltage']) * self._voltage_scale_factor
        current: float = check_num(device_status['cur_current']) * self._current_scale_factor * self._calibration_factor
        power: float = check_num(device_status['cur_power']) * self._power_scale_factor * self._calibration_factor
        on: bool = check_bool(device_status['switch_1'])
        accumulated_energy: float | None = None
        # TODO #38: Verify the units and cumulative meaning of Tuya 'add_ele'.
        if self._include_accumulated_energy:
            try:
                accumulated_energy = check_non_negative(device_status['add_ele'])
            except (KeyError, TypeError, ValueError) as err:
                LOGGER.warning(f'Tuya accumulated energy unavailable: {err!r}')
        return ConsumerStatus(
            voltage=voltage,
            current=current,
            power=power,
            on=on,
            accumulated_energy=accumulated_energy,
        )

    async def _get_switch(self) -> bool:
        """
        Return the switch state reported by Tuya.
        """
        device_status: JSONDict = await self._cache()
        return check_bool(device_status['switch_1'])

    async def _set_switch(self, on: bool) -> None:
        """
        Set the Tuya switch state.

        Args:
            on: True to switch on, False to switch off.
        """
        await self._connect()
        payload = {'commands': [{'code': 'switch_1', 'value': on}]}
        try:
            response = await self._request(self._tuya.post, self._command_url, payload)
            if not response.get('success', False):
                raise ConnectionError(response)
        finally:
            await self._cache.invalidate()

    def get_connection_info(self) -> JSONDict:
        return self._connection_info

    async def close(self) -> None:
        """
        Reject new SDK requests and close the session after the current request.
        """
        close_task = self._close_task
        if close_task is None:
            self._closing.set()
            close_task = asyncio.create_task(asyncio.to_thread(self._close_session))
            self._close_task = close_task
        await asyncio.shield(close_task)

    def _close_session(self) -> None:
        with self._session_lock:
            self._tuya.session.close()

    async def _request[R, **P](self, call: Callable[P, R], *args: P.args, **kwargs: P.kwargs) -> R:
        """
        Run one SDK request while the delegate transaction owns the session.

        Cancellation withdraws a request that has not started. Once the SDK
        call starts, wait for the worker to release the session and discard
        its outcome before propagating cancellation.
        """
        cancelled = Event()

        def request() -> R:
            with self._session_lock:
                if cancelled.is_set():
                    raise asyncio.CancelledError
                if self._closing.is_set():
                    raise ConnectionError('Tuya Cloud session is closing or closed')
                return call(*args, **kwargs)

        worker = asyncio.create_task(asyncio.to_thread(request))
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            cancelled.set()
            while not worker.done():
                try:
                    await asyncio.wait((worker,))
                except asyncio.CancelledError:
                    continue
            if not worker.cancelled():
                worker.exception()
            raise

    async def _get_register_keys(self) -> AsyncIterator[tuple[str, RegisterType]]:
        """
        Get the device status fields supported by the register system.

        Returns:
            An asynchronous iterator of status field names and their
            corresponding register types. Fields with unsupported value types
            are skipped.
        """
        device_status: JSONDict = await self._cache()
        for key, value in device_status.items():
            try:
                sample = check_value(value)
                reg_type = resolve_register_type(key, sample, _REGISTER_TYPES)
            except TypeError:
                continue
            yield key, reg_type

    async def _get_register_value(self, key: str) -> RegisterValue:
        """
        Get the current value of a device status field.

        Args:
            key: Name of the status field to retrieve.

        Returns:
            The field value converted to a supported register type.
        """
        device_status: JSONDict = await self._cache()
        value = device_status[key]
        return check_value(value)

    async def __get_device_status(self) -> JSONDict:
        """
        Retrieve the device status from the Tuya IoT API.

        Returns:
            A dictionary mapping status codes to values.

        Raises:
            ConnectionError: If the Tuya API reports an unsuccessful response.
            Exception: If connecting or requesting device status fails.
        """
        await self._connect()
        response = await self._request(self._tuya.get, self._status_url)
        if not response.get('success', False):
            raise ConnectionError(response)
        return {
            item['code']: item['value']
            for item in response['result']
        }
