"""
Manage the control package's lifetime for a connected power pricer.
"""

from collections.abc import Awaitable, Callable
from datetime import date

from solala.control.control_health import ControlHealth
from solala.control.information_delegate_manager import InformationDelegateManager
from solala.delegates.power_pricer.power_pricer import PossibleDemandWindow, PowerPricer
from solala.delegates.power_pricer.price import Price


class PowerPricerManager(InformationDelegateManager[PowerPricer]):
    """
    Manage price, forecast and demand-window refreshes for one power pricer.

    """

    def __init__(
            self,
            delegate: PowerPricer,
            close_delegate: Callable[[], Awaitable[None]],
            *,
            requests_allowed: Callable[[], bool] | None = None,
            health: ControlHealth | None = None,
    ) -> None:
        """
        Bind the prepared pricer using its fixed name for lifecycle diagnostics.
        """
        super().__init__(
            delegate, close_delegate, display_name='power pricer', requests_allowed=requests_allowed, health=health,
        )

    async def get_price(self) -> Price:
        """
        Fetch the current price under this manager's admission gate.
        """
        return await self._request('current price', self._delegate.get_price)

    async def get_price_forecast(self, count: int) -> list[Price]:
        """
        Fetch the requested number of forecast prices.
        """
        return await self._request('price forecast', self._delegate.get_price_forecast, count)

    async def get_demand_window(self, day: date) -> PossibleDemandWindow:
        """
        Fetch the demand window for the requested day.
        """
        return await self._request('demand window', self._delegate.get_demand_window, day)
