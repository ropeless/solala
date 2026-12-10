"""
Provide the persistent master alarm and browser-side freshness monitoring.
"""
import json
from collections.abc import Awaitable, Callable
from typing import Mapping

from nicegui import ui
from nicegui.elements.mixins.text_element import TextElement

from solala.constants import Constants
from solala.control import control_loop
from solala.control.control_health import HealthIssue, Severity

DISCONNECTED = 'DISCONNECTED'
STALLED = 'STALLED'

HEALTH_STATES: Mapping[str, str] = {
    DISCONNECTED: 'Cannot contact the Solala server',
    STALLED: 'Suspected total loss of hardware control. Check the Solala log.',
    Severity.LIVE.name: 'Hardware control and reporting appear to be working correctly.',
    Severity.WARNING.name: 'Hardware control failure or uncertainty detected.',
    Severity.CAUTION.name: 'Noncritical functionality is impaired.'
}


class MasterAlarm:
    """
    Own the page-header alarm, details dialogue and client heartbeat timer.

    A browser watchdog displays DISCONNECTED when server updates stop. A
    server-confirmed STALLED state is never inferred from network silence.
    """

    def __init__(self, select_tab: Callable[[str], Awaitable[None]]) -> None:
        """
        Create the alarm display and bind the control used to open the details tab.
        """
        self._select_tab = select_tab
        self._state = DISCONNECTED
        self._issues: tuple[HealthIssue, ...] = ()
        self._details_snapshot: tuple[str, tuple[HealthIssue, ...]] | None = None
        with ui.element('button').classes('solala-master-alarm').props(
            'type=button aria-label="System Health" aria-haspopup=dialog'
        ) as indicator:
            self._label = TextElement(tag='span', text=_state_to_status_label(self._state)).classes(
                'solala-alarm-label solala-alarm-disconnected')
            self._light = ui.element('span').classes('solala-alarm-light solala-alarm-disconnected')
        indicator.props(f'aria-describedby={self._label.html_id}')
        self._light_id = self._light.id
        self._label_id = self._label.id
        indicator.on('click', self._open_details)

        with ui.dialog() as self._dialog, ui.card().classes('w-full').style('max-width: 520px'):
            ui.label('System Health').classes('text-h6')
            self._details = ui.column().classes('w-full gap-2')
            with ui.row().classes('w-full justify-end'):
                ui.button('Go to Log', on_click=self._open_log).props('flat')
                ui.button('Close', on_click=self._dialog.close).props('flat')

        ui.on('solala_health_reconnected', self._close_after_reconnect)

        # Keep this timer alive across tab switches; root_page owns its clean-up.
        self._timer = ui.timer(2.0, self._refresh)
        self._initialise_browser()
        self._refresh()

    def _initialise_browser(self) -> None:
        """
        Install one browser watchdog and socket listener for this page.
        """
        script = f"""
            (() => {{
                const key = 'solalaMasterAlarm';
                window[key]?.close();
                const light = getHtmlElement({self._light_id});
                const label = getHtmlElement({self._label_id});
                let hiddenDialog = null;
                let awaitingReset = false;
                // NiceGUI/Quasar cannot reliably dismiss an open dialog after socket loss.
                // Hide its DOM locally, then close it through NiceGUI after reconnecting
                // before removing the temporary style, so stale details never reappear.
                const hideHealthDialog = () => {{
                    const dialog = [...document.querySelectorAll('.q-dialog')]
                        .find(el => el.textContent?.includes('System Health'));
                    if (!dialog) return;
                    hiddenDialog = dialog;
                    dialog.style.setProperty('display', 'none', 'important');
                }};
                const resetHealthDialog = () => {{
                    if (hiddenDialog) hiddenDialog.style.removeProperty('display');
                    hiddenDialog = null;
                    awaitingReset = false;
                }};
                let lastResponse = 0;
                const states = ['live', 'caution', 'warning', 'stalled', 'disconnected'];
                const setState = (state) => {{
                    const name = state.toLowerCase();
                    for (const element of [light, label]) {{
                        element.classList.remove(...states.map(s => 'solala-alarm-' + s));
                        element.classList.add('solala-alarm-' + name);
                    }}
                    label.textContent = name;
                }};
                const disconnected = () => {{
                    setState('disconnected');
                    hideHealthDialog();
                }};
                const onDisconnect = () => disconnected();
                const onConnect = () => {{
                    disconnected();
                }};
                window.socket.on('disconnect', onDisconnect);
                window.socket.on('connect', onConnect);
                const watchdog = window.setInterval(() => {{
                    if (Date.now() - lastResponse > 6500) disconnected();
                }}, 1000);
                window[key] = {{
                    receive(state) {{
                        if (!window.socket.connected) return;
                        lastResponse = Date.now();
                        setState(state);
                        if (hiddenDialog && !awaitingReset) {{
                            awaitingReset = true;
                            emitEvent('solala_health_reconnected');
                        }}
                    }},
                    dialogClosed() {{ resetHealthDialog(); }},
                    close() {{
                        resetHealthDialog();
                        window.clearInterval(watchdog);
                        window.socket.off('disconnect', onDisconnect);
                        window.socket.off('connect', onConnect);
                    }}
                }};
                disconnected();
            }})();
        """
        _ = ui.run_javascript(script)

    def _close_after_reconnect(self) -> None:
        """
        Reset a browser-hidden dialogue after connectivity is restored.
        """
        self._dialog.close()
        _ = ui.run_javascript('window.solalaMasterAlarm?.dialogClosed();')

    def _refresh(self) -> None:
        """
        Send a fresh server-confirmed state to the browser.
        """
        self._state, self._issues = _alarm_state(self._state)
        status = _state_to_status_label(self._state)
        self._light.classes(replace=f'solala-alarm-light solala-alarm-{status}')
        self._label.classes(replace=f'solala-alarm-label solala-alarm-{status}')
        self._label.set_text(status)
        _ = ui.run_javascript(
            f'window.solalaMasterAlarm?.receive({json.dumps(self._state)});'
        )
        if self._dialog.value:
            self._refresh_details()

    def _open_details(self) -> None:
        """
        Show the current alarm state and active issue details.
        """
        self._state, self._issues = _alarm_state(self._state)
        self._refresh_details()
        self._dialog.open()

    def _refresh_details(self) -> None:
        """
        Refresh visible details only when the health snapshot changes.
        """
        snapshot = (self._state, self._issues)
        if snapshot == self._details_snapshot:
            return
        self._details_snapshot = snapshot
        self._details.clear()
        with self._details:
            status = _state_to_status_label(self._state)
            ui.label(f'Status: {status}').classes(
                f'text-subtitle1 solala-alarm-label solala-alarm-{status}'
            )
            message = HEALTH_STATES.get(self._state)
            if message is not None:
                ui.label(message)

            if not self._issues:
                ui.label('No active operational issues reported.').classes('text-grey-7')

            for issue in self._issues:
                with ui.card().classes('w-full'):
                    ui.label(f'{issue.severity.name}: {issue.message}').classes('text-weight-medium')
                    ui.label(f'First: {issue.first_seen.astimezone().strftime('%Y-%m-%d %H:%M:%S')}').classes(
                        'text-caption')
                    ui.label(f'Last: {issue.last_seen.astimezone().strftime('%Y-%m-%d %H:%M:%S')}').classes(
                        'text-caption')
                    ui.label(f'Occurrences: {issue.occurrences}').classes('text-caption')

    async def _open_log(self) -> None:
        """
        Close details and navigate to the Log tab.
        """
        _ = self._dialog.close()
        await self._select_tab('Log')

    def close(self) -> None:
        """
        Cancel the client-owned timer.
        """
        self._timer.cancel()


def _state_to_status_label(state: str) -> str:
    """
    Convert the state name into a displayed status name.
    """
    return state.lower()


def _alarm_state(previous: str) -> tuple[str, tuple[HealthIssue, ...]]:
    """
    Select the server-confirmed alarm state, preserving overdue hysteresis.

    Read the operational health snapshot and the control-loop heartbeat.
    Use the heartbeat to decide whether to display STALLED. Otherwise use
    the reported severity. The browser tracks server contact separately.

    Args:
        previous: Previous server-confirmed state.

    Returns:
        Alarm label and the current health-issue snapshot.
    """
    severity, issues = control_loop.get_control_health()
    overdue = control_loop.loop_check_overdue()
    if overdue > Constants.OVERDUE_THRESHOLD.total_seconds():
        return STALLED, issues
    if overdue > 0 and previous == STALLED:
        return STALLED, issues
    return severity.name, issues
