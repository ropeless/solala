"""
Store GUI preferences and manage their persistence.
"""

import asyncio
import json
from dataclasses import dataclass, field
from datetime import date
from typing import Self

from nicegui.client import Client

from solala.logger import LOGGER
from solala.utils.json_extras import JSONDict

_STORAGE_KEY = 'solala_ui_state'


@dataclass
class UIState:
    """
    Describe the browser UI state needed to restore the active page on refresh.

    The displayed day is a concrete date, not a preference for future visits.
    Ordinary tab navigation must initialise date-sensitive pages to `today`.
    """

    tab: str
    displayed_day: date | None = None
    graph_series: dict[str, dict[str, bool]] = field(default_factory=dict)
    register_filter: str = ''
    # Only the server holds a control lock. Restoring browser state starts locked.
    controls_locked: bool = True

    def to_dict(self) -> JSONDict:
        """
        Serialize the UI state using JSON-compatible values.
        """
        return {
            'tab': self.tab,
            'displayed_day': self.displayed_day.isoformat() if self.displayed_day else None,
            'register_filter': self.register_filter,
            'graph_series': {
                chart: selections.copy()
                for chart, selections in self.graph_series.items()
            },
        }

    @classmethod
    def from_dict(cls, value: object, valid_tabs: set[str], default_tab: str) -> Self:
        """
        Create a UI state from a JSON compatible dictionary.

        Browser storage may contain invalid data or values written by an older
        version of Solala. Restore valid fields and use defaults otherwise.

        Args:
            value: Untrusted serialized state.
            valid_tabs: Currently supported tab names.
            default_tab: Tab to use when no valid selection is stored.

        Returns:
            Validated UI state with defaults for missing or invalid fields.
        """
        if not isinstance(value, dict):
            return cls(default_tab)

        tab = value.get('tab')
        raw_day = value.get('displayed_day')
        raw_series = value.get('graph_series')
        raw_filter = value.get('register_filter')

        if not isinstance(tab, str) or tab not in valid_tabs:
            tab = default_tab

        try:
            displayed_day = date.fromisoformat(raw_day) if isinstance(raw_day, str) else None
        except ValueError:
            displayed_day = None

        graph_series: dict[str, dict[str, bool]] = {}
        if isinstance(raw_series, dict):
            for chart, selections in raw_series.items():
                if not isinstance(chart, str) or not isinstance(selections, dict):
                    continue
                valid_selections = {
                    series: selected
                    for series, selected in selections.items()
                    if isinstance(series, str) and isinstance(selected, bool)
                }
                graph_series[chart] = valid_selections

        return cls(
            tab=tab,
            displayed_day=displayed_day,
            graph_series=graph_series,
            register_filter=raw_filter if isinstance(raw_filter, str) else '',
        )


class UIStateStorage:
    """
    Persist UI state in a specific browser client's sessionStorage.
    """

    def __init__(self, client: Client, valid_tabs: set[str], default_tab: str) -> None:
        self._client = client
        self._valid_tabs = valid_tabs
        self._default_tab = default_tab
        self._save_lock = asyncio.Lock()

    async def load(self) -> UIState:
        """
        Load the current browser tab's saved UI state.
        """
        try:
            value = await self._client.run_javascript(
                f'''(() => {{
                    try {{
                        return JSON.parse(sessionStorage.getItem({_STORAGE_KEY!r}) || 'null');
                    }} catch {{
                        return null;
                    }}
                }})()'''
            )
        except TimeoutError:
            LOGGER.warning('Timed out loading browser UI state')
            value = None
        return UIState.from_dict(value, self._valid_tabs, self._default_tab)

    async def save(self, state: UIState) -> None:
        """
        Save a UI state snapshot for the current browser tab.

        Args:
            state: Current UI state to persist.
        """
        async with self._save_lock:
            payload = json.dumps(state.to_dict())
            try:
                await self._client.run_javascript(
                    f'sessionStorage.setItem({_STORAGE_KEY!r}, {json.dumps(payload)})'
                )
            except TimeoutError:
                LOGGER.warning('Timed out saving browser UI state')
