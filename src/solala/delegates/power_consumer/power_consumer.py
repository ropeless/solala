"""
Define the consumer interface and its shared switch-register adapters.
"""

from abc import ABC, abstractmethod
from types import TracebackType
from typing import Self, final

from solala.delegates.power_consumer.consumer_status import ConsumerStatus
from solala.logger import LOGGER
from solala.registers.errors import ReadOnlyError, RegisterWriteError
from solala.registers.register import Register, WritableRegister
from solala.registers.register_bank import RegisterBank
from solala.registers.types import RegisterValue
from solala.utils.json_extras import JSONDict


class PowerConsumer(ABC):
    """
    High-level interface for monitoring an instrumented power consumer.

    Implementations provide access to device registers, current status,
    connection information, and connection clean-up.
    """

    def __init__(self, can_switch: bool) -> None:
        self._can_switch: bool = can_switch
        self._switch_register: Register = self.__make_switch_register()

    @abstractmethod
    async def get_registers(self) -> RegisterBank:
        """
        Get the registers exposed by the consumer.

        Returns:
            A register bank containing the consumer's registers.
        """
        ...

    @abstractmethod
    async def get_status(self) -> ConsumerStatus:
        """
        Get the current electrical status of the consumer.

        Required measurements (switch state, voltage, current, and power) must be
        read successfully. Communication failures, missing fields, and invalid
        required measurements must raise an exception, never produce synthetic
        default readings.

        Accumulated energy is optional and measured in Wh. Return None when the
        device does not support it, reporting is disabled, or the reading cannot
        be obtained. A valid zero reading must be preserved as zero. Unexpected
        failures or invalid readings for supported, enabled energy measurements
        must be logged as warnings without discarding otherwise valid status.
        Absence of an unsupported energy measurement is not an error.

        Returns:
            The consumer's switch state, voltage, current, active power in watts,
            and accumulated energy in Wh where available.
        """
        ...

    @abstractmethod
    def get_connection_info(self) -> JSONDict:
        """
        Get information about the consumer connection.

        Returns:
            A JSON-compatible dictionary containing connection information.
        """
        ...

    @abstractmethod
    async def close(self) -> None:
        """
        Close any connections or resources held by the consumer.
        """
        ...

    # =================================================
    #  Switch Control
    # =================================================

    @property
    def can_switch(self) -> bool:
        return self._can_switch

    @property
    def switch_register(self) -> Register:
        """
        Get the register for the consumer's switch state.
        """
        return self._switch_register

    @final
    async def get_switch(self) -> bool:
        """
        Get the switch state of the consumer (on = True, off = False).
        This should be equivalent to the on field returned by get_status().
        """
        return await self._get_switch()

    @final
    async def set_switch(self, on: bool) -> None:
        """
        Set the switch state of the consumer (on = True, off = False).

        Args:
            on: True to switch on, False to switch off.

        Raises:
            ReadOnlyError: If the consumer does not support switching.
        """
        if self._can_switch:
            await self._set_switch(on)
        else:
            raise ReadOnlyError()

    @abstractmethod
    async def _get_switch(self) -> bool:
        ...

    @abstractmethod
    async def _set_switch(self, on: bool) -> None:
        ...

    def __make_switch_register(self) -> Register:
        """
        Create a switch register for a delegate to include in its register bank.
        """
        if self.can_switch:
            return _WritableSwitchRegister(self)
        else:
            return _SwitchRegister(self)

    # =================================================
    #  Async context manager
    # =================================================

    async def __aenter__(self) -> Self:
        """
        Enter the asynchronous context manager.

        Returns:
            This consumer instance.
        """
        return self

    async def __aexit__(
            self,
            exc_type: type[BaseException] | None,
            exc_value: BaseException | None,
            traceback: TracebackType | None,
    ) -> None:
        """
        Exit the asynchronous context manager and close the consumer.
        """
        await self.close()


class _SwitchRegister(Register):
    """
    Expose the switch state of a power consumer.
    """

    def __init__(self, consumer: PowerConsumer) -> None:
        super().__init__(bool)
        self._consumer = consumer

    async def get(self) -> bool:
        return await self._consumer.get_switch()


class _WritableSwitchRegister(_SwitchRegister, WritableRegister):
    async def _set(self, value: RegisterValue) -> None:
        assert isinstance(value, bool), 'should be ensured by the parent class'
        try:
            await self._consumer.set_switch(value)
        except RegisterWriteError:
            raise
        except Exception as cause:
            LOGGER.exception('Consumer switch write could not be confirmed')
            raise RegisterWriteError('Write not confirmed', (str(cause) or type(cause).__name__,)) from cause
