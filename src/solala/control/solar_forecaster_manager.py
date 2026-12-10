"""
Manage the control package's lifetime for a connected solar forecaster.
"""

from collections.abc import Awaitable, Callable
from datetime import date

from solala.control.control_health import ControlHealth
from solala.control.information_delegate_manager import InformationDelegateManager
from solala.delegates.solar_forecaster.solar_forecast import DailySolarForecast
from solala.delegates.solar_forecaster.solar_forecaster import SolarForecaster


class SolarForecasterManager(InformationDelegateManager[SolarForecaster]):
    """
    Manage forecast refreshes for one solar forecaster.

    """

    def __init__(
            self,
            delegate: SolarForecaster,
            close_delegate: Callable[[], Awaitable[None]],
            *,
            requests_allowed: Callable[[], bool] | None = None,
            health: ControlHealth | None = None,
    ) -> None:
        """
        Bind the prepared forecaster using its fixed name for lifecycle diagnostics.
        """
        super().__init__(
            delegate, close_delegate, display_name='solar forecaster', requests_allowed=requests_allowed, health=health,
        )

    async def get_forecast(self, day: date) -> DailySolarForecast:
        """
        Fetch a daily forecast under this manager's admission gate.
        """
        return await self._request('solar forecast', self._delegate.get_forecast, day)
