"""
Expose current tariff values through read-only registers.
"""

from collections.abc import Awaitable, Callable

from solala.delegates.power_pricer.price import Price
from solala.registers.register import Register
from solala.registers.types import RegisterType, RegisterValue


class PriceRegister(Register):
    """
    Expose a current electricity price field as a read-only register.
    """

    def __init__(
            self,
            get_price_now: Callable[[], Awaitable[Price]],
            field_name: str,
            register_type: RegisterType,
    ) -> None:
        self._field_name = field_name
        self._get_price_now = get_price_now
        super().__init__(register_type)

    async def get(self) -> RegisterValue:
        return self.value_from_price(await self._get_price_now())

    def value_from_price(self, price: Price) -> RegisterValue:
        """
        Read this register's field from a shared current-price observation.
        """
        return getattr(price, self._field_name)
