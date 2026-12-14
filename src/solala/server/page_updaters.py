"""
Provides page updaters for NiceGUI pages.
"""

import asyncio
from abc import abstractmethod
from collections.abc import Callable, Sequence
from contextlib import aclosing
from datetime import date
from enum import Enum
from functools import partial
from html import escape
from itertools import count
from typing import final, Mapping

from nicegui import events, ui
from nicegui.elements.button import Button
from nicegui.elements.mixins.content_element import ContentElement

from solala.constants import GUI_DATE_FORMAT, GUI_TIME_FORMAT, Units, Constants
from solala.control import control_loop
from solala.control.control_mode import ControlMode
from solala.modes.modes import BatteryCommand, InverterCommand
from solala.policies.standard_portfolio import manual_key
from solala.control.control_settings import ControlUpdate
from solala.delegates.power_pricer.power_pricer import PossibleDemandWindow
from solala.delegates.power_pricer.price import Price
from solala.delegates.solar_forecaster.solar_forecast import DailySolarForecast, SolarForecast
from solala.delegates.solar_forecaster.weather_code import WeatherCode
from solala.logger import LOGGER
from solala.registers.errors import RegisterValueUnavailable, RegisterWriteError
from solala.registers.register_bank_access import CatalogEntry, RegisterReading, RegisterReference
from solala.registers.register_constraint import EnumeratedRegisterConstraint
from solala.registers.types import RegisterValue
from solala.server.control_lock_slider import ControlLockSlider
from solala.server.graph_interpolator import GraphingInterpolator
from solala.server.graphs import ChargeChart, PriceChart, PowerChart, EnergyChart
from solala.server.icons import weather_code_to_icon_url
from solala.server.infographic import Infographic
from solala.server.page_session import PageSession
from solala.server.register_filter import compile_register_filter
from solala.server.units_lookup import CONNECTION_UNITS, STATUS_UNITS
from solala.utils.change_listener import ChangeListener
from solala.utils.json_extras import JSONDict, render_json
from solala.utils.lifecycle_cache import read_cache_for_refresh
from solala.utils.time_extras import now


class StatusListener(ChangeListener):
    """
    Refresh an updater from the current control status.

    Subclasses implement `_update()` to refresh their own page elements.
    """

    @final
    async def update(self) -> None:
        status_json: JSONDict = await control_loop.get_status()
        self._update(status_json)

    @abstractmethod
    def _update(self, status_json: JSONDict) -> None:
        ...


class InverterButtonUpdater(ChangeListener):
    """
    Updater for inverter control buttons so that buttons reflect the
    selected mode and policy.
    """

    def __init__(
            self,
            mode_buttons: Mapping[InverterCommand, Button],
            policy_buttons: Mapping[str, Button],
            session: PageSession,
    ) -> None:
        """
        Bind inverter mode and policy buttons to the current page session.
        """
        super().__init__()
        self._session = session
        self._mode_buttons = mode_buttons
        self._policy_buttons = policy_buttons
        self._selection: tuple[InverterCommand | None, str] = (None, 'IDLE')

        for mode, button in mode_buttons.items():
            button.on_click(partial(
                self._click, mode, manual_key(mode)
            ))
        for policy, button in policy_buttons.items():
            button.on_click(partial(
                self._click, None, policy
            ))
        session.add_control_lock_listener(self._render_selection)

    def _render_selection(self, locked: bool) -> None:
        """
        Restyle the current inverter selection when the control lock changes.
        """
        _button_visual_update(self._mode_buttons, self._policy_buttons, *self._selection, locked=locked)

    async def _click(self, mode: InverterCommand | None, policy: str) -> None:
        """
        Submit an inverter control action only while the control lock allows it.
        """
        if not self._session.accept_control_action():
            return
        controls = control_loop.get_control_settings()
        if mode is None:
            await controls.update(ControlUpdate(inverter_policy=policy))
        else:
            await controls.request_inverter_mode(mode)
        if self._session.closed:
            return
        self._selection = mode, policy
        self._render_selection(self._session.controls_locked)

    async def update(self) -> None:
        status: ControlMode = await control_loop.get_control_mode()
        self._selection = (status.inverter_mode.command if status.inverter_mode is not None else None), status.inverter_policy
        self._render_selection(self._session.controls_locked)


class BatteryButtonUpdater(ChangeListener):
    """
    Updater for battery control buttons so that buttons reflect the
    selected mode and policy.
    """

    def __init__(
            self,
            mode_buttons: Mapping[BatteryCommand, Button],
            policy_buttons: Mapping[str, Button],
            session: PageSession,
    ) -> None:
        """
        Bind battery mode and policy buttons to the current page session.
        """
        super().__init__()
        self._session = session
        self._mode_buttons = mode_buttons
        self._policy_buttons = policy_buttons
        self._selection: tuple[BatteryCommand | None, str] = (None, 'IDLE')

        for mode, button in mode_buttons.items():
            button.on_click(partial(
                self._click, mode, manual_key(mode)
            ))
        for policy, button in policy_buttons.items():
            button.on_click(partial(
                self._click, None, policy
            ))
        session.add_control_lock_listener(self._render_selection)

    def _render_selection(self, locked: bool) -> None:
        """
        Restyle the current battery selection when the control lock changes.
        """
        _button_visual_update(self._mode_buttons, self._policy_buttons, *self._selection, locked=locked)

    async def _click(self, mode: BatteryCommand | None, policy: str) -> None:
        """
        Submit a battery control action only while the control lock allows it.
        """
        if not self._session.accept_control_action():
            return
        controls = control_loop.get_control_settings()
        if mode is None:
            await controls.update(ControlUpdate(battery_policy=policy))
        else:
            await controls.request_battery_mode(mode)
        if self._session.closed:
            return
        self._selection = mode, policy
        self._render_selection(self._session.controls_locked)

    async def update(self) -> None:
        status: ControlMode = await control_loop.get_control_mode()
        self._selection = (status.battery_mode.command if status.battery_mode is not None else None), status.battery_policy
        self._render_selection(self._session.controls_locked)


def _button_visual_update[Mode: Enum](
        mode_buttons: Mapping[Mode, Button],
        policy_buttons: Mapping[str, Button],
        current_mode: Mode | None,
        current_policy: str,
        *,
        locked: bool,
) -> None:
    """
    Display the selected mode and policy with the appropriate control lock styling.
    """
    selected = 'solala-button-selected'
    automatic = 'solala-button-automatic'
    locked_selected = 'solala-button-locked-selected'
    unselected = 'solala-button-unselected'
    state_classes = f'{selected} {automatic} {locked_selected} {unselected}'

    for mode, button in mode_buttons.items():
        accessible_label = None
        if current_mode != mode:
            state_class = unselected
        elif current_policy.startswith('MANUAL('):
            state_class = locked_selected if locked else selected
            accessible_label = f'{button.text}, selected'
        else:
            state_class = locked_selected if locked else automatic
            accessible_label = f'{button.text}, selected by policy'
        button.props.set_optional('aria-disabled', 'true' if locked else None)
        button.props.set_optional('aria-label', accessible_label)
        button.classes(state_class, remove=state_classes)

    for policy, button in policy_buttons.items():
        accessible_label = None
        if current_policy == policy:
            state_class = locked_selected if locked else selected
            accessible_label = f'{button.text}, selected'
        else:
            state_class = unselected
        button.props.set_optional('aria-disabled', 'true' if locked else None)
        button.props.set_optional('aria-label', accessible_label)
        button.classes(state_class, remove=state_classes)


class StatusUpdater(StatusListener):
    """
    Render the control-loop status as formatted JSON in a page element.
    """

    def __init__(
            self,
            status_element: ContentElement,
    ) -> None:
        super().__init__()
        self.status_element = status_element

    def _update(self, status_json: JSONDict) -> None:
        # Set the content of the status and infographic elements
        json_as_str = render_json(status_json, float_format='.2f', units=STATUS_UNITS)
        self.status_element.set_content(json_as_str)


class InfographicUpdater(StatusListener):
    """
    Render the SVG power-flow infographic in a page element.
    """

    def __init__(self, infographic_element: ContentElement) -> None:
        super().__init__()
        self.infographic_element = infographic_element
        self.infographic = Infographic()

    def _update(self, status_json: JSONDict) -> None:
        self.infographic.make_from_status(status_json)
        self.infographic_element.set_content(self.infographic.as_svg())


class RegistersUpdater(ChangeListener):
    """
    Display filtered register names and values from the current control-loop iteration.
    """

    def __init__(
            self,
            session: PageSession,
            initial_filter: str = '',
            on_filter_change: Callable[[str], None] | None = None,
    ) -> None:
        """
        Request discovery and initialize the register catalogue view and write controls.
        """
        super().__init__()
        self._session = session
        self._on_filter_change = on_filter_change
        control_loop.request_consumer_register_discovery()
        self._access = control_loop.get_register_bank_access()
        # Each pencil sends its register reference's page-local token back on click.
        # Keep tokens stable across refreshes and never reuse them, so a delayed
        # click cannot open the write dialog for a replacement with the same name.
        self._pencil_token_sequence = count(1)
        self._pencil_tokens: dict[RegisterReference, str] = {}
        self._entries: dict[str, CatalogEntry] = {}
        self._refresh_catalog()
        self._readings: dict[str, RegisterReading] = {}
        self._read_generation = 0
        self._read_task: asyncio.Task[None] | None = None
        self._filter = compile_register_filter('')
        self._rendered_content: str | None = None
        self._loading_element = ui.label('loading registers...').classes('w-full text-center italic')
        if Constants.CONTROLS_ENABLED:
            ControlLockSlider(session)
        with ui.column().classes('w-full gap-1').style('max-width: 520px'):
            with ui.row().classes('items-center gap-2 w-full flex-nowrap'):
                self._input = ui.input(label='Filter', value=initial_filter).props(
                    'dense outlined spellcheck=false autocorrect=off autocapitalize=off'
                )
                self._input.classes('min-w-0 flex-1').style('font-size: 16px').props(
                    'input-style="font-size: 16px"'
                )
                ui.button(
                    icon='close', on_click=lambda: self._input.set_value('')
                ).props('flat round dense shrink-0')
                copy_button = ui.button(icon='content_copy').props(
                    'round flat size=sm aria-label="Copy registers"',
                ).classes(
                    'shrink-0 opacity-50 hover:opacity-100'
                )
                copy_button.tooltip('Copy registers')
            self._error = ui.label('invalid pattern').classes('text-red-600 w-full').set_visibility(False)
        # Browser sanitization strips the pencil buttons. _render escapes all register text.
        self._registers_element = ui.html(sanitize=False).classes(
            'text-sm font-mono whitespace-pre w-full grow overflow-auto'
        ).style('margin-top: 6px').set_visibility(False)
        self._registers_element.on(
            'click', self._open_write_dialog,
            js_handler="""(event) => {
                const pencil = event.target.closest('button');
                if (pencil) emit(pencil.value);
            }""",
        )
        self._write_dialog = ui.dialog().props('persistent')
        self._session.add_cleanup(self._delete_write_dialog)
        copy_button.on('click', self._report_copy_result, js_handler=rf'''async () => {{
            const registers = getHtmlElement({self._registers_element.id});
            if (!registers?.children.length) {{
                emit('empty');
                return;
            }}
            const text = Array.from(registers.children, row => row.lastElementChild.textContent).join('\n');
            if (navigator.clipboard?.writeText) {{
                try {{
                    await navigator.clipboard.writeText(text);
                    emit('copied');
                    return;
                }} catch {{
                    // Try copying the selected text when the Clipboard API is unavailable to this page.
                }}
            }}
            const activeElement = document.activeElement;
            const field = document.createElement('textarea');
            field.value = text;
            field.readOnly = true;
            field.style.position = 'fixed';
            field.style.left = '-9999px';
            document.body.append(field);
            let copied = false;
            try {{
                field.select();
                copied = document.execCommand('copy');
            }} catch {{
                copied = false;
            }} finally {{
                field.remove();
                activeElement?.focus({{preventScroll: true}});
            }}
            emit(copied ? 'copied' : 'failed');
        }}''')
        self._input.on_value_change(lambda event: self.set_filter(event.value))
        self.set_filter(initial_filter, initial=True)
        session.add_control_lock_listener(self._control_lock_changed)

    @staticmethod
    def _report_copy_result(event: events.GenericEventArguments) -> None:
        """
        Report the browser's clipboard result to the operator.
        """
        if event.args == 'copied':
            ui.notify('Registers copied', type='positive')
        elif event.args == 'empty':
            ui.notify('No registers to copy')
        elif event.args == 'failed':
            ui.notify('Could not copy registers. Select the text and copy it manually.', type='warning')

    def _control_lock_changed(self, locked: bool) -> None:
        """
        Close any write dialog on lock and update register edit affordances.
        """
        if locked:
            self._write_dialog.close()
        if self._rendered_content is not None:
            self._render()

    def _delete_write_dialog(self) -> None:
        if not self._write_dialog.is_deleted:
            self._write_dialog.delete()

    def set_filter(self, pattern: str, *, initial: bool = False) -> None:
        """
        Apply a valid pattern immediately; preserve the last valid pattern otherwise.
        """
        if self._session.closed:
            return
        try:
            matcher = compile_register_filter(pattern)
        except ValueError:
            self._error.set_visibility(True)
            self._input.classes(add='text-red-600')
            return
        self._error.set_visibility(False)
        self._input.classes(remove='text-red-600')
        self._filter = matcher
        if not initial:
            self._refresh_catalog()
        self._render()
        if not initial:
            self._schedule_read(reread_cached=False)
            if self._on_filter_change is not None:
                self._on_filter_change(pattern)

    @final
    async def update(self) -> None:
        if self._session.closed:
            return
        control_loop.request_consumer_register_discovery()
        if self._refresh_catalog():
            self._readings = {
                name: reading for name, reading in self._readings.items() if self._access.is_current(reading)
            }
            self._render()
        self._schedule_read(reread_cached=True)

    def _refresh_catalog(self) -> bool:
        catalogue = self._access.catalog()
        if catalogue == tuple(self._entries.values()):
            return False
        self._entries = {entry.reference.name: entry for entry in catalogue}
        tokens: dict[RegisterReference, str] = {}
        for entry in self._entries.values():
            if entry.writable:
                token = self._pencil_tokens.get(entry.reference)
                if token is None:
                    token = str(next(self._pencil_token_sequence))
                tokens[entry.reference] = token
        self._pencil_tokens = tokens
        return True

    def _schedule_read(self, *, reread_cached: bool) -> None:
        self._read_generation += 1
        if self._read_task is not None and not self._read_task.done():
            self._read_task.cancel()
        task = asyncio.create_task(self._read_values(self._read_generation, reread_cached=reread_cached))
        self._read_task = task
        self._session.add_task(task)

    async def _read_values(self, generation: int, *, reread_cached: bool) -> None:
        """
        Stream current readings and ignore results from superseded page requests.
        """
        def is_active() -> bool:
            return not self._session.closed and generation == self._read_generation

        if not is_active():
            return
        references = [entry.reference for name, entry in self._entries.items()
                      if self._filter.match(name) and (reread_cached or self._current_value(entry) is None)]
        render_handle: asyncio.Handle | None = None

        def render_completed() -> None:
            nonlocal render_handle
            render_handle = None
            if is_active():
                self._render()

        try:
            async with aclosing(self._access.read_many(references)) as readings:
                async for reading in readings:
                    if not is_active():
                        return
                    name = reading.reference.name
                    if reading.value is None:
                        cached = self._readings.get(name)
                        if cached is None or cached.reference is not reading.reference:
                            continue
                        del self._readings[name]
                    elif self._access.is_current(reading):
                        self._readings[name] = reading
                    else:
                        continue
                    if render_handle is None:
                        render_handle = asyncio.get_running_loop().call_soon(render_completed)
        finally:
            if render_handle is not None:
                render_handle.cancel()
        render_completed()

    def _current_value(self, entry: CatalogEntry) -> RegisterValue | None:
        reading = self._readings.get(entry.reference.name)
        if reading is not None and reading.reference is entry.reference and self._access.is_current(reading):
            return reading.value
        return None

    def _render(self) -> None:
        """
        Render filtered catalogue entries with their latest readings and write controls.
        """
        locked = self._session.controls_locked
        rows: list[str] = []
        for name, entry in self._entries.items():
            if not self._filter.match(name):
                continue
            rendered = name
            value = self._current_value(entry)
            if value is not None:
                rendered = render_json(
                    {name: value},
                    float_format='.2f',
                    remove_key_underscores=False,
                    remove_value_underscores=False,
                ) or name
            icon = ''
            if entry.writable and not locked:
                token = self._pencil_tokens[entry.reference]
                icon = (
                    '<button type="button" class="cursor-pointer p-0 border-0 bg-transparent" '
                    f'aria-label="Write register" value="{token}">'
                    '<svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">'
                    '<path d="M3 17.25V21h3.75L17.81 9.94l-3.75-3.75L3 17.25zM20.71 7.04a1 1 0 0 0 0-1.41'
                    'l-2.34-2.34a1 1 0 0 0-1.41 0l-1.83 1.83 3.75 3.75 1.83-1.83z"/></svg>'
                    '</button>'
                )
            rows.append(
                '<div class="flex items-start gap-1 flex-nowrap">'
                f'<span class="w-4 shrink-0 select-none">{icon}</span>'
                f'<span>{escape(rendered)}</span></div>'
            )
        content = ''.join(rows)
        if content != self._rendered_content:
            self._registers_element.set_content(content)
            self._rendered_content = content
        self._loading_element.set_visibility(False)
        self._registers_element.set_visibility(True)

    def _open_write_dialog(self, event: events.GenericEventArguments) -> None:
        """
        Open a write dialog for a current writable register while controls are unlocked.
        """
        token = event.args
        if self._session.controls_locked or self._write_dialog.value or not isinstance(token, str):
            return
        entry = next((current for current in self._access.catalog()
                      if current.writable and self._pencil_tokens.get(current.reference) == token), None)
        if entry is None:
            return
        reference = entry.reference
        name = reference.name
        register_type = entry.register_type

        enumeration = next((constraint for constraint in entry.constraints
                            if isinstance(constraint, EnumeratedRegisterConstraint)), None)
        if enumeration is not None:
            choices, choice_labels = enumeration.values, enumeration.labels
        elif register_type is bool:
            choices, choice_labels = (True, False), ('True', 'False')
        else:
            choices, choice_labels = (), ()
        dialog = self._write_dialog
        writing = False
        refresh_task: asyncio.Task[None] | None = None

        def dialog_is_current() -> bool:
            """
            Check whether results still belong to the visible write dialog.
            """
            return not self._session.closed and dialog.value and not write_button.is_deleted

        def show_register_changed() -> None:
            write_error.set_text('Register changed. Cancel and reopen the dialog.')
            write_error.set_visibility(True)
            write_button.disable()

        def cancel() -> None:
            if not writing:
                dialog.value = False

        def validate() -> RegisterValue | None:
            """
            Convert the dialog input to a typed value and validate it against the catalogue entry.
            """
            try:
                if isinstance(value_input, ui.radio):
                    selected = value_input.value
                    if selected is None:
                        error.classes(add='invisible')
                        value_input.classes(remove='text-red-600')
                        write_button.disable()
                        return None
                    value = choices[selected]
                else:
                    value = register_type(value_input.value)
                self._access.validate_write(reference, value)
            except RegisterValueUnavailable:
                show_register_changed()
                return None
            except (TypeError, ValueError):
                error.classes(remove='invisible')
                value_input.classes(add='text-red-600')
                write_button.disable()
                return None
            error.classes(add='invisible')
            value_input.classes(remove='text-red-600')
            write_button.set_enabled(not writing)
            return value

        async def refresh_after_write_error() -> None:
            async with aclosing(self._access.read_many((reference,))) as readings:
                reading = await anext(readings, None)
            if (self._session.closed or reading is None or reading.value is None
                    or not self._access.is_current(reading)):
                return
            if self._entries.get(name) is entry:
                self._readings[name] = reading
                self._render()
            if dialog.value and not current_value_label.is_deleted:
                current_value_label.set_text(f'Current value: {reading.value!r}')

        async def write() -> None:
            """
            Submit a validated register write while controls are unlocked.
            """
            nonlocal writing, refresh_task
            if not dialog_is_current() or writing or self._session.controls_locked:
                return
            value = validate()
            if value is None or not self._session.accept_control_action():
                return
            writing = True
            if refresh_task is not None:
                refresh_task.cancel()
                refresh_task = None
            write_error.set_visibility(False)
            write_details.set_visibility(False)
            write_details.value = False
            write_details.clear()
            value_input.disable()
            write_button.disable()
            cancel_button.disable()
            try:
                await self._access.write(reference, value)
            except RegisterValueUnavailable:
                if dialog_is_current():
                    show_register_changed()
            except RegisterWriteError as error_details:
                if dialog_is_current():
                    write_error.set_text(str(error_details))
                    write_error.set_visibility(True)
                    if error_details.diagnostics:
                        with write_details:
                            for diagnostic in error_details.diagnostics:
                                ui.label(diagnostic).classes('break-all whitespace-pre-wrap')
                        write_details.set_visibility(True)
                    current_value_label.set_text('Current value: Unavailable')
                    self._render()
                    task = asyncio.create_task(refresh_after_write_error())
                    refresh_task = task
                    self._session.add_task(task)
                elif not self._session.closed:
                    _ = self._session.refresh(self)  # intentional unawaited coroutine
            except Exception:
                LOGGER.exception(f'Failed to write register {name}')
                if dialog_is_current():
                    write_error.set_text('Write failed')
                    write_error.set_visibility(True)
            else:
                if dialog_is_current():
                    dialog.value = False
                if not self._session.closed:
                    _ = self._session.refresh(self)  # intentional unawaited coroutine
            finally:
                writing = False
                if dialog_is_current():
                    value_input.enable()
                    cancel_button.enable()
                    validate()

        dialog.clear()
        with dialog, ui.card().classes('w-full').style('max-width: 520px') as card:
            ui.label('Write register').classes('text-h6')
            ui.label(name).classes('font-mono break-all')
            ui.label(f'Type: {register_type.__name__}')
            for constraint in entry.constraints:
                if constraint is not enumeration:
                    ui.label(constraint.description)
            current = self._current_value(entry)
            current_text = 'Unavailable' if current is None else repr(current)
            current_value_label = ui.label(f'Current value: {current_text}').classes('break-all')
            value_input: ui.input | ui.radio
            if enumeration is None and register_type is not bool:
                initial = '' if current is None else str(current)
                value_input = ui.input('Value', value=initial).props('outlined autofocus').classes('w-full')
                value_input.on('focus.once', js_handler='event => event.target.select()')
            else:
                options = dict(enumerate(choice_labels))
                disabled_choices: list[int] = []
                initial_choice = None
                for index, choice in enumerate(choices):
                    try:
                        self._access.validate_write(reference, choice)
                    except (TypeError, ValueError):
                        disabled_choices.append(index)
                    else:
                        if initial_choice is None and choice == current:
                            initial_choice = index
                value_input = ui.radio(options, value=initial_choice).props('aria-label="Value"').classes('w-full')
                if disabled_choices:
                    # Quasar receives the option indices generated by NiceGUI.
                    value_input.props[':option-disable'] = f'option => {disabled_choices}.includes(option.value)'
            error = ui.label('invalid input').classes('text-red-600')
            write_error = ui.label().classes('text-red-600').set_visibility(False)
            write_details = ui.expansion('Details').classes('w-full').set_visibility(False)
            with ui.row().classes('w-full justify-end'):
                cancel_button = ui.button('Cancel', on_click=cancel).props('flat')
                write_button = ui.button('Write', on_click=write)
        card.on('keydown.enter', js_handler=f'''event => {{
            if (event.isComposing || event.repeat || event.defaultPrevented || event.target.closest('button, [role="button"]')) {{
                return;
            }}
            const write = getHtmlElement({write_button.id});
            if (write && !write.disabled) {{
                event.preventDefault();
                write.click();
            }}
        }}''')
        value_input.on_value_change(lambda: validate())
        validate()
        dialog.open()


async def _fetch_price_forecast() -> Sequence[Price]:
    """
    Read the forecast while preserving cancellation of the calling task.

    Raises:
        RuntimeError: The shared price forecast cache refresh was invalidated.
    """
    return await read_cache_for_refresh(
        control_loop.get_price_forecast, 'Price forecast cache was invalidated during refresh',
    )


class PriceForecastUpdater(ChangeListener):
    """
    Render a price forecast table with demand-window row highlighting.

    Rebuild the table when the forecast object or the demand window changes.
    """

    def __init__(self, element: ui.element) -> None:
        super().__init__()
        self._prev: Sequence[Price] | None = None
        self._prev_demand_window: PossibleDemandWindow = None
        self._element = element

    @final
    async def update(self) -> None:
        async with asyncio.TaskGroup() as group:
            prices = group.create_task(_fetch_price_forecast())
            demand = group.create_task(control_loop.get_demand_window(date.today()))
        price_forecast = prices.result()
        demand_window = demand.result()
        if self._prev is not price_forecast or self._prev_demand_window != demand_window:
            self._update(price_forecast, demand_window)
            self._prev = price_forecast
            self._prev_demand_window = demand_window

    def _update(self, price_forecast: Sequence[Price], demand_window: PossibleDemandWindow) -> None:

        """
        Render forecast prices and distinguish intervals in the demand window.
        """
        def _is_demand_window(_price: Price) -> bool:
            if demand_window is None:
                return False
            demand_start, demand_end = demand_window
            return _price.start_time < demand_end and _price.end_time > demand_start

        # Recreate the price forecast table
        self._element.clear()
        with self._element:

            if len(price_forecast) == 0:
                with ui.card().classes('w-full bg-white rounded-xl border border-[#e1e6ea] p-6'):
                    ui.icon('query_stats').classes('text-3xl text-[#a1a9ae]')
                    ui.label('No price forecast available').classes('text-lg font-semibold')
                    ui.label('There are currently no forecast prices to display.').classes('text-sm text-gray-500')
                return

            forecast_date = price_forecast[0].start_time.date()

            with ui.row().classes('items-center gap-2 mb-5 h-[42px]'):
                with ui.element('div').classes('w-8 h-8 flex items-center justify-center shrink-0'):
                    ui.icon('calendar_today', size='20px').classes('text-gray-500')
                ui.label(forecast_date.strftime(GUI_DATE_FORMAT)).classes('text-sm text-gray-500')

            # Forecast table
            with ui.column().classes('w-full gap-3'):
                with ui.element('div').classes('price-table'):
                    with ui.element('div').classes('price-row price-header'):
                        ui.label('Time')
                        ui.label('Buy').classes('text-right')
                        ui.label('Feed-in').classes('text-right')
                        ui.label('Renewables').classes('text-right')

                    for i, price in enumerate(price_forecast):
                        row_classes = 'price-row'

                        if _is_demand_window(price):
                            row_classes += ' price-row-demand'
                        elif i % 2 == 1:
                            row_classes += ' price-row-alt'

                        with ui.element('div').classes(row_classes):
                            ui.label(price.start_time.strftime(GUI_TIME_FORMAT)).classes('price-time')

                            buy_class = _buy_price_class(price.buy_price)
                            ui.label(f'{price.buy_price:.1f}').classes(f'price-number {buy_class}')

                            feed_class = _feed_in_price_class(price.feed_in_price)
                            ui.label(f'{price.feed_in_price:.1f}').classes(f'price-number {feed_class}')

                            ui.label(f'{price.renewables:.1f}{Units.PERCENT}').classes('price-number')


class SolarForecastUpdater(ChangeListener):
    """
    Render a selected day's solar forecast and estimated generation.

    A call to `set_day()` will change the day and schedule a page-owned refresh task.
    Displays a "loading" message until the forecast is available.
    """

    def __init__(self, element: ui.element, session: PageSession) -> None:
        super().__init__()
        self._session = session
        self._prev: DailySolarForecast | None = None
        self._day: date = date.today()
        # Discard in-flight results after any new day selection, even if it returns to the same date.
        self._day_revision = 0
        self._element: ui.element = element
        self._show_loading()

    @final
    async def update(self) -> None:
        revision = self._day_revision
        solar_forecast: DailySolarForecast = await control_loop.get_solar_forecast(self._day)
        if revision != self._day_revision:
            return
        if self._prev is not solar_forecast:
            self._update(solar_forecast)
            self._prev = solar_forecast

    @property
    def day(self) -> date:
        return self._day

    def set_day(self, day: date) -> None:
        """
        Select a forecast date and schedule a refresh of its table.

        Args:
            day: Date to display.
        """
        self._show_loading()
        self._day = day
        self._day_revision += 1
        self._prev = None
        self._session.refresh(self)

    def _show_loading(self) -> None:
        self._element.clear()
        with self._element:
            ui.label('loading solar forecast...').classes('text-center italic')

    def _update(self, solar_forecast: DailySolarForecast) -> None:
        """
        Render solar forecast intervals and identify the current interval.
        """
        _now = now()

        def _forecast_for_now(_forecast: SolarForecast) -> bool:
            return _forecast.start_time <= _now < _forecast.end_time

        # Recreate the solar forecast table if needed
        self._element.clear()
        with self._element:
            forecasts = solar_forecast.forecasts
            if len(forecasts) == 0:
                with ui.card().classes('w-full bg-white rounded-xl border border-[#e1e6ea] p-6'):
                    ui.icon('query_stats').classes('text-3xl text-[#a1a9ae]')
                    ui.label('No solar forecast available').classes('text-lg font-semibold')
                return

            with ui.row().classes('items-center gap-2 mb-5'):
                ui.label('Daily generation estimate:').classes('text-sm text-gray-500')
                total = f'{solar_forecast.total_forecast_energy() / 1000:.2f}'
                ui.label(f'{total}{Units.KILOWATT_HOURS}').classes('solar-number')

            # Forecast table
            with ui.column().classes('w-full gap-3'):
                with ui.element('div').classes('solar-table'):
                    with ui.element('div').classes('solar-row solar-header'):
                        ui.label('Time')
                        ui.label('Temp').classes('text-right')
                        ui.label('Sky').classes('text-right')
                        ui.label('Irradiance').classes('text-right')
                        ui.label('Power').classes('text-right')

                    forecast: SolarForecast
                    for i, forecast in enumerate(solar_forecast):
                        row_classes = 'solar-row'
                        if _forecast_for_now(forecast):
                            row_classes += ' solar-row-now'
                        elif i % 2 == 1:
                            row_classes += ' solar-row-alt'

                        icon: str | None = weather_code_to_icon_url(
                            forecast.weather, Constants.ANIMATE_WEATHER_ICONS
                        )

                        with ui.element('div').classes(row_classes):
                            ui.label(
                                forecast.start_time.strftime(GUI_TIME_FORMAT)
                            ).classes('solar-time')

                            ui.label(
                                f'{int(forecast.temperature + 0.5)}{Units.CELSIUS}'
                            ).classes('solar-number')

                            with ui.element('div').classes('solar-weather-cell'):
                                if icon is not None:
                                    ui.image(icon).classes('solar-weather-image')

                            if forecast.weather == WeatherCode.NIGHT:
                                ui.label('.').classes('solar-number')
                                ui.label('.').classes('solar-number')
                            else:
                                ui.label(
                                    f'{int(forecast.irradiance + 0.5)}'
                                ).classes('solar-number')

                                ui.label(
                                    f'{forecast.power / 1000:.2f}{Units.KILOWATTS}'
                                ).classes('solar-number')


class ConnectionUpdater(ChangeListener):
    """
    Render current delegate slot state and database connection information.
    """

    def __init__(self, element: ui.code, session: PageSession) -> None:
        self._element = element
        self._session = session

    async def update(self) -> None:
        """
        Read current connection state after a slot or database availability notification.
        """
        slots = await control_loop.get_delegate_slot_snapshot()
        database = self._session.database_service
        connection_info: JSONDict = {
            **slots,
            'database': database.connection_info() if database is not None else {'connection': 'disconnected'},
        }
        self._element.set_content(render_json(connection_info, float_format='.2f', units=CONNECTION_UNITS))


class ChartUpdater(ChangeListener):
    """
    Fetch and display charts for the selected day.

    Chart data are fetched concurrently and combined using a `GraphingInterpolator`.
    """

    def __init__(self, element: ui.element, session: PageSession) -> None:
        """
        Bind chart refresh and navigation state to the current page session.
        """
        super().__init__()
        self._session = session
        self._prev: DailySolarForecast | None = None
        self._day: date | None = None
        self._day_revision = 0

        with element:
            self._loading = ui.label('loading graphs...').classes('text-center italic').set_visibility(True)
            self._history_unavailable = ui.label('History is unavailable').set_visibility(False)
            self._graphs = ui.element('div').set_visibility(False)

            with self._graphs:
                self._charge_chart = ChargeChart(session.colours)
                self._price_chart = PriceChart(session.colours)
                self._power_chart = PowerChart(
                    session.colours, session.graph_series.get('Power'), self._legend_changed,
                )
                self._energy_chart = EnergyChart(
                    session.colours, session.graph_series.get('Energy'), self._legend_changed,
                )

    async def _legend_changed(self, chart: str, selected: dict[str, bool]) -> None:
        """
        Apply a legend selection to all carousel slides and persist it.
        """
        if self._session.closed:
            return
        self._session.graph_series[chart] = selected.copy()
        if self._session.on_legend_change is not None:
            await self._session.on_legend_change(chart, selected)

    def sync_legend(self, chart: str, selected: dict[str, bool]) -> None:
        """
        Apply a shared legend selection to this slide.
        """
        if chart == 'Power':
            self._power_chart.set_selected_series(selected)
        elif chart == 'Energy':
            self._energy_chart.set_selected_series(selected)

    @property
    def day(self) -> date | None:
        return self._day

    def set_day(self, day: date) -> None:
        """
        Select a chart date and schedule a refresh of the graphs.

        Args:
            day: Date to display.
        """
        self._show_loading()
        self._day = day
        self._day_revision += 1
        self._session.refresh(self)

    @final
    async def update(self) -> None:
        if self._day is None:
            return
        revision = self._day_revision
        graph_interpolator = await self._get_data()
        if revision == self._day_revision:
            self._update(graph_interpolator)

    async def _get_data(self) -> GraphingInterpolator:
        day = self._day
        assert day is not None
        async with asyncio.TaskGroup() as group:
            measurements = group.create_task(self._session.measurements(day))
            prices = group.create_task(_fetch_price_forecast())
            demand_window = group.create_task(control_loop.get_demand_window(day))
            solar_forecast = group.create_task(control_loop.get_solar_forecast(day))
        return GraphingInterpolator(
            day, measurements.result(), prices.result(), solar_forecast.result(), demand_window.result(),
        )

    def _show_loading(self) -> None:
        self._graphs.set_visibility(False)
        self._loading.set_visibility(True)

    def _update(self, graph_interpolator: GraphingInterpolator) -> None:
        self._loading.set_visibility(False)
        database_service = self._session.database_service
        history_available = database_service is not None and database_service.available
        self._history_unavailable.set_visibility(not history_available)
        if not history_available:
            self._graphs.set_visibility(False)
            return
        self._charge_chart.update(graph_interpolator)
        self._price_chart.update(graph_interpolator)
        self._power_chart.update(graph_interpolator)
        self._energy_chart.update(graph_interpolator)
        self._graphs.set_visibility(True)


def _buy_price_class(price: float) -> str:
    """
    Select the CSS class for the configured electricity purchase price bands.
    """
    if price >= Constants.BUY_PRICE_RED:
        return 'price-buy-high'
    elif price >= Constants.BUY_PRICE_AMBER:
        return 'price-buy-okay'
    else:
        return 'price-buy-good'


def _feed_in_price_class(price: float) -> str:
    """
    Select the CSS class for nonnegative or negative feed-in prices.
    """
    if price >= 0:
        return 'price-feed-in-okay'
    else:
        return 'price-feed-in-bad'
