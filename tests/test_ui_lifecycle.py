"""
Exercise GUI session, tab, control button, and chart lifecycles.
"""

import asyncio
import unittest
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch

from nicegui import Client, core, ui

from solala.constants import Constants
from solala.control import control_loop
from solala.control.control_settings import ControlSettings, ControlUpdate
from solala.control.control_mode import ControlMode
from solala.database.database_service import DatabaseService
from solala.modes.modes import BatteryCommand, FixedLimitInverterMode, InverterCommand, SimpleInverterMode
from solala.delegates.power_pricer.price import Price
from solala.server.control_lock import ControlLock
from solala.server.css_colours import Colours
from solala.server.day_navigator import DayNavigator
from solala.server.graph_interpolator import GraphingInterpolator
from solala.server.graphs import PowerChart, EnergyChart, PriceChart
from solala.server.page_session import PageSession
from solala.server.page_updaters import (
    BatteryButtonUpdater, ChartUpdater, InverterButtonUpdater, PriceForecastUpdater,
    SolarForecastUpdater, StatusUpdater,
)
from solala.server.server_gui import TabSelector, root_page
from solala.server.ui_state import UIState, UIStateStorage
from solala.utils.change_listener import ChangeListener
from solala.utils.json_extras import JSONDict, JSONValue

# Exercise the tab builders with a session and without a browser connection.
# noinspection PyProtectedMember
from solala.server.server_gui import (
    _build_connection_page, _build_graphs_page, _build_log_page, _build_registers_page, _ui_control_buttons,
)


def _test_colours() -> Colours:
    """
    Provide concrete CSS colours for chart construction without a browser.
    """
    return Colours(*(['#123456'] * 10))


def _fake_echart(options: dict[str, JSONValue]) -> MagicMock:
    """
    Capture ECharts options without constructing NiceGUI UI elements.
    """
    chart = MagicMock()
    chart.options = options
    chart.classes.return_value = chart
    return chart


class TabSelectorTestCase(unittest.IsolatedAsyncioTestCase):
    """
    Verify tab navigation and disconnect persist the Registers filter appropriately.
    """

    def setUp(self) -> None:
        self.storage = MagicMock(spec=UIStateStorage)
        self.content = MagicMock()
        with patch('solala.server.server_gui.ui'):
            self.selector = TabSelector(_test_colours(), MagicMock(), self.content, self.storage)
        self.selector.buttons.clear()
        self.selector.builder.update(Registers=AsyncMock(), Graphs=AsyncMock())
        self.state = UIState(tab='Registers', register_filter='battery')
        self.selector.restore_state(self.state)
        self.session = MagicMock(spec=PageSession)
        self.addAsyncCleanup(self.selector.close_active_session)

    async def test_log_tab_installs_navigation_from_background_task(self) -> None:
        # Queue browser navigation on the log element's client without an active UI slot.
        with Client(ui.page('/log-tab-test')) as client:
            self.addCleanup(client.delete)
            container = ui.element('div')

        with (
            patch('solala.server.server_gui.server_log.add'),
            patch.object(client, 'run_javascript') as run_javascript,
        ):
            await asyncio.create_task(_build_log_page(container, self.session))

        run_javascript.assert_called_once()

    async def test_control_lock_deadline_and_state_follow_the_gui_session(self) -> None:
        # Carry an unlock across tabs, enforce a renewed deadline, and start other sessions locked.
        control_lock_timeout = Constants.CONTROL_LOCK_TIMEOUT.total_seconds()
        with patch('solala.server.control_lock.asyncio') as clock:
            loop = clock.get_running_loop.return_value
            loop.time.return_value = 100.0
            await self.selector.select_tab('Registers')
            registers = self.selector.active_session
            assert registers is not None
            self.assertTrue(registers.controls_locked)
            self.assertFalse(registers.accept_control_action())
            registers.set_controls_locked(False)
            self.assertFalse(self.state.controls_locked)
            initial_timer = loop.call_at.return_value
            self.assertEqual(loop.call_at.call_args.args[0], 100.0 + control_lock_timeout)

            loop.time.return_value = 120.0
            await self.selector.select_tab('Graphs')
            graphs = self.selector.active_session
            assert graphs is not None
            self.assertFalse(graphs.controls_locked)
            self.assertFalse(registers.accept_control_action())
            self.assertTrue(graphs.accept_control_action())
            initial_timer.cancel.assert_called_once_with()
            deadline, expire = loop.call_at.call_args.args
            self.assertEqual(deadline, 120.0 + control_lock_timeout)

            with patch('solala.server.server_gui.ui'):
                second = TabSelector(_test_colours(), MagicMock(), MagicMock(), self.storage)
            second.buttons.clear()
            second.builder['Registers'] = AsyncMock()
            try:
                await second.select_tab('Registers')
                second_registers = second.active_session
                assert second_registers is not None
                self.assertTrue(second_registers.controls_locked)
            finally:
                await second.close_active_session()

            on_change = MagicMock()
            graphs.add_control_lock_listener(on_change)
            on_change.assert_called_once_with(False)
            loop.time.return_value = deadline
            expire()
            self.assertTrue(self.state.controls_locked)
            on_change.assert_called_with(True)

            graphs.set_controls_locked(False)
            loop.time.return_value = 240.0
            self.assertFalse(graphs.accept_control_action())
            self.assertTrue(graphs.controls_locked)

    async def test_navigation_saves_filter_before_changing_tabs(self) -> None:
        saved: list[tuple[str, str]] = []

        async def save(state: UIState) -> None:
            self.session.close.assert_awaited_once()
            saved.append((state.tab, state.register_filter))

        next_session = MagicMock(spec=PageSession)
        with patch('solala.server.server_gui.PageSession', side_effect=[self.session, next_session]):
            await self.selector.select_tab('Registers')
            self.storage.save.side_effect = save
            await asyncio.wait_for(self.selector.select_tab('Graphs'), timeout=1)

        self.assertEqual(saved, [('Registers', 'battery'), ('Graphs', 'battery')])
        self.assertEqual(self.selector.active_tab, 'Graphs')
        self.assertIs(self.selector.active_session, next_session)

    async def test_navigation_waits_for_cleanup_after_prior_switch_is_cancelled(self) -> None:
        await self.selector.select_tab('Registers')
        await asyncio.sleep(0)
        outgoing = self.selector.active_session
        assert outgoing is not None
        self.content.clear.reset_mock()
        started = asyncio.Event()
        release = asyncio.Event()

        async def cleanup() -> None:
            started.set()
            await release.wait()

        outgoing.add_cleanup(cleanup)
        first = asyncio.create_task(self.selector.select_tab('Graphs'))
        await asyncio.wait_for(started.wait(), timeout=1)
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first

        second = asyncio.create_task(self.selector.select_tab('Graphs'))
        try:
            await asyncio.sleep(0)
            self.content.clear.assert_not_called()
        finally:
            release.set()
            await asyncio.wait_for(second, timeout=1)

        self.content.clear.assert_called_once_with()
        self.assertEqual(self.selector.active_tab, 'Graphs')

    async def test_cancelled_navigation_does_not_interrupt_build_teardown(self) -> None:
        build_started = asyncio.Event()
        teardown_started = asyncio.Event()
        release = asyncio.Event()
        finished = asyncio.Event()

        async def build(_content: object, _session: PageSession) -> None:
            build_started.set()
            try:
                await asyncio.Future()
            finally:
                teardown_started.set()
                await release.wait()
                finished.set()

        self.selector.builder['Graphs'] = build
        await self.selector.select_tab('Graphs')
        await asyncio.wait_for(build_started.wait(), timeout=1)
        first = asyncio.create_task(self.selector.select_tab('Registers'))
        await asyncio.wait_for(teardown_started.wait(), timeout=1)
        first.cancel()
        try:
            with self.assertRaises(asyncio.CancelledError):
                await first
            self.assertFalse(finished.is_set())
        finally:
            release.set()
            await self.selector.close_active_session()

        self.assertTrue(finished.is_set())

    async def test_tab_selection_retries_after_cancelled_state_save(self) -> None:
        started = asyncio.Event()

        async def save(_state: UIState) -> None:
            started.set()
            await asyncio.Future()

        self.storage.save.side_effect = save
        selection = asyncio.create_task(self.selector.select_tab('Graphs'))
        await asyncio.wait_for(started.wait(), timeout=1)
        selection.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await selection
        self.storage.save.side_effect = None

        await self.selector.select_tab('Graphs')

        self.assertIsNotNone(self.selector.active_session)

    async def test_queued_navigation_from_replaced_tab_does_not_override_selection(self) -> None:
        await self.selector.select_tab('Registers')
        source = self.selector.active_session
        assert source is not None
        self.selector.builder['Solar'] = AsyncMock()
        save_started = asyncio.Event()
        release_save = asyncio.Event()

        async def save(state: UIState) -> None:
            if state.tab == 'Graphs':
                save_started.set()
                await release_save.wait()

        self.storage.save.side_effect = save
        transition = asyncio.create_task(self.selector.select_tab('Graphs'))
        await asyncio.wait_for(save_started.wait(), timeout=1)
        queued = asyncio.create_task(source.select_tab('Solar'))
        try:
            await asyncio.sleep(0)
        finally:
            release_save.set()
            await asyncio.gather(transition, queued)

        self.assertEqual(self.selector.active_tab, 'Graphs')

    async def test_browser_storage_timeout_does_not_leave_selected_tab_blank(self) -> None:
        client = MagicMock()
        client.run_javascript = AsyncMock(side_effect=[TimeoutError('browser did not respond'), None])
        storage = UIStateStorage(client, {'Graphs', 'Registers'}, 'Registers')
        with patch('solala.server.server_gui.ui'):
            selector = TabSelector(_test_colours(), MagicMock(), MagicMock(), storage)
        self.addAsyncCleanup(selector.close_active_session)
        selector.buttons.clear()
        graphs, registers = AsyncMock(), AsyncMock()
        selector.builder.update(Graphs=graphs, Registers=registers)

        with self.assertLogs('solala', level='WARNING'):
            await selector.select_tab('Graphs')
        await asyncio.sleep(0)
        graphs.assert_awaited_once()

        await selector.select_tab('Registers')
        await asyncio.sleep(0)
        registers.assert_awaited_once()

    async def test_disconnect_closes_session_without_saving_filter(self) -> None:
        with patch('solala.server.server_gui.PageSession', return_value=self.session):
            await self.selector.select_tab('Registers')
        self.storage.save.reset_mock()

        await self.selector.close_active_session()

        self.session.close.assert_awaited_once()
        self.storage.save.assert_not_awaited()
        self.assertIsNone(self.selector.active_session)


class RootPageLifecycleTestCase(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self) -> None:
        self.client = Client(ui.page('/'))
        self.enterContext(patch.object(core, 'loop', asyncio.get_running_loop()))
        self.addAsyncCleanup(self._delete_client)
        self.handle_exception = self.enterContext(patch.object(core.app, 'handle_exception'))
        self.storage = MagicMock(spec=UIStateStorage)
        self.storage.load.return_value = UIState(tab='Price')
        self.enterContext(patch('solala.server.server_gui.css_colours', return_value=_test_colours()))
        self.enterContext(patch('solala.server.server_gui.UIStateStorage', return_value=self.storage))
        alarm_type = self.enterContext(patch('solala.server.server_gui.MasterAlarm'))
        self.alarm = alarm_type.return_value
        self.build = self.enterContext(patch.object(TabSelector, '_build_tab'))
        with self.client:
            await root_page()
        await asyncio.sleep(0)

        alarm_call = alarm_type.call_args
        assert alarm_call is not None
        self.select_tab = alarm_call.args[0]
        build_call = self.build.await_args
        assert build_call is not None
        self.session: PageSession = build_call.args[1]
        self.addAsyncCleanup(self.session.close)
        self.storage.save.reset_mock()

    async def _delete_client(self) -> None:
        if not self.client.is_deleted:
            self.client.delete()
            await asyncio.sleep(0)

    async def test_socket_disconnect_preserves_session_and_alarm(self) -> None:
        # Keep the same page live when its browser socket can still reconnect.
        for handler in self.client.disconnect_handlers:
            self.client.safe_invoke(handler)
        await asyncio.sleep(0)

        self.handle_exception.assert_not_called()
        self.assertFalse(self.session.closed)
        self.alarm.close.assert_not_called()

    async def test_client_deletion_closes_session_before_queued_refresh(self) -> None:
        # Discard queued refreshes and release the page after NiceGUI deletes it.
        listener = MagicMock(spec=ChangeListener)
        cleanup = asyncio.Event()
        self.session.add_cleanup(cleanup.set)
        refresh = self.session.refresh(listener)

        self.client.delete()
        await refresh

        self.handle_exception.assert_not_called()
        listener.update.assert_not_awaited()
        await asyncio.wait_for(cleanup.wait(), timeout=1)
        self.assertTrue(self.session.closed)
        self.alarm.close.assert_called_once_with()
        self.storage.save.assert_not_awaited()

    async def test_deleted_client_does_not_build_tab_after_state_save(self) -> None:
        # Stop a tab switch if client deletion happens while its state is being saved.
        started = asyncio.Event()
        release = asyncio.Event()

        async def save(_state: UIState) -> None:
            started.set()
            await release.wait()

        self.storage.save.side_effect = save
        navigation = asyncio.create_task(self.select_tab('Graphs'))
        try:
            await asyncio.wait_for(started.wait(), timeout=1)
            self.client.delete()
        finally:
            release.set()
            await navigation

        self.build.assert_awaited_once()
        self.handle_exception.assert_not_called()

    async def test_client_deletion_cancels_ready_tab_build(self) -> None:
        # Cancel an in-flight build even when its next step is already queued.
        started = asyncio.Event()
        resume = asyncio.Event()
        render = MagicMock()

        async def build(_name: str, _session: PageSession) -> None:
            started.set()
            await resume.wait()
            render()

        self.build.side_effect = build
        await self.select_tab('Graphs')
        await asyncio.wait_for(started.wait(), timeout=1)

        resume.set()
        self.client.delete()
        await asyncio.sleep(0)

        render.assert_not_called()
        self.handle_exception.assert_not_called()


class ControlButtonTestCase(unittest.IsolatedAsyncioTestCase):
    """
    Verify control button requests, rendering, and tab ownership.
    """

    async def test_all_click_handlers_are_attached_before_first_refresh(self) -> None:
        # NiceGUI can send buttons to the browser as soon as the builder waits for a refresh.
        session = MagicMock(spec=PageSession)
        session.add_control_listener = AsyncMock()
        with (
            Client(ui.page('/control-button-build-test')) as client,
            patch.object(ui.button, 'on_click', autospec=True, side_effect=ui.button.on_click) as on_click,
        ):
            self.addCleanup(client.delete)

            async def refresh(_updater: ChangeListener) -> None:
                buttons = [element for element in client.elements.values() if isinstance(element, ui.button)]
                self.assertTrue(buttons)
                self.assertCountEqual([entry.args[0] for entry in on_click.call_args_list], buttons)

            session.refresh = AsyncMock(side_effect=refresh)
            await _ui_control_buttons(session)

        battery = session.refresh.await_args_list[0].args[0]
        inverter = session.refresh.await_args_list[1].args[0]
        self.assertIsInstance(battery, BatteryButtonUpdater)
        self.assertIsInstance(inverter, InverterButtonUpdater)
        self.assertEqual(
            [entry for entry in session.mock_calls if entry[0] in {'refresh', 'add_control_listener'}],
            [call.refresh(battery), call.add_control_listener(battery),
             call.refresh(inverter), call.add_control_listener(inverter)],
        )

    async def test_queued_battery_click_is_ignored_after_tab_stops(self) -> None:
        lock = ControlLock(UIState(tab='Power'), 60.0, MagicMock())
        self.addCleanup(lock.set_locked, True)
        lock.set_locked(False)
        session = PageSession(_test_colours(), AsyncMock(), control_lock=lock)
        self.addAsyncCleanup(session.close)
        button = MagicMock()
        BatteryButtonUpdater({BatteryCommand.DISABLE: button}, {}, session)
        click = button.on_click.call_args.args[0]
        controls = MagicMock(spec=ControlSettings)

        with patch('solala.server.page_updaters.control_loop.get_control_settings', return_value=controls):
            queued = asyncio.create_task(click())
            session.stop()
            await queued

        controls.request_battery_mode.assert_not_awaited()

    async def test_inverter_click_does_not_render_after_tab_stops(self) -> None:
        lock = ControlLock(UIState(tab='Power'), 60.0, MagicMock())
        self.addCleanup(lock.set_locked, True)
        lock.set_locked(False)
        session = PageSession(_test_colours(), AsyncMock(), control_lock=lock)
        self.addAsyncCleanup(session.close)
        button = MagicMock()
        InverterButtonUpdater({InverterCommand.FIXED_LIMIT: button}, {}, session)
        click = button.on_click.call_args.args[0]
        controls = MagicMock(spec=ControlSettings)

        async def request(_mode: InverterCommand) -> None:
            session.stop()

        controls.request_inverter_mode.side_effect = request
        button.classes.reset_mock()
        with patch('solala.server.page_updaters.control_loop.get_control_settings', return_value=controls):
            await click()

        controls.request_inverter_mode.assert_awaited_once_with(InverterCommand.FIXED_LIMIT)
        button.classes.assert_not_called()

    async def test_fixed_limit_button_selects_manual_mode(self) -> None:
        on_lock_change = MagicMock()
        lock = ControlLock(UIState(tab='Power'), 60.0, on_lock_change)
        self.addCleanup(lock.set_locked, True)
        session = PageSession(_test_colours(), AsyncMock(), control_lock=lock)
        on_lock_change.side_effect = session.control_lock_changed
        self.addAsyncCleanup(session.close)
        fixed_limit = MagicMock()
        fixed_limit.text = 'FIXED LIMIT'
        zero_export = MagicMock()
        zero_export.text = 'ZERO EXPORT'
        policy = MagicMock()
        policy.text = 'NEG FEED-IN ⇒ ZERO EXPORT'
        updater = InverterButtonUpdater(
            {InverterCommand.FIXED_LIMIT: fixed_limit, InverterCommand.ZERO_EXPORT: zero_export},
            {'NEG_FEED_IN_ZERO_EXPORT': policy},
            session,
        )
        click = fixed_limit.on_click.call_args.args[0]

        controls = ControlSettings()
        await controls.update(ControlUpdate(inverter_policy='NEG_FEED_IN_ZERO_EXPORT'))
        with patch('solala.server.page_updaters.control_loop.get_control_settings', return_value=controls):
            await click()
            self.assertEqual((await controls.snapshot()).inverter_policy, 'NEG_FEED_IN_ZERO_EXPORT')
            session.set_controls_locked(False)
            await click()

        requested = await controls.snapshot()
        self.assertEqual(requested.inverter_mode, FixedLimitInverterMode(limit_pct=10))
        self.assertEqual(requested.inverter_policy, 'MANUAL(FIXED_LIMIT)')
        self.assertEqual(fixed_limit.classes.call_args.args[0], 'solala-button-selected')
        session.set_controls_locked(True)
        self.assertEqual(fixed_limit.classes.call_args.args[0], 'solala-button-locked-selected')
        session.set_controls_locked(False)

        control = ControlMode(
            inverter_mode=FixedLimitInverterMode(limit_pct=37.125), inverter_policy='MANUAL(FIXED_LIMIT)',
            fixed_limit_pct=37.125,
        )
        status = control.to_json()
        parameter = status['parameter']
        assert isinstance(parameter, dict)
        self.assertEqual(parameter['fixed_limit_pct'], 37.125)
        with patch('solala.server.page_updaters.control_loop.get_control_mode', return_value=control):
            await updater.update()
            self.assertEqual(fixed_limit.classes.call_args.args[0], 'solala-button-selected')
            fixed_limit.props.set_optional.assert_called_with('aria-label', 'FIXED LIMIT, selected')
            self.assertEqual(policy.classes.call_args.args[0], 'solala-button-unselected')

            control.inverter_mode = SimpleInverterMode(command=InverterCommand.ZERO_EXPORT)
            control.inverter_policy = 'NEG_FEED_IN_ZERO_EXPORT'
            await updater.update()
            self.assertEqual(fixed_limit.classes.call_args.args[0], 'solala-button-unselected')
            self.assertEqual(zero_export.classes.call_args.args[0], 'solala-button-automatic')
            zero_export.props.set_optional.assert_called_with('aria-label', 'ZERO EXPORT, selected by policy')
            self.assertEqual(policy.classes.call_args.args[0], 'solala-button-selected')
            policy.props.set_optional.assert_called_with('aria-label', 'NEG FEED-IN ⇒ ZERO EXPORT, selected')

            control.inverter_policy = 'MANUAL(FIXED_LIMIT)'
            await updater.update()
            zero_export.props.set_optional.assert_called_with('aria-label', 'ZERO EXPORT, selected')
            policy.props.set_optional.assert_called_with('aria-label', None)

            control.inverter_mode = FixedLimitInverterMode(limit_pct=10)
            await updater.update()
            zero_export.props.set_optional.assert_called_with('aria-label', None)


class GraphLegendTestCase(unittest.IsolatedAsyncioTestCase):
    """
    Check native chart event registration and legend propagation.
    """

    async def test_echarts_legend_event_is_forwarded(self) -> None:
        on_change = AsyncMock()

        with patch('solala.server.graphs.ui.echart', side_effect=_fake_echart):
            power = PowerChart(_test_colours(), {'Solar': False}, on_change)
        chart = power.chart

        options = chart.options
        self.assertEqual(options['legend']['selected'], {'Solar': False})
        chart.on.assert_called_once()
        event_name, handler = chart.on.call_args.args
        self.assertEqual(event_name, 'chart:legendselectchanged')

        selected = {'Solar': True, 'Forecast': False}
        await handler(SimpleNamespace(args={'type': 'legendselectchanged', 'selected': selected}))
        on_change.assert_awaited_once_with('Power', selected)

    async def test_one_slide_updates_shared_state_and_all_slides(self) -> None:
        shared: dict[str, dict[str, bool]] = {}
        save_legend = AsyncMock()
        session = SimpleNamespace(graph_series=shared, on_legend_change=None, closed=False)
        updaters = [ChartUpdater.__new__(ChartUpdater) for _ in range(3)]
        for updater in updaters:
            updater._session = session
            updater._power_chart = MagicMock()
            updater._energy_chart = MagicMock()

        async def propagate(chart: str, selection: dict[str, bool]) -> None:
            """
            Apply the shared legend selection to every slide and persist it.
            """
            for slide in updaters:
                slide.sync_legend(chart, selection)
            await save_legend(chart, selection)

        session.on_legend_change = propagate
        selected = {'Solar': False, 'Forecast': True}
        await updaters[1]._legend_changed('Power', selected)

        self.assertEqual(shared['Power'], selected)
        for updater in updaters:
            updater._power_chart.set_selected_series.assert_called_once_with(selected)
            updater._energy_chart.set_selected_series.assert_not_called()
        save_legend.assert_awaited_once_with('Power', selected)

        await updaters[2]._legend_changed('Energy', {'Import': False})
        self.assertEqual(shared['Energy'], {'Import': False})
        for updater in updaters:
            updater._energy_chart.set_selected_series.assert_called_once_with({'Import': False})

    async def test_late_legend_change_does_not_modify_shared_state(self) -> None:
        shared = {'Power': {'Solar': True}}
        persist = AsyncMock()
        session = SimpleNamespace(graph_series=shared, on_legend_change=persist, closed=True)
        updater = ChartUpdater.__new__(ChartUpdater)
        updater._session = session

        await updater._legend_changed('Power', {'Solar': False})

        self.assertEqual(shared, {'Power': {'Solar': True}})
        persist.assert_not_awaited()

    def test_synchronising_chart_updates_legend_options(self) -> None:
        with patch('solala.server.graphs.ui.echart', side_effect=_fake_echart):
            power = PowerChart(_test_colours())

        chart = power.chart
        selections = {'Solar': False}
        power.set_selected_series(selections)
        self.assertEqual(chart.options['legend']['selected'], selections)
        chart.update.assert_called_once()

    def test_restored_selections_applied_to_energy_chart(self) -> None:
        with patch('solala.server.graphs.ui.echart', side_effect=_fake_echart):
            chart = EnergyChart(_test_colours(), {'Import': False}, AsyncMock()).chart

        self.assertEqual(chart.options['legend']['selected'],
                         {'Import': False})

    def test_price_chart_renders_recorded_prices_without_a_forecast(self) -> None:
        # Render recorded tariff series when no price forecast is available.
        data = MagicMock(spec=GraphingInterpolator)
        data.timestamps = [datetime(2026, 11, 26, 12, tzinfo=UTC)]
        data.buy_price = [25.0]
        data.feed_in_price = [5.0]
        data.forecast_buy_price = []
        data.forecast_feed_in_price = []
        data.demand_window = None

        with patch('solala.server.graphs.ui.echart', side_effect=_fake_echart):
            price_chart = PriceChart(_test_colours())

        price_chart.update(data)

        self.assertEqual([series['data'] for series in price_chart.chart.options['series']], [[25.0], [5.0], [], []])


class PageLifecycleTestCase(unittest.IsolatedAsyncioTestCase):
    """
    Ensure page-owned work is stopped before UI resources are discarded.
    """

    async def test_registers_tab_subscribes_to_control_and_slot_changes_before_refreshing(self) -> None:
        # Refresh the register rows after a slot change independently of control steps.
        session = MagicMock(spec=PageSession)
        session.register_filter = ''
        session.on_register_filter_change = None
        session.refresh = AsyncMock()
        with patch('solala.server.server_gui.RegistersUpdater') as factory:
            await _build_registers_page(ui.element('div'), session)
        self.assertEqual(session.mock_calls, [
            call.add_control_listener(factory.return_value),
            call.add_slot_listener(factory.return_value),
            call.refresh(factory.return_value),
        ])

    async def test_connection_tab_reads_latest_slot_state_after_notifications_during_first_read(self) -> None:
        # Register first and coalesce changes that occur while the initial slot snapshot is being read.
        client = Client(ui.page('/'))
        session = PageSession(_test_colours(), AsyncMock())
        self.addAsyncCleanup(session.close)
        self.addCleanup(client.delete)
        registration_started = asyncio.Event()
        allow_registration = asyncio.Event()
        reading = asyncio.Event()
        release_read = asyncio.Event()
        latest_displayed = asyncio.Event()
        registered: list[ChangeListener] = []
        displayed: list[str] = []
        status = 'vacant'
        reads = 0

        async def register(listener: ChangeListener) -> None:
            """
            Delay completion of the slot listener registration until the test changes the slot.
            """
            registered.append(listener)
            registration_started.set()
            await allow_registration.wait()

        async def unregister(listener: ChangeListener) -> None:
            registered.remove(listener)

        async def snapshot() -> JSONDict:
            """
            Hold the initial slot read open after capturing its state.
            """
            nonlocal reads
            self.assertEqual(len(registered), 1)
            reads += 1
            captured = status
            if reads == 1:
                reading.set()
                await release_read.wait()
            return {'controller': {'state': captured}}

        def display(content: str) -> None:
            displayed.append(content)
            if 'retiring' in content:
                latest_displayed.set()

        with (
            client,
            patch.object(control_loop, 'add_slot_listener', side_effect=register),
            patch.object(control_loop, 'remove_slot_listener', side_effect=unregister),
            patch.object(control_loop, 'get_delegate_slot_snapshot', side_effect=snapshot),
            patch('nicegui.ui.code') as code,
        ):
            code.return_value.classes.return_value.set_content.side_effect = display
            build = asyncio.create_task(_build_connection_page(ui.element('div'), session))
            try:
                await asyncio.wait_for(registration_started.wait(), 1)
                status = 'available'
                allow_registration.set()
                await asyncio.wait_for(reading.wait(), 1)
                status = 'retiring'
                for _ in range(3):
                    await registered[0].update()
                release_read.set()
                await asyncio.wait_for(latest_displayed.wait(), 1)
                await build
                self.assertEqual(reads, 2)
                self.assertIn('available', displayed[0])
                self.assertIn('retiring', displayed[-1])
            finally:
                allow_registration.set()
                release_read.set()
                await session.close()
                await asyncio.gather(build, return_exceptions=True)
        self.assertEqual(registered, [])

    async def test_graphs_only_show_chart_panels_while_history_is_available(self) -> None:
        # Show the history status while read admission is closed, including after withdrawal.
        client = Client(ui.page('/'))
        database = MagicMock(spec=DatabaseService)
        data = MagicMock(spec=GraphingInterpolator)
        session = PageSession(_test_colours(), AsyncMock(), database_service=database)
        self.addCleanup(client.delete)
        self.addAsyncCleanup(session.close)

        with (
            client,
            patch('solala.server.page_updaters.ChargeChart'),
            patch('solala.server.page_updaters.PriceChart'),
            patch('solala.server.page_updaters.PowerChart'),
            patch('solala.server.page_updaters.EnergyChart'),
        ):
            updater = ChartUpdater(ui.element('div'), session)
            for available in (False, True, False):
                with self.subTest(available=available):
                    database.available = available
                    updater._update(data)
                    self.assertEqual(updater._graphs.visible, available)
                    self.assertEqual(updater._history_unavailable.visible, not available)
                    self.assertFalse(updater._loading.visible)

    async def test_graphs_refreshes_when_read_only_history_becomes_available(self) -> None:
        # Register each chart for both database signals before its first history request.
        client = Client(ui.page('/'))
        database = MagicMock(spec=DatabaseService)
        database.available = False
        selected = date(2026, 11, 26)
        session = PageSession(_test_colours(), AsyncMock(), initial_day=selected, database_service=database)
        self.addAsyncCleanup(session.close)
        self.addCleanup(client.delete)
        rendered: asyncio.Queue[tuple[date | None, bool]] = asyncio.Queue()

        async def chart_data(_updater: ChartUpdater) -> MagicMock:
            """
            Verify both database listeners are registered before a slide reads history.
            """
            self.assertEqual(database.add_measurement_database_listener.await_count, 3)
            self.assertEqual(database.add_database_availability_listener.await_count, 3)
            return MagicMock()

        def render(updater: ChartUpdater, _data: object) -> None:
            rendered.put_nowait((updater.day, database.available))

        with (
            client,
            patch('solala.server.graphs.ui.echart', side_effect=_fake_echart),
            patch.object(DayNavigator, 'initialise_auto_height', new_callable=AsyncMock),
            patch.object(ChartUpdater, '_get_data', autospec=True, side_effect=chart_data),
            patch.object(ChartUpdater, '_update', autospec=True, side_effect=render),
        ):
            await _build_graphs_page(ui.element('div'), session)
            before = [await asyncio.wait_for(rendered.get(), 1) for _ in range(3)]
            self.assertIn((selected, False), before)
            database.available = True
            for registration in database.add_database_availability_listener.await_args_list:
                await registration.args[0].update()
            after = [await asyncio.wait_for(rendered.get(), 1) for _ in range(3)]
            self.assertCountEqual(after, [(day, True) for day, _ in before])

    async def test_root_page_stops_if_client_is_deleted_while_loading_colours(self) -> None:
        # A deleted NiceGUI client resolves the browser colour query with no result.
        client = Client(ui.page('/'))

        async def load_colours(*_args: object, **_kwargs: object) -> None:
            client.delete()

        with (
            client,
            patch.object(client, 'run_javascript', side_effect=load_colours),
            patch('solala.server.server_gui._page_header') as page_header,
        ):
            await root_page()

        self.assertTrue(client.is_deleted)
        page_header.assert_not_called()

    async def test_failed_price_refresh_drains_sibling_before_pending_refresh(self) -> None:
        # Verify a failed price fetch drains the sibling read before retrying.
        await self._assert_price_refresh_drains_sibling(ValueError('fetch failed'))

    async def test_invalidated_price_refresh_drains_sibling_before_pending_refresh(self) -> None:
        # Verify an invalidated price forecast preserves the queued refresh.
        await self._assert_price_refresh_drains_sibling(asyncio.CancelledError())

    async def test_invalidated_status_price_read_preserves_pending_refresh(self) -> None:
        # Verify a status rerun waits for cancellation of the interrupted snapshot.
        session = PageSession(_test_colours(), AsyncMock())
        self.addAsyncCleanup(session.close)
        updater = StatusUpdater(MagicMock())
        power_started = asyncio.Event()
        power_stopped = asyncio.Event()
        invalidate = asyncio.Event()
        release_power = asyncio.Event()
        stopped_before_retry: list[bool] = []
        power = MagicMock()
        power.to_json.return_value = {'power': 100}
        price = MagicMock()
        price.to_json.return_value = {'price': 25}

        async def get_power() -> MagicMock:
            """
            Block the first power read and record when it stops relative to the retry.
            """
            if power_started.is_set():
                stopped_before_retry.append(power_stopped.is_set())
                return power
            power_started.set()
            try:
                await release_power.wait()
            finally:
                power_stopped.set()
            return power

        async def get_price() -> MagicMock:
            """
            Simulate current-price cache invalidation during the first read.
            """
            if not invalidate.is_set():
                await invalidate.wait()
                raise asyncio.CancelledError()
            return price

        with (
            patch('solala.control.control_loop.get_control_status', return_value=ControlMode()),
            patch('solala.control.control_loop.get_power_status', side_effect=get_power),
            patch('solala.control.control_loop.get_price_now', side_effect=get_price),
            patch('solala.control.control_loop.get_consumers_status', return_value={}),
            patch('solala.server.page_session.LOGGER') as logger,
            patch.object(updater, '_update') as render,
        ):
            first = session.refresh(updater)
            try:
                await asyncio.wait_for(power_started.wait(), timeout=2)
                await session.refresh(updater)
                invalidate.set()
                await asyncio.wait_for(first, timeout=2)
                self.assertEqual(stopped_before_retry, [True])
            finally:
                invalidate.set()
                release_power.set()
                if power_started.is_set():
                    await asyncio.wait_for(power_stopped.wait(), timeout=2)

        logger.exception.assert_called_once()
        render.assert_called_once_with({
            'control': ControlMode().to_json(),
            'power': {'power': 100},
            'price': {'price': 25},
        })

    async def _assert_price_refresh_drains_sibling(self, failure: BaseException) -> None:
        """
        Check that the queued refresh starts only after the blocked sibling stops.
        """
        session = PageSession(_test_colours(), AsyncMock())
        self.addAsyncCleanup(session.close)
        updater = PriceForecastUpdater(MagicMock())
        started = asyncio.Event()
        stopped = asyncio.Event()
        allow_failure = asyncio.Event()
        release_fetch = asyncio.Event()
        stopped_before_retry: list[bool] = []

        async def fetch_prices() -> list[Price]:
            """
            Raise the supplied failure after the test queues a second refresh.
            """
            if not allow_failure.is_set():
                await allow_failure.wait()
                raise failure
            return []

        async def fetch_demand_window(_day: date) -> None:
            """
            Block the first demand read and record whether it stops before the retry.
            """
            if started.is_set():
                stopped_before_retry.append(stopped.is_set())
                return
            started.set()
            try:
                await release_fetch.wait()
            finally:
                stopped.set()

        with (
            patch('solala.server.page_updaters.control_loop.get_price_forecast', side_effect=fetch_prices),
            patch('solala.server.page_updaters.control_loop.get_demand_window', side_effect=fetch_demand_window),
            patch('solala.server.page_session.LOGGER') as logger,
            patch.object(updater, '_update') as render,
        ):
            first = session.refresh(updater)
            try:
                await asyncio.wait_for(started.wait(), timeout=2)
                await session.refresh(updater)
                allow_failure.set()
                await asyncio.wait_for(first, timeout=2)
                self.assertEqual(stopped_before_retry, [True])
            finally:
                allow_failure.set()
                release_fetch.set()
                if started.is_set():
                    await asyncio.wait_for(stopped.wait(), timeout=2)
        logger.exception.assert_called_once()
        render.assert_called_once_with([], None)

    async def test_price_forecast_retries_rendering_cached_data(self) -> None:
        # Verify a failed render retries with the same cached prices.
        session = PageSession(_test_colours(), AsyncMock())
        updater = PriceForecastUpdater(MagicMock())
        forecast = [MagicMock()]
        self.addAsyncCleanup(session.close)
        with (
            patch('solala.server.page_updaters.control_loop.get_price_forecast', return_value=forecast),
            patch('solala.server.page_updaters.control_loop.get_demand_window', return_value=None),
            patch('solala.server.page_session.LOGGER') as logger,
            patch.object(updater, '_update', side_effect=[ValueError('render failed'), None]) as render,
        ):
            await session.refresh(updater)
            await session.refresh(updater)
            await session.refresh(updater)
        logger.exception.assert_called_once()
        self.assertEqual(render.call_count, 2)
        render.assert_called_with(forecast, None)

    async def test_price_forecast_redraws_when_only_demand_window_changes(self) -> None:
        # Verify demand highlights update while the forecast object stays the same.
        session = PageSession(_test_colours(), AsyncMock())
        self.addAsyncCleanup(session.close)
        updater = PriceForecastUpdater(MagicMock())
        forecast = [MagicMock()]
        start = datetime(2026, 11, 26, 15, tzinfo=UTC)
        end = start + timedelta(hours=1)
        window = (start, end)
        with (
            patch('solala.server.page_updaters.control_loop.get_price_forecast', return_value=forecast),
            patch('solala.server.page_updaters.control_loop.get_demand_window',
                  side_effect=[None, window, (start, end), None]),
            patch.object(updater, '_update') as render,
        ):
            for _ in range(4):
                await session.refresh(updater)

        self.assertEqual(render.call_args_list, [call(forecast, None), call(forecast, window), call(forecast, None)])

    async def test_solar_forecast_retries_rendering_cached_data(self) -> None:
        # Verify a failed render retries with the same cached solar forecast.
        session = PageSession(_test_colours(), AsyncMock())
        with patch.object(SolarForecastUpdater, '_show_loading'):
            updater = SolarForecastUpdater(MagicMock(), session)
        forecast = MagicMock()
        self.addAsyncCleanup(session.close)
        with (
            patch('solala.server.page_updaters.control_loop.get_solar_forecast', return_value=forecast),
            patch('solala.server.page_session.LOGGER') as logger,
            patch.object(updater, '_update', side_effect=[ValueError('render failed'), None]) as render,
        ):
            await session.refresh(updater)
            await session.refresh(updater)
            await session.refresh(updater)
        logger.exception.assert_called_once()
        self.assertEqual(render.call_count, 2)
        render.assert_called_with(forecast)

    async def test_graph_discards_refresh_for_superseded_day(self) -> None:
        # Verify only the current date is rendered after an overlapping selection.
        first_day = date(2026, 11, 26)
        next_day = date(2026, 11, 27)
        started = asyncio.Event()
        release = asyncio.Event()
        updater = ChartUpdater.__new__(ChartUpdater)
        session = PageSession(_test_colours(), AsyncMock())
        updater._session = session
        updater._day = first_day
        updater._day_revision = 0
        first_result = MagicMock()
        next_result = MagicMock()

        async def get_data() -> MagicMock:
            """
            Block the old date's data until the new date is selected.
            """
            if updater.day == first_day:
                started.set()
                await release.wait()
                return first_result
            return next_result

        with (
            patch.object(updater, '_get_data', side_effect=get_data),
            patch.object(updater, '_show_loading'),
            patch.object(updater, '_update') as render,
        ):
            first = session.refresh(updater)
            await started.wait()
            try:
                updater.set_day(next_day)
                await asyncio.sleep(0)
                self.assertFalse(render.called)
                release.set()
                await first
                render.assert_called_once_with(next_result)
            finally:
                await session.close()

    async def test_session_closes_background_tasks_and_cleanup_once(self) -> None:
        session = PageSession(MagicMock(), AsyncMock())
        started = asyncio.Event()
        cancelled = asyncio.Event()
        cleanup = MagicMock()

        async def background() -> None:
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        task = asyncio.create_task(background())
        session.add_task(task)
        session.add_cleanup(cleanup)
        await started.wait()
        await session.close()

        self.assertTrue(task.cancelled())
        self.assertTrue(cancelled.is_set())
        cleanup.assert_called_once_with()
        await session.close()
        cleanup.assert_called_once_with()

    async def test_date_picker_closes_and_applies_selection_on_first_click(self) -> None:
        initial = date(2026, 11, 26)
        selected = date(2026, 12, 10)
        selection_saved = asyncio.Event()

        async def save_day(day: date) -> None:
            if day == selected:
                selection_saved.set()

        self.enterContext(patch.object(core, 'loop', asyncio.get_running_loop()))
        client = Client(ui.page('/'))
        self.addCleanup(client.delete)
        with client:
            navigator = DayNavigator(on_day_change=save_day)
            await navigator.set_day(initial)
            navigator._dialog.open()
            navigator._date_picker.value = selected.isoformat()
            try:
                await asyncio.wait_for(selection_saved.wait(), timeout=1)
                self.assertEqual(navigator._day, selected)
                self.assertFalse(navigator._dialog.value)
            finally:
                navigator._dialog.close()
                await asyncio.sleep(0)

    async def test_opening_date_picker_does_not_replay_a_stale_date(self) -> None:
        initial = date(2026, 11, 26)
        newer = date(2026, 12, 10)
        save_day = AsyncMock()
        self.enterContext(patch.object(core, 'loop', asyncio.get_running_loop()))
        client = Client(ui.page('/'))
        self.addCleanup(client.delete)
        with client:
            navigator = DayNavigator(on_day_change=save_day)
            await navigator.set_day(initial)
            save_day.reset_mock()
            navigator._show_dialog()
            await navigator.set_day(newer)
            await asyncio.sleep(0)

        self.assertEqual(navigator._day, newer)
        save_day.assert_awaited_once_with(newer)

    async def test_queued_day_change_is_ignored_after_tab_content_is_deleted(self) -> None:
        initial = date(2026, 11, 26)
        save_day = AsyncMock()
        self.enterContext(patch.object(core, 'loop', asyncio.get_running_loop()))
        client = Client(ui.page('/'))
        self.addCleanup(client.delete)
        with client, ui.column() as container:
            navigator = DayNavigator(on_day_change=save_day)
            await navigator.set_day(initial)
        save_day.reset_mock()

        change_day = asyncio.create_task(navigator.change_day(1))
        container.clear()
        with self.assertNoLogs('nicegui', level='WARNING'):
            await change_day

        self.assertEqual(navigator._day, initial)
        save_day.assert_not_awaited()

    async def test_navigator_keeps_slides_aligned_while_first_save_waits(self) -> None:
        # Verify the carousel stays aligned across overlapping selections and saves.
        today = date(2026, 11, 26)
        one_day = timedelta(days=1)
        tomorrow = today + one_day
        final_day = tomorrow + one_day
        assigned = [today, tomorrow, today - one_day]
        save_started = asyncio.Event()
        release_save = asyncio.Event()
        navigator = DayNavigator.__new__(DayNavigator)
        navigator._day = today
        navigator._focus_slide = 0
        carousel = MagicMock(is_deleted=False)
        carousel.value = 0
        navigator._carousel = carousel

        async def save_day(day: date) -> None:
            """
            Pause persistence of the first date selection.
            """
            if day == tomorrow:
                save_started.set()
                await release_save.wait()

        def slide_updater(index: int) -> Callable[[date], None]:
            """
            Return a callback that records the date assigned to a slide.
            """
            def assign(day: date) -> None:
                """
                Record the selected date for this callback's slide.
                """
                assigned[index] = day

            return assign

        def display(slide: int) -> None:
            """
            Reflect a visible-slide change in the fake carousel.
            """
            carousel.value = slide

        navigator._on_day_change = save_day
        navigator._updaters = tuple(slide_updater(index) for index in range(3))
        with patch.object(navigator, 'refresh_day_label'), patch.object(navigator, '_set_display_slide', display):
            first = asyncio.create_task(navigator.set_day(tomorrow))
            await save_started.wait()
            try:
                self.assertEqual(assigned[navigator._focus_slide], tomorrow)
                await navigator.set_day(final_day)
            finally:
                release_save.set()
                await first

        self.assertEqual(navigator._day, final_day)
        self.assertEqual(navigator._display_slide, navigator._focus_slide)
        self.assertEqual(assigned[navigator._focus_slide], final_day)
        self.assertEqual(assigned[navigator._left_slide()], final_day - one_day)
        self.assertEqual(assigned[navigator._right_slide()], final_day + one_day)

    async def test_navigator_date_jump_takes_precedence_over_pending_swipe(self) -> None:
        # Verify a pending swipe cannot move the carousel after a date jump.
        selected_day = date(2026, 12, 10)
        navigator = DayNavigator.__new__(DayNavigator)
        navigator._day = date(2026, 11, 26)
        navigator._focus_slide = 0
        save_day = AsyncMock()
        navigator._on_day_change = save_day
        left, focus, right = MagicMock(), MagicMock(), MagicMock()
        navigator._updaters = (focus, right, left)
        carousel = MagicMock(is_deleted=False)
        carousel.value = 1
        navigator._carousel = carousel

        def show_previous_slide() -> None:
            """
            Move the fake carousel back to its focused slide.
            """
            carousel.value = 0

        carousel.previous.side_effect = show_previous_slide
        with patch.object(navigator, 'refresh_day_label'):
            await navigator.set_day(selected_day)
            await navigator._on_slide_change()

        self.assertEqual(navigator._day, selected_day)
        self.assertEqual(navigator._display_slide, navigator._focus_slide)
        save_day.assert_awaited_once_with(selected_day)
        focus.assert_called_once_with(selected_day)
        left.assert_called_once_with(selected_day - timedelta(days=1))
        right.assert_called_once_with(selected_day + timedelta(days=1))

    async def test_page_session_reports_closed_state(self) -> None:
        session = PageSession(MagicMock(), AsyncMock())
        self.assertFalse(session.closed)
        await session.close()
        self.assertTrue(session.closed)

    async def test_closed_listener_ignores_late_updates(self) -> None:
        class Listener:
            calls = 0

            async def update(self) -> None:
                """
                Count calls so unexpected updates after closure are visible.
                """
                self.calls += 1

        session = PageSession(_test_colours(), AsyncMock())
        listener = Listener()
        queued = session.refresh(listener)
        await session.close()
        await queued
        self.assertEqual(listener.calls, 0)

    async def test_closing_listener_cancels_inflight_update(self) -> None:
        started = asyncio.Event()
        stopped = asyncio.Event()

        class Listener:
            @staticmethod
            async def update() -> None:
                """
                Wait until closure cancels the update, then signal completion.
                """
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    stopped.set()

        session = PageSession(_test_colours(), AsyncMock())
        task = session.refresh(Listener())
        await started.wait()
        await session.close()

        self.assertTrue(task.cancelled())
        self.assertTrue(stopped.is_set())


if __name__ == '__main__':
    unittest.main()
