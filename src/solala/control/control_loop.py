"""
Coordinate device control, delegate lifecycles, and settings persistence.

Lock acquisition order: connections -> control -> cache.
"""

import asyncio
import json
import math
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime, UTC, date
from functools import partial
from logging import INFO
from pathlib import Path
from threading import Lock
from typing import Any

from pymodbus.client import AsyncModbusTcpClient

from solala.constants import Constants, GUI_TIMESTAMP_FORMAT
from solala.control import configuration
from solala.control.control_health import ControlHealth, HealthIssue, Severity
from solala.control.control_loop_error import ConfigurationDeadlineExpired, ControlLoopError
from solala.control.control_mode import ControlMode
from solala.control.control_register import build_control_registers
from solala.control.control_settings import ControlSettings, ControlUpdate
from solala.control.delegate_slot import DelegatePublicist, DelegateSlot, PreparedDelegateConnection
from solala.control.drain import Drain, DrainHandle
from solala.control.drainable import Drainable
from solala.control.power_consumer_manager import PowerConsumerManager
from solala.control.power_controller_manager import PowerControllerManager
from solala.control.power_pricer_manager import PowerPricerManager
from solala.control.register_manager import CatalogueClosed, RegisterManager, POWER, PRICE, CONTROL
from solala.control.resolve_addresses import ResolvedAddress, resolve_addresses
from solala.control.solar_forecaster_manager import SolarForecasterManager
from solala.delegates.power_consumer.dummy_power_consumer.dummy_power_consumer import DummyPowerConsumer
from solala.delegates.power_consumer.matter_power_consumer.matter_power_consumer import MatterPowerConsumer
from solala.delegates.power_consumer.power_consumer import PowerConsumer, ConsumerStatus
from solala.delegates.power_consumer.tesla_wall_connector.tesla_wall_connector import TeslaWallConnector
from solala.delegates.power_consumer.tuya_cloud_power_consumer.tuya_cloud_power_consumer import TuyaCloudPowerConsumer
from solala.delegates.power_consumer.tuya_local_power_consumer.tuya_local_power_consumer import TuyaLocalPowerConsumer
from solala.delegates.power_controller.dummy_power_controller.dummy_power_controller import DummyPowerController
from solala.delegates.power_controller.modbus_power_controller.modbus import Modbus, ModbusDevice
from solala.delegates.power_controller.modbus_power_controller.modbus_power_controller import ModbusPowerController
from solala.delegates.power_controller.modbus_power_controller.modbus_register_access import ModbusConnection
from solala.delegates.power_controller.power_controller import PowerController
from solala.delegates.power_controller.power_controller import PowerStatus
from solala.delegates.power_pricer.amber_power_pricer.amber_power_pricer import AmberPowerPricer
from solala.delegates.power_pricer.dummy_power_pricer.dummy_power_pricer import DummyPowerPricer
from solala.delegates.power_pricer.power_pricer import PossibleDemandWindow, PowerPricer
from solala.delegates.power_pricer.price import Price
from solala.delegates.solar_forecaster.dummy_solar_forecaster.dummy_solar_forecaster import DummySolarForecaster
from solala.delegates.solar_forecaster.open_meteo_forecaster.open_meteo_forecaster import OpenMeteoForecaster
from solala.delegates.solar_forecaster.solar_forecaster import SolarForecaster, DailySolarForecast
from solala.logger import LOGGER
from solala.modes.modes import (
    BatteryCommand, BatteryMode, FixedLimitInverterMode, InverterCommand, InverterMode,
)
from solala.policies.policy import NOCHANGE, Policy
from solala.registers.bank_manager import BankManager as _BankManager
from solala.registers.bank_manager import ManagedRegisterConnection as _RegisterConnection
from solala.registers.errors import RegisterValueUnavailable
from solala.registers.register_bank import RegisterBank, EMPTY_REGISTER_BANK
from solala.registers.register_bank_access import RegisterBankAccess
from solala.registers.types import RegisterValue
from solala.runtime.request_deadline import RequestTimeout
from solala.settings import (
    Settings, AmberPricerConnection, ModbusControllerConnection, TeslaWallConnectorConnection,
    ControllerConnection, PricerConnection, ConsumerConnection, DummyControllerConnection, DummyPricerConnection,
    DummyConsumerConnection, ForecasterConnection, OpenMeteoConnection, DummySolarForecasterConnection,
    TuyaCloudConnection, TuyaLocalConnection, MatterConnection, codec
)
from solala.settings.persistence import SettingsWriter
from solala.utils.async_rlock import require_locks_held
from solala.utils.change_listener import ChangeListener, dispatch_change, schedule_change_listener
from solala.utils.json_extras import JSONDict, JSONValue
from solala.utils.lifecycle_cache import LifecycleCache, LifecycleReturn, error, interim, read_cache_for_refresh, valid
from solala.utils.ordered_async_rlock import OrderedAsyncRLock
from solala.utils.string_extras import split_addresses
from solala.utils.time_extras import now, DateKey
from solala.utils.type_extras import check_num

_MIN_DATE = datetime.min.replace(tzinfo=UTC)
_NO_POWER = PowerStatus(
    state_of_charge=0,
    power_limit=0,
    grid_power=0,
    solar_power=0,
    battery_power=0,
    house_power=0,
    accumulated_grid_energy_export=0,
    accumulated_grid_energy_import=0,
    accumulated_solar_energy=0,
    accumulated_battery_energy_charge=0,
    accumulated_battery_energy_discharge=0,
)
_NO_PRICE = Price(
    start_time=_MIN_DATE,
    end_time=_MIN_DATE,
    renewables=0,
    buy_price=0,
    feed_in_price=0,
    is_estimate=True,
)
_DISCONNECTED: JSONDict = {'connection': 'disconnected'}
_NO_SOLAR_FORECAST = DailySolarForecast([])
_NO_REGISTERS: RegisterBank = EMPTY_REGISTER_BANK
_RUN_OWNERSHIP_LOCK = Lock()


@dataclass
class _PrevControl:
    """
    Track the previous request and outcomes of control commands.

    Attributes:
        controller: Controller associated with the tracked state.
        control_mode: Last completed step's requested modes, policies, and parameters.
            A failed command leaves the requested mode available for future policy evaluation.
        battery_commanded_mode: Last successful battery command, or UNKNOWN
            after a failure; not independently verified hardware state.
        inverter_commanded_mode: Last successful inverter command, or UNKNOWN
            after a failure; not independently verified hardware state.
        failed_battery_mode: Battery request with an uncertain command outcome.
        failed_inverter_mode: Inverter ENABLE request with an uncertain command outcome.
    """
    controller: PowerController | None = None
    control_mode: ControlMode = field(default_factory=ControlMode)
    battery_commanded_mode: BatteryMode | None = None
    inverter_commanded_mode: InverterMode | None = None
    failed_battery_mode: BatteryMode | None = None
    failed_inverter_mode: InverterMode | None = None

    def reset(self, controller: PowerController | None) -> None:
        """
        Reset tracked modes and policies when the controller changes.

        Args:
            controller: Controller associated with the new tracking state.
        """
        self.controller = controller
        self.battery_commanded_mode = None
        self.inverter_commanded_mode = None
        self.failed_battery_mode = None
        self.failed_inverter_mode = None
        self.control_mode.battery_mode = None
        self.control_mode.inverter_mode = None
        self.control_mode.battery_policy = 'IDLE'
        self.control_mode.inverter_policy = 'IDLE'


class _PriceCache(LifecycleCache[Price]):
    """
    Cache the current price until it needs refreshing.
    """

    def __init__(self) -> None:
        """
        Initialise the current price cache with the price settlement retry interval.
        """
        super().__init__(
            _get_price_now,
            log_error=log_error,
            log_info=log_info,
            old=Constants.PRICE_OLD.total_seconds(),
            retry=Constants.PRICE_SETTLE_CHECK.total_seconds(),
            default=_NO_PRICE,
        )


class _PriceForecastCache(LifecycleCache[Sequence[Price]]):
    """
    Cache forecast prices for policy and operator reads.
    """

    def __init__(self) -> None:
        """
        Initialise the price forecast cache with its refresh and expiry intervals.
        """
        super().__init__(
            _get_price_forecast,
            log_error=log_error,
            log_info=log_info,
            retry=Constants.PRICE_FORECAST_RETRY.total_seconds(),
            young=Constants.PRICE_FORECAST_YOUNG.total_seconds(),
            old=Constants.PRICE_FORECAST_OLD.total_seconds(),
            default=(),
        )


class _DemandWindowCache(LifecycleCache[PossibleDemandWindow]):
    """
    Cache the demand window for a single day.
    """

    def __init__(self, day: date) -> None:
        """
        Initialise the demand window cache for the requested day.

        Args:
            day: Local date covered by the demand window.
        """
        super().__init__(
            partial(_get_demand_window, day),
            log_error=log_error,
            log_info=log_info,
            retry=Constants.PRICE_DEMAND_WINDOW_RETRY.total_seconds(),
            young=Constants.PRICE_DEMAND_WINDOW_YOUNG.total_seconds(),
            old=Constants.PRICE_DEMAND_WINDOW_OLD.total_seconds(),
            default=None,
        )


class _SolarForecastCache(LifecycleCache[DailySolarForecast]):
    """
    Cache the solar forecast for a single day.
    """

    def __init__(self, day: date) -> None:
        """
        Initialise the solar forecast cache for the requested day.

        Args:
            day: Local date covered by the solar forecast.
        """
        super().__init__(
            partial(_get_solar_forecast, day),
            log_error=log_error,
            log_info=log_info,
            retry=Constants.SOLAR_FORECAST_RETRY.total_seconds(),
            young=Constants.SOLAR_FORECAST_YOUNG.total_seconds(),
            old=Constants.SOLAR_FORECAST_OLD.total_seconds(),
            default=_NO_SOLAR_FORECAST,
        )


@dataclass
class _ConnectionsState:
    """
    Group connection state under the connections lock.

    Connection delegates, settings, and reporting information share one owner.
    """
    lock: OrderedAsyncRLock = field(default_factory=lambda: OrderedAsyncRLock(10))

    controller_slot: DelegateSlot[PowerControllerManager] = field(default_factory=DelegateSlot)
    pricer_slot: DelegateSlot[PowerPricerManager] = field(default_factory=DelegateSlot)
    forecaster_slot: DelegateSlot[SolarForecasterManager] = field(default_factory=DelegateSlot)
    consumer_slots: dict[str, DelegateSlot[PowerConsumerManager]] = field(default_factory=dict)

    # Keep track of the settings used to connect to the solar power system.
    controller_settings: ControllerConnection | None = None
    pricer_settings: PricerConnection | None = None
    forecaster_settings: ForecasterConnection | None = None
    consumers_settings: dict[str, ConsumerConnection] = field(default_factory=dict)

    @property
    def controller(self) -> PowerController | None:
        """
        Return the controller held by the slot for configuration or reporting.
        """
        manager = self.controller_slot.occupant
        return None if manager is None else manager.delegate

    @property
    def retiring_controller(self) -> DrainHandle | None:
        """
        Return the controller slot's active retirement, if any.
        """
        return self.controller_slot.retirement

    @property
    def pricer(self) -> PowerPricerManager | None:
        """
        Return the manager held by the pricer slot.
        """
        return self.pricer_slot.occupant

    @property
    def forecaster(self) -> SolarForecasterManager | None:
        """
        Return the manager held by the forecaster slot.
        """
        return self.forecaster_slot.occupant

    @property
    def consumers(self) -> dict[str, PowerConsumerManager]:
        """
        Return the managers held by the occupied consumer slots.
        """
        return {name: manager for name, slot in self.consumer_slots.items() if (manager := slot.occupant) is not None}

    @property
    def controller_connection_info(self) -> JSONDict:
        """
        Return controller connection details or the disconnected status.
        """
        controller = self.controller
        return _DISCONNECTED if controller is None else controller.get_connection_info()

    @property
    def pricer_connection_info(self) -> JSONDict:
        """
        Return pricer connection details or the disconnected status.
        """
        pricer = self.pricer
        return _DISCONNECTED if pricer is None else pricer.get_connection_info()

    @property
    def forecaster_connection_info(self) -> JSONDict:
        """
        Return forecaster connection details or the disconnected status.
        """
        forecaster = self.forecaster
        return _DISCONNECTED if forecaster is None else forecaster.get_connection_info()

    @property
    def consumers_connection_info(self) -> dict[str, JSONDict]:
        """
        Return connection details keyed by registered consumer name.
        """
        return {
            name: consumer.get_connection_info()
            for name, consumer in self.consumers.items()
        }


@dataclass
class _CacheState:
    """
    Group cached readings under the cache lock.

    Own cached power readings and price, demand, and solar forecasts.
    """
    lock: OrderedAsyncRLock = field(default_factory=lambda: OrderedAsyncRLock(30))

    # Caches of status components.
    last_power: PowerStatus = field(default_factory=lambda: _NO_POWER)
    last_power_valid: bool = False
    price_cache: _PriceCache = field(default_factory=_PriceCache)
    demand_window_cache: dict[DateKey, _DemandWindowCache] = field(default_factory=dict)
    price_forecast_cache: _PriceForecastCache = field(default_factory=_PriceForecastCache)
    solar_forecast_cache: dict[DateKey, _SolarForecastCache] = field(default_factory=dict)


@dataclass
class _SlotRequest:
    """
    Record a queued or active slot request for caller and shutdown cancellation.

    A request becomes ready when preparation succeeds or a disconnect starts.
    Only ready requests are eligible to finish during ordinary shutdown.
    """
    slot: DelegateSlot[Any]
    ready: bool = False


@dataclass
class _ControlState:
    """
    Hold delegate connections, cached readings, control settings, and loop state.

    Mutable connection, control, and cache fields use their dedicated locks.
    """
    connections: _ConnectionsState = field(default_factory=_ConnectionsState)
    control: ControlSettings = field(init=False)
    prev_control: _PrevControl = field(default_factory=_PrevControl)
    cache: _CacheState = field(default_factory=_CacheState)
    settings_writer: SettingsWriter = field(default_factory=SettingsWriter)
    configuration_revision: int = 0
    health: ControlHealth = field(default_factory=lambda: ControlHealth(log_event=_log_health_event))

    # Listener lists are used on the same asyncio event loop; synchronous updates and snapshots need no lock.
    control_listeners: list[ChangeListener] = field(default_factory=list)
    delegate_publicist: DelegatePublicist = field(default_factory=DelegatePublicist)

    # Internal control loop tracking variables.
    control_loop_running: bool = True
    active_control_step: asyncio.Future[None] | None = None
    retired_service_closes: set[asyncio.Task[None]] = field(default_factory=set)
    delegate_drain: Drain = field(init=False)
    delegate_cleanup: asyncio.Task[None] | None = None
    delegate_cleanup_expired: asyncio.Event = field(default_factory=asyncio.Event)
    shutdown_requested: bool = False
    request_shutdown: Callable[[], None] | None = None
    configuration_closed: bool = False
    configuration_deadline: float | None = None
    configuration_cutoff: asyncio.Future[None] | None = None
    startup_pending: bool = False
    configuration_changes: dict[asyncio.Task[Any], asyncio.Future[None]] = field(default_factory=dict)
    slot_requests: dict[asyncio.Task[None], _SlotRequest] = field(default_factory=dict)
    queued_configuration: set[asyncio.Task[Any]] = field(default_factory=set)
    deferred_policy_updates: set[asyncio.Task[Any]] = field(default_factory=set)
    policy_update_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    controller_replacement_settled: asyncio.Event = field(default_factory=asyncio.Event)
    # Whether startup restored saved settings, once ready for its checkpoint.
    startup_restored: bool | None = None
    control_changed: asyncio.Event = field(default_factory=asyncio.Event)
    iteration_start: datetime = field(default_factory=now)  # used for control-loop scheduling
    last_control_step: datetime = field(default_factory=now)  # last completed control-step attempt

    def __post_init__(self) -> None:
        """
        Bind policy and parameter changes to the control loop's configuration update.
        """
        self.controller_replacement_settled.set()
        self.control = ControlSettings(
            persist_change=partial(_configuration_update, self),
            on_update=lambda mode: log_info(f'Control: {json.dumps(mode.to_json())}'),
            changed=self.control_changed,
        )
        self.delegate_drain = Drain(self._schedule_delegate_cleanup)

    def read_believed_modes(self) -> tuple[BatteryMode | None, InverterMode | None]:
        """
        Read the believed modes for the available power controller in one event-loop turn.

        Report UNKNOWN for both devices when the available slot and last
        completed control step refer to different controllers.
        """
        previous = self.prev_control
        manager = self.connections.controller_slot.available_manager
        if manager is None or manager.delegate is not previous.controller:
            return None, None
        return previous.battery_commanded_mode, previous.inverter_commanded_mode

    def _schedule_delegate_cleanup(self, job: Callable[[], Awaitable[None]], manager: Drainable) -> None:
        """
        Track an accepted delegate close and subsequent slot detachment.

        Drain gives the manager authority to close. Observe the manager's outcome
        before acquiring configuration locks for any remaining slot detachment.
        Report close and detachment failures independently.
        """

        async def run() -> None:
            """
            Observe close before clearing a slot still occupied by the retired manager.
            """
            try:
                await job()
            except Exception as err:
                _log_connection_outcome(f'Failed to clean up retired delegate: {err!r}', failed=True)
            finally:
                try:
                    await self._detach_closed_delegate(manager)
                except Exception as err:
                    _log_connection_outcome(f'Failed to detach retired delegate slot: {err!r}', failed=True)

        work = run()
        try:
            task = asyncio.create_task(work)
        except BaseException:
            work.close()
            raise
        self.retired_service_closes.add(task)
        task.add_done_callback(self.retired_service_closes.discard)

    def set_controller_slot(
            self,
            manager: PowerControllerManager | None,
            settings: ControllerConnection | None,
    ) -> None:
        """
        Set or clear the power controller slot and invalidate cached power.

        The caller must hold the connections, control settings and cache locks.
        Slot replacement and slot disconnect reset the current policies and
        requested modes through ControlSettings. Clear the retired controller's
        completed-step state in the same update so measurements cannot combine
        those outcomes with the replacement's telemetry. When the slot is vacant,
        connecting a controller leaves the current battery and inverter policies in effect.
        The configuration update caller takes and queues the settings snapshot
        under the same locks. Shutdown clean-up can clear the slot without a
        snapshot.

        Args:
            manager: Prepared manager to install, or None to clear the slot.
            settings: Connection settings for the delegate, or None when clearing the slot.

        Raises:
            RuntimeError: If the current task does not hold all three locks.
        """
        require_locks_held(self.connections.lock, self.control.lock, self.cache.lock)
        assert (manager is None) == (settings is None)
        if self.connections.controller is not None:
            self.control.reset_for_controller_change()
            self.prev_control.reset(None)

        self.connections.controller_slot.set_occupant(manager)
        self.connections.controller_settings = settings

        self.cache.last_power = _NO_POWER
        self.cache.last_power_valid = False

    def set_pricer_slot(
            self,
            manager: PowerPricerManager | None,
            settings: PricerConnection | None,
    ) -> tuple[asyncio.Task[None], ...]:
        """
        Set or clear the power pricer slot and invalidate cached prices and demand information.

        The caller must hold the connections and cache locks. This invalidates
        the price, price forecast and demand window caches without suspension.

        Args:
            manager: Prepared manager to install, or None to clear the slot.
            settings: Connection settings for the delegate, or None when clearing the slot.

        Returns:
            Retired refreshes for the caller to drain after the configuration
            update queues its snapshot.

        Raises:
            RuntimeError: If the current task does not hold both locks.
        """
        require_locks_held(self.connections.lock, self.cache.lock)
        assert (manager is None) == (settings is None)
        if manager is not None:
            _REGISTERS.invalidate_price_status()
        elif self.connections.pricer is not None:
            if _REGISTERS.catalogue_open:
                try:
                    _REGISTERS.invalidate_price_status()
                except Exception as err:
                    _REGISTERS.discard_price_status()
                    log_error(f'Failed to publish refreshed price status registers: {err!r}')
            else:
                _REGISTERS.discard_price_status()
        self.connections.pricer_slot.set_occupant(manager)
        self.connections.pricer_settings = settings

        caches = (self.cache.price_cache, self.cache.price_forecast_cache, *self.cache.demand_window_cache.values())
        refreshes = tuple(cache.detach_refresh() if manager is None else cache.invalidate_now() for cache in caches)
        self.cache.demand_window_cache.clear()
        return tuple(task for task in refreshes if task is not None)

    def set_forecaster_slot(
            self,
            manager: SolarForecasterManager | None,
            settings: ForecasterConnection | None,
    ) -> tuple[asyncio.Task[None], ...]:
        """
        Set or clear the solar forecaster slot and invalidate cached forecasts.

        The caller must hold the connections and cache locks.

        Args:
            manager: Prepared manager to install, or None to clear the slot.
            settings: Connection settings for the delegate, or None when clearing the slot.

        Returns:
            Retired refreshes to drain after the configuration update queues its snapshot.

        Raises:
            RuntimeError: If the current task does not hold both locks.
        """
        require_locks_held(self.connections.lock, self.cache.lock)
        assert (manager is None) == (settings is None)
        self.connections.forecaster_slot.set_occupant(manager)
        self.connections.forecaster_settings = settings

        refreshes = tuple(
            cache.detach_refresh() if manager is None else cache.invalidate_now()
            for cache in self.cache.solar_forecast_cache.values()
        )
        self.cache.solar_forecast_cache.clear()
        return tuple(task for task in refreshes if task is not None)

    def reset_consumer(
            self,
            consumer_name: str,
            consumer: PowerConsumerManager | None,
            settings: ConsumerConnection | None,
            *,
            keep_settings: bool = False,
    ) -> None:
        """
        Register a consumer or clear its active connection and health state.

        The caller must hold the connections lock and bind any replacement
        manager to its managed register connection before installing it.

        Args:
            consumer_name: Name of the consumer slot.
            consumer: Replacement manager, or None to remove the active consumer.
            settings: Connection settings for the replacement, or None on removal.
            keep_settings: Preserve the configured connection when removing the consumer.
        """
        require_locks_held(self.connections.lock)
        if consumer is None:
            assert settings is None
            slot = self.connections.consumer_slots.get(consumer_name)
            if slot is not None:
                slot.set_occupant(None)
            if not keep_settings:
                self.connections.consumers_settings.pop(consumer_name, None)
        else:
            assert settings is not None
            slot = self.connections.consumer_slots.get(consumer_name)
            if slot is None:
                slot = DelegateSlot[PowerConsumerManager]()
                self.connections.consumer_slots[consumer_name] = slot
            slot.set_occupant(consumer)
            self.connections.consumers_settings[consumer_name] = settings
        self.health.report_success(f'consumer_status:{consumer_name}')
        self.health.report_success(f'consumer_registers:{consumer_name}')

    def delegate_requests_allowed(self) -> bool:
        """
        Check delegate transaction admission and result delivery for this run.
        """
        if self.configuration_closed:
            return False
        deadline = self.configuration_deadline
        return deadline is None or asyncio.get_running_loop().time() < deadline

    def manage_controller(
            self,
            controller: PowerController,
            register_connection: _RegisterConnection | None,
    ) -> PowerControllerManager:
        """
        Bind one controller to its managed register connection and transport close.

        For a published controller, supply the same connection used to
        publish the controller's register definitions.
        """
        return PowerControllerManager(
            controller, register_connection, lambda: controller.close(),
            requests_allowed=self.delegate_requests_allowed, health=self.health,
        )

    def manage_pricer(self, pricer: PowerPricer) -> PowerPricerManager:
        """
        Bind one pricer to its cache refreshes and slot-specific close.
        """

        return PowerPricerManager(
            pricer, lambda: pricer.close(), requests_allowed=self.delegate_requests_allowed, health=self.health,
        )

    def manage_forecaster(self, forecaster: SolarForecaster) -> SolarForecasterManager:
        """
        Bind one forecaster to its cache refreshes and slot-specific close.
        """

        return SolarForecasterManager(
            forecaster, lambda: forecaster.close(), requests_allowed=self.delegate_requests_allowed, health=self.health,
        )

    async def _detach_closed_delegate(self, manager: Drainable) -> None:
        """
        Clear a retiring slot left occupied when shutdown took over its close.

        The clean-up job calls this after observing the delegate close. Ordinary
        slot changes already commit a vacancy. Select a slot by manager identity
        and repeat that check under the locks before clearing it.
        """
        connections = self.connections
        if connections.controller_slot.occupant is manager:
            retirement = connections.controller_slot.retirement
            assert retirement is not None
            await self._detach_retiring_slot(
                connections.controller_slot, manager, partial(_finish_controller_retirement, self, retirement),
                (connections.lock, self.control.lock, self.cache.lock),
            )
        elif connections.pricer_slot.occupant is manager:
            await self._detach_retiring_slot(
                connections.pricer_slot, manager, partial(self.set_pricer_slot, None, None),
                (connections.lock, self.cache.lock),
            )
        elif connections.forecaster_slot.occupant is manager:
            await self._detach_retiring_slot(
                connections.forecaster_slot, manager, partial(self.set_forecaster_slot, None, None),
                (connections.lock, self.cache.lock),
            )
        else:
            for name, slot in connections.consumer_slots.items():
                if slot.occupant is manager:
                    await self._detach_retiring_slot(
                        slot, manager, partial(_vacate_consumer, self, name), (connections.lock,),
                    )
                    break

    async def _detach_retiring_slot[Manager: Drainable](
            self,
            slot: DelegateSlot[Manager],
            manager: Drainable,
            clear_slot: Callable[[], object],
            locks: tuple[OrderedAsyncRLock, ...],
    ) -> None:
        """
        Clear the slot under its configuration locks if the manager still occupies it.

        The control package retains the enclosing job past the clean-up deadline
        if slot detachment is still waiting for the locks.
        """
        changed = False
        try:
            async with AsyncExitStack() as stack:
                for lock in locks:
                    await stack.enter_async_context(lock)
                if slot.occupant is manager:
                    try:
                        clear_slot()
                    finally:
                        changed = slot.occupant is not manager
        finally:
            if changed:
                self.delegate_publicist.notify_change()

    def report_consumer_status(self, name: str, manager: PowerConsumerManager, read_error: Exception | None) -> None:
        """
        Report a status read for the current consumer.
        """
        if self.connections.consumers.get(name) is manager:
            self._report_consumer_health(name, 'status', read_error)

    def report_consumer_registers(self, name: str, manager: PowerConsumerManager, read_error: Exception | None) -> None:
        """
        Report register discovery and publish a successfully discovered bank.
        """
        if self.connections.consumers.get(name) is manager:
            self._report_consumer_health(name, 'registers', read_error)
            if read_error is None:
                _REGISTERS.refresh_catalogue()

    def _report_consumer_health(self, name: str, label: str, read_error: Exception | None) -> None:
        """
        Update the health entry for a read completed by the current consumer.
        """
        key = f'consumer_{label}:{name}'
        if read_error is None:
            self.health.report_success(key, log_message=f'Consumer {name!r} {label} recovered')
        else:
            message = f'Consumer {name!r} {label} unavailable'
            self.health.report_failure(key, Severity.CAUTION, message, log_message=f'{message}: {read_error!r}')


_LOG_SRC = '[control loop] '  # prefix for log messages

# ============================================================================
#  Public control loop functions
# ============================================================================
____PUBLIC = None


def log_debug(message: str) -> None:
    """
    Log a debug message from the control loop.
    """
    LOGGER.debug(f'{_LOG_SRC}{message}')


def log_info(message: str) -> None:
    """
    Log an informational message from the control loop.
    """
    LOGGER.info(f'{_LOG_SRC}{message}')


def log_warn(message: str) -> None:
    """
    Log a warning from the control loop.
    """
    LOGGER.warning(f'{_LOG_SRC}{message}')


def log_error(message: str) -> None:
    """
    Log an error from the control loop.
    """
    LOGGER.error(f'{_LOG_SRC}{message}')


def log_exception(message: str) -> None:
    """
    Should only be used when handling an exception.
    """
    LOGGER.exception(f'{_LOG_SRC}{message}')


def get_control_health() -> tuple[Severity, tuple[HealthIssue, ...]]:
    """
    Read the control loop's operational health for the master alarm.

    This synchronous accessor returns reports already collected on the control
    event loop. The alarm reads heartbeat freshness separately.

    Returns:
        Current highest severity and immutable issue snapshots.
    """
    return _CONTROL_STATE.health.snapshot()


async def control_loop(
        settings_path: Path | str | None = None,
        settings: Settings | None = None,
        force_settings: bool = False,
        *,
        ready: asyncio.Event | None = None,
) -> None:
    """
    Run Solala control without HTTP or a database service.

    The runtime supervisor applies settings and closes delegates on exit.
    Call exit_control_loop() on the same event loop to request shutdown.

    Args:
        settings_path: Path to the saved control settings file.
        settings: Supplied settings used when saved settings are unavailable or overridden.
        force_settings: Whether supplied settings override saved settings.
        ready: Event to set after the startup checkpoint.
    """
    from solala.runtime.supervisor import RuntimeSupervisor

    runtime = RuntimeSupervisor()
    runtime.start(settings_path, settings, force_settings, ready=ready)
    await runtime.wait()


def loop_check_overdue() -> float:
    """
    The control loop is expected to complete a step every `Constants.LOOP_TIME` seconds.
    Return the number of seconds past the next expected completion, i.e.
    `max(0, now - (last_control_step + Constants.LOOP_TIME))`.

    Returns:
        The number of seconds the loop check is overdue (a small number if running normally).
    """
    # The timestamp is updated on the same event loop; no lock is needed.
    return max(
        0,
        now().timestamp() - (_CONTROL_STATE.last_control_step.timestamp() + Constants.LOOP_TIME.total_seconds()),
    )


def exit_control_loop() -> None:
    """
    Request shutdown of the current run on the control event loop.
    """
    request_shutdown = _CONTROL_STATE.request_shutdown
    if request_shutdown is not None:
        request_shutdown()


def close_shutdown_admission(*, configuration_deadline: float | None) -> tuple[asyncio.Future[None], ...]:
    """
    Close admission and return the configuration changes eligible to finish.

    Args:
        configuration_deadline: Absolute event-loop time when eligible changes
            must stop. Pass None when sealing configuration in the same call stack.
    """
    state = _CONTROL_STATE
    if not state.shutdown_requested:
        state.configuration_deadline = configuration_deadline
        if configuration_deadline is not None:
            _REGISTERS.set_configuration_deadline(configuration_deadline)
        state.shutdown_requested = True
        deferred_policy_updates = state.deferred_policy_updates
        if state.controller_replacement_settled.is_set():
            # A policy update already in its configuration turn retains ordinary shutdown admission.
            deferred_policy_updates = deferred_policy_updates.difference(state.configuration_changes)
        for task in state.queued_configuration | deferred_policy_updates:
            if not task.cancelling():
                task.cancel()
        for task, request in state.slot_requests.items():
            if not request.ready and not task.cancelling():
                task.cancel()
    state.control_loop_running = False
    state.control_changed.set()
    return _shutdown_configuration_work(state)


def prepare_run(request_shutdown: Callable[[], None]) -> None:
    """
    Close mutation admission and route control-loop exit to the supervisor.

    Admit only one runtime supervisor per process, including across event loops.
    Give a run on a different event loop fresh control state and register
    access once the previous run has released ownership and finished delegate
    clean-up. Check accepted close jobs even if the previous batch has ended.

    Args:
        request_shutdown: Callback for requesting shutdown on the owning event loop.
    """
    global _CONTROL_STATE, _BANK_MANAGER, _REGISTERS
    with _RUN_OWNERSHIP_LOCK:
        state = _CONTROL_STATE
        if state.request_shutdown is not None or (state.delegate_cleanup is not None and not state.delegate_cleanup.done()):
            raise RuntimeError('Solala control already has a runtime supervisor')
        if state.configuration_closed and (
                state.delegate_drain.has_pending or any(not job.done() for job in state.retired_service_closes)
        ):
            raise RuntimeError('Previous delegate clean-up is still running')
        loop = asyncio.get_running_loop()
        previous_cutoff = state.configuration_cutoff
        if previous_cutoff is not None and previous_cutoff.get_loop() is not loop:
            state = _ControlState()
            bank_manager = _BankManager(accept_writes=_accept_register_writes)
            registers = _make_register_manager(state)
            _CONTROL_STATE, _BANK_MANAGER, _REGISTERS = state, bank_manager, registers
        state.shutdown_requested = False
        state.delegate_cleanup_expired = asyncio.Event()
        state.configuration_closed = False
        state.configuration_deadline = None
        state.configuration_cutoff = loop.create_future()
        state.startup_pending = True
        state.startup_restored = None
        state.control_changed = state.control.reset_wakeup()
        state.control_loop_running = True
        _REGISTERS.resume_catalogue_rebuilds()
        state.request_shutdown = request_shutdown


def release_run() -> None:
    """
    Release the shutdown callback after the supervisor's control tasks finish.
    """
    with _RUN_OWNERSHIP_LOCK:
        _CONTROL_STATE.request_shutdown = None


async def initialize_control() -> None:
    """
    Initialise IDLE policies and UNKNOWN modes before starting the control loop.
    """
    state = _CONTROL_STATE
    async with state.control.lock:
        _require_before_cutoff(state)
        state.control.reset_for_controller_change()
        state.prev_control.reset(None)


async def apply_startup_settings(settings_path: Path | None, settings: Settings | None, force_settings: bool) -> None:
    """
    Apply settings with startup admission after the control loop starts.

    Args:
        settings_path: Saved settings location, if configured.
        settings: Supplied settings, if available.
        force_settings: Prefer supplied settings when available.
    """
    token = _STARTUP_CONFIGURATION.set(True)
    try:
        await _configure_startup(settings_path, settings, force_settings)
    finally:
        _STARTUP_CONFIGURATION.reset(token)


def reach_configuration_cutoff() -> None:
    """
    Stop configuration updates and catalogue rebuilds, and cancel pending changes.
    """
    close_shutdown_admission(configuration_deadline=None)
    state = _CONTROL_STATE
    if state.configuration_closed:
        return
    state.configuration_closed = True
    _REGISTERS.stop_catalogue_rebuilds()
    if state.configuration_cutoff is not None and not state.configuration_cutoff.done():
        state.configuration_cutoff.set_result(None)
    state.settings_writer.seal()
    state.startup_restored = None
    for task in state.configuration_changes:
        if not task.cancelling():
            task.cancel()
    for task in state.slot_requests:
        if not task.cancelling():
            task.cancel()
    _retire_shutdown_delegates(state)


async def close_delegates() -> None:
    """
    Retire and close delegates without waiting for settings persistence.
    """
    assert _CONTROL_STATE.configuration_closed
    await asyncio.shield(_start_delegate_cleanup())


def cancel_delegate_cleanup() -> None:
    """
    Apply the shared clean-up deadline while preserving delegate retirements.

    Call after the configuration cut-off. Retry unfinished handoffs before
    the supervisor stops waiting. Remember expiry for any later retry and
    observe failures from the accepted delegate clean-up.
    """
    state = _CONTROL_STATE
    if state.delegate_cleanup_expired.is_set():
        return
    state.delegate_cleanup_expired.set()
    _retire_shutdown_delegates(state)
    cleanup = state.delegate_cleanup
    if cleanup is not None and not cleanup.done():
        cleanup.add_done_callback(_report_late_delegate_cleanup)


async def drain_shutdown_settings() -> None:
    """
    Wait for accepted settings saves independently of delegate clean-up.

    The supervisor seals the writer at the configuration cut-off before
    starting the final drain.
    """
    await _CONTROL_STATE.settings_writer.drain()


async def complete_startup_checkpoint() -> None:
    """
    Complete the startup checkpoint after the database startup attempt.

    The caller must wait for the startup settings attempt. Enable persistence
    with the startup source's keep or discard rule, then clear the startup
    admission gate in the same event-loop turn. If cut-off has cleared the
    startup source, leave the writer sealed.
    """
    state = _CONTROL_STATE
    restored = state.startup_restored
    if restored is None:
        return
    _require_before_cutoff(state)
    if restored:
        state.settings_writer.discard_pending_startup_snapshot()
    state.settings_writer.enable_persistence()
    state.startup_restored = None
    state.startup_pending = False


def active_control_step() -> asyncio.Future[None] | None:
    """
    Return a completion signal for a control step in progress, if any.
    """
    return _CONTROL_STATE.active_control_step


async def configure_from_settings(settings: Settings) -> None:
    """
    Apply the selected startup settings by configuration element.

    Attempt each delegate independently. Validate and apply policy parameters
    together, then attempt each device policy separately if validation succeeds.
    A failed element leaves earlier successful elements in effect.
    """
    if settings.controller is not None:
        await _apply_startup_element('power controller', partial(connect_controller, settings.controller))
    if settings.pricer is not None:
        await _apply_startup_element('power pricer', partial(connect_pricer, settings.pricer))
    for name, connection in (settings.consumers or {}).items():
        await _apply_startup_element(f'power consumer {name!r}', partial(connect_consumer, name, connection))
    if settings.forecaster is not None:
        await _apply_startup_element('solar forecaster', partial(connect_forecaster, settings.forecaster))

    control = get_control_settings()
    parameters = ControlUpdate(
        fixed_limit_pct=settings.fixed_limit_pct,
        disable_export_price_threshold=settings.disable_export_price_threshold,
        enable_export_price_threshold=settings.enable_export_price_threshold,
        start_charge_price_threshold=settings.start_charge_price_threshold,
        stop_charge_price_threshold=settings.stop_charge_price_threshold,
    )
    if not await _apply_startup_element('policy parameters', partial(control.restore, parameters)):
        return
    if settings.battery_portfolio is not None:
        battery_policy = ControlUpdate(battery_policy=settings.battery_portfolio.selected)
        await _apply_startup_element('battery policy', partial(control.restore, battery_policy))
    if settings.inverter_portfolio is not None:
        inverter_policy = ControlUpdate(inverter_policy=settings.inverter_portfolio.selected)
        await _apply_startup_element('inverter policy', partial(control.restore, inverter_policy))


async def get_settings() -> Settings:
    """
    Take a settings snapshot under the connections lock for a programmatic caller.

    Returns:
        A detached description of the current configuration. Connection
        settings can contain credentials.
    """
    async with _connections_state():
        return _take_settings_snapshot(_CONTROL_STATE, consumers=None)


async def add_control_listener(listener: ChangeListener) -> None:
    """
    Register a control listener for completed control steps.

    Args:
        listener: Listener to register. A repeated registration moves it to the end.
    """
    try:
        _CONTROL_STATE.control_listeners.remove(listener)
    except ValueError:
        pass
    _CONTROL_STATE.control_listeners.append(listener)


async def remove_control_listener(listener: ChangeListener) -> None:
    """
    Unregister a control listener if present.

    Args:
        listener: Listener to unregister.
    """
    try:
        _CONTROL_STATE.control_listeners.remove(listener)
    except ValueError:
        pass


async def add_slot_listener(listener: ChangeListener) -> None:
    """
    Register for changes to any delegate slot in the current control run.
    """
    _CONTROL_STATE.delegate_publicist.add_listener(listener)


async def remove_slot_listener(listener: ChangeListener) -> None:
    """
    Remove a slot listener from the current delegate publicist.
    """
    _CONTROL_STATE.delegate_publicist.remove_listener(listener)


def get_control_settings() -> ControlSettings:
    """
    Return the service that accepts control updates for the running loop.
    """
    return _CONTROL_STATE.control


async def get_control_mode() -> ControlMode:
    """
    Return a snapshot of the control loop's current modes, policies, and parameters.

    Each active automatic policy supplies the mode from the last completed step
    if that step used the same policy. Manual modes and automatic policies
    awaiting a matching step use the reported settings. The modes describe the
    loop's control decisions.
    """
    state = _CONTROL_STATE
    current = await state.control.status_snapshot()
    previous = state.prev_control
    completed = previous.control_mode
    if not current.battery_policy.startswith('MANUAL(') and current.battery_policy == completed.battery_policy:
        current.battery_mode = (
            None if completed.battery_mode == previous.failed_battery_mode else completed.battery_mode
        )
    if not current.inverter_policy.startswith('MANUAL(') and current.inverter_policy == completed.inverter_policy:
        current.inverter_mode = (
            None if completed.inverter_mode == previous.failed_inverter_mode else completed.inverter_mode
        )
    return current


async def completed_control_mode() -> tuple[object | None, ControlMode]:
    """
    Return the controller generation and last reported command outcomes.
    """
    async with _connections_state() as connections:
        previous = _CONTROL_STATE.prev_control
        result = previous.control_mode.copy()
        result.battery_mode = previous.battery_commanded_mode
        result.inverter_mode = previous.inverter_commanded_mode
        return connections.controller, result


async def get_control_status() -> ControlMode:
    """
    Capture the operator's current settings and the believed modes for status reporting.
    """
    state = _CONTROL_STATE
    async with state.control.lock:
        status = state.control.copy_requested_control()
        status.battery_mode, status.inverter_mode = state.read_believed_modes()
        return status


def get_health_reporter() -> ControlHealth:
    """
    Return the shared reporter for services composed alongside control.
    """
    return _CONTROL_STATE.health


async def get_measured_power_status() -> PowerStatus | None:
    """
    Read power telemetry and distinguish unavailable data from real zero readings.
    """
    power = await get_power_status()
    return None if power is _NO_POWER else power


async def get_power_status() -> PowerStatus:
    """
    Get the power status.
    If a valid cached power status exists, it is returned.
    Otherwise, the status is obtained from the power controller and cached.

    Returns:
        The current cached status, or the default status if no controller is connected.
    """
    async with _connections_state() as connections:
        async with _cache_state() as cache:
            if cache.last_power_valid and connections.retiring_controller is None:
                return cache.last_power

            manager = connections.controller_slot.available_manager
            if manager is None:
                cache.last_power = _NO_POWER
                _CONTROL_STATE.health.report_failure(
                    'power_status', Severity.CAUTION, 'Power status unavailable: controller disconnected',
                    log_message='Power update not available. Error: power controller not connected',
                )
            else:
                try:
                    status = await manager.get_status()
                except RequestTimeout:
                    cache.last_power = _NO_POWER
                except Exception:
                    cache.last_power = _NO_POWER
                    _CONTROL_STATE.health.report_failure(
                        'power_status', Severity.CAUTION, 'Power status could not be read',
                        log_message='Power status update failed', traceback=True,
                    )
                else:
                    cache.last_power = status
                    cache.last_power_valid = True
                    _CONTROL_STATE.health.report_success(
                        'power_status', log_message='Power status recovered after previous failure',
                    )
            return cache.last_power


def get_register_bank() -> RegisterBank:
    """
    Return the current immutable mapping of known registers.

    Register values are obtained separately and may change or become
    unavailable after the bank is returned.

    Subsequent calls to this function may return a different register
    bank when delegates change or publish newly discovered registers.
    """
    return _REGISTERS.get_register_bank()


def get_register_bank_access() -> RegisterBankAccess:
    """
    Return managed register access without rebuilding the catalogue after the cut-off.
    """
    _REGISTERS.refresh_catalogue()
    return _BANK_MANAGER


def request_consumer_register_discovery() -> None:
    """
    Request missing register definitions from active consumer managers.
    """
    for consumer in _CONTROL_STATE.connections.consumers.values():
        consumer.request_register_discovery()


async def get_price_now() -> Price:
    """
    Return a price covering the current time or report it as unavailable.
    """
    if _CONTROL_STATE.connections.pricer is None:
        raise RegisterValueUnavailable('Current price unavailable: no power pricer is connected')
    price = await _CONTROL_STATE.cache.price_cache()
    if (
            price.start_time.utcoffset() is None
            or price.end_time.utcoffset() is None
            or not price.start_time.astimezone(UTC) <= now().astimezone(UTC) < price.end_time.astimezone(UTC)
    ):
        raise RegisterValueUnavailable('Current price unavailable: no observation covers the current time')
    return price


async def get_price_now_no_estimate(max_tries: int = 10) -> Price:
    """
    Wait for a current actual price within the price settlement retry budget.

    Retry an estimate or an unavailable price while a power pricer is available.
    The measurement source handles a final estimate or an unavailable price.

    Args:
        max_tries: Settlement limit with one initial read and up to `max_tries - 2` retries.

    Returns:
        A current price, which may be an estimate if no further retry is possible.

    Raises:
        RegisterValueUnavailable: The current price is unavailable and no further retry is possible.
    """
    connections = _CONTROL_STATE.connections
    for _ in range(max_tries - 2):
        try:
            price = await get_price_now()
        except RegisterValueUnavailable:
            if connections.pricer_slot.available_manager is None:
                raise
        else:
            if not price.is_estimate or connections.pricer_slot.available_manager is None:
                # The loop stops when it gets an actual price
                # or when a power pricer is no longer available for another read.
                return price
        await asyncio.sleep(Constants.PRICE_SETTLE_CHECK.total_seconds())
    return await get_price_now()


async def get_demand_window(day: date) -> PossibleDemandWindow:
    """
    Get the demand window for the given day.

    Returns None if the demand window is not active on the given day.
    """
    async with _cache_state() as cache:
        key = DateKey(day.year, day.month, day.day)
        demand_window_cache: _DemandWindowCache | None = cache.demand_window_cache.get(key)
        if demand_window_cache is None:
            demand_window_cache: _DemandWindowCache = _DemandWindowCache(day)
            cache.demand_window_cache[key] = demand_window_cache
        demand_window_cache: _DemandWindowCache
    return await demand_window_cache()  # defers to _get_demand_window


async def get_price_forecast() -> Sequence[Price]:
    """
    Get the forecast prices from the power pricer.

    Get the 30-minute price forecasts, in ascending order of time from now.
    Nominally this will return `Constants.PRICE_FORECAST_DURATION * 2` prices
    but may be less (or zero) if there is an error.

    Errors will be logged but should not raise an exception.
    """
    prices: Sequence[Price] = await _CONTROL_STATE.cache.price_forecast_cache()  # defers to _get_price_forecast()

    # A race condition or error may mean that the first forecast is already in the past.
    while len(prices) > 0 and prices[0].end_time < now():
        log_info(f'Price forecast contains old data: {prices[0]}')
        prices = prices[1:]

    return prices[:_needed_forecasts()]


async def get_consumers_status() -> dict[str, ConsumerStatus]:
    """
    Request consumer status and return the readings available immediately.

    Returns:
        A mapping from consumer names to their available status readings.
    """
    async with _connections_state() as connections:
        return {
            name: status
            for name, consumer in connections.consumers.items()
            if (status := consumer.try_get_status()) is not None
        }


async def get_connection_info() -> JSONDict:
    """
    Get connection information for the configured system delegates.

    Returns:
        A JSON-compatible dictionary of connection information.
    """
    async with _connections_state() as connections:
        result: dict[str, JSONValue] = {
            'controller': connections.controller_connection_info,
            'pricer': connections.pricer_connection_info,
            'forecaster': connections.forecaster_connection_info,
        }
        if len(connections.consumers) > 0:
            result['consumers'] = connections.consumers_connection_info
        return result


async def get_delegate_slot_snapshot() -> JSONDict:
    """
    Read current delegate slot state and redacted connection info under the connections lock.
    """
    async with _connections_state() as connections:
        return {
            'controller': connections.controller_slot.snapshot(),
            'pricer': connections.pricer_slot.snapshot(),
            'forecaster': connections.forecaster_slot.snapshot(),
            'consumers': {name: slot.snapshot() for name, slot in connections.consumer_slots.items()},
        }


async def get_status() -> JSONDict:
    """
    Take a snapshot of the current overall status, as a JSON dictionary.
    """
    async with asyncio.TaskGroup() as group:
        control = group.create_task(get_control_status())
        power = group.create_task(get_power_status())
        price = group.create_task(_get_price_status())
        consumers = group.create_task(get_consumers_status())

    power_status = power.result()
    consumers_status = consumers.result()
    power_json: JSONDict = power_status.to_json()
    if len(consumers_status) > 0:
        power_json: dict[str, JSONValue] = dict(power_json)
        power_json['consumer'] = {
            consumer: status.to_json()
            for consumer, status in consumers_status.items()
        }
        total = sum(check_num(consumer.power) for consumer in consumers_status.values())
        house_power = power_status.house_power
        power_json['consumer_total'] = total
        power_json['consumer_remaining'] = house_power - total

    return {
        CONTROL: control.result().to_json(),
        POWER: power_json,
        PRICE: price.result(),
    }


async def _get_price_status() -> JSONDict:
    """
    Render current pricing or report unavailability alongside the rest of status.
    """
    try:
        price = await read_cache_for_refresh(get_price_now, 'Current-price cache was invalidated during status refresh')
    except RegisterValueUnavailable:
        return {'status': 'unavailable'}
    return price.to_json(datetime_format=GUI_TIMESTAMP_FORMAT, include_time=False)


async def get_solar_forecast(day: date) -> DailySolarForecast:
    """
    Get the daily forecast for solar power, for the given date.
    """
    async with _cache_state() as cache:
        key = DateKey(day.year, day.month, day.day)
        solar_forecast_cache: _SolarForecastCache | None = cache.solar_forecast_cache.get(key)
        if solar_forecast_cache is None:
            solar_forecast_cache: _SolarForecastCache = _SolarForecastCache(day)
            cache.solar_forecast_cache[key] = solar_forecast_cache
        solar_forecast_cache: _SolarForecastCache
    return await solar_forecast_cache()  # defers to _get_solar_forecast


async def connect_controller(controller_connection: ControllerConnection) -> None:
    """
    Connect or replace the power controller using the given settings.
    """
    state = _CONTROL_STATE
    await _change_slot(
        state,
        state.connections.controller_slot,
        'power controller',
        'connect',
        partial(_prepare_controller_change, state, controller_connection),
    )


async def disconnect_controller() -> None:
    """
    Retire the power controller and commit its slot vacancy.
    """
    state = _CONTROL_STATE
    await _change_slot(
        state, state.connections.controller_slot, 'power controller', 'disconnect',
        partial(_prepare_controller_change, state, None),
    )


async def connect_pricer(pricer_connection: PricerConnection) -> None:
    """
    Connect or replace the power pricer using the supplied connection settings.
    """
    state = _CONTROL_STATE
    await _change_slot(
        state, state.connections.pricer_slot, 'power pricer', 'connect',
        partial(_prepare_pricer_change, state, pricer_connection),
    )


async def disconnect_pricer() -> None:
    """
    Retire the power pricer and commit its slot vacancy.
    """
    state = _CONTROL_STATE
    await _change_slot(
        state, state.connections.pricer_slot, 'power pricer', 'disconnect',
        partial(_prepare_pricer_change, state, None),
    )


async def connect_consumer(name: str, consumer_connection: ConsumerConnection) -> None:
    """
    Connect or replace the power consumer in the slot for name.
    """
    state = _CONTROL_STATE
    slot = _get_consumer_slot(state, name)
    await _change_slot(
        state, slot, f'power consumer {name!r}', 'connect',
        partial(_prepare_consumer_change, state, name, consumer_connection),
    )


async def disconnect_consumer(name: str) -> None:
    """
    Retire the power consumer in the slot for name and commit its vacancy.
    """
    state = _CONTROL_STATE
    slot = state.connections.consumer_slots.get(name)
    if slot is None:
        _disconnect_requested_on_vacant_slot(f'Power consumer {name!r}')
    else:
        await _change_slot(
            state, slot, f'Power consumer {name!r}', 'disconnect',
            partial(_prepare_consumer_change, state, name, None),
        )


async def connect_forecaster(forecaster_connection: ForecasterConnection) -> None:
    """
    Connect or replace the solar forecaster using the supplied connection settings.
    """
    state = _CONTROL_STATE
    await _change_slot(
        state, state.connections.forecaster_slot, 'solar forecaster', 'connect',
        partial(_prepare_forecaster_change, state, forecaster_connection),
    )


async def disconnect_forecaster() -> None:
    """
    Retire the solar forecaster and commit its slot vacancy.
    """
    state = _CONTROL_STATE
    await _change_slot(
        state, state.connections.forecaster_slot, 'solar forecaster', 'disconnect',
        partial(_prepare_forecaster_change, state, None),
    )


# ============================================================================
#  Private control loop functions (support)
# ============================================================================
____PRIVATE = None

type _SlotCommit = Callable[[], Awaitable[DrainHandle | None]]
type _SlotPreparation = Callable[[AsyncExitStack], Awaitable[tuple[str | None, _SlotCommit, _SlotCommit]]]

_STARTUP_CONFIGURATION: ContextVar[bool] = ContextVar('startup_configuration', default=False)


def _get_consumer_slot(state: _ControlState, name: str) -> DelegateSlot[PowerConsumerManager]:
    """
    Return the persistent slot for name, creating a vacant slot on first connect.
    """
    slots = state.connections.consumer_slots
    slot = slots.get(name)
    if slot is None:
        slot = DelegateSlot[PowerConsumerManager]()
        slots[name] = slot
        state.delegate_publicist.notify_change()
    return slot


def _log_health_event(level: int, message: str, traceback: bool) -> None:
    """
    Forward a health diagnostic to the application's log.
    """
    if level == INFO:
        log_info(message)
    elif traceback:
        log_exception(message)
    else:
        log_error(message)


async def _apply_startup_element(name: str, apply: Callable[[], Awaitable[None]]) -> bool:
    """
    Attempt one startup configuration element and report whether it succeeded.

    The operation owns validation and clean-up of its own element. Log failures
    without logging settings values. A preparation cancelled by first shutdown
    admission can leave later startup policy settings eligible before cut-off.
    """
    try:
        await apply()
    except ConfigurationDeadlineExpired:
        raise
    except asyncio.CancelledError:
        # Shutdown may interrupt a startup delegate preparation while the
        # remaining non-resource settings still qualify for the checkpoint.
        task = asyncio.current_task()
        assert task is not None
        state = _CONTROL_STATE
        if not state.shutdown_requested or state.configuration_closed or task.cancelling():
            raise
        return False
    except Exception as exception:
        _log_connection_outcome(f'Startup {name} failed ({type(exception).__name__})', failed=True)
        return False
    return True


def _publish_register_bank(
        bank: RegisterBank,
        owners: Mapping[str, _RegisterConnection],
        check_publication: Callable[[], None],
) -> None:
    """
    Publish the catalogue with each device register's managed connection.

    Ordinary retirement discards outgoing definitions before publication can
    run again. Shutdown stops catalogue rebuilds before retiring delegates.

    Args:
        bank: Register definitions for the replacement catalogue.
        owners: Managed connections that own delegate register entries.
        check_publication: Admission check for the final catalogue publication.
    """
    _BANK_MANAGER.publish(bank, owners=owners, check_publication=check_publication)


async def _get_price_now() -> LifecycleReturn[Price]:
    """
    Refresh current pricing for the available pricer and discard a replaced pricer's result.
    """
    manager = _CONTROL_STATE.connections.pricer_slot.available_manager
    if manager is None:
        return error('Price update not available. Error: power pricer not connected')

    try:
        price: Price = await manager.get_price()
    except RequestTimeout as timeout:
        return error(str(timeout), log=False)
    except Exception as err:
        return error(f'Price update not available. {err!r}')

    if manager is not _CONTROL_STATE.connections.pricer:
        # The pricer got changed, abandon the update
        # The issue will be corrected naturally when next polled.
        return error('Price update not available. Error: power pricer changed')

    note = ' (estimate)' if price.is_estimate else ''
    log_info(f'Updated current price: {price.buy_price} {price.feed_in_price} {note}')

    if price.is_estimate:
        return interim(price, expires_at=price.end_time)
    else:
        return valid(price, refresh_at=price.end_time, expires_at=price.end_time)


async def _get_demand_window(day: date) -> LifecycleReturn[PossibleDemandWindow]:
    """
    Retrieve and cache the selected day's demand window for the current pricer.
    """
    manager = _CONTROL_STATE.connections.pricer_slot.available_manager
    if manager is None:
        return error('Demand window not available. Error: power pricer not connected')

    try:
        demand_window = await manager.get_demand_window(day)
    except RequestTimeout as timeout:
        return error(str(timeout), log=False)
    except Exception as err:
        return error(f'Demand window not available. Error: {err!r}')

    if manager is not _CONTROL_STATE.connections.pricer:
        # The pricer got changed, abandon the update
        # The issue will be corrected naturally when next polled.
        return error('Demand window not available. Error: power pricer changed')

    log_info(f'Updated price demand window: day = {day.strftime('%Y-%m-%d')}')
    return valid(demand_window)


async def _get_price_forecast() -> LifecycleReturn[Sequence[Price]]:
    """
    Refresh the current pricer's forecast and return the result to its lifecycle cache.
    """
    manager = _CONTROL_STATE.connections.pricer_slot.available_manager
    if manager is None:
        return error('Price forecast not available. Error: power pricer not connected')

    try:
        # Plus one to account for possible race condition
        prices: list[Price] = await manager.get_price_forecast(_needed_forecasts() + 1)
        log_info('Price forecast updated')
    except RequestTimeout as timeout:
        return error(str(timeout), log=False)
    except Exception as err:
        return error(f'Price forecast not available. Error: {err!r}')

    if manager is not _CONTROL_STATE.connections.pricer:
        # The pricer got changed, abandon the update
        # The issue will be corrected naturally when next polled.
        return error('Price forecast not available. Error: power pricer changed')

    if len(prices) == 0:
        return error('Price forecast not available. Error: power pricer returned no prices')

    log_info('Updated price forecast')
    return valid(prices, refresh_at=prices[0].end_time)


def _needed_forecasts() -> int:
    """
    How many 30-minute forecasts are needed to cover PRICE_FORECAST_DURATION.
    """
    return int(math.ceil(Constants.PRICE_FORECAST_DURATION.total_seconds() / 60 / 30))


async def _get_solar_forecast(day: date) -> LifecycleReturn[DailySolarForecast]:
    """
    Fetch a daily solar forecast from the current forecaster for the cache.

    Return a failed cache result if the slot is vacant, the fetch fails, or
    the forecaster changes before the fetch completes.
    """
    manager = _CONTROL_STATE.connections.forecaster_slot.available_manager
    if manager is None:
        return error(
            f'Solar forecast not available for {day.strftime('%Y-%m-%d')}. Error: solar forecaster not connected',
        )

    try:
        forecast: DailySolarForecast = await manager.get_forecast(day)
    except RequestTimeout as timeout:
        return error(str(timeout), log=False)
    except Exception as err:
        return error(f'Solar forecast not available for {day.strftime('%Y-%m-%d')}. Error: {err!r}')

    if manager is not _CONTROL_STATE.connections.forecaster:
        # The forecaster got changed, abandon the update.
        # The issue will be corrected naturally when next polled.
        return error(f'Solar forecast not available for {day.strftime('%Y-%m-%d')}. Error: solar forecaster changed')

    log_info(f'Updated solar forecast for day {day.strftime('%Y-%m-%d')}')
    return valid(forecast)


async def _prepare_controller_change(
        state: _ControlState,
        connection: ControllerConnection | None,
        preparation: AsyncExitStack,
) -> tuple[str | None, _SlotCommit, _SlotCommit]:
    """
    Construct a controller and discover its registers before retiring the occupant.

    Register the prepared controller's close with preparation before discovery
    so cancellation or discovery failure releases its transport.
    """
    vacate = partial(_commit_controller, state, None, None, None, _NO_REGISTERS)
    if connection is None:
        return None, vacate, vacate

    if isinstance(connection, DummyControllerConnection):
        controller = await _prepare_dummy_controller(connection)
    elif isinstance(connection, ModbusControllerConnection):
        controller = await _prepare_modbus(connection)
    else:
        raise ControlLoopError('unknown controller connection type', errors={'type': type(connection).__name__})

    close = controller.close
    await preparation.enter_async_context(_prepare_delegate(lambda: close()))
    info = json.dumps(controller.get_connection_info())
    registers = await controller.get_registers()
    register_connection = _BANK_MANAGER.open_connection(
        'power controller', requests_allowed=state.delegate_requests_allowed, health=state.health,
    )

    close = partial(_close_unmanaged_controller, register_connection, controller)
    manager = state.manage_controller(controller, register_connection)
    close = manager.close
    return info, partial(_commit_controller, state, connection, manager, register_connection, registers), vacate


async def _close_unmanaged_controller(register_connection: _RegisterConnection, controller: PowerController) -> None:
    """
    Release both resources if manager creation fails.
    """
    try:
        register_connection.begin_drain()
        await register_connection.close()
    finally:
        await controller.close()


async def _commit_controller(
        state: _ControlState,
        connection: ControllerConnection | None,
        manager: PowerControllerManager | None,
        register_connection: _RegisterConnection | None,
        registers: RegisterBank,
) -> DrainHandle | None:
    """
    Apply a controller slot update and queue its settings snapshot.

    The caller holds the connections lock. On disconnect, discard the
    retiring controller's definitions. On connect, publish the prepared
    catalogue before installing the controller. Check the configuration
    cut-off after taking the control and cache locks.
    """
    connections = state.connections
    require_locks_held(connections.lock)
    async with state.control.lock, state.cache.lock:
        _require_before_cutoff(state)
        retirement = None
        if manager is None:
            retirement = connections.controller_slot.begin_retirement(state.delegate_drain)
            assert retirement is not None
            _finish_controller_retirement(state, retirement)
        else:
            assert register_connection is not None
            _REGISTERS.publish_controller_registers(register_connection, registers)
            state.set_controller_slot(manager, connection)
        state.configuration_revision += 1
        if state.settings_writer.accepting:
            snapshot = _take_settings_snapshot(state, consumers=None)
            _queue_settings_snapshot(state, snapshot)
        return retirement


def _finish_controller_retirement(state: _ControlState, retirement: DrainHandle) -> None:
    """
    Clear the retired controller slot and its register definitions synchronously.

    The caller must hold the connections, control settings and cache locks.
    """
    connections = state.connections
    require_locks_held(connections.lock, state.control.lock, state.cache.lock)
    assert connections.retiring_controller is retirement
    _REGISTERS.discard_controller_registers()
    state.set_controller_slot(None, None)


async def _prepare_pricer_change(
        state: _ControlState,
        connection: PricerConnection | None,
        preparation: AsyncExitStack,
) -> tuple[str | None, _SlotCommit, _SlotCommit]:
    """
    Prepare the pricer and retain its close until the slot takes ownership.
    """
    vacate = partial(_commit_pricer, state, None, None)
    if connection is None:
        return None, vacate, vacate
    if isinstance(connection, DummyPricerConnection):
        pricer = await _prepare_dummy_pricer(connection)
    elif isinstance(connection, AmberPricerConnection):
        pricer = await _prepare_amber(connection)
    else:
        raise ControlLoopError('unknown pricer connection type', errors={'type': type(connection).__name__})

    close = pricer.close
    await preparation.enter_async_context(_prepare_delegate(lambda: close()))
    info = json.dumps(pricer.get_connection_info())
    manager = state.manage_pricer(pricer)
    close = manager.close
    return info, partial(_commit_pricer, state, connection, manager), vacate


async def _commit_pricer(
        state: _ControlState,
        connection: PricerConnection | None,
        manager: PowerPricerManager | None,
) -> DrainHandle | None:
    """
    Apply and record a pricer slot change under the connections and cache locks.

    The caller holds the connections lock. Prepare the snapshot before applying
    the update, check the deadline again before committing, and queue the
    snapshot after catalogue publication succeeds.
    """
    async with state.cache.lock:
        _require_before_cutoff(state)
        snapshot = None
        if state.settings_writer.accepting:
            snapshot = _take_settings_snapshot(state, consumers=None)
            snapshot.pricer = connection.model_copy(deep=True) if connection is not None else None
            _require_before_cutoff(state)
        retirement = state.connections.pricer_slot.begin_retirement(state.delegate_drain) if manager is None else None
        state.set_pricer_slot(manager, connection)
        state.configuration_revision += 1
        if snapshot is not None:
            _queue_settings_snapshot(state, snapshot)
        return retirement


async def _prepare_consumer_change(
        state: _ControlState,
        name: str,
        connection: ConsumerConnection | None,
        preparation: AsyncExitStack,
) -> tuple[str | None, _SlotCommit, _SlotCommit]:
    """
    Create a consumer and its idle manager before revoking the old connection.

    Preparation owns the consumer until its manager starts. If the slot
    update fails, preparation closes the manager and its delegate.
    """
    vacate = partial(_commit_consumer, state, name, None, None, None)
    if connection is None:
        return None, vacate, vacate
    if isinstance(connection, DummyConsumerConnection):
        consumer = await _prepare_dummy_consumer(connection)
    elif isinstance(connection, TeslaWallConnectorConnection):
        consumer = await _prepare_tesla_wall_connector(connection)
    elif isinstance(connection, MatterConnection):
        consumer = await _prepare_matter(connection)
    elif isinstance(connection, TuyaCloudConnection):
        consumer = await _prepare_tuya_cloud(connection)
    elif isinstance(connection, TuyaLocalConnection):
        consumer = await _prepare_tuya_local(connection)
    else:
        raise ControlLoopError(
            f'unknown consumer connection type for consumer: {name!r}',
            errors={'name': name, 'type': type(connection).__name__},
        )

    close = consumer.close
    await preparation.enter_async_context(_prepare_delegate(lambda: close()))
    info = json.dumps(consumer.get_connection_info())
    manager = PowerConsumerManager(
        consumer=consumer,
        on_status_complete=partial(state.report_consumer_status, name),
        on_registers_complete=partial(state.report_consumer_registers, name),
        consumer_name=name,
        requests_allowed=state.delegate_requests_allowed,
        health=state.health,
    )
    close = manager.close
    register_connection = _BANK_MANAGER.open_connection(
        f'power consumer {name!r}', requests_allowed=state.delegate_requests_allowed, health=state.health,
    )
    manager.bind_retirement(register_connection)
    return info, partial(_commit_consumer, state, name, connection, manager, register_connection), vacate


async def _commit_consumer(
        state: _ControlState,
        name: str,
        connection: ConsumerConnection | None,
        manager: PowerConsumerManager | None,
        register_connection: _RegisterConnection | None,
) -> DrainHandle | None:
    """
    Apply a consumer slot update and queue its settings snapshot.

    The caller holds the connections lock. On disconnect, discard the
    retiring consumer's definitions. On connect, publish the new definitions
    before installing the consumer and changing its settings. Check the
    deadline again after preparing a settings snapshot.
    """
    connections = state.connections
    require_locks_held(connections.lock)
    _require_before_cutoff(state)
    snapshot = None
    if state.settings_writer.accepting:
        proposed = connections.consumers_settings.copy()
        if connection is None:
            del proposed[name]
        else:
            proposed[name] = connection
        snapshot = _take_settings_snapshot(state, consumers=proposed)
        _require_before_cutoff(state)

    retirement = None
    if manager is None:
        retirement = connections.consumer_slots[name].begin_retirement(state.delegate_drain)
        _vacate_consumer(state, name)
    else:
        assert register_connection is not None
        _REGISTERS.publish_consumer_registers(name, manager, register_connection)
        state.reset_consumer(name, manager, connection)

    state.configuration_revision += 1
    if snapshot is not None:
        _queue_settings_snapshot(state, snapshot)
    return retirement


def _vacate_consumer(state: _ControlState, name: str) -> None:
    """
    Clear a retiring consumer slot and discard its register definitions.
    """
    _REGISTERS.discard_consumer_registers(name)
    state.reset_consumer(name, None, None)


async def _prepare_forecaster_change(
        state: _ControlState,
        connection: ForecasterConnection | None,
        preparation: AsyncExitStack,
) -> tuple[str | None, _SlotCommit, _SlotCommit]:
    """
    Construct the forecaster and register its close until the slot takes ownership.
    """
    vacate = partial(_commit_forecaster, state, None, None)
    if connection is None:
        return None, vacate, vacate
    if isinstance(connection, DummySolarForecasterConnection):
        forecaster = await _prepare_dummy_solar_forecaster(connection)
    elif isinstance(connection, OpenMeteoConnection):
        forecaster = await _prepare_open_meteo_forecaster(connection)
    else:
        raise ControlLoopError('unknown forecaster connection type', errors={'type': type(connection).__name__})

    close = forecaster.close
    await preparation.enter_async_context(_prepare_delegate(lambda: close()))
    info = json.dumps(forecaster.get_connection_info())
    manager = state.manage_forecaster(forecaster)
    close = manager.close
    return info, partial(_commit_forecaster, state, connection, manager), vacate


@asynccontextmanager
async def _prepare_delegate(close: Callable[[], Awaitable[None]]) -> AsyncIterator[None]:
    """
    Close a prepared delegate if work fails before it is installed.
    """
    try:
        yield
    except (Exception, asyncio.CancelledError) as err:
        try:
            await close()
        except Exception as close_error:
            err.add_note(f'Failed to close prepared delegate: {close_error!r}')
        raise


async def _commit_forecaster(
        state: _ControlState,
        connection: ForecasterConnection | None,
        manager: SolarForecasterManager | None,
) -> DrainHandle | None:
    """
    Apply and record a forecaster slot change under the connections and cache locks.

    The caller holds the connections lock. Check the deadline after taking the
    cache lock and again after preparing a snapshot, before changing the slot.
    """
    async with state.cache.lock:
        _require_before_cutoff(state)
        snapshot = None
        if state.settings_writer.accepting:
            snapshot = _take_settings_snapshot(state, consumers=None)
            snapshot.forecaster = connection.model_copy(deep=True) if connection is not None else None
            _require_before_cutoff(state)
        retirement = (
            state.connections.forecaster_slot.begin_retirement(state.delegate_drain) if manager is None else None
        )
        state.set_forecaster_slot(manager, connection)
        state.configuration_revision += 1
        if snapshot is not None:
            _queue_settings_snapshot(state, snapshot)
        return retirement


async def _change_slot[Manager: Drainable](
        state: _ControlState,
        slot: DelegateSlot[Manager],
        name: str,
        action: str,
        prepare: _SlotPreparation,
) -> None:
    """
    Submit a connect or disconnect request and wait for its configuration outcome.

    Run on the control event loop without holding the slot request lock or
    any state locks needed by the slot change. Requests for the same slot
    run in order from preparation through commit. A connect action replaces an
    occupied slot. A disconnect of a vacant slot succeeds without a
    configuration update. After committing a retirement, hand off resource
    closure to background clean-up.

    Caller cancellation withdraws a queued request or interrupts preparation.
    Once preparation succeeds or disconnect starts, the worker continues
    independently of the caller. The configuration cut-off can cancel
    an uncommitted change and release the caller while clean-up continues.

    Args:
        state: Control state that owns the request and its retirement service.
        slot: Slot to change.
        name: a delegate name that is only used for logging.
        action: an action name that is only used for logging, either 'connect' or 'disconnect'.
        prepare: Async callback run at the head of the slot queue. Register
            failure clean-up for any prepared delegate with the supplied exit
            stack. Return serialized connection metadata for a connect or
            None for a disconnect, followed by the requested configuration
            update callback and the vacancy callback. Both callbacks run with
            the connections lock held. The vacancy callback acquires any
            remaining locks before revoking access and returns the drain
            handle. Installation follows the drain wait.

    Raises:
        ControlLoopError: The slot request failed.
        asyncio.CancelledError: The caller or runtime cancelled the request
            or the wait for its outcome.
    """
    request = _SlotRequest(slot)
    task = asyncio.create_task(_apply_slot_change(state, request, name, prepare))
    state.slot_requests[task] = request
    state.delegate_drain.track_deadline_task(task)

    task.add_done_callback(state.slot_requests.pop)
    with _report_connection_errors(action, name):
        try:
            await _await_slot_request(state, task)
        except asyncio.CancelledError as cancellation:
            if not task.done() and not state.configuration_closed:
                if not request.ready and not task.cancelling():
                    task.cancel()
                try:
                    await _await_slot_request(state, task)
                except asyncio.CancelledError:
                    pass
                except Exception as err:
                    raise cancellation from err
            if not task.done():
                task.add_done_callback(_observe_slot_request)
            raise


@contextmanager
def _report_connection_errors(operation: str, delegate: str) -> Iterator[None]:
    """
    Log failures and expose them through the connection API.
    """
    try:
        yield
    except asyncio.CancelledError:
        _log_connection_outcome(f'{operation.capitalize()} cancelled for {delegate}', failed=False)
        raise
    except Exception as err:
        detail = f'could not {operation} {delegate}'
        _log_connection_outcome(f'{detail}: {err!r}', failed=True)
        if isinstance(err, ControlLoopError):
            raise
        raise ControlLoopError(detail, errors={'error': repr(err)}) from err


async def _await_slot_request(state: _ControlState, task: asyncio.Task[None]) -> None:
    """
    Wait for a slot request without transferring caller cancellation to the worker.

    At the configuration cut-off release the caller while the worker finishes
    cancellation and preparation clean-up.
    """
    cutoff = state.configuration_cutoff
    if cutoff is None:
        await asyncio.shield(task)
        return
    await asyncio.wait((task, cutoff), return_when=asyncio.FIRST_COMPLETED)
    if task.done():
        task.result()
    else:
        raise asyncio.CancelledError('configuration cut-off reached')


def _observe_slot_request(task: asyncio.Task[None]) -> None:
    """
    Report a slot request failure if its caller has stopped waiting.
    """
    if not task.cancelled() and (exception := task.exception()) is not None:
        LOGGER.error('Slot request failed after its caller stopped waiting', exc_info=exception)


@asynccontextmanager
async def _slot_configuration_turn[Manager: Drainable](
        state: _ControlState,
        slot: DelegateSlot[Manager],
) -> AsyncIterator[None]:
    """
    Publish visible slot changes after releasing the configuration turn, even on failure.
    """
    changed = False
    try:
        async with _configuration_turn(state, admitted=True):
            occupant = slot.occupant
            retirement = slot.retirement
            try:
                yield
            finally:
                changed = slot.occupant is not occupant or slot.retirement is not retirement
    finally:
        if changed:
            state.delegate_publicist.notify_change()


async def _apply_slot_change(
        state: _ControlState,
        request: _SlotRequest,
        name: str,
        prepare: _SlotPreparation,
) -> None:
    """
    Prepare, retire and commit one slot change in the slot's request order.

    Revoke access and commit a vacancy under the configuration turn. Keep
    the slot request lock while waiting for the drain outside that turn.
    Defer policy selections from controller replacement readiness through
    settlement. Hand off resource closure after draining. Preparation owns any new
    delegate until the slot takes ownership.
    """
    display_name = name[0].upper() + name[1:]
    slot = request.slot
    _require_configuration(state)
    async with slot.request_lock, AsyncExitStack() as settlement, AsyncExitStack() as preparation:
        _require_configuration(state)
        if state.shutdown_requested:
            raise asyncio.CancelledError('delegate preparation is closed during shutdown')
        info, commit, vacate = await prepare(preparation)
        connection = PreparedDelegateConnection(info) if info is not None else None
        _require_configuration(state)
        if state.shutdown_requested:
            raise asyncio.CancelledError('delegate preparation was cancelled during shutdown')
        request.ready = True
        if slot is state.connections.controller_slot and slot.occupant is not None and info is not None:
            state.controller_replacement_settled.clear()
            settlement.callback(state.controller_replacement_settled.set)

        async with _slot_configuration_turn(state, slot):
            old = slot.occupant
            if old is None and info is None:
                _disconnect_requested_on_vacant_slot(display_name)
                return
            retirement: DrainHandle | None = await vacate() if old is not None else None

        if retirement is not None:
            await retirement.wait_drained()
            _schedule_retired_delegate_close(retirement)

        if connection is not None:
            async with _slot_configuration_turn(state, slot):
                if slot.occupant is not None:
                    raise asyncio.CancelledError('slot occupant changed before commit')
                try:
                    await commit()
                except CatalogueClosed as closed_catalogue:
                    raise ConfigurationDeadlineExpired('configuration cut-off reached') from closed_catalogue
                finally:
                    if slot.occupant is not None:
                        slot.publish_connection(connection)
                        await preparation.aclose()

        if info is None:
            _log_connection_outcome(f'{display_name} disconnected', failed=False)
        else:
            _log_connection_outcome(f'{display_name} connection: {info}', failed=False)


def _schedule_retired_delegate_close(retirement: DrainHandle) -> None:
    """
    Schedule close after commit and retain failed handoffs for shutdown.
    """
    try:
        retirement.schedule_close()
    except Exception as err:
        _log_connection_outcome(f'Failed to schedule retired delegate clean-up: {err!r}', failed=True)


def _shutdown_configuration_work(state: _ControlState) -> tuple[asyncio.Future[None], ...]:
    """
    Return configuration work eligible to finish before the cut-off.
    """
    return (
        *state.configuration_changes.values(),
        *(task for task, request in state.slot_requests.items() if request.ready),
    )


def _report_late_delegate_cleanup(task: asyncio.Task[None]) -> None:
    """
    Log a delegate clean-up failure after the clean-up deadline released its waiter.
    """
    if not task.cancelled() and (exception := task.exception()) is not None:
        _log_connection_outcome(f'Delegate clean-up failed after its deadline: {exception!r}', failed=True)


def _retire_shutdown_delegates(state: _ControlState) -> None:
    """
    Retire delegates independently after the configuration cut-off.

    The sealed commit gate keeps slot ownership stable while an active step
    holds the connections lock. Retry only unstarted retirements and pending
    clean-up handoffs when shutdown joins the delegate work or reaches the
    clean-up deadline. Deliver an expired deadline before accepting close
    handoffs so a first safe close can start afterward.
    """

    def retire[Manager: Drainable](
            delegate_slot: DelegateSlot[Manager],
            withdraw_registers: Callable[[], None] | None,
    ) -> bool:
        """
        Begin retirement, withdraw catalogue entries, and report a change.
        """
        if delegate_slot.available_manager is None:
            return False
        _changed = False
        try:
            delegate_slot.begin_retirement(state.delegate_drain)
            _changed = True
            if withdraw_registers is not None:
                withdraw_registers()
        except Exception as retirement_error:
            _log_connection_outcome(f'Failed to start delegate retirement: {retirement_error!r}', failed=True)
        return _changed

    connections = state.connections
    changed = False
    for name, slot in connections.consumer_slots.items():
        if retire(slot, partial(_REGISTERS.discard_consumer_registers, name)):
            changed = True
    controller_changed = retire(connections.controller_slot, _REGISTERS.discard_controller_registers)
    pricer_changed = retire(connections.pricer_slot, None)
    forecaster_changed = retire(connections.forecaster_slot, None)
    if changed or controller_changed or pricer_changed or forecaster_changed:
        state.delegate_publicist.notify_change()
    if state.delegate_cleanup_expired.is_set():
        state.delegate_drain.cancel_cleanup()
    for handoff_error in state.delegate_drain.take_over_draining():
        _log_connection_outcome(f'Failed to schedule retired delegate clean-up: {handoff_error!r}', failed=True)


def _start_delegate_cleanup() -> asyncio.Task[None]:
    """
    Start delegate clean-up or join the batch already in progress.
    """
    state = _CONTROL_STATE
    cleanup = state.delegate_cleanup
    if cleanup is None or cleanup.done():
        cleanup = asyncio.create_task(_close_control_loop_resources())
        state.delegate_cleanup = cleanup
    return cleanup


async def _close_control_loop_resources() -> None:
    """
    Drain and close delegates after the configuration cut-off.

    Join slot requests and accepted retirements. The clean-up deadline can
    accept additional retirements while this batch is waiting. Keep the
    batch alive until those jobs settle too.
    """
    state = _CONTROL_STATE
    slot_tasks = tuple(state.slot_requests)
    for task in slot_tasks:
        if not task.cancelling():
            task.cancel()
    _retire_shutdown_delegates(state)
    closes: dict[str, Awaitable[None]] = {}
    if slot_tasks:
        closes['slot requests'] = _wait_for_retired_service_closes(slot_tasks)
    retirements = tuple(state.retired_service_closes)
    if retirements:
        closes['retired delegate clean-up tasks'] = _wait_for_retired_service_closes(retirements)
    await _report_connection_closes(closes)
    if state.delegate_drain.has_pending:
        await state.delegate_cleanup_expired.wait()
    while True:
        pending = tuple(job for job in state.retired_service_closes if not job.done())
        if not pending:
            break
        await _wait_for_retired_service_closes(pending)


async def _wait_for_retired_service_closes(tasks: tuple[asyncio.Task[None], ...]) -> None:
    """
    Join tracked delegate clean-up without interrupting it if this waiter is cancelled.
    """
    await asyncio.wait(tasks)


async def _report_connection_closes(closes: Mapping[str, Awaitable[None]]) -> None:
    """
    Await clean-up groups concurrently and log the outcome of each wait.
    """
    interrupted: set[asyncio.Future[None]] = set()

    def report(name: str, closing: asyncio.Future[None]) -> None:
        """
        Report a completed clean-up wait for one group of tasks.

        Call after the wait finishes. An interruption already reported by the
        group waiter does not need another cancellation report.
        """
        if closing.cancelled():
            if closing not in interrupted:
                _log_connection_outcome(f'Wait cancelled for {name} during control-loop shutdown', failed=True)
        elif (err := closing.exception()) is not None:
            _log_connection_outcome(
                f'Failed while waiting for {name} during control-loop shutdown: {err!r}', failed=True,
            )
        else:
            _log_connection_outcome(f'Finished waiting for {name}.', failed=False)

    tasks = {asyncio.ensure_future(close): name for name, close in closes.items()}
    if not tasks:
        return
    for task, name in tasks.items():
        task.add_done_callback(partial(report, name))
    try:
        await asyncio.wait(tasks)
    except asyncio.CancelledError:
        for task, name in tasks.items():
            if not task.done():
                interrupted.add(task)
                _log_connection_outcome(
                    f'Still waiting for {name} when control-loop shutdown was interrupted', failed=True,
                )
                task.cancel()
        raise


async def run_control_loop() -> None:
    """
    Run control steps until the runtime supervisor closes step admission.
    """
    await _control_loop()


async def _control_loop() -> None:
    """
    Execute the main control loop.
    """
    log_info('Running control loop')

    # Sleep to start the loop on a preferred time boundary.
    # Also gives some time to queued async tasks.
    await _wait_for_control_change(_CONTROL_STATE, _get_sleep_time())

    while _CONTROL_STATE.control_loop_running:
        state = _CONTROL_STATE
        state.iteration_start = iteration_start = now()  # timestamp to calculate loop sleep time
        # Hold the connections lock while issuing commands to prevent
        # controller replacement or closure during a control step.
        try:
            async with _connections_state():
                # Shutdown can begin while this iteration is waiting for the lock.
                if not state.control_loop_running:
                    break
                completed = asyncio.get_running_loop().create_future()
                state.active_control_step = completed
                try:
                    await _control_step(state)
                    _require_before_cutoff(state)
                finally:
                    state.active_control_step = None
                    completed.set_result(None)
        except asyncio.CancelledError:
            if not state.configuration_closed:
                _require_before_cutoff(state)
            raise
        except Exception:
            if state.configuration_closed:
                break
            _require_before_cutoff(state)
            # Do not automatically retry an uncertain hardware command here.
            # Continue on the next scheduled iteration instead.
            state.health.report_failure(
                'control_step', Severity.WARNING, 'Control step failed',
                log_message='Control step failed', traceback=True,
            )
        else:
            if state.configuration_closed:
                break
            state.health.report_success('control_step', log_message='Control step recovered after previous failure')
        # A completed attempt is a heartbeat even when its failure was handled.
        # Cancellation propagates before this point and must not refresh it.
        state.last_control_step = now()

        # Ancillary work must not prevent the next control iteration.
        try:
            async with _cache_state() as cache:
                cache.last_power_valid = False
        except Exception:
            log_exception('Power cache invalidation failed')

        # Listener callbacks are dispatched without holding state locks.
        dispatch_change(
            state.control_listeners,
            _notify_control_listener,
        )

        # Sleep for the remaining time until the next loop iteration.
        sleep_time = _get_sleep_time()
        loop_time_multiple = (
                (now().timestamp() - iteration_start.timestamp() + sleep_time)
                / Constants.LOOP_TIME.total_seconds()
        )
        if loop_time_multiple > 1:
            log_warn(f'Loop time multiple > 1 ({loop_time_multiple})')
        await _wait_for_control_change(state, sleep_time)

    log_info('Stopped control loop')


@asynccontextmanager
async def _connections_state() -> AsyncIterator[_ConnectionsState]:
    """
    Get exclusive access to the connection state.
    """
    async with _CONTROL_STATE.connections.lock:
        yield _CONTROL_STATE.connections


@asynccontextmanager
async def _cache_state() -> AsyncIterator[_CacheState]:
    """
    Get exclusive access to the cache state.
    """
    async with _CONTROL_STATE.cache.lock:
        yield _CONTROL_STATE.cache


async def _wait_for_control_change(state: _ControlState, timeout: float) -> None:
    """
    Wait until control settings change or the periodic deadline arrives.

    The event is cleared when the next step snapshots settings, not here,
    so changes during a step cannot be lost.
    """
    try:
        await asyncio.wait_for(state.control_changed.wait(), timeout=timeout)
    except TimeoutError:
        pass


def _get_sleep_time() -> float:
    """
    Return the sleep time required to wake up on a Constants.LOOP_TIME multiple.
    The result is > Constants.LOOP_MIN_SLEEP_TIME.
    """
    ts: float = now().timestamp()
    loop_time: int = int(Constants.LOOP_TIME.total_seconds())
    start_timestamp = int(ts / loop_time + 1) * loop_time
    sleep_time = start_timestamp - ts
    while sleep_time < Constants.LOOP_MIN_SLEEP_TIME.total_seconds():
        start_timestamp += loop_time
        sleep_time = start_timestamp - ts
    return sleep_time


async def _control_step(state: _ControlState) -> None:
    """
    Run a control step while the caller holds the connections lock.

    Evaluate both policies against their previous requests, dispatch due
    commands in battery then inverter order, and publish the completed step
    under the settings lock. Keep the settings lock free during delegate I/O.
    """
    require_locks_held(state.connections.lock)
    step = await state.control.take_for_step()
    previous = state.prev_control
    controller = _check_power_controller(state, previous)
    if controller is None:
        return

    battery_policy = step.battery_policy
    inverter_policy = step.inverter_policy
    required_registers = tuple(dict.fromkeys((*battery_policy.required_registers, *inverter_policy.required_registers)))
    register_inputs: Mapping[str, RegisterValue | Exception] | Exception
    try:
        register_inputs = await _get_register_values(required_registers)
    except Exception as read_error:
        _require_before_cutoff(state)
        register_inputs = read_error

    pending = replace(previous, control_mode=step.mode)
    pending.control_mode.battery_mode = _evaluate_policy(
        state, 'battery', battery_policy, previous.control_mode.battery_mode, register_inputs,
    )
    pending.control_mode.inverter_mode = _evaluate_policy(
        state, 'inverter', inverter_policy, previous.control_mode.inverter_mode, register_inputs,
    )

    await _send_battery_command(state, controller, pending)
    await _send_inverter_command(state, controller, pending)

    async with state.control.lock:
        _require_before_cutoff(state)
        await state.control.report_failed_modes(
            step,
            battery=(
                    pending.failed_battery_mode is not None
                    and pending.failed_battery_mode == pending.control_mode.battery_mode
            ),
            inverter=(
                    pending.failed_inverter_mode is not None
                    and pending.failed_inverter_mode == pending.control_mode.inverter_mode
            ),
        )
        state.prev_control = pending


def _check_power_controller(state: _ControlState, prev_state: _PrevControl) -> PowerController | None:
    """
    Reset tracking if the power controller is absent or has changed.
    """
    connections = state.connections
    controller = connections.controller if connections.retiring_controller is None else None
    if controller is None:
        prev_state.reset(None)
    elif controller is not prev_state.controller:
        prev_state.reset(controller)
    return controller


def _evaluate_policy[T: BatteryMode | InverterMode](
        state: _ControlState,
        device: str,
        policy: Policy[T],
        previous_requested_mode: T | None,
        register_inputs: Mapping[str, RegisterValue | Exception] | Exception,
) -> T | None:
    """
    Evaluate one policy and retain the complete previous request on NOCHANGE
    or evaluation failure. Report failures only while the step remains admitted.
    """
    # A policy or its input source can raise any exception without stopping the other policy.
    # noinspection PyBroadException
    try:
        register_values: dict[str, RegisterValue] = {}
        for name in policy.required_registers:
            if isinstance(register_inputs, Exception):
                raise register_inputs
            value = register_inputs.get(name)
            if isinstance(value, Exception):
                raise value
            if value is None:
                raise RegisterValueUnavailable(f'Required register unavailable: {name}')
            register_values[name] = value
        result = policy.execute(register_values, previous=previous_requested_mode)
    except Exception:
        _require_before_cutoff(state)
        state.health.report_failure(
            f'{device}_policy', Severity.CAUTION, f'{device.capitalize()} price policy could not be evaluated',
            log_message=f'{device.capitalize()} price policy failed', traceback=True,
        )
        return previous_requested_mode
    _require_before_cutoff(state)
    state.health.report_success(f'{device}_policy', log_message=f'{device.capitalize()} price policy issue resolved')
    return previous_requested_mode if result == NOCHANGE else result


async def _get_register_values(names: tuple[str, ...]) -> dict[str, RegisterValue | Exception]:
    """
    Read the requested names from the published register catalogue.
    """
    return await _REGISTERS.read_policy_registers(names, _BANK_MANAGER)


async def _send_battery_command(
        state: _ControlState,
        controller: PowerController,
        pending: _PrevControl,
) -> None:
    """
    Dispatch a battery command when its request differs from the believed mode.
    Record the command outcome in the pending step and retain the request.
    """
    mode = pending.control_mode.battery_mode
    if mode is None:
        return
    mode: BatteryMode
    if mode == pending.battery_commanded_mode:
        return
    # Any exception from a dispatched command makes the outcome uncertain.
    # noinspection PyBroadException
    try:
        await _run_controller_command(state, controller, mode, pending=pending)
    except RequestTimeout:
        return
    except Exception:
        pending.battery_commanded_mode = None
        pending.failed_battery_mode = mode
        state.health.report_failure(
            'battery_command', Severity.WARNING, 'Battery command outcome is uncertain',
            log_message=f'Battery command failed: {mode}', traceback=True,
        )
    else:
        pending.battery_commanded_mode = mode
        pending.failed_battery_mode = None
        state.health.report_success('battery_command', log_message='Battery command completed after previous failure')


async def _dispatch_battery_mode(controller: PowerController, mode: BatteryMode) -> None:
    match mode.command:
        case BatteryCommand.ENABLE:
            await controller.enable_battery()
        case BatteryCommand.DISABLE:
            await controller.disable_battery()
        case BatteryCommand.FORCE_CHARGE:
            await controller.force_charge()
        case BatteryCommand.FORCE_DISCHARGE:
            await controller.force_discharge()
        case BatteryCommand.CHARGE_ONLY:
            await controller.charge_only()
        case BatteryCommand.DISCHARGE_ONLY:
            await controller.discharge_only()


async def _send_inverter_command(
        state: _ControlState,
        controller: PowerController,
        pending: _PrevControl,
) -> None:
    """
    Send a due inverter command and record its outcome in the pending step.
    Keep-alive requests are due each step. ENABLE is due when belief differs.
    """
    mode = pending.control_mode.inverter_mode
    if mode is None:
        return
    one_shot = mode.command is InverterCommand.ENABLE
    if one_shot and mode == pending.inverter_commanded_mode:
        return
    try:
        await _run_controller_command(state, controller, mode, pending=pending)
    except RequestTimeout:
        return
    except Exception:
        pending.inverter_commanded_mode = None
        pending.failed_inverter_mode = mode if one_shot else None
        message = 'Inverter command outcome is uncertain'
        command = str(mode) if one_shot else mode.command.name
        if isinstance(mode, FixedLimitInverterMode):
            command = f'{command} ({mode.limit_pct:g}%)'
            message = f'{message}: {command}'
        state.health.report_failure(
            'inverter_command', Severity.WARNING, message,
            log_message=f'Inverter command failed: {command}', traceback=True,
        )
    else:
        pending.inverter_commanded_mode = mode
        pending.failed_inverter_mode = None
        state.health.report_success('inverter_command', log_message='Inverter command completed after previous failure')


async def _run_controller_command(
        state: _ControlState,
        controller: PowerController,
        mode: BatteryMode | InverterMode,
        *,
        pending: _PrevControl | None = None,
) -> None:
    """
    Dispatch a mode command and report uncertainty if cancellation interrupts it.

    A queued command produces no hardware outcome. On cancellation, let an
    active Modbus command finish verification before propagating cancellation.
    On timeout, end the control step's wait while the active transaction keeps
    ownership of the transport until release. A device error that reaches the
    control step after the configuration cut-off counts as an interruption.
    Record a dispatched timeout in the pending step when supplied. On
    cancellation, update live uncertainty because the step will be abandoned.
    """

    _require_before_cutoff(state)
    manager = state.connections.controller_slot.available_manager
    assert manager is not None and manager.delegate is controller
    dispatched = asyncio.Event()

    async def execute() -> None:
        """
        Check the cut-off and its deadline after acquiring the controller transaction.
        """
        _require_before_cutoff(state)
        dispatched.set()
        if isinstance(mode, BatteryMode):
            await _dispatch_battery_mode(controller, mode)
        else:
            await _dispatch_inverter_mode(controller, mode)

    deadline = manager.accept_command('battery command' if isinstance(mode, BatteryMode) else 'inverter command')
    task = deadline.start_worker(manager.run_command(execute, deadline))
    state.delegate_drain.track_deadline_task(task)
    try:
        try:
            await asyncio.wait((task, deadline.expiry), return_when=asyncio.FIRST_COMPLETED)
            deadline.check()
            task.result()
        except Exception:
            _require_before_cutoff(state)
            raise
        else:
            _require_before_cutoff(state)
    except RequestTimeout as error:
        if error.queued:
            task.cancel()
        elif dispatched.is_set() and state.connections.controller_slot.occupant is manager:
            _report_interrupted_command(state, mode, log=False, pending=pending)
        task.add_done_callback(_observe_expired_command)
        raise
    except asyncio.CancelledError:
        if dispatched.is_set() and state.connections.controller_slot.occupant is manager:
            _report_interrupted_command(state, mode, log=True)
        if (not isinstance(controller, ModbusPowerController) or not dispatched.is_set()) and not task.cancelling():
            task.cancel()
        if isinstance(controller, ModbusPowerController):
            while not task.done():
                try:
                    await asyncio.wait((task,))
                except asyncio.CancelledError:
                    continue
            if not task.cancelled() and (command_error := task.exception()) is not None:
                _log_connection_outcome(
                    f'Modbus controller command failed after cancellation: {command_error!r}', failed=True,
                )
        else:
            task.add_done_callback(_observe_expired_command)
        raise


def _observe_expired_command(task: asyncio.Task[None]) -> None:
    """
    Retrieve a command outcome after the control step relinquishes its wait.
    """
    if not task.cancelled() and (error := task.exception()) is not None and not isinstance(error, RequestTimeout):
        _log_connection_outcome(f'Controller command failed after its caller stopped waiting: {error!r}', failed=True)


def _report_interrupted_command(
        state: _ControlState,
        mode: BatteryMode | InverterMode,
        *,
        log: bool,
        pending: _PrevControl | None = None,
) -> None:
    """
    Clear belief for the affected device and record an uncertain command outcome.

    The caller must establish that the command was dispatched and its
    controller generation still occupies the slot. Set log to false when the
    request timeout has already been logged.
    """
    previous = state.prev_control if pending is None else pending
    if isinstance(mode, BatteryMode):
        device = 'Battery'
        previous.battery_commanded_mode = None
        previous.failed_battery_mode = mode
    else:
        device = 'Inverter'
        previous.inverter_commanded_mode = None
        previous.failed_inverter_mode = mode if mode.command is InverterCommand.ENABLE else None
    state.health.report_failure(
        f'{device.lower()}_command', Severity.WARNING, f'{device} command outcome is uncertain',
        log_message=f'{device} command interrupted: {mode.command.name}' if log else None,
    )


def _disconnect_requested_on_vacant_slot(display_name: str) -> None:
    """
    Log an ignored disconnect after the caller has established vacancy.

    An existing slot is checked in request order. An unused consumer name
    has no slot and can be handled immediately.
    """
    _log_connection_outcome(f'{display_name} is already disconnected', failed=False)


def _log_connection_outcome(message: str, *, failed: bool) -> None:
    """
    Log a connection outcome without letting logger failures affect the caller.
    """
    logger = log_error if failed else log_info
    try:
        logger(message)
    except Exception:
        pass


async def _dispatch_inverter_mode(controller: PowerController, mode: InverterMode) -> None:
    if isinstance(mode, FixedLimitInverterMode):
        await controller.fixed_limit(mode.limit_pct, change_duration=_control_duration())
        return

    match mode.command:
        case InverterCommand.ENABLE:
            await controller.enable_inverter()
        case InverterCommand.DISABLE:
            await controller.disable_inverter(change_duration=_control_duration())
        case InverterCommand.ZERO_EXPORT:
            await controller.zero_export(change_duration=_control_duration())


def _control_duration() -> int:
    """
    Return the reversion duration in whole seconds.
    """
    duration = Constants.CONTROL_DURATION
    if duration.microseconds:
        raise ControlLoopError(f'CONTROL_DURATION must be a whole number of seconds: {duration.total_seconds():g}')
    return int(duration.total_seconds())


async def _prepare_dummy_controller(controller_connection: DummyControllerConnection) -> PowerController:
    return DummyPowerController(
        inverter_limit=controller_connection.inverter_limit,
        house_power=controller_connection.house_power,
        max_charge_param=controller_connection.max_charge_param,
        max_discharge_param=controller_connection.max_discharge_param,
        failure=controller_connection.failure,
    )


async def _prepare_dummy_pricer(pricer_connection: DummyPricerConnection) -> PowerPricer:
    return DummyPowerPricer(
        buy_price_min=pricer_connection.buy_price_min,
        buy_price_max=pricer_connection.buy_price_max,
        feed_in_price_discount_min=pricer_connection.feed_in_price_discount_min,
        feed_in_price_discount_max=pricer_connection.feed_in_price_discount_max,
        cur_price_is_estimate=pricer_connection.cur_price_is_estimate,
        demand_window=pricer_connection.demand_window,
        failure=pricer_connection.failure,
    )


async def _prepare_dummy_consumer(consumer_connection: DummyConsumerConnection) -> PowerConsumer:
    return DummyPowerConsumer(
        voltage=consumer_connection.voltage,
        current=consumer_connection.current,
        power=consumer_connection.power,
        on=consumer_connection.on,
        failure=consumer_connection.failure,
        can_switch=consumer_connection.can_switch,
        include_accumulated_energy=consumer_connection.include_accumulated_energy,
    )


async def _prepare_dummy_solar_forecaster(forecaster_connection: DummySolarForecasterConnection) -> SolarForecaster:
    return DummySolarForecaster(
        panel_capacity=forecaster_connection.panel_capacity,
        inverter_limit=forecaster_connection.inverter_limit,
        failure=forecaster_connection.failure,
    )


async def _prepare_modbus(controller_connection: ModbusControllerConnection) -> PowerController:
    """
    Establish a power controller modbus connection to the inverter.

    Does not change the control state in any way.

    Raises:
        ControlLoopError: a connection cannot be established.
    """
    addresses: list[ResolvedAddress] = await asyncio.to_thread(
        resolve_addresses, split_addresses(controller_connection.address),
    )
    if len(addresses) == 0:
        raise ControlLoopError('no controller address provided')

    connections: dict[str, ModbusConnection] = {}
    try:
        errors: list[JSONDict] = []
        for address in addresses:
            host = address.ip_address
            if host in connections:
                continue
            try:
                connection = ModbusConnection(AsyncModbusTcpClient(host))
                connections[host] = connection
                if not await connection.connect():
                    raise ConnectionError('Modbus TCP connection failed')
            except Exception as err:
                errors.append({'host': host, 'mac_address': address.mac_address, 'error': str(err)})
        if errors:
            raise ControlLoopError('could not connect Modbus TCP client', errors=errors)
        return await _discover_modbus_controller(
            controller_connection, addresses, [connections[address.ip_address] for address in addresses],
        )
    except (Exception, asyncio.CancelledError) as err:
        results = await asyncio.gather(
            *(connection.close() for connection in connections.values()),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, BaseException):
                err.add_note(f'Failed to close prepared Modbus connection: {result!r}')
        raise


async def _discover_modbus_controller(
        controller_connection: ModbusControllerConnection,
        addresses: Sequence[ResolvedAddress],
        connections: Sequence[ModbusConnection],
) -> ModbusPowerController:
    """
    Discover the register models on the configured master and slave devices.
    """
    master, *slaves = connections
    devices: dict[str, ModbusDevice] = {
        'master': ModbusDevice(master, controller_connection.master_device_id),
    }
    slave_names: list[str]
    if len(slaves) == 1:
        slave_names = ['slave']
        devices['slave'] = ModbusDevice(slaves[0], controller_connection.slave_device_id)
    else:
        slave_names = []
        for slave_id, slave_connection in enumerate(slaves, start=1):
            name = f'slave_{slave_id}'
            slave_names.append(name)
            devices[name] = ModbusDevice(slave_connection, controller_connection.slave_device_id)
    devices['meter'] = ModbusDevice(master, controller_connection.meter_device_id)

    mac_addr_lookup: dict[str, str] = {
        address.ip_address: address.mac_address
        for address in addresses
    }

    controller = ModbusPowerController(
        await Modbus.create(devices),
        master='master',
        meter='meter',
        slaves=slave_names,
        mac_addr_lookup=mac_addr_lookup,
        power_control_slaves=controller_connection.power_control_slaves,
        default_MinRsvPct=controller_connection.default_MinRsvPct,
        default_WMaxLimPct_RvrtTms=controller_connection.default_WMaxLimPct_RvrtTms,
    )

    return controller


async def _prepare_amber(pricer_connection: AmberPricerConnection) -> PowerPricer:
    """
    Register the Amber client's close before looking up the site asynchronously.
    """
    api_token = pricer_connection.api_token.strip()
    nmi = pricer_connection.nmi.strip()
    if api_token == '' or nmi == '':
        log_warn('No API token or NMI provided for Amber pricer')
        raise ControlLoopError('no API token or NMI provided for Amber pricer')
    amber_pricer = AmberPowerPricer(api_token, nmi)
    async with _prepare_delegate(amber_pricer.close):
        await amber_pricer.prepare()
    return amber_pricer


async def _prepare_tesla_wall_connector(consumer_connection: TeslaWallConnectorConnection) -> PowerConsumer:
    """
    Resolve the configured address and prepare the charger's HTTP client.

    Raises:
        ControlLoopError: a connection cannot be established.
    """
    addresses = await asyncio.to_thread(resolve_addresses, [consumer_connection.address])
    address = addresses[0]
    try:
        charger = TeslaWallConnector(
            address.ip_address,
            mac_address=address.mac_address,
            cache_duration=consumer_connection.cache_duration,
            timeout=consumer_connection.timeout,
        )
    except Exception as err:
        raise ControlLoopError('could not connect Tesla Wall Connector', errors=[str(err)])
    async with _prepare_delegate(charger.close):
        await charger.prepare()
    return charger


async def _prepare_matter(consumer_connection: MatterConnection) -> PowerConsumer:
    """
    Construct a Matter consumer from explicitly supplied connection settings.
    """
    try:
        return MatterPowerConsumer(
            host=consumer_connection.host,
            port=consumer_connection.port,
            node_id=consumer_connection.node_id,
            endpoint_id=consumer_connection.endpoint_id,
            token=consumer_connection.token,
            secure=consumer_connection.secure,
            timeout=consumer_connection.timeout,
            cache_duration=consumer_connection.cache_duration,
        )
    except Exception as err:
        raise ControlLoopError('could not configure Matter consumer', errors=[str(err)])


async def _prepare_tuya_cloud(consumer_connection: TuyaCloudConnection) -> PowerConsumer:
    """
    Establish a power consumer connection using Tuya.

    Does not change the control state in any way.

    Raises:
        ControlLoopError: a connection cannot be established.
    """
    try:
        return TuyaCloudPowerConsumer(
            access_id=consumer_connection.access_id,
            access_secret=consumer_connection.access_secret,
            device_id=consumer_connection.device_id,
            voltage_scale_factor=consumer_connection.voltage_scale_factor,
            current_scale_factor=consumer_connection.current_scale_factor,
            power_scale_factor=consumer_connection.power_scale_factor,
            calibration_factor=consumer_connection.calibration_factor,
            cache_duration=consumer_connection.cache_duration,
            include_accumulated_energy=consumer_connection.include_accumulated_energy,
            connect_timeout=consumer_connection.connect_timeout,
            read_timeout=consumer_connection.read_timeout,
        )
    except Exception as err:
        raise ControlLoopError('could not connect to the Tuya device', errors=[str(err)])


async def _prepare_tuya_local(connection: TuyaLocalConnection) -> PowerConsumer:
    """
    Construct a Tuya LAN power consumer without connecting to the device.
    """
    try:
        return TuyaLocalPowerConsumer(
            host=connection.host,
            device_id=connection.device_id,
            local_key=connection.local_key,
            version=connection.version,
            calibration_factor=connection.calibration_factor,
            timeout=connection.timeout,
            cache_duration=connection.cache_duration,
        )
    except Exception as err:
        raise ControlLoopError('could not configure Tuya LAN consumer', errors=[str(err)])


async def _prepare_open_meteo_forecaster(forecaster_connection: OpenMeteoConnection) -> SolarForecaster:
    """
    Construct an Open-Meteo solar forecaster and prepare its HTTP client.

    Args:
        forecaster_connection: Open-Meteo forecast configuration.

    Returns:
        The configured solar forecaster.

    Raises:
        ControlLoopError: If the forecaster cannot be constructed.
    """
    try:
        forecaster = OpenMeteoForecaster(
            latitude=forecaster_connection.latitude,
            longitude=forecaster_connection.longitude,
            panel_orientation=forecaster_connection.panel_orientation,
            panel_tilt=forecaster_connection.panel_tilt,
            panel_capacity=forecaster_connection.panel_capacity,
            panel_temperature_coefficient=forecaster_connection.panel_temperature_coefficient,
            inverter_limit=forecaster_connection.inverter_limit,
            inverter_efficiency=forecaster_connection.inverter_efficiency,
            eastern_horizon_cutoff=forecaster_connection.eastern_horizon_cutoff,
            western_horizon_cutoff=forecaster_connection.western_horizon_cutoff,
        )
    except Exception as err:
        raise ControlLoopError('could not connect Open-Meteo', errors=[str(err)])
    async with _prepare_delegate(forecaster.close):
        await forecaster.prepare()
    return forecaster


def _notify_control_listener(listener: ChangeListener) -> None:
    """
    Schedule a control listener callback after a control step has released its state locks.
    """
    schedule_change_listener(listener, name='Control listener')


@asynccontextmanager
async def _configuration_update(state: _ControlState, selects_policy: bool) -> AsyncIterator[Callable[[], None]]:
    """
    Run an unconditional configuration update and queue its settings snapshot.

    The caller applies the change inside the context and calls the yielded
    check before modifying settings. On normal exit, advance
    the revision and, if persistence is accepting snapshots, take and queue a
    settings snapshot under the same connections lock. On an
    exception from the body, skip queueing. The caller owns preparation and any
    rollback. Slot paths that can ignore requests or need a prebuilt snapshot
    use _configuration_turn and call _queue_settings_snapshot only after
    applying a change.

    Args:
        state: Control state that owns the configuration and snapshot writer.
        selects_policy: Whether to defer this update during a power controller slot-replace.

    Yields:
        A synchronous deadline check to run after validation with the settings lock held.
    """
    turn = _policy_configuration_turn(state) if selects_policy else _configuration_turn(state, admitted=False)
    async with turn:
        yield partial(_require_before_cutoff, state)
        state.configuration_revision += 1
        if state.settings_writer.accepting:
            snapshot = _take_settings_snapshot(state, consumers=None)
            _queue_settings_snapshot(state, snapshot)


@asynccontextmanager
async def _policy_configuration_turn(state: _ControlState) -> AsyncIterator[None]:
    """
    Admit policy selections in arrival order after a power controller slot-replace settles.

    Register waiting requests for shutdown cancellation. Wait outside the
    configuration turn and acquire the settings lock before checking settlement
    again. A prepared replacement may become ready during either lock wait.
    Hold both locks through commit once the request crosses the gate.
    """
    _require_configuration(state)
    task = asyncio.current_task()
    assert task is not None
    if not _STARTUP_CONFIGURATION.get():
        state.deferred_policy_updates.add(task)
    settled = state.controller_replacement_settled
    try:
        async with state.policy_update_lock:
            while True:
                await settled.wait()
                async with _configuration_turn(state, admitted=False):
                    if not settled.is_set():
                        continue
                    async with state.control.lock:
                        if not settled.is_set():
                            continue
                        state.deferred_policy_updates.discard(task)
                        yield
                        return
    finally:
        state.deferred_policy_updates.discard(task)


def _take_settings_snapshot(state: _ControlState, *, consumers: Mapping[str, ConsumerConnection] | None) -> Settings:
    """
    Take a complete settings snapshot while the caller holds the connections lock.

    This function does not queue the snapshot for persistence. The caller
    decides whether to pass the returned snapshot to `_queue_settings_snapshot()`.

    Args:
        state: Source of the policy values and delegate slot connection settings.
        consumers: Proposed consumer connection settings for a slot update, or
            None to use the current consumer connection settings.

    Returns:
        A detached settings snapshot. A proposed consumer snapshot must be
        queued only if that proposal is applied.
    """
    require_locks_held(state.connections.lock)
    return configuration.take_settings_snapshot(
        state.control.copy_requested_control(),
        controller=state.connections.controller_settings,
        pricer=state.connections.pricer_settings,
        forecaster=state.connections.forecaster_settings,
        consumers=state.connections.consumers_settings if consumers is None else consumers,
    )


def _queue_settings_snapshot(state: _ControlState, snapshot: Settings) -> None:
    """
    Queue a prepared settings snapshot for persistence without suspension.

    The caller must hold the connections lock, apply the change, and assign
    its configuration revision before calling this function. The snapshot must
    describe that revision. SettingsWriter handles admission and disk I/O.
    An ignored offer leaves the writer's pending snapshot intact.

    Args:
        state: Control state containing the configuration revision and writer.
        snapshot: Complete, detached settings snapshot whose ownership passes
            to the writer.
    """
    require_locks_held(state.connections.lock)
    state.settings_writer.offer(state.configuration_revision, snapshot)


@asynccontextmanager
async def _configuration_turn(
        state: _ControlState,
        *,
        admitted: bool,
) -> AsyncIterator[_ConnectionsState]:
    """
    Admit configuration work and grant the caller a configuration turn.

    Check admission before waiting and again after taking the lock. Track
    ordinary requests while queued so shutdown can cancel them. The shared
    connections lock excludes other configuration changes and the control step
    until the caller exits. Track admitted work so shutdown can await completion.
    The caller owns any change and snapshot queueing within the turn.

    Args:
        state: Control state that owns the lock and admission records.
        admitted: The caller already owns the request and needs only the cut-off check.

    Yields:
        Connection state protected by the connections lock.
    """
    check_admission = _require_before_cutoff if admitted else _require_configuration
    check_admission(state)
    task = asyncio.current_task()
    assert task is not None
    if not admitted and not _STARTUP_CONFIGURATION.get():
        state.queued_configuration.add(task)
    try:
        async with state.connections.lock:
            state.queued_configuration.discard(task)
            check_admission(state)
            finished = asyncio.get_running_loop().create_future()
            state.configuration_changes[task] = finished
            try:
                yield state.connections
            finally:
                del state.configuration_changes[task]
                finished.set_result(None)
    finally:
        state.queued_configuration.discard(task)


def _require_configuration(state: _ControlState) -> None:
    """
    Check admission for new configuration requests.

    Startup requests may proceed before the checkpoint or during shutdown
    until the configuration cut-off.
    """
    _require_before_cutoff(state)
    if state.shutdown_requested and not _STARTUP_CONFIGURATION.get():
        raise asyncio.CancelledError('configuration request cancelled during shutdown')
    if state.startup_pending and not _STARTUP_CONFIGURATION.get():
        raise ControlLoopError('configuration is unavailable before the startup checkpoint')


async def _configure_startup(settings_path: Path | None, settings: Settings | None, force_settings: bool) -> None:
    """
    Select and apply startup settings while the settings writer is paused.

    Prefer readable saved settings unless supplied settings are forced.
    Select the source before applying its elements. A saved source discards
    the pending startup snapshot at the checkpoint even if some elements fail.

    Args:
        settings_path: Saved settings location, or None to disable persistence.
        settings: Supplied startup settings, if available.
        force_settings: Prefer supplied settings when present.
    """
    state = _CONTROL_STATE
    state.settings_writer = SettingsWriter(settings_path)
    saved = None
    if settings_path is not None and (not force_settings or settings is None):
        saved = codec.load_settings(settings_path)

    selected = saved if saved is not None else settings
    if selected is not None:
        await configure_from_settings(selected)

    _require_before_cutoff(state)
    state.startup_restored = saved is not None


def _require_before_cutoff(state: _ControlState) -> None:
    """
    Cancel work at the configuration cut-off or when the absolute deadline expires.

    Check after lock waits and before committing configuration, dispatching a
    command, or reporting a control step result. The runtime supervisor seals
    configuration even when a caller detects expiry first.
    """
    if state.configuration_closed:
        raise asyncio.CancelledError('configuration cut-off reached')
    deadline = state.configuration_deadline
    if deadline is not None and asyncio.get_running_loop().time() >= deadline:
        raise ConfigurationDeadlineExpired('configuration cut-off reached')


def _accept_register_writes() -> bool:
    """
    Admit new client writes after startup and before shutdown.
    """
    state = _CONTROL_STATE
    return not (state.startup_pending or state.shutdown_requested or state.configuration_closed)


def _make_register_manager(state: _ControlState) -> RegisterManager:
    """
    Build a register catalogue backed by the given run's control settings.

    Args:
        state: Control state read and updated by the catalogue's system registers.
    """
    return RegisterManager(
        control_registers=build_control_registers(state.control, read_believed_modes=state.read_believed_modes),
        get_power_status=get_power_status,
        get_price_now=get_price_now,
        publish=_publish_register_bank,
    )


# Initialise global state after the cache delegates have been defined.
_CONTROL_STATE: _ControlState = _ControlState()
_BANK_MANAGER = _BankManager(accept_writes=_accept_register_writes)
_REGISTERS = _make_register_manager(_CONTROL_STATE)
