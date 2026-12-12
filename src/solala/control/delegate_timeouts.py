"""
Report request deadlines for one delegate connection generation.
"""

from functools import partial

from solala.constants import Constants
from solala.control.control_health import ControlHealth, Severity
from solala.control.control_log import log
from solala.runtime.request_deadline import RequestDeadline, RequestTimeout


class DelegateTimeouts:
    """
    Apply the delegate request budget and report timeouts for one connection.
    """

    def __init__(self, display_name: str, health: ControlHealth | None) -> None:
        """
        Keep timeout reports scoped to this connection and operation.
        """
        self._display_name = display_name
        self._health = health
        self._retired = False
        self._issues: set[str] = set()

    def accept(self, operation: str) -> RequestDeadline:
        """
        Start one timeout for an accepted operation, including time queued.
        """
        return RequestDeadline(Constants.DELEGATE_REQUEST_TIMEOUT.total_seconds(), partial(self._report, operation))

    def retire(self) -> None:
        """
        Remove this generation's timeout issues and ignore subsequent outcomes.
        """
        self._retired = True
        if self._health is not None:
            for key in self._issues:
                self._health.report_success(key)
        self._issues.clear()

    def _report(self, operation: str, failure: RequestTimeout | None) -> None:
        """
        Log each timeout and clear only the corresponding timely recovery.
        """
        if self._retired:
            return
        key = f'delegate_timeout:{id(self)}:{operation}'
        if failure is None:
            self._issues.discard(key)
            if self._health is not None:
                self._health.report_success(key)
            return
        message = f'{self._display_name} {operation}: {failure}'
        if self._health is not None:
            self._issues.add(key)
            self._health.report_failure(key, Severity.CAUTION, message)
        log.warn(message)
