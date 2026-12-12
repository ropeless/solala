"""
Verify delegate slot changes and retirement across runtime roles.
"""

import asyncio
import unittest
from collections.abc import Awaitable, Callable
from datetime import timedelta
from threading import get_ident
from types import CoroutineType
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import httpx
from pydantic import ValidationError

from solala.constants import Constants
from solala.control import control_loop
from solala.control.control_health import ControlHealth
from solala.control.control_loop_error import ControlLoopError
from solala.control.drain import Drain
from solala.control.drainable import Drainable
from solala.registers.bank_manager import ManagedRegisterConnection
from solala.delegates.power_controller.modbus_power_controller.modbus import Modbus
from solala.delegates.power_controller.modbus_power_controller.modbus_power_controller import ModbusPowerController
from solala.delegates.power_controller.modbus_power_controller.modbus_register_access import ModbusConnection
from solala.control.power_pricer_manager import PowerPricerManager
from solala.delegates.power_pricer.dummy_power_pricer.dummy_power_pricer import DummyPowerPricer
from solala.delegates.power_pricer.price import Price
from solala.runtime.request_deadline import RequestTimeout
from solala.settings import (
    AmberPricerConnection, DummyConsumerConnection, DummyControllerConnection, DummyPricerConnection,
    DummySolarForecasterConnection, ModbusControllerConnection, OpenMeteoConnection, TeslaWallConnectorConnection,
)
from solala.settings.persistence import SettingsWriter
from solala.utils.json_extras import json_dict
from tests.unittest_fixture import temporary_fixture_directory


class DelegateConnectionsTestCase(unittest.IsolatedAsyncioTestCase):
    """
    Verify connection errors and outcome logging for the primary delegates.
    """

    async def test_amber_preparation_allows_a_control_step_and_closes_on_cancellation(self) -> None:
        # Keep the current power pricer while the Amber site lookup is pending or cancelled.
        state = control_loop._ControlState()
        lookup_started = asyncio.Event()
        lookup_finished = asyncio.Event()
        step_completed = asyncio.Event()

        async def get_site(*_args: object, **_kwargs: object) -> httpx.Response:
            """
            Simulate an HTTP request that stays open until cancellation arrives.
            """
            lookup_started.set()
            try:
                await asyncio.Future[None]()
            finally:
                lookup_finished.set()
            raise AssertionError('The test must cancel site discovery')

        class Listener:
            @staticmethod
            async def update() -> None:
                step_completed.set()

        client = AsyncMock(spec=httpx.AsyncClient)
        client.get.side_effect = get_site
        listener = Listener()
        with (
            patch.object(control_loop, '_CONTROL_STATE', state),
            patch.object(control_loop, '_REGISTERS'),
            patch.object(control_loop.log, 'error'),
            patch('requests.get', side_effect=AssertionError('Amber site lookup used blocking HTTP')),
            patch('httpx.AsyncClient', return_value=client),
        ):
            await control_loop.connect_pricer(DummyPricerConnection())
            original = state.connections.pricer
            await control_loop.add_control_listener(listener)
            replacement = asyncio.create_task(control_loop.connect_pricer(AmberPricerConnection(
                api_token='test-token', nmi='test-nmi',
            )))
            lookup = asyncio.create_task(lookup_started.wait())
            control: asyncio.Task[None] | None = None
            try:
                await asyncio.wait((replacement, lookup), timeout=2, return_when=asyncio.FIRST_COMPLETED)
                if replacement.done():
                    await replacement
                self.assertTrue(lookup_started.is_set())
                state.control_loop_running = True
                state.control_changed.set()
                control = asyncio.create_task(control_loop.run_control_loop())
                await asyncio.wait_for(step_completed.wait(), 1)
                self.assertIs(state.connections.pricer, original)
                self.assertFalse(replacement.done())
                replacement.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await replacement
                self.assertTrue(lookup_finished.is_set())
                client.aclose.assert_awaited_once()
                self.assertIs(state.connections.pricer, original)
            finally:
                state.control_loop_running = False
                state.control_changed.set()
                replacement.cancel()
                lookup.cancel()
                await asyncio.gather(replacement, lookup, return_exceptions=True)
                if control is not None:
                    await control
                await control_loop.remove_control_listener(listener)
                await control_loop.disconnect_pricer()
                await asyncio.gather(*state.retired_service_closes)

    async def test_amber_preparation_publishes_matching_site_and_transfers_client_ownership(self) -> None:
        # Install the pricer after discovering its site and leave close to delegate retirement.
        state = control_loop._ControlState()
        response = httpx.Response(
            200,
            json=[{'nmi': 'other-nmi', 'id': 'other-site'}, {'nmi': 'test-nmi', 'id': 'test-site'}],
            request=httpx.Request('GET', 'https://api.amber.com.au/v1/sites'),
        )
        client = AsyncMock(spec=httpx.AsyncClient)
        client.get.return_value = response
        with (
            patch.object(control_loop, '_CONTROL_STATE', state),
            patch.object(control_loop, '_REGISTERS'),
            patch('httpx.AsyncClient', return_value=client),
        ):
            try:
                await control_loop.connect_pricer(AmberPricerConnection(api_token='test-token', nmi='test-nmi'))
                snapshot = json_dict((await control_loop.get_delegate_slot_snapshot())['pricer'])
                self.assertEqual(snapshot['state'], 'available')
                self.assertEqual(snapshot['connection_info'], {
                    'connection': 'Amber', 'nmi': 'test-nmi', 'site': 'test-site',
                })
                client.aclose.assert_not_awaited()
            finally:
                await control_loop.disconnect_pricer()
                await asyncio.gather(*state.retired_service_closes)
            client.aclose.assert_awaited_once()

    async def test_tesla_preparation_resolves_address_and_loads_trust_off_loop(self) -> None:
        # Resolve the configured address and prepare HTTP trust before installing a power consumer.
        state = control_loop._ControlState()
        event_loop_thread = get_ident()
        address = '00:11:22:33:44:55'
        resolved_host = '192.0.2.10'
        trust_context = object()
        client = AsyncMock(spec=httpx.AsyncClient)

        def find_ip_by_mac(addresses: list[str]) -> dict[str, str]:
            """
            Return the test address after verifying that resolution ran outside the event loop.
            """
            self.assertNotEqual(get_ident(), event_loop_thread)
            self.assertEqual(addresses, [address])
            return {address: resolved_host}

        def load_trust() -> object:
            self.assertNotEqual(get_ident(), event_loop_thread)
            return trust_context

        with (
            patch.object(control_loop, '_CONTROL_STATE', state),
            patch.object(control_loop, '_REGISTERS'),
            patch.object(control_loop.log, 'error'),
            patch('solala.control.resolve_addresses.find_ip_by_mac', side_effect=find_ip_by_mac),
            patch('httpx.create_ssl_context', side_effect=load_trust) as trust_loader,
            patch('httpx.AsyncClient', return_value=client) as client_factory,
        ):
            await control_loop.connect_consumer('charger', TeslaWallConnectorConnection(address=address, timeout=2.5))
            try:
                slots = await control_loop.get_delegate_slot_snapshot()
                charger = json_dict(json_dict(slots['consumers'])['charger'])
                self.assertEqual(charger['state'], 'available')
                info = json_dict(charger['connection_info'])
                self.assertEqual(info['host'], resolved_host)
                self.assertEqual(info['mac_address'], address)
                trust_loader.assert_called_once_with()
                client_factory.assert_called_once_with(verify=trust_context, timeout=2.5)
                client.aclose.assert_not_awaited()
            finally:
                await control_loop.disconnect_consumer('charger')
                await asyncio.gather(*state.retired_service_closes)
            client.aclose.assert_awaited_once()

    async def test_open_meteo_preparation_loads_trust_off_loop(self) -> None:
        # Prepare HTTP trust before installing the Open-Meteo solar forecaster.
        state = control_loop._ControlState()
        event_loop_thread = get_ident()
        trust_context = object()
        client = AsyncMock(spec=httpx.AsyncClient)

        def load_trust() -> object:
            self.assertNotEqual(get_ident(), event_loop_thread)
            return trust_context

        with (
            patch.object(control_loop, '_CONTROL_STATE', state),
            patch.object(control_loop, '_REGISTERS'),
            patch('httpx.create_ssl_context', side_effect=load_trust) as trust_loader,
            patch('httpx.AsyncClient', return_value=client) as client_factory,
        ):
            await control_loop.connect_forecaster(OpenMeteoConnection(
                latitude=-33.0, longitude=151.0, panel_orientation=0, panel_tilt=20, panel_capacity=8000,
                eastern_horizon_cutoff=23, western_horizon_cutoff=39,
            ))
            try:
                forecaster = json_dict((await control_loop.get_delegate_slot_snapshot())['forecaster'])
                self.assertEqual(forecaster['state'], 'available')
                connection_info = json_dict(forecaster['connection_info'])
                self.assertEqual(connection_info['connection'], 'Open-Meteo')
                self.assertEqual(connection_info['eastern_horizon_cutoff'], 23.0)
                self.assertEqual(connection_info['western_horizon_cutoff'], 39.0)
                trust_loader.assert_called_once_with()
                client_factory.assert_called_once_with(verify=trust_context)
                client.aclose.assert_not_awaited()
            finally:
                await control_loop.disconnect_forecaster()
                await asyncio.gather(*state.retired_service_closes)
            client.aclose.assert_awaited_once()

    async def test_slot_listener_can_read_vacancy_while_delegate_drains(self) -> None:
        # Deliver the committed vacancy before a blocked delegate transaction releases.
        state = control_loop._ControlState()
        started = asyncio.Event()
        release = asyncio.Event()
        vacancy = asyncio.Event()

        async def read_price(_delegate: DummyPowerPricer) -> Price:
            """
            Keep the power pricer transaction active while the slot listener reads the vacancy.
            """
            started.set()
            await release.wait()
            return control_loop._NO_PRICE

        class Listener:
            @staticmethod
            async def update() -> None:
                snapshot = await control_loop.get_delegate_slot_snapshot()
                if snapshot['pricer'] == {'state': 'vacant'}:
                    vacancy.set()

        listener = Listener()
        with (
            patch.object(control_loop, '_CONTROL_STATE', state),
            patch.object(control_loop, '_REGISTERS'),
            patch.object(DummyPowerPricer, 'get_price', autospec=True, side_effect=read_price),
        ):
            await control_loop.connect_pricer(DummyPricerConnection())
            pricer = state.connections.pricer
            assert pricer is not None
            read = asyncio.create_task(pricer.get_price())
            await control_loop.add_slot_listener(listener)
            disconnect: asyncio.Task[None] | None = None
            try:
                await asyncio.wait_for(started.wait(), 1)
                disconnect_task = asyncio.create_task(control_loop.disconnect_pricer())
                disconnect = disconnect_task
                await asyncio.wait_for(vacancy.wait(), 1)
                self.assertFalse(disconnect_task.done())
            finally:
                await control_loop.remove_slot_listener(listener)
                release.set()
                await asyncio.gather(read, return_exceptions=True)
                if disconnect is not None:
                    await disconnect
                await asyncio.gather(*state.retired_service_closes)

    async def test_slot_snapshot_distinguishes_same_settings_replacement(self) -> None:
        # Report a new connection identity even when replacement uses the same effective settings.
        state = control_loop._ControlState()
        settings = DummyPricerConnection()
        with patch.object(control_loop, '_CONTROL_STATE', state), patch.object(control_loop, '_REGISTERS'):
            try:
                await control_loop.connect_pricer(settings)
                first = json_dict((await control_loop.get_delegate_slot_snapshot())['pricer'])
                await control_loop.connect_pricer(settings)
                second = json_dict((await control_loop.get_delegate_slot_snapshot())['pricer'])
                self.assertEqual(first['state'], 'available')
                self.assertEqual(second['state'], 'available')
                self.assertEqual(first['connection_info'], second['connection_info'])
                self.assertNotEqual(first['connection_id'], second['connection_id'])
            finally:
                await control_loop.disconnect_pricer()
                await asyncio.gather(*state.retired_service_closes)

    async def test_failed_first_consumer_connection_publishes_its_vacant_slot(self) -> None:
        # Report the persistent vacant slot created before the first connection attempt fails.
        state = control_loop._ControlState()
        received = asyncio.Event()

        class Listener:
            @staticmethod
            async def update() -> None:
                consumers = json_dict((await control_loop.get_delegate_slot_snapshot())['consumers'])
                if consumers.get('meter') == {'state': 'vacant'}:
                    received.set()

        listener = Listener()
        with (
            patch.object(control_loop, '_CONTROL_STATE', state),
            patch.object(control_loop, '_prepare_dummy_consumer', side_effect=OSError('preparation failed')),
            patch.object(control_loop.log, 'error'),
        ):
            await control_loop.add_slot_listener(listener)
            try:
                with self.assertRaises(ControlLoopError):
                    await control_loop.connect_consumer('meter', DummyConsumerConnection())
                await asyncio.wait_for(received.wait(), 1)
            finally:
                await control_loop.remove_slot_listener(listener)

    async def test_lifecycle_owned_drain_failure_is_reported_once(self) -> None:
        # Let the lifecycle report a provider drain failure and prevent transport close.
        state = control_loop._ControlState()
        controller = AsyncMock()
        registers = Mock(spec=ManagedRegisterConnection)
        registers.revoke_admission.return_value = False
        failure = OSError('register drain failed')
        registers.wait_drained = AsyncMock(side_effect=failure)
        manager = state.manage_controller(controller, registers)
        with (
            patch('solala.runtime.resource_lifecycle.LOGGER') as lifecycle_logger,
            patch.object(control_loop.log, 'error') as control_log,
        ):
            state.delegate_drain.drain(manager).schedule_close()
            jobs = tuple(state.retired_service_closes)
            self.assertTrue(jobs)
            async with asyncio.timeout(2):
                await asyncio.wait(jobs)

        lifecycle_logger.error.assert_called_once_with('power controller clean-up failed', exc_info=failure)
        control_log.assert_not_called()
        controller.close.assert_not_awaited()

    async def test_shutdown_retries_one_refused_handoff_without_delaying_the_other(self) -> None:
        # Retain a refused handoff while an independent retirement proceeds.
        state = control_loop._ControlState()
        pricer = AsyncMock()
        forecaster = AsyncMock()
        state.connections.pricer_slot.set_occupant(state.manage_pricer(pricer))
        state.connections.forecaster_slot.set_occupant(state.manage_forecaster(forecaster))
        schedule_cleanup = state._schedule_delegate_cleanup
        refusal = asyncio.CancelledError('scheduler refused one retirement')
        attempts = 0

        def schedule_job(job: Callable[[], Awaitable[None]], manager: Drainable) -> None:
            """
            Refuse the first handoff before accepting subsequent jobs.
            """
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise refusal
            schedule_cleanup(job, manager)

        with (
            patch.object(control_loop, '_CONTROL_STATE', state),
            patch.object(control_loop, '_REGISTERS'),
            patch.object(control_loop.log, 'error') as report,
            patch.object(state.delegate_drain, '_schedule_cleanup', side_effect=schedule_job),
        ):
            control_loop.reach_configuration_cutoff()
            self.assertEqual(attempts, 2)
            async with asyncio.timeout(2):
                await control_loop.close_delegates()

        pricer.close.assert_awaited_once()
        forecaster.close.assert_awaited_once()
        report.assert_called_once()
        self.assertIn(str(refusal), report.call_args.args[0])

    async def test_shutdown_retries_refused_close_worker_before_joining_retirements(self) -> None:
        # Keep access revoked while retrying a refused worker and closing other delegates.
        state = control_loop._ControlState()
        pricer = AsyncMock()
        forecaster = AsyncMock()
        state.connections.pricer_slot.set_occupant(state.manage_pricer(pricer))
        state.connections.forecaster_slot.set_occupant(state.manage_forecaster(forecaster))
        refused: list[CoroutineType] = []
        create_task = asyncio.get_running_loop().create_task

        def schedule(work: CoroutineType, **options: Any) -> asyncio.Task[Any]:
            """
            Refuse scheduling the first lifecycle clean-up coroutine.
            """
            if work.cr_code.co_name == '_run_cleanup' and not refused:
                refused.append(work)
                raise asyncio.CancelledError('close worker refused')
            return create_task(work, **options)

        with (
            patch.object(control_loop, '_CONTROL_STATE', state),
            patch.object(control_loop, '_REGISTERS'),
            patch.object(control_loop.log, 'error') as report,
            patch.object(asyncio.get_running_loop(), 'create_task', side_effect=schedule),
        ):
            control_loop.reach_configuration_cutoff()
            self.assertIsNone(state.connections.pricer_slot.available_manager)
            self.assertIsNotNone(state.connections.pricer_slot.retirement)
            self.assertTrue(state.delegate_drain.has_pending)
            self.assertIsNotNone(state.connections.forecaster_slot.retirement)
            async with asyncio.timeout(2):
                await control_loop.close_delegates()

        self.assertIsNone(refused[0].cr_frame)
        pricer.close.assert_awaited_once()
        forecaster.close.assert_awaited_once()
        report.assert_called_once()
        self.assertIn('close worker refused', report.call_args.args[0])

    async def test_refused_close_waits_for_deadline_retry_after_other_delegates_finish(self) -> None:
        # Keep a refused retirement visible until the deadline can retry its close.
        state = control_loop._ControlState()
        pricer = AsyncMock()
        forecaster = AsyncMock()
        manager = state.manage_pricer(pricer)
        state.connections.pricer_slot.set_occupant(manager)
        state.connections.forecaster_slot.set_occupant(state.manage_forecaster(forecaster))
        stage_close = manager.stage_close
        second_refusal = asyncio.Event()
        other_closed = asyncio.Event()
        attempts = 0

        def stage() -> None:
            """
            Refuse staging at revocation and when shutdown first joins the batch.
            """
            nonlocal attempts
            attempts += 1
            if attempts == 2:
                second_refusal.set()
            if attempts <= 2:
                raise RuntimeError('close worker refused')
            stage_close()

        async def close_other() -> None:
            """
            Observe another delegate closing while the first remains pending.
            """
            other_closed.set()

        forecaster.close.side_effect = close_other
        with (
            patch.object(control_loop, '_CONTROL_STATE', state),
            patch.object(control_loop, '_REGISTERS'),
            patch.object(control_loop.log, 'error'),
            patch.object(manager, stage_close.__name__, side_effect=stage),
            self.assertLogs('solala', level='WARNING'),
        ):
            control_loop.reach_configuration_cutoff()
            waiter = asyncio.create_task(control_loop.close_delegates())
            try:
                async with asyncio.timeout(2):
                    await second_refusal.wait()
                    await other_closed.wait()
                    self.assertIsNone(state.connections.pricer_slot.available_manager)
                    self.assertTrue(state.delegate_drain.has_pending)
                    with self.assertRaises(asyncio.CancelledError):
                        await manager.get_price()
                    pricer.get_price.assert_not_awaited()
                    pricer.close.assert_not_awaited()
                    self.assertFalse(waiter.done())
            finally:
                control_loop.cancel_delegate_cleanup()
                await asyncio.wait_for(waiter, 2)
        self.assertEqual(attempts, 3)
        self.assertFalse(state.delegate_drain.has_pending)
        pricer.close.assert_awaited_once_with()
        forecaster.close.assert_awaited_once_with()

    async def test_retirement_started_after_cleanup_deadline_cancels_active_work(self) -> None:
        # Retain the deadline across repeated refusal to start retirement.
        state = control_loop._ControlState()
        started = asyncio.Event()
        cancelled = asyncio.Event()
        release = asyncio.Event()

        async def get_price() -> Price:
            """
            Keep provider access until cancellation clean-up finishes.
            """
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled.set()
                await release.wait()
                raise
            return control_loop._NO_PRICE

        pricer = AsyncMock(get_price=AsyncMock(side_effect=get_price))
        manager = state.manage_pricer(pricer)
        state.connections.pricer_slot.set_occupant(manager)
        begin_drain = manager.begin_drain
        with (
            patch.object(control_loop, '_CONTROL_STATE', state),
            patch.object(control_loop, '_REGISTERS'),
            patch.object(control_loop.log, 'error'),
            patch.object(manager, begin_drain.__name__, side_effect=RuntimeError('close worker refused')) as begin,
            self.assertLogs('solala', level='WARNING'),
        ):
            caller = asyncio.create_task(manager.get_price())
            try:
                async with asyncio.timeout(2):
                    await started.wait()
                    control_loop.reach_configuration_cutoff()
                    self.assertIsNone(state.connections.pricer_slot.retirement)
                    control_loop.cancel_delegate_cleanup()
                    self.assertEqual(begin.call_count, 2)
                    self.assertIsNone(state.connections.pricer_slot.retirement)
                    begin.side_effect = begin_drain

                    async with asyncio.TaskGroup() as tasks:
                        tasks.create_task(control_loop.close_delegates())
                        await cancelled.wait()
                        pricer.close.assert_not_awaited()
                        release.set()
                    with self.assertRaises(asyncio.CancelledError):
                        await caller
            finally:
                release.set()
                await asyncio.gather(caller, return_exceptions=True)
                await control_loop.close_delegates()
        pricer.close.assert_awaited_once_with()

    async def test_delegate_cleanup_joins_a_retirement_accepted_at_the_deadline(self) -> None:
        # Keep shutdown clean-up active while a late retirement still owns its transport.
        state = control_loop._ControlState()
        first_closing = asyncio.Event()
        late_closing = asyncio.Event()
        release = asyncio.Event()
        initial_wait_started = asyncio.Event()
        initial_wait_finished = asyncio.Event()

        async def close_forecaster() -> None:
            """
            Wait for the deadline to cancel the initially accepted close.
            """
            first_closing.set()
            await release.wait()

        async def close_pricer() -> None:
            """
            Hold the late close independently of the initial close.
            """
            late_closing.set()
            await release.wait()

        pricer = AsyncMock(close=AsyncMock(side_effect=close_pricer))
        forecaster = AsyncMock(close=AsyncMock(side_effect=close_forecaster))
        manager = state.manage_pricer(pricer)
        state.connections.pricer_slot.set_occupant(manager)
        state.connections.forecaster_slot.set_occupant(state.manage_forecaster(forecaster))
        begin_drain = manager.begin_drain
        report_closes = control_loop._report_connection_closes

        async def observe_initial_wait(closes: dict[str, Awaitable[None]]) -> None:
            """
            Signal completion of the original snapshot of clean-up jobs.
            """
            initial_wait_started.set()
            await report_closes(closes)
            initial_wait_finished.set()

        with (
            patch.object(control_loop, '_CONTROL_STATE', state),
            patch.object(control_loop, '_REGISTERS'),
            patch.object(control_loop.log, 'error'),
            patch.object(control_loop, report_closes.__name__, side_effect=observe_initial_wait),
            patch.object(manager, begin_drain.__name__, side_effect=RuntimeError('retirement refused')) as begin,
            self.assertLogs('solala', level='WARNING'),
        ):
            control_loop.reach_configuration_cutoff()
            waiter = asyncio.create_task(control_loop.close_delegates())
            try:
                async with asyncio.timeout(2):
                    await first_closing.wait()
                    await initial_wait_started.wait()
                    self.assertEqual(begin.call_count, 2)
                    begin.side_effect = begin_drain
                    control_loop.cancel_delegate_cleanup()
                    await late_closing.wait()
                    await initial_wait_finished.wait()
                    batch = state.delegate_cleanup
                    assert batch is not None
                    self.assertFalse(batch.done())
            finally:
                release.set()
                await waiter
                await asyncio.gather(*state.retired_service_closes)

        pricer.close.assert_awaited_once_with()
        forecaster.close.assert_awaited_once_with()

    async def test_new_run_rejects_clean_up_accepted_outside_the_previous_batch(self) -> None:
        # Preserve the previous run's ownership until an independently held close finishes.
        state = control_loop._ControlState()
        state.configuration_closed = True
        closing = asyncio.Event()
        release = asyncio.Event()

        async def close() -> None:
            """
            Hold an accepted clean-up job without a batch waiter.
            """
            closing.set()
            await release.wait()

        with patch.object(control_loop, '_CONTROL_STATE', state), patch.object(control_loop, '_REGISTERS'):
            state._schedule_delegate_cleanup(close, Mock(spec=Drainable))
            job, = state.retired_service_closes
            try:
                async with asyncio.timeout(2):
                    await closing.wait()
                    with self.assertRaisesRegex(RuntimeError, 'delegate clean-up is still running'):
                        control_loop.prepare_run(Mock())
            finally:
                release.set()
                await job
                control_loop.release_run()

            control_loop.prepare_run(Mock())
            control_loop.release_run()

    async def test_pricer_close_does_not_depend_on_scheduling_a_release_confirmation(self) -> None:
        # Close a pricer once its request has finished all provider work.
        pricer = AsyncMock()
        pricer.get_price.return_value = control_loop._NO_PRICE
        manager = PowerPricerManager(pricer, pricer.close)
        self.addAsyncCleanup(manager.close)
        loop = asyncio.get_running_loop()
        create_task = loop.create_task

        def schedule(work: CoroutineType, **options: Any) -> asyncio.Task[Any]:
            """
            Refuse a separate return worker while allowing other work to run.
            """
            if work.cr_code.co_name == '_run_return':
                raise RuntimeError('return worker refused')
            return create_task(work, **options)

        with patch.object(loop, 'create_task', side_effect=schedule):
            self.assertEqual(await asyncio.wait_for(manager.get_price(), 2), control_loop._NO_PRICE)
        await asyncio.wait_for(manager.close(), 2)
        pricer.close.assert_awaited_once_with()

    async def test_pricer_checks_the_cutoff_before_start_and_result_delivery(self) -> None:
        # Reject new and queued requests and discard an active result before shutdown seals.
        state = control_loop._ControlState()
        entered = asyncio.Event()
        queued = asyncio.Event()
        release = asyncio.Event()

        async def read_price() -> Price:
            """
            Return a price only after the absolute deadline.
            """
            entered.set()
            await release.wait()
            return control_loop._NO_PRICE

        pricer = AsyncMock(get_price=AsyncMock(side_effect=read_price))
        manager = state.manage_pricer(pricer)
        self.addAsyncCleanup(manager.close)
        self.addCleanup(release.set)

        async def forecast() -> None:
            """
            Queue a forecast behind the active price request.
            """
            queued.set()
            await manager.get_price_forecast(1)

        async with asyncio.timeout(2):
            reading = asyncio.create_task(manager.get_price())
            await entered.wait()
            pending = asyncio.create_task(forecast())
            await queued.wait()
            state.configuration_deadline = asyncio.get_running_loop().time()
            self.assertFalse(state.configuration_closed)
            try:
                with self.assertRaises(asyncio.CancelledError):
                    await manager.get_price_forecast(1)
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await reading
            with self.assertRaises(asyncio.CancelledError):
                await pending
        pricer.get_price_forecast.assert_not_awaited()

    async def test_pricer_timeout_distinguishes_queue_and_execution_and_preserves_drain(self) -> None:
        # Expire accepted requests independently of the active transaction's release.
        started = asyncio.Event()
        release = asyncio.Event()

        async def get_price() -> Price:
            """
            Hold the current price read while the forecast request queues.
            """
            started.set()
            await release.wait()
            return control_loop._NO_PRICE

        pricer = AsyncMock(get_price=AsyncMock(side_effect=get_price))
        health = ControlHealth()
        manager = PowerPricerManager(pricer, pricer.close, health=health)
        self.addAsyncCleanup(manager.close)
        self.addCleanup(release.set)
        loop = asyncio.get_running_loop()
        real_time = loop.time
        offset = 0.0

        with (
            patch.object(loop, 'time', lambda: real_time() + offset),
            # The simulated clock advance also affects asyncio's callback timing.
            patch.object(loop, 'slow_callback_duration', float('inf')),
            patch.object(Constants, 'DELEGATE_REQUEST_TIMEOUT', timedelta(seconds=5)),
            self.assertLogs('solala', level='WARNING') as timeout_logs,
        ):
            price = asyncio.create_task(manager.get_price())
            await asyncio.wait_for(started.wait(), 1)
            forecast = asyncio.create_task(manager.get_price_forecast(1))
            await asyncio.sleep(0)
            offset = 6.0

            for request, queued in ((price, False), (forecast, True)):
                with self.assertRaises(RequestTimeout) as expired:
                    await asyncio.wait_for(request, 1)
                self.assertIs(expired.exception.queued, queued)
            pricer.get_price_forecast.assert_not_awaited()
            pricer.close.assert_not_awaited()
            expected_messages = [
                'power pricer current price: Request timed out during execution',
                'power pricer price forecast: Request timed out while queued',
            ]
            self.assertCountEqual([issue.message for issue in health.get_issues()], expected_messages)
            for message in expected_messages:
                self.assertEqual(
                    sum(
                        record.levelname == 'WARNING' and record.getMessage().endswith(message)
                        for record in timeout_logs.records
                    ),
                    1,
                )

            release.set()
            self.assertIs(await asyncio.wait_for(manager.get_price(), 1), control_loop._NO_PRICE)
            issue, = health.get_issues()
            self.assertIn('price forecast', issue.message)
            await manager.close()
            self.assertEqual(health.get_issues(), ())

    async def test_pricer_retirement_cancels_a_queued_forecast(self) -> None:
        # Serialize information requests and cancel queued work at retirement.
        started = asyncio.Event()
        release = asyncio.Event()

        async def get_price() -> Price:
            """
            Keep the price request active until the test releases it.
            """
            started.set()
            await release.wait()
            return control_loop._NO_PRICE

        pricer = AsyncMock(get_price=AsyncMock(side_effect=get_price))
        manager = PowerPricerManager(pricer, pricer.close)
        async with asyncio.TaskGroup() as tasks, asyncio.timeout(2):
            tasks.create_task(manager.get_price())
            try:
                await started.wait()
                forecast = tasks.create_task(manager.get_price_forecast(1))
                await asyncio.sleep(0)
                pricer.get_price_forecast.assert_not_awaited()
                manager.begin_drain()
                done, _ = await asyncio.wait((forecast,), timeout=1)
                self.assertIn(forecast, done)
                with self.assertRaises(asyncio.CancelledError):
                    await forecast
            finally:
                release.set()
        await manager.wait_drained()
        await manager.close()

    async def test_pricer_caller_cancellation_leaves_active_transaction_owned(self) -> None:
        # Complete an admitted transaction and observe drain before authorizing close.
        started = asyncio.Event()
        release = asyncio.Event()
        cancelled = asyncio.Event()

        async def get_price() -> Price:
            """
            Hold provider access until the test releases the admitted request.
            """
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise
            return control_loop._NO_PRICE

        pricer = AsyncMock(get_price=AsyncMock(side_effect=get_price))
        manager = PowerPricerManager(pricer, pricer.close)
        self.addAsyncCleanup(manager.close)
        self.addCleanup(release.set)
        async with asyncio.timeout(2):
            caller = asyncio.create_task(manager.get_price())
            await started.wait()
            caller.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await caller
            self.assertFalse(cancelled.is_set())
            manager.begin_drain()
            await cancelled.wait()
            pricer.close.assert_not_awaited()
            release.set()
            await manager.wait_drained()
            pricer.close.assert_not_awaited()
            await manager.close()
        pricer.close.assert_awaited_once()

    async def test_pricer_close_handoff_can_be_retried_after_deadline(self) -> None:
        # Keep close authorization with the retirement registry after scheduling refusal.
        started = asyncio.Event()
        cancelled = asyncio.Event()
        release = asyncio.Event()

        async def get_price() -> Price:
            """
            Hold provider access through cancellation until the test releases it.
            """
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled.set()
                await release.wait()
                raise
            return control_loop._NO_PRICE

        pricer = AsyncMock(get_price=AsyncMock(side_effect=get_price))
        manager = PowerPricerManager(pricer, pricer.close)
        self.addAsyncCleanup(manager.close)
        self.addCleanup(release.set)
        schedule = Mock(side_effect=[RuntimeError('scheduler refused'), None])
        retirements = Drain(schedule)

        async with asyncio.timeout(2):
            caller = asyncio.create_task(manager.get_price())
            try:
                await started.wait()
                handle = retirements.drain(manager)
                with self.assertRaisesRegex(RuntimeError, 'scheduler refused'):
                    handle.schedule_close()

                retirements.cancel_cleanup()
                await cancelled.wait()
                pricer.close.assert_not_awaited()
                self.assertEqual(retirements.take_over_draining(), ())
                job, owner = schedule.call_args.args
                self.assertIs(owner, manager)
                handle.schedule_close()
                self.assertEqual(schedule.call_count, 2)
                pricer.close.assert_not_awaited()
                release.set()
                await job()
                with self.assertRaises(asyncio.CancelledError):
                    await caller
            finally:
                release.set()
                await asyncio.gather(caller, return_exceptions=True)
        pricer.close.assert_awaited_once()

    async def test_pricer_retirement_discards_late_result_before_closing_transport(self) -> None:
        # End the caller's wait while a cancelled delegate still uses its transport.
        started = asyncio.Event()
        cancelled = asyncio.Event()
        release = asyncio.Event()

        async def read_price() -> Price:
            """
            Return a price after handling cancellation and releasing access.
            """
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled.set()
                await release.wait()
            return control_loop._NO_PRICE

        pricer = AsyncMock(get_price=AsyncMock(side_effect=read_price))
        manager = PowerPricerManager(pricer, pricer.close)
        self.addAsyncCleanup(manager.close)
        self.addCleanup(release.set)

        async with asyncio.timeout(2):
            caller = asyncio.create_task(manager.get_price())
            await started.wait()
            manager.begin_drain()
            closing = asyncio.create_task(manager.close())
            try:
                with self.assertRaises(asyncio.CancelledError):
                    await caller
                await cancelled.wait()
                self.assertFalse(closing.done())
                pricer.close.assert_not_awaited()
            finally:
                release.set()
            await closing
        pricer.close.assert_awaited_once()

    def test_modbus_settings_validate_the_battery_reserve(self) -> None:
        for reserve in (True, False, -1, 101, float('nan'), float('inf'), -float('inf')):
            with self.subTest(reserve=reserve):
                with self.assertRaisesRegex(ValidationError, 'default_MinRsvPct'):
                    ModbusControllerConnection(address='192.0.2.1', default_MinRsvPct=reserve)
        for reserve in (0, 7.5, 100):
            with self.subTest(reserve=reserve):
                settings = ModbusControllerConnection(address='192.0.2.1', default_MinRsvPct=reserve)
                self.assertEqual(settings.default_MinRsvPct, reserve)

    def test_modbus_controller_rejects_an_invalid_reserve_before_using_modbus(self) -> None:
        modbus = Mock(spec=Modbus)
        for reserve in (-1, 101, float('nan'), float('inf'), -float('inf')):
            with self.subTest(reserve=reserve):
                with self.assertRaisesRegex(ValueError, 'default_MinRsvPct'):
                    ModbusPowerController(modbus, default_MinRsvPct=reserve)
        self.assertEqual(modbus.mock_calls, [])

    async def test_modbus_factory_reports_effective_configuration(self) -> None:
        defaults = ModbusControllerConnection(address='192.0.2.1')
        self.assertFalse(defaults.power_control_slaves)
        settings = ModbusControllerConnection(
            address='192.0.2.1, 192.0.2.2', power_control_slaves=True,
            default_MinRsvPct=9, default_WMaxLimPct_RvrtTms=15,
        )
        with (
            patch.object(ModbusConnection, 'connect', autospec=True, return_value=True) as connect,
            patch('solala.delegates.power_controller.modbus_power_controller.modbus._find_model_offsets',
                  return_value={}),
        ):
            controller = await control_loop._prepare_modbus(settings)
        self.assertEqual([entry.args[0].client.comm_params.host for entry in connect.await_args_list], [
            '192.0.2.1', '192.0.2.2',
        ])
        async with controller:
            info = controller.get_connection_info()
            self.assertEqual(info['master'], 'master')
            self.assertEqual(info['meter'], 'meter')
            self.assertEqual(info['slaves'], ['slave'])
            self.assertIs(info['power_control_slaves'], True)
            self.assertEqual(info['default_MinRsvPct'], 9)
            self.assertEqual(info['default_WMaxLimPct_RvrtTms'], 15)
            devices = json_dict(info['devices'])
            self.assertNotIn('mac_address', json_dict(devices['slave']))

    async def test_dummy_delegates_report_failure_configuration_without_exception_message(self) -> None:
        for factory, model, location in (
            (control_loop._prepare_dummy_controller, DummyControllerConnection, 'get_status'),
            (control_loop._prepare_dummy_consumer, DummyConsumerConnection, 'get_status'),
            (control_loop._prepare_dummy_pricer, DummyPricerConnection, 'get_price'),
            (control_loop._prepare_dummy_solar_forecaster, DummySolarForecasterConnection, 'get_forecast'),
        ):
            with self.subTest(factory=factory.__name__):
                settings = model.model_validate({'failure': {
                    'location': location,
                    'exception': {'type': 'RuntimeError', 'message': 'test-password'},
                    'probability': 0.5,
                    'sleep': 0.1,
                    'max_injections': 2,
                }})
                async with await factory(settings) as delegate:
                    self.assertEqual(delegate.get_connection_info()['failure'], {
                        'location': location,
                        'exception': {'type': 'RuntimeError'},
                        'probability': 0.5,
                        'sleep': 0.1,
                        'max_injections': 2,
                    })

    async def test_connect_wraps_and_logs_factory_failure(self) -> None:
        for connect, factory, settings in (
            (control_loop.connect_controller, '_prepare_dummy_controller', DummyControllerConnection()),
            (control_loop.connect_pricer, '_prepare_dummy_pricer', DummyPricerConnection()),
            (control_loop.connect_forecaster, '_prepare_dummy_solar_forecaster', DummySolarForecasterConnection()),
        ):
            with (
                self.subTest(factory=factory),
                patch.object(control_loop, factory, side_effect=RuntimeError('factory failed')),
                patch.object(control_loop.log, 'error') as error_log,
            ):
                with self.assertRaises(ControlLoopError):
                    await connect(settings)
                error_log.assert_called_once()
                self.assertIn('factory failed', error_log.call_args.args[0])

    async def test_controller_disconnect_logs_background_close_failure(self) -> None:
        # Keep the slot vacant when background controller close fails.
        state = control_loop._ControlState()
        delegate = AsyncMock()
        delegate.close.side_effect = RuntimeError('close failed')
        state.connections.controller_slot.set_occupant(state.manage_controller(delegate, None))
        with (
            patch.object(control_loop, '_CONTROL_STATE', state),
            patch('solala.runtime.resource_lifecycle.LOGGER') as logger,
        ):
            await control_loop.disconnect_controller()
            self.assertIsNone(state.connections.controller)
            control_loop.reach_configuration_cutoff()
            await control_loop.close_delegates()
            logger.error.assert_called_once_with(
                'power controller clean-up failed', exc_info=delegate.close.side_effect,
            )

    async def test_information_service_disconnect_keeps_slot_vacant_if_retired_close_fails(self) -> None:
        # Log information service clean-up failure independently of the applied slot change.
        for slot, name, disconnect, settings in (
            ('pricer', 'power pricer', control_loop.disconnect_pricer, DummyPricerConnection()),
            ('forecaster', 'solar forecaster', control_loop.disconnect_forecaster, DummySolarForecasterConnection()),
        ):
            state = control_loop._ControlState()
            service = AsyncMock()
            service.close.side_effect = RuntimeError('close failed')
            getattr(state.connections, f'{slot}_slot').set_occupant(getattr(state, f'manage_{slot}')(service))
            setattr(state.connections, f'{slot}_settings', settings)
            with (
                self.subTest(slot=slot),
                patch.object(control_loop, '_CONTROL_STATE', state),
                patch('solala.runtime.resource_lifecycle.LOGGER') as logger,
            ):
                await disconnect()
                self.assertIsNone(getattr(state.connections, slot))
                self.assertIsNone(getattr(state.connections, f'{slot}_settings'))
                self.assertEqual(state.configuration_revision, 1)
                control_loop.reach_configuration_cutoff()
                await control_loop.close_delegates()
                service.close.assert_awaited_once()
                logger.error.assert_called_once_with(f'{name} clean-up failed', exc_info=service.close.side_effect)

    async def test_information_service_disconnect_returns_before_background_close(self) -> None:
        # Report slot-disconnect after queueing the snapshot while clean-up is pending.
        for slot, name, disconnect, settings in (
            ('pricer', 'Power pricer', control_loop.disconnect_pricer, DummyPricerConnection()),
            ('forecaster', 'Solar forecaster', control_loop.disconnect_forecaster, DummySolarForecasterConnection()),
        ):
            state = control_loop._ControlState()
            state.settings_writer = SettingsWriter(self.enterContext(temporary_fixture_directory()) / 'settings.json')
            close_started = asyncio.Event()
            release_close = asyncio.Event()

            async def close() -> None:
                """
                Hold resource closure open until the test observes slot-disconnect.
                """
                close_started.set()
                await release_close.wait()

            delegate = Mock(close=AsyncMock(side_effect=close))
            getattr(state.connections, f'{slot}_slot').set_occupant(getattr(state, f'manage_{slot}')(delegate))
            setattr(state.connections, f'{slot}_settings', settings)
            with (
                self.subTest(slot=slot),
                patch.object(control_loop, '_CONTROL_STATE', state),
                patch.object(control_loop.log, 'info') as info_log,
                patch.object(control_loop, '_queue_settings_snapshot') as queue_snapshot,
            ):
                request = asyncio.create_task(disconnect())
                try:
                    await asyncio.wait_for(close_started.wait(), 2)
                    await asyncio.wait_for(asyncio.shield(request), 2)
                    self.assertIsNone(getattr(state.connections, slot))
                    self.assertEqual(state.configuration_revision, 1)
                    queue_snapshot.assert_called_once()
                    snapshot = queue_snapshot.call_args.args[1]
                    self.assertIsNone(getattr(snapshot, slot))
                    info_log.assert_called_once_with(f'{name} disconnected')
                    cleanup, = state.retired_service_closes
                    self.assertFalse(cleanup.done())
                finally:
                    release_close.set()
                    await asyncio.wait_for(request, 2)
                    control_loop.reach_configuration_cutoff()
                    await control_loop.close_delegates()

    async def test_disconnect_logs_when_already_disconnected(self) -> None:
        for disconnect in (
            control_loop.disconnect_controller,
            control_loop.disconnect_pricer,
            control_loop.disconnect_forecaster,
        ):
            with (
                self.subTest(disconnect=disconnect.__name__),
                patch.object(control_loop, '_CONTROL_STATE', control_loop._ControlState()),
                patch.object(control_loop, '_REGISTERS', autospec=True),
                patch.object(control_loop.log, 'info') as info_log,
            ):
                await disconnect()
                info_log.assert_called_once()
                self.assertIn('already disconnected', info_log.call_args.args[0])

    async def test_connect_and_disconnect_log_success(self) -> None:
        for name, connect, disconnect, settings in (
            ('controller', control_loop.connect_controller, control_loop.disconnect_controller,
             DummyControllerConnection()),
            ('pricer', control_loop.connect_pricer, control_loop.disconnect_pricer, DummyPricerConnection()),
            ('forecaster', control_loop.connect_forecaster, control_loop.disconnect_forecaster,
             DummySolarForecasterConnection()),
        ):
            state = control_loop._ControlState()
            with (
                self.subTest(delegate=name),
                patch.object(control_loop, '_CONTROL_STATE', state),
                patch.object(control_loop, '_REGISTERS', autospec=True),
                patch.object(control_loop.log, 'info') as info_log,
            ):
                await connect(settings)
                self.assertIsNotNone(getattr(state.connections, name))
                info_log.assert_called_once()
                self.assertIn('connection:', info_log.call_args.args[0])

                info_log.reset_mock()
                await disconnect()
                self.assertIsNone(getattr(state.connections, name))
                info_log.assert_called_once()
                self.assertTrue(info_log.call_args.args[0].endswith('disconnected'))
