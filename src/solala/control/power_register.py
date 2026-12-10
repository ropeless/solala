"""
Expose controller power status through read-only registers.
"""

from collections.abc import Awaitable, Callable

from solala.delegates.power_controller.power_status import PowerStatus
from solala.registers.register import Register
from solala.registers.types import RegisterType, RegisterValue


class PowerRegister(Register):
    """
    Expose a power status field as a read-only register.
    """

    def __init__(
            self,
            get_power_status: Callable[[], Awaitable[PowerStatus]],
            field_name: str,
            register_type: RegisterType,
    ) -> None:
        self._field_name = field_name
        self._get_power_status = get_power_status
        super().__init__(register_type)

    async def get(self) -> RegisterValue:
        return getattr(await self._get_power_status(), self._field_name)
