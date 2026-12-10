"""
Track requests admitted through the caches for one information delegate.
"""

from collections.abc import Awaitable, Callable

from solala.control.control_health import ControlHealth
from solala.control.delegate_timeouts import DelegateTimeouts
from solala.control.drainable import Drainable
from solala.delegates.power_pricer.power_pricer import PowerPricer
from solala.delegates.solar_forecaster.solar_forecaster import SolarForecaster
from solala.runtime.resource_lifecycle import ReleaseObligationId, ResourceLifecycle
from solala.utils.json_extras import JSONDict


class InformationDelegateManager[Delegate: PowerPricer | SolarForecaster](Drainable):
    """
    Own one information delegate's active refreshes and resource close.
    """

    def __init__(
            self,
            delegate: Delegate,
            close_delegate: Callable[[], Awaitable[None]],
            *,
            display_name: str,
            requests_allowed: Callable[[], bool] | None = None,
            health: ControlHealth | None = None,
    ) -> None:
        """
        Create an information delegate manager with request admission open.

        Construct the manager for one prepared connection. Use the manager
        on the connection's event loop. The control package owns publication
        of the manager and authorizes clean-up after retirement.

        Args:
            delegate: Prepared delegate whose requests this manager admits and drains.
            close_delegate: Asynchronous clean-up operation for this connection.
                The clean-up owner invokes it after active requests finish.
            display_name: Role name supplied by the subclass for lifecycle diagnostics.
            requests_allowed: Optional owner policy for request admission and result delivery.
            health: Optional operator health tracker for request timeouts.
        """
        self._delegate = delegate
        self._timeouts = DelegateTimeouts(display_name, health)
        self._lifecycle = ResourceLifecycle(display_name, requests_allowed=requests_allowed)
        self._lifecycle.adopt_prepared_resource((ReleaseObligationId(0),), close_delegate)

    def get_connection_info(self) -> JSONDict:
        """
        Return the delegate's connection metadata without exposing the delegate.
        """
        return self._delegate.get_connection_info()

    async def _request[Result, *Args](
            self,
            operation: str,
            perform: Callable[[*Args], Awaitable[Result]],
            *args: *Args,
    ) -> Result:
        """
        Run one delegate transaction at a time in admission order.
        """
        return await self._lifecycle.run_request(lambda: perform(*args), deadline=self._timeouts.accept(operation))

    def begin_drain(self) -> None:
        """
        Revoke admission and cancel queued and active delegate requests.
        """
        self._timeouts.retire()
        self._lifecycle.start_draining()

    def stage_close(self) -> None:
        """
        Schedule the lifecycle worker before the retirement handoff.
        """
        self._lifecycle.stage_close()

    async def wait_drained(self) -> None:
        """
        Wait for retired refreshes without transferring waiter cancellation.
        """
        await self._lifecycle.wait_drained()

    def cancel_cleanup(self) -> None:
        """
        Request cancellation of unfinished refreshes at the clean-up deadline.
        """
        self._lifecycle.expire_cleanup()

    async def close(self) -> None:
        """
        Release this delegate's resources after its active refreshes stop.
        """
        self._timeouts.retire()
        await self._lifecycle.close_resource()
