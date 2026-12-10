"""
Manage the control package's lifetime for a connected power controller.
"""

from collections.abc import Awaitable, Callable

from solala.control.control_health import ControlHealth
from solala.control.delegate_timeouts import DelegateTimeouts
from solala.control.drainable import Drainable
from solala.delegates.power_controller.power_controller import PowerController
from solala.delegates.power_controller.power_status import PowerStatus
from solala.registers.bank_manager import ManagedRegisterConnection
from solala.runtime.request_deadline import RequestDeadline
from solala.runtime.resource_lifecycle import ReleaseObligationId, ResourceLifecycle


class PowerControllerManager(Drainable):
    """
    Own a controller's command and managed-register retirement.
    """

    def __init__(
            self,
            delegate: PowerController,
            register_connection: ManagedRegisterConnection | None,
            close_delegate: Callable[[], Awaitable[None]],
            *,
            requests_allowed: Callable[[], bool] | None = None,
            health: ControlHealth | None = None,
    ) -> None:
        """
        Create a retirement manager for one prepared controller connection.

        Use the manager on the control event loop. Before starting retirement,
        the caller must apply the controller retirement barrier.

        Args:
            delegate: Prepared controller for this connection.
            register_connection: Managed register access for this controller, if registered.
            close_delegate: Asynchronous clean-up operation for this connection.
                The clean-up owner invokes it after the command and register work finish.
            requests_allowed: Optional admission policy when no register connection is used.
            health: Optional operator health tracker for request timeouts.
        """
        self._timeouts = DelegateTimeouts('power controller', health)
        self.delegate = delegate
        self._register_connection = register_connection

        async def close_connection() -> None:
            """
            Release the register connection and then the transport.
            """
            try:
                if register_connection is not None:
                    await register_connection.close()
            finally:
                await close_delegate()

        self._lifecycle = ResourceLifecycle('power controller', requests_allowed=requests_allowed)
        self._lifecycle.adopt_prepared_resource(
            (ReleaseObligationId(0),), close_connection,
            revoke_admission=register_connection.revoke_admission if register_connection is not None else None,
            drain=register_connection.wait_drained if register_connection is not None else None,
            cancel_provider_work=register_connection.cancel_cleanup if register_connection is not None else None,
        )

    async def get_status(self) -> PowerStatus:
        """
        Read controller status in the same queue as commands and register access.
        """
        connection = self._register_connection
        if connection is None:
            return await self._lifecycle.run_request(self.delegate.get_status, deadline=self._timeouts.accept('status'))
        return await connection.run(self.delegate.get_status, name='status')

    def accept_command(self, name: str) -> RequestDeadline:
        """
        Start a command timeout at acceptance, before waiting for a transaction.
        """
        return self._timeouts.accept(name)

    async def run_command(
            self,
            command: Callable[[], Awaitable[None]],
            deadline: RequestDeadline | None = None,
    ) -> None:
        """
        Run one controller command as a delegate transaction.
        """
        connection = self._register_connection
        if connection is None:
            await self._lifecycle.run_request(command, deadline=deadline)
            return
        async with connection.transaction(deadline):
            await command()
        connection.require_request_admission()

    def begin_drain(self) -> None:
        """
        Revoke admission and cancel queued and active controller requests.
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
        Wait for the retired controller's command and managed register work.
        """
        await self._lifecycle.wait_drained()

    def cancel_cleanup(self) -> None:
        """
        Request cancellation of the retired controller's command and register work.
        """
        self._lifecycle.expire_cleanup()

    async def close(self) -> None:
        """
        Release the retired controller's transport.
        """
        self._timeouts.retire()
        await self._lifecycle.close_resource()
