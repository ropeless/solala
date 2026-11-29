"""
Manage requested battery and inverter modes, policies, and parameters.

A ControlMode (solala.control.control_mode) specifies the operating modes, policies, and
associated policy parameters. It is used by the control loop to control inverters and batteries
of a home solar energy system. (Control is via a PowerController delegate.)

The `control_settings` module accepts requests to change battery and inverter
modes, policies, and parameters. The GUI's control buttons and the writable
control registers submit updates here.

`ControlSettings.status_snapshot()` reports the requested settings with failed
one-shot modes shown as `UNKNOWN`. The control loop uses this snapshot and its
policy decisions to report the current control state.

There are three classes in this module, each with distinct responsibilities.

`ControlUpdate` describes a requested change to one or more control settings.
Omitted fields keep their current values.

A single `ControlSettings` object is created by the control loop module. It is the communication
channel into the control loop. `ControlSettings` validates each update atomically, wakes
the loop, and supplies a snapshot. It tracks request revisions
so a late failure can only affect the reported mode for the request that
was attempted. The injected persistence context coordinates saving
accepted updates with changes to device connections.

`ControlStepSettings` holds a detached `ControlMode` working copy and the
battery and inverter request revisions captured for one loop step. The loop
can modify its copy during policy evaluation. The revisions let
`ControlSettings` apply failure reports only to requests that are still current.

"""

from asyncio import Event
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager, nullcontext
from dataclasses import dataclass, fields, replace
from sys import float_info

from solala.control.control_loop_error import ControlLoopError
from solala.control.control_mode import BatteryMode, BatteryPolicy, ControlMode, InverterMode, InverterPolicy
from solala.utils.ordered_async_rlock import OrderedAsyncRLock


@dataclass(frozen=True, kw_only=True)
class ControlUpdate:
    """
    A partial control update. Omitted fields retain their current values.
    """

    battery_mode: BatteryMode | None = None
    inverter_mode: InverterMode | None = None
    battery_policy: BatteryPolicy | None = None
    inverter_policy: InverterPolicy | None = None
    fixed_limit_pct: float | None = None
    disable_export_price_threshold: float | None = None
    enable_export_price_threshold: float | None = None
    start_charge_price_threshold: float | None = None
    stop_charge_price_threshold: float | None = None


@dataclass(frozen=True)
class ControlStepSettings:
    """
    The control loop's working copy and the revisions it can report against.
    """

    mode: ControlMode
    battery_revision: int
    inverter_revision: int


class ControlSettings:
    """
    Own user requests and the reported mode used by the loop and settings file.

    The persistence context coordinates changes with connection settings and
    queues the full settings snapshot after a successful update.
    """

    def __init__(
            self,
            *,
            persist_change: Callable[[], AbstractAsyncContextManager[object]] = nullcontext,
            on_update: Callable[[ControlMode], None] | None = None,
            changed: Event | None = None,
    ) -> None:
        self._lock = OrderedAsyncRLock(20)
        self._persist_change = persist_change
        self._on_update = on_update
        self._changed = changed if changed is not None else Event()
        self._requested = ControlMode()
        self._battery_revision = 0
        self._inverter_revision = 0
        self._battery_failed = False
        self._inverter_failed = False

    async def request_battery_mode(self, mode: BatteryMode) -> None:
        """
        Request a battery mode and select manual battery policy.
        """
        await self.update(ControlUpdate(battery_mode=mode, battery_policy=BatteryPolicy.MANUAL))

    async def request_inverter_mode(self, mode: InverterMode) -> None:
        """
        Request an inverter mode and select manual inverter policy.
        """
        await self.update(ControlUpdate(inverter_mode=mode, inverter_policy=InverterPolicy.MANUAL))

    async def update(self, update: ControlUpdate) -> None:
        """
        Validate and apply the supplied settings as one user request.

        Raises:
            ControlLoopError: If a mode is UNKNOWN or a parameter is invalid.
        """
        if update.battery_mode is BatteryMode.UNKNOWN or update.inverter_mode is InverterMode.UNKNOWN:
            raise ControlLoopError('UNKNOWN is not a requestable control mode')
        await self._apply(update)

    async def restore(self, update: ControlUpdate) -> None:
        """
        Apply saved settings, allowing UNKNOWN modes from the settings file.
        """
        await self._apply(update)

    async def _apply(self, update: ControlUpdate) -> None:
        changes = {
            field.name: value
            for field in fields(update)
            if (value := getattr(update, field.name)) is not None
        }
        async with self._persist_change():
            async with self._lock:
                current = self._requested
                candidate = replace(current, **changes)
                _validate(candidate)
                if update.battery_mode is not None or candidate.battery_policy != current.battery_policy:
                    self._battery_revision += 1
                if update.inverter_mode is not None or candidate.inverter_policy != current.inverter_policy:
                    self._inverter_revision += 1
                if update.battery_mode is not None:
                    self._battery_failed = False
                if update.inverter_mode is not None:
                    self._inverter_failed = False
                self._requested = candidate
                reported = self._reported_mode()
                self._changed.set()
        if self._on_update is not None:
            self._on_update(reported)

    async def snapshot(self) -> ControlMode:
        """
        Return a detached copy of the requested settings.
        """
        async with self._lock:
            return self._requested.copy()

    async def status_snapshot(self) -> ControlMode:
        """
        Return the current settings with failed one-shot modes reported as UNKNOWN.
        """
        async with self._lock:
            return self._reported_mode()

    async def take_for_step(self) -> ControlStepSettings:
        """
        Take the next step's working copy and acknowledge the pending wakeup.
        """
        async with self._lock:
            self._changed.clear()
            return ControlStepSettings(self._reported_mode(), self._battery_revision, self._inverter_revision)

    async def report_failed_modes(self, step: ControlStepSettings, *, battery: bool, inverter: bool) -> None:
        """
        Report failures only for requests still current when the step completes.
        """
        async with self._lock:
            if battery and step.battery_revision == self._battery_revision:
                self._battery_failed = True
            if inverter and step.inverter_revision == self._inverter_revision:
                self._inverter_failed = True

    async def reset_for_controller_change(self) -> None:
        """
        Reset mode and policy requests when the connection is replaced.

        The connection change owns settings persistence.
        """
        async with self._lock:
            self._requested = replace(
                self._requested,
                battery_mode=BatteryMode.UNKNOWN,
                inverter_mode=InverterMode.UNKNOWN,
                battery_policy=BatteryPolicy.MANUAL,
                inverter_policy=InverterPolicy.MANUAL,
            )
            self._battery_revision += 1
            self._inverter_revision += 1
            self._battery_failed = self._inverter_failed = False

    def _reported_mode(self) -> ControlMode:
        mode = self._requested.copy()
        if self._battery_failed:
            mode.battery_mode = BatteryMode.UNKNOWN
        if self._inverter_failed:
            mode.inverter_mode = InverterMode.UNKNOWN
        return mode


def is_finite_price(value: float) -> bool:
    """
    Check that a price is finite and representable as a float.
    """
    return -float_info.max <= value <= float_info.max


def _validate(mode: ControlMode) -> None:
    """
    Validate numeric parameters and threshold ordering before publishing settings.

    Raises:
        ControlLoopError: If a numeric parameter is boolean or non-finite,
            fixed_limit_pct is outside 0–100, or a threshold pair is out of order.
    """
    if isinstance(mode.fixed_limit_pct, bool):
        raise ControlLoopError('fixed_limit_pct must be numeric')
    if not 0 <= mode.fixed_limit_pct <= 100:
        raise ControlLoopError('fixed inverter limit must be a finite percentage from 0 to 100')

    for name, threshold in (
            ('disable_export_price_threshold', mode.disable_export_price_threshold),
            ('enable_export_price_threshold', mode.enable_export_price_threshold),
            ('start_charge_price_threshold', mode.start_charge_price_threshold),
            ('stop_charge_price_threshold', mode.stop_charge_price_threshold),
    ):
        if isinstance(threshold, bool):
            raise ControlLoopError(f'{name} must be numeric')
        if not is_finite_price(threshold):
            raise ControlLoopError(f'{name} must be finite')

    if mode.disable_export_price_threshold >= mode.enable_export_price_threshold:
        raise ControlLoopError('export price threshold: disable must be less than enable')
    if mode.start_charge_price_threshold >= mode.stop_charge_price_threshold:
        raise ControlLoopError('charge price threshold: start must be less than stop')
