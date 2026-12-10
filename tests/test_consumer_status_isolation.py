"""
Exercise consumer polling, discovery, and retirement independently by connection.
"""

import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch

from solala.control import control_loop
from solala.control.control_health import Severity
from solala.control.control_loop_error import ControlLoopError
from solala.control.delegate_slot import DelegateSlot
from solala.control.power_consumer_manager import PowerConsumerManager
from solala.delegates.power_consumer.consumer_status import ConsumerStatus
from solala.registers.bank_manager import BankManager
from solala.registers.register import ConstantRegister
from solala.registers.register_bank import EMPTY_REGISTER_BANK, RegisterBank
from solala.settings import DummyConsumerConnection


def _mock_consumer() -> AsyncMock:
    return AsyncMock(switch_register=ConstantRegister(False))


class ConsumerStatusIsolationTestCase(unittest.IsolatedAsyncioTestCase):
    """
    Verify that consumer reporting remains available after individual failures.
    """

    async def asyncSetUp(self) -> None:
        self.state = control_loop._ControlState()
        self.state_patch = patch.object(control_loop, '_CONTROL_STATE', self.state)
        self.state_patch.start()
        self.addCleanup(self.state_patch.stop)

    async def _connect_observed_consumer(self, name: str, delegate: AsyncMock) -> PowerConsumerManager:
        delegate.get_connection_info = Mock(return_value={})
        with (
            patch.object(control_loop, '_prepare_dummy_consumer', return_value=delegate),
            patch.object(control_loop, '_REGISTERS'),
            patch.object(control_loop, 'log_info'),
        ):
            await control_loop.connect_consumer(name, DummyConsumerConnection())
        manager = self.state.connections.consumers[name]
        self.addAsyncCleanup(self._close_observed_consumer, name, manager)
        return manager

    async def _close_observed_consumer(self, name: str, manager: PowerConsumerManager) -> None:
        """
        Clean up through the slot when the test left its manager installed.
        """
        if self.state.connections.consumers.get(name) is manager:
            await control_loop.disconnect_consumer(name)
        cleanup = tuple(self.state.retired_service_closes)
        if cleanup:
            await asyncio.wait(cleanup)

    def _install_consumer_fixture(self, name: str, manager: PowerConsumerManager) -> None:
        """
        Populate a test slot with an isolated worker or mock manager.
        """
        slot = DelegateSlot[PowerConsumerManager]()
        slot.set_occupant(manager)
        self.state.connections.consumer_slots[name] = slot

    async def test_pending_consumer_does_not_hide_successful_consumer_or_raise_alert(self) -> None:
        # Return published statuses while another consumer is waiting for its first value.
        expected = ConsumerStatus(on=True, power=120.0, voltage=240.0, current=0.5, accumulated_energy=None)
        working = Mock(spec=PowerConsumerManager)
        working.try_get_status.return_value = expected
        pending = Mock(spec=PowerConsumerManager)
        pending.try_get_status.return_value = None
        self._install_consumer_fixture('working', working)
        self._install_consumer_fixture('pending', pending)

        with patch.object(control_loop, 'log_error') as log_error:
            result = await control_loop.get_consumers_status()

        self.assertEqual(result, {'working': expected})
        working.try_get_status.assert_called_once()
        pending.try_get_status.assert_called_once()
        log_error.assert_not_called()
        self.assertEqual(self.state.health.get_issues(), ())

    async def test_status_and_discovery_start_in_acceptance_order(self) -> None:
        # Keep acceptance order and coalesce duplicate requests for each operation.
        status = ConsumerStatus(on=True, power=120.0, voltage=240.0, current=0.5, accumulated_energy=None)
        for discovery_first in (False, True):
            with self.subTest(discovery_first=discovery_first):
                delegate = _mock_consumer()
                delegate.get_status.return_value = status
                delegate.get_registers.return_value = EMPTY_REGISTER_BANK
                completed = asyncio.Event()
                manager = PowerConsumerManager(
                    consumer_name='meter', consumer=delegate,
                    on_status_complete=Mock(side_effect=lambda *_: completed.set() if discovery_first else None),
                    on_registers_complete=Mock(side_effect=lambda *_: None if discovery_first else completed.set()),
                )
                try:
                    first, second = (manager.try_get_status, manager.request_register_discovery)
                    if discovery_first:
                        first, second = second, first
                    first()
                    second()
                    first()
                    await asyncio.wait_for(completed.wait(), 1)
                    expected = ['get_registers', 'get_status'] if discovery_first else ['get_status', 'get_registers']
                    self.assertEqual([call[0] for call in delegate.mock_calls], expected)
                finally:
                    await manager.close()

    async def test_consumer_timeout_starts_when_demand_is_accepted(self) -> None:
        # Report discovery expiry while status is active and discard a late status.
        started = asyncio.Event()
        release = asyncio.Event()
        returned = asyncio.Event()
        report_status = Mock()
        report_registers = Mock()
        status = ConsumerStatus(on=True, power=120.0, voltage=240.0, current=0.5, accumulated_energy=None)
        delegate = _mock_consumer()

        async def read_status() -> ConsumerStatus:
            """
            Delay returning a consumer status until the request deadline passes.
            """
            started.set()
            await release.wait()
            returned.set()
            return status

        delegate.get_status.side_effect = read_status
        manager = PowerConsumerManager(
            consumer_name='meter', consumer=delegate, on_status_complete=report_status,
            on_registers_complete=report_registers, health=self.state.health,
        )
        self.addAsyncCleanup(manager.close)
        self.addCleanup(release.set)
        loop = asyncio.get_running_loop()
        real_time = loop.time
        offset = 0.0

        # The simulated clock advance also affects asyncio's callback timing.
        with (
            patch.object(loop, 'time', lambda: real_time() + offset),
            patch.object(loop, 'slow_callback_duration', float('inf')),
        ):
            self.assertIsNone(manager.try_get_status())
            await asyncio.wait_for(started.wait(), 1)
            manager.request_register_discovery()
            manager.request_register_discovery()
            offset = 6.0
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            self.assertCountEqual(
                [issue.message for issue in self.state.health.get_issues()],
                [
                    "power consumer 'meter' status: Request timed out during execution",
                    "power consumer 'meter' register discovery: Request timed out while queued",
                ],
            )
            self.assertTrue(all(issue.occurrences == 1 for issue in self.state.health.get_issues()))
            release.set()
            await asyncio.wait_for(returned.wait(), 1)
            self.assertIsNone(manager.try_get_status())
            report_status.assert_not_called()
            report_registers.assert_not_called()
            delegate.get_registers.assert_not_awaited()

    async def test_consumer_drops_status_returned_after_configuration_deadline(self) -> None:
        # Suppress publication and new discovery before the supervisor seals admission.
        started = asyncio.Event()
        release = asyncio.Event()
        returned = asyncio.Event()
        report = Mock()
        status = ConsumerStatus(on=True, power=120.0, voltage=240.0, current=0.5, accumulated_energy=None)
        delegate = _mock_consumer()

        async def read_status() -> ConsumerStatus:
            """
            Return telemetry after the deadline without inspecting the application.
            """
            started.set()
            await release.wait()
            returned.set()
            return status

        delegate.get_status.side_effect = read_status
        manager = PowerConsumerManager(
            consumer_name='meter', consumer=delegate, on_status_complete=report,
            on_registers_complete=Mock(), requests_allowed=self.state.delegate_requests_allowed,
        )
        self.addAsyncCleanup(manager.close)
        self.addCleanup(release.set)
        async with asyncio.timeout(2):
            self.assertIsNone(manager.try_get_status())
            await started.wait()
            self.state.configuration_deadline = asyncio.get_running_loop().time()
            self.assertFalse(self.state.configuration_closed)
            manager.request_register_discovery()
            release.set()
            await returned.wait()
            self.assertIsNone(manager.try_get_status())
        report.assert_not_called()
        delegate.get_registers.assert_not_awaited()

    async def test_cold_consumer_runs_no_io_until_a_client_requests_it(self) -> None:
        # Keep a consumer idle until a client asks for a status or discovery.
        delegate = _mock_consumer()
        delegate.get_registers.return_value = RegisterBank({})
        delegate.get_status.return_value = ConsumerStatus(
            on=True, power=120.0, voltage=240.0, current=0.5, accumulated_energy=None,
        )
        manager = PowerConsumerManager(
            consumer_name='meter',
            consumer=delegate,
            on_status_complete=lambda *_: None,
            on_registers_complete=lambda *_: None,
        )
        try:
            await asyncio.sleep(0)
            delegate.get_registers.assert_not_awaited()
            delegate.get_status.assert_not_awaited()

            self.assertIsNone(manager.try_get_status())
            self.assertIsNone(manager.discovered_registers)
            manager.request_register_discovery()
            await asyncio.sleep(0)
            self.assertEqual(manager.try_get_status(), delegate.get_status.return_value)
            self.assertIs(manager.discovered_registers, delegate.get_registers.return_value)
            manager.request_register_discovery()
            await asyncio.sleep(0)
            delegate.get_status.assert_awaited_once()
            delegate.get_registers.assert_awaited_once()
        finally:
            await manager.close()

    async def test_consumer_cancellation_propagates(self) -> None:
        # Do not interpret cancellation as an ordinary consumer failure.
        cancelled = Mock(spec=PowerConsumerManager)
        cancelled.try_get_status.side_effect = asyncio.CancelledError()
        self._install_consumer_fixture('cancelled', cancelled)

        with self.assertRaises(asyncio.CancelledError):
            await control_loop.get_consumers_status()

    async def test_bank_lookup_observes_discovery_without_requesting_it(self) -> None:
        # Leave register discovery idle when a client only reads the catalogue.
        old_delegate = _mock_consumer()
        old_delegate.get_registers.return_value = RegisterBank({'old': 1})
        new_delegate = _mock_consumer()
        new_delegate.get_registers.return_value = RegisterBank({'new': 2})
        old = PowerConsumerManager(
            consumer_name='meter',
            consumer=old_delegate,
            on_status_complete=lambda *_: None,
            on_registers_complete=lambda *_: None,
        )
        new = PowerConsumerManager(
            consumer_name='meter',
            consumer=new_delegate,
            on_status_complete=lambda *_: None,
            on_registers_complete=lambda *_: None,
        )
        registers = control_loop.RegisterManager(
            control_registers=EMPTY_REGISTER_BANK,
            get_power_status=control_loop.get_power_status,
            get_price_now=control_loop.get_price_now,
        )
        bank = BankManager()
        try:
            registers.publish_consumer_registers('meter', old, bank.open_connection('old meter'))
            self._install_consumer_fixture('meter', old)
            initial = registers.get_register_bank()
            await asyncio.sleep(0)
            old_delegate.get_registers.assert_not_awaited()
            self.assertIs(registers.get_register_bank(), initial)

            control_loop.request_consumer_register_discovery()
            await asyncio.sleep(0)
            discovered = registers.get_register_bank()
            self.assertIs(discovered['consumer/meter/old'], old_delegate.get_registers.return_value['old'])
            self.assertIs(registers.get_register_bank(), discovered)

            registers.publish_consumer_registers('meter', new, bank.open_connection('new meter'))
            self._install_consumer_fixture('meter', new)
            self.assertNotIn('consumer/meter/old', registers.get_register_bank())
            control_loop.request_consumer_register_discovery()
            await asyncio.sleep(0)
            replacement = registers.get_register_bank()
            self.assertIn('consumer/meter/new', replacement)
            self.assertNotIn('consumer/meter/old', replacement)
            self.assertIs(registers.get_register_bank(), replacement)
        finally:
            await asyncio.gather(old.close(), new.close())

    async def test_failed_reads_retry_only_on_new_demand(self) -> None:
        # Retry failed status reads and discovery when fresh demand arrives.
        delegate = _mock_consumer()
        status = ConsumerStatus(on=False, power=0.0, voltage=240.0, current=0.0, accumulated_energy=None)
        bank = RegisterBank({})
        delegate.get_status.side_effect = [ConnectionError('offline'), status]
        delegate.get_registers.side_effect = [ConnectionError('offline'), bank]
        manager = PowerConsumerManager(
            consumer_name='meter',
            consumer=delegate,
            on_status_complete=lambda *_: None,
            on_registers_complete=lambda *_: None,
        )
        try:
            self.assertIsNone(manager.try_get_status())
            manager.request_register_discovery()
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            delegate.get_status.assert_awaited_once()
            delegate.get_registers.assert_awaited_once()
            self.assertIsNone(manager.try_get_status())
            self.assertIsNone(manager.discovered_registers)
            manager.request_register_discovery()
            await asyncio.sleep(0)
            self.assertEqual(manager.try_get_status(), status)
            self.assertIs(manager.discovered_registers, bank)
        finally:
            await manager.close()

    async def test_consumer_failure_repetition_and_recovery(self) -> None:
        # Count completed attempts and log the first failure and subsequent recovery.
        expected = ConsumerStatus(on=True, power=120.0, voltage=240.0, current=0.5, accumulated_energy=None)
        started = asyncio.Event()
        release = asyncio.Event()
        consumer = _mock_consumer()

        async def slow_failure() -> ConsumerStatus:
            started.set()
            await release.wait()
            raise ConnectionError('offline')

        consumer.get_status.side_effect = slow_failure
        await self._connect_observed_consumer('meter', consumer)

        with (
            patch.object(control_loop, 'log_error') as log_error,
            patch.object(control_loop, 'log_info') as log_info,
        ):
            try:
                self.assertEqual(await control_loop.get_consumers_status(), {})
                await asyncio.wait_for(started.wait(), 1)
                for _ in range(3):
                    self.assertEqual(await control_loop.get_consumers_status(), {})
                self.assertEqual(self.state.health.get_issues(), ())
                log_error.assert_not_called()
            finally:
                release.set()
            await asyncio.sleep(0)
            issues = self.state.health.get_issues()
            self.assertEqual(len(issues), 1)
            self.assertEqual(issues[0].key, 'consumer_status:meter')
            self.assertEqual(issues[0].severity, Severity.CAUTION)
            self.assertEqual(issues[0].occurrences, 1)
            log_error.assert_called_once_with("Consumer 'meter' status unavailable: ConnectionError('offline')")

            for _ in range(3):
                self.assertEqual(await control_loop.get_consumers_status(), {})
            self.assertEqual(self.state.health.get_issues()[0].occurrences, 1)
            await asyncio.sleep(0)
            self.assertEqual(self.state.health.get_issues()[0].occurrences, 2)
            log_error.assert_called_once()

            consumer.get_status.side_effect = None
            consumer.get_status.return_value = expected
            self.assertEqual(await control_loop.get_consumers_status(), {})
            await asyncio.sleep(0)
            self.assertEqual(await control_loop.get_consumers_status(), {'meter': expected})
            self.assertEqual(self.state.health.get_issues(), ())
            log_info.assert_called_once_with("Consumer 'meter' status recovered")

    async def test_removed_consumer_clears_reporting_issue(self) -> None:
        # Removing a consumer must not leave an obsolete health issue.
        consumer = _mock_consumer()
        consumer.get_status.side_effect = ConnectionError('offline')
        consumer.get_registers.side_effect = ConnectionError('discovery failed')
        await self._connect_observed_consumer('meter', consumer)

        with (
            patch.object(control_loop, 'log_error') as log_error,
            patch.object(control_loop, 'log_info') as log_info,
        ):
            await control_loop.get_consumers_status()
            control_loop.request_consumer_register_discovery()
            await asyncio.sleep(0)
            self.assertEqual(
                {issue.key for issue in self.state.health.get_issues()},
                {'consumer_status:meter', 'consumer_registers:meter'},
            )
            log_error.assert_any_call("Consumer 'meter' registers unavailable: ConnectionError('discovery failed')")

            consumer.get_registers.side_effect = [RegisterBank({})]
            control_loop.request_consumer_register_discovery()
            await asyncio.sleep(0)
            self.assertEqual([issue.key for issue in self.state.health.get_issues()], ['consumer_status:meter'])
            log_info.assert_called_once_with("Consumer 'meter' registers recovered")

            with patch.object(control_loop, '_REGISTERS'):
                await control_loop.disconnect_consumer('meter')
        self.assertEqual(self.state.health.get_issues(), ())

    async def test_stalled_read_leaves_control_step_and_other_consumer_available(self) -> None:
        # Keep other consumers and control available while one read is blocked.
        started = asyncio.Event()
        release = asyncio.Event()
        expected = ConsumerStatus(on=False, power=0.0, voltage=240.0, current=0.0, accumulated_energy=None)

        async def stalled_status() -> ConsumerStatus:
            started.set()
            await release.wait()
            return expected

        stalled = _mock_consumer()
        stalled.get_status.side_effect = stalled_status
        healthy = _mock_consumer()
        healthy.get_status.return_value = expected
        healthy.get_registers.return_value = RegisterBank({'voltage': 240.0})
        stalled_manager = PowerConsumerManager(
            consumer_name='stalled',
            consumer=stalled,
            on_status_complete=lambda *_: None,
            on_registers_complete=lambda *_: None,
        )
        healthy_manager = PowerConsumerManager(
            consumer_name='healthy',
            consumer=healthy,
            on_status_complete=lambda *_: None,
            on_registers_complete=lambda *_: None,
        )
        self._install_consumer_fixture('stalled', stalled_manager)
        self._install_consumer_fixture('healthy', healthy_manager)
        with patch.object(control_loop, 'log_error'), patch.object(control_loop, 'log_info'):
            try:
                self.assertEqual(await control_loop.get_consumers_status(), {})
                await asyncio.wait_for(started.wait(), 1)
                self.assertIsNone(healthy_manager.discovered_registers)
                healthy_manager.request_register_discovery()
                await asyncio.sleep(0)
                async with asyncio.timeout(1):
                    async with control_loop._connections_state():
                        await control_loop._control_step(self.state)
                    self.assertEqual(await control_loop.get_consumers_status(), {'healthy': expected})
                self.assertIs(healthy_manager.discovered_registers, healthy.get_registers.return_value)
                stalled.get_status.assert_awaited_once()
            finally:
                release.set()
                await asyncio.gather(stalled_manager.close(), healthy_manager.close())
        stalled.close.assert_awaited_once()
        healthy.close.assert_awaited_once()

    async def test_consumer_requests_share_the_slot_until_the_queue_empties(self) -> None:
        # Queue reconnect behind a stalled disconnect and an ignored vacant disconnect.
        started = asyncio.Event()
        release = asyncio.Event()
        draining = asyncio.Event()
        config = DummyConsumerConnection()

        async def stalled_status() -> ConsumerStatus:
            """
            Raise a late read failure from a retired consumer.
            """
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()
            raise ConnectionError('late failure from retired consumer')

        old_delegate = _mock_consumer()
        old_delegate.get_status.side_effect = stalled_status
        new_delegate = _mock_consumer()
        new_delegate.get_connection_info = Mock(return_value={})
        old_manager = await self._connect_observed_consumer('meter', old_delegate)
        old_slot = self.state.connections.consumer_slots['meter']
        begin_drain = old_manager.begin_drain

        def observe_drain() -> None:
            begin_drain()
            draining.set()

        with (
            patch.object(old_manager, 'begin_drain', side_effect=observe_drain),
            patch.object(control_loop, '_prepare_dummy_consumer', return_value=new_delegate) as factory,
            patch.object(control_loop, '_REGISTERS'),
            patch.object(control_loop, 'log_info') as info_log,
            patch.object(control_loop, 'log_error') as error_log,
        ):
            self.assertIsNone(old_manager.try_get_status())
            await asyncio.wait_for(started.wait(), 1)
            revision = self.state.configuration_revision
            async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
                retirement = tasks.create_task(control_loop.disconnect_consumer('meter'))
                concurrent_disconnect = tasks.create_task(control_loop.disconnect_consumer('meter'))
                reconnect = tasks.create_task(control_loop.connect_consumer('meter', config))
                try:
                    await draining.wait()
                    async with control_loop._connections_state():
                        await control_loop._control_step(self.state)
                        self.assertNotIn('meter', self.state.connections.consumers)
                        self.assertIsNone(old_slot.occupant)
                        self.assertIsNone(old_slot.available_manager)
                        self.assertIsNone(old_manager.try_get_status())
                    done, _ = await asyncio.wait((retirement, concurrent_disconnect, reconnect), timeout=0.05)
                    self.assertFalse(done)
                    old_delegate.close.assert_not_awaited()
                    factory.assert_not_called()
                finally:
                    release.set()
            try:
                cleanup = tuple(self.state.retired_service_closes)
                if cleanup:
                    await asyncio.wait(cleanup)
                old_delegate.close.assert_awaited_once()
                self.assertEqual(self.state.health.get_issues(), ())
                self.assertEqual(
                    [call.args[0] for call in info_log.call_args_list],
                    [
                        "Power consumer 'meter' disconnected",
                        "Power consumer 'meter' is already disconnected",
                        "Power consumer 'meter' connection: {}",
                    ],
                )
                self.assertEqual(self.state.configuration_revision, revision + 2)
                replacement = self.state.connections.consumers['meter']
                self.assertIs(self.state.connections.consumer_slots['meter'], old_slot)
                self.assertIs(old_slot.available_manager, replacement)
                self.assertIsNot(replacement, old_manager)
                self.assertIsNone(replacement.try_get_status())
                await asyncio.sleep(0)
                new_delegate.get_status.assert_awaited_once()
                factory.assert_called_once()
                error_log.assert_not_called()
            finally:
                await control_loop.disconnect_consumer('meter')
        self.assertIs(self.state.connections.consumer_slots['meter'], old_slot)
        self.assertIsNone(old_slot.occupant)

    async def test_connect_to_an_occupied_consumer_slot_replaces_the_occupant(self) -> None:
        # Prepare the replacement while the old consumer is available, then vacate and install.
        original = _mock_consumer()
        manager = await self._connect_observed_consumer('Meter', original)
        self.addAsyncCleanup(control_loop.disconnect_consumer, 'Meter')
        slot = self.state.connections.consumer_slots['Meter']
        revision = self.state.configuration_revision
        replacement = _mock_consumer()
        replacement.get_connection_info = Mock(return_value={})
        config = DummyConsumerConnection(current=9)

        def prepare(_: DummyConsumerConnection) -> Mock:
            """
            Check that the old consumer remains available during preparation.
            """
            self.assertIs(slot.available_manager, manager)
            self.assertEqual(self.state.configuration_revision, revision)
            return replacement

        with patch.object(control_loop, '_prepare_dummy_consumer', side_effect=prepare):
            await control_loop.connect_consumer('Meter', config)
        cleanup = tuple(self.state.retired_service_closes)
        if cleanup:
            await asyncio.wait(cleanup)

        original.close.assert_awaited_once()
        replacement.close.assert_not_awaited()
        self.assertIsNot(slot.available_manager, manager)
        self.assertEqual(self.state.connections.consumers_settings['Meter'], config)
        self.assertEqual(self.state.configuration_revision, revision + 2)

    async def test_connect_failure_leaves_consumer_unregistered(self) -> None:
        # Keep a failed consumer connection out of the live register catalogue.
        config = DummyConsumerConnection()
        for failure_at in ('connection_info', 'registers'):
            with self.subTest(failure_at=failure_at):
                delegate = _mock_consumer()
                info = Mock(return_value={})
                delegate.get_connection_info = info
                update = Mock()
                if failure_at == 'connection_info':
                    info.side_effect = RuntimeError('connection info failed')
                else:
                    update.side_effect = RuntimeError('register update failed')
                with (
                    patch.object(control_loop, '_prepare_dummy_consumer', return_value=delegate),
                    patch.object(control_loop, '_REGISTERS', Mock(publish_consumer_registers=update)),
                    patch.object(control_loop, 'log_error') as error_log,
                ):
                    try:
                        tasks_before = asyncio.all_tasks()
                        with self.assertRaises(ControlLoopError):
                            await control_loop.connect_consumer('meter', config)
                        self.assertNotIn('meter', self.state.connections.consumers)
                        self.assertNotIn('meter', self.state.connections.consumers_settings)
                        delegate.close.assert_awaited_once()
                        if failure_at == 'registers':
                            _, _, register_connection = update.call_args.args
                            self.assertEqual(asyncio.all_tasks() - tasks_before, set())
                            self.assertFalse(register_connection.belongs_to(control_loop._BANK_MANAGER))
                        error_log.assert_called_once()
                        self.assertIn("could not connect power consumer 'meter'", error_log.call_args.args[0])
                    finally:
                        manager = self.state.connections.consumers.get('meter')
                        if manager is not None:
                            await manager.close()
                            async with control_loop._connections_state():
                                self.state.reset_consumer('meter', None, None)

    async def test_disconnect_unknown_name_during_shutdown_is_ignored(self) -> None:
        # Log an unknown-name disconnect even after configuration has closed.
        self.state.shutdown_requested = True
        self.state.configuration_closed = True
        revision = self.state.configuration_revision

        with patch.object(control_loop, 'log_info') as info_log:
            await control_loop.disconnect_consumer('unused')

        info_log.assert_called_once_with("Power consumer 'unused' is already disconnected")
        self.assertNotIn('unused', self.state.connections.consumer_slots)
        self.assertEqual(self.state.configuration_revision, revision)

    async def test_disconnect_logs_already_disconnected_and_failed_close(self) -> None:
        # Report an ignored disconnect and observe a later transport close failure.
        with patch.object(control_loop, 'log_info') as info_log:
            await control_loop.disconnect_consumer('meter')
        info_log.assert_called_once_with("Power consumer 'meter' is already disconnected")
        self.assertNotIn('meter', self.state.connections.consumer_slots)

        delegate = _mock_consumer()
        delegate.close.side_effect = RuntimeError('close failed')
        async with control_loop._connections_state():
            manager = PowerConsumerManager(
                consumer_name='meter',
                consumer=delegate,
                on_status_complete=lambda *_: None,
                on_registers_complete=lambda *_: None,
            )
            register_connection = control_loop._BANK_MANAGER.open_connection('meter')
            manager.bind_retirement(register_connection)
            self.state.reset_consumer('meter', manager, DummyConsumerConnection())
        with (
            patch.object(control_loop, '_REGISTERS'),
            patch('solala.runtime.resource_lifecycle.LOGGER') as logger,
        ):
            await control_loop.disconnect_consumer('meter')
            self.assertNotIn('meter', self.state.connections.consumers)
            cleanup = tuple(self.state.retired_service_closes)
            if cleanup:
                await asyncio.wait(cleanup)
        logger.error.assert_called_once_with(
            "power consumer 'meter' clean-up failed", exc_info=delegate.close.side_effect,
        )
