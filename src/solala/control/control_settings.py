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
was attempted. The injected configuration update context serialises policy
and parameter changes with delegate slot changes and queues a settings snapshot
after applying the change.

`ControlStepSettings` holds the selected policy objects, a detached
`ControlMode` working copy, and the battery and inverter request revisions
captured for one control step. The control loop can modify the working copy
during policy evaluation. The revisions let
`ControlSettings` apply failure reports only to requests that are still current.

"""

from asyncio import Event
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager, nullcontext
from dataclasses import dataclass, fields, replace
from sys import float_info

from solala.control.control_loop_error import ControlLoopError
from solala.control.control_mode import ControlMode
from solala.modes.modes import BatteryCommand, BatteryMode, FixedLimitInverterMode, InverterCommand, InverterMode
from solala.policies.policy import BatteryPolicy, InverterPolicy, NOCHANGE
from solala.policies.standard_portfolio import (
    IdleBatteryPolicy, IdleInverterPolicy, ManualBatteryPolicy, ManualFixedLimitPolicy, ManualInverterPolicy,
    build_battery_portfolio, build_inverter_portfolio, manual_key,
)
from solala.utils.async_rlock import require_locks_held
from solala.utils.ordered_async_rlock import OrderedAsyncRLock


@dataclass(frozen=True, kw_only=True)
class ControlUpdate:
    """
    A partial control update. Omitted fields retain their current values.
    """

    battery_mode: BatteryMode | None = None
    inverter_mode: InverterMode | None = None
    battery_policy: str | None = None
    inverter_policy: str | None = None
    fixed_limit_pct: float | None = None
    disable_export_price_threshold: float | None = None
    enable_export_price_threshold: float | None = None
    start_charge_price_threshold: float | None = None
    stop_charge_price_threshold: float | None = None


@dataclass(frozen=True)
class ControlStepSettings:
    """
    The selected policies, working copy, and request revisions for a control step.
    """

    mode: ControlMode
    battery_policy: BatteryPolicy
    inverter_policy: InverterPolicy
    battery_revision: int
    inverter_revision: int


class ControlSettings:
    """
    Own operator requests and the reported mode used by the loop.

    The injected configuration update context owns admission and settings
    snapshot queueing. ControlSettings owns validation and publication of
    current policies and policy parameters.
    """

    def __init__(
            self,
            *,
            persist_change: Callable[[bool], AbstractAsyncContextManager[Callable[[], None] | None]] | None = None,
            on_update: Callable[[ControlMode], None] | None = None,
            changed: Event | None = None,
    ) -> None:
        """
        Initialise control requests and bind the hooks for configuration changes.

        Args:
            persist_change: Factory for the configuration update context. The
                control loop provides admission and settings snapshot queueing.
                Pass True if the request selects a policy or requests a manual mode.
                The context may yield a check to run immediately before committing.
            on_update: Callback invoked after applying the change and leaving
                the configuration update context.
            changed: Event used to wake the control loop.
        """
        self._lock = OrderedAsyncRLock(20)
        self._persist_change = persist_change
        self._on_update = on_update
        self._changed = changed if changed is not None else Event()
        self._requested = ControlMode()
        self._battery_policy: BatteryPolicy = IdleBatteryPolicy()
        self._inverter_policy: InverterPolicy = IdleInverterPolicy()
        self._battery_revision = 0
        self._inverter_revision = 0
        self._battery_failed = False
        self._inverter_failed = False

    async def request_battery_mode(self, mode: BatteryCommand) -> None:
        """
        Request a battery mode and select manual battery policy.
        """
        if not isinstance(mode, BatteryCommand):
            raise ControlLoopError('Invalid battery command')
        await self.update(ControlUpdate(battery_policy=manual_key(mode)))

    async def request_inverter_mode(self, mode: InverterCommand) -> None:
        """
        Request an inverter mode and select manual inverter policy.
        """
        if not isinstance(mode, InverterCommand):
            raise ControlLoopError('Invalid inverter command')
        await self.update(ControlUpdate(inverter_policy=manual_key(mode)))

    async def update(self, update: ControlUpdate) -> None:
        """
        Validate and apply the supplied settings as one user request.

        Raises:
            ControlLoopError: If a selected policy or parameter is invalid.
        """
        await self._apply(update)

    async def restore(self, update: ControlUpdate) -> None:
        """
        Apply saved portfolio selections and parameters through normal validation.
        """
        await self._apply(update)

    async def _apply(self, update: ControlUpdate) -> None:
        """
        Apply the policy and parameter stage of a configuration update.

        Validate the merged request and resolve policy keys and parameters to
        policy objects before publishing the full update under the settings
        lock. Wake the control loop after assignment. The injected
        configuration update context queues the settings snapshot on exit.
        Invoke the reporting callback after leaving the context.
        """
        changes = {
            field.name: value
            for field in fields(update)
            if (value := getattr(update, field.name)) is not None
        }
        if isinstance(update.inverter_mode, FixedLimitInverterMode):
            changes.setdefault('fixed_limit_pct', update.inverter_mode.limit_pct)
        selects_policy = any(value is not None for value in (
            update.battery_policy, update.inverter_policy, update.battery_mode, update.inverter_mode,
        ))
        persist = nullcontext() if self._persist_change is None else self._persist_change(selects_policy)
        async with persist as check_commit:
            async with self._lock:
                current = self._requested
                candidate = replace(current, **changes)
                if update.battery_mode is not None and update.battery_policy is None and (
                        isinstance(self._battery_policy, (IdleBatteryPolicy, ManualBatteryPolicy))
                ):
                    candidate.battery_policy = manual_key(update.battery_mode.command)
                if update.inverter_mode is not None and update.inverter_policy is None and (
                        isinstance(self._inverter_policy, (IdleInverterPolicy, ManualInverterPolicy, ManualFixedLimitPolicy))
                ):
                    candidate.inverter_policy = manual_key(update.inverter_mode.command)
                _validate(candidate)
                battery = build_battery_portfolio(
                    start=candidate.start_charge_price_threshold, stop=candidate.stop_charge_price_threshold,
                )
                inverter = build_inverter_portfolio(
                    percent=candidate.fixed_limit_pct, disable=candidate.disable_export_price_threshold,
                    enable=candidate.enable_export_price_threshold,
                )
                battery_policy = battery.get(candidate.battery_policy)
                inverter_policy = inverter.get(candidate.inverter_policy)
                if battery_policy is None or inverter_policy is None:
                    raise ControlLoopError('Unknown portfolio policy')
                if isinstance(battery_policy, ManualBatteryPolicy):
                    mode = battery_policy.execute({}, previous=current.battery_mode)
                    if mode != NOCHANGE:
                        candidate.battery_mode = mode
                if isinstance(inverter_policy, (ManualInverterPolicy, ManualFixedLimitPolicy)):
                    inverter_mode = inverter_policy.execute({}, previous=current.inverter_mode)
                    if inverter_mode != NOCHANGE:
                        candidate.inverter_mode = inverter_mode
                if check_commit is not None:
                    check_commit()
                if update.battery_mode is not None or update.battery_policy is not None:
                    self._battery_revision += 1
                if update.inverter_mode is not None or update.inverter_policy is not None:
                    self._inverter_revision += 1
                if update.battery_mode is not None or update.battery_policy is not None:
                    self._battery_failed = False
                if update.inverter_mode is not None or update.inverter_policy is not None:
                    self._inverter_failed = False
                self._requested = candidate
                self._battery_policy = battery_policy
                self._inverter_policy = inverter_policy
                reported = self._reported_mode()
                self._changed.set()
        if self._on_update is not None:
            self._on_update(reported)

    async def snapshot(self) -> ControlMode:
        """
        Return a detached copy of the requested settings.
        """
        async with self._lock:
            return self.copy_requested_control()

    def copy_requested_control(self) -> ControlMode:
        """
        Copy the current request and parameters synchronously on the owning loop.

        The copy and publication are both synchronous on the owning event loop.
        A caller assembling a settings snapshot acquires the connections lock
        to keep the copy consistent with the connection settings.
        """
        return self._requested.copy()

    async def status_snapshot(self) -> ControlMode:
        """
        Return the current settings with failed one-shot modes reported as UNKNOWN.
        """
        async with self._lock:
            return self._reported_mode()

    def reset_wakeup(self) -> Event:
        """
        Create the wakeup event for a new run and return it to the control loop.

        Call after the previous run has stopped waiting on its event.

        Returns:
            The event that settings updates will signal during the new run.
        """
        self._changed = Event()
        return self._changed

    async def take_for_step(self) -> ControlStepSettings:
        """
        Capture resolved policies and a working copy for the next control step.

        Capture both under the settings lock and acknowledge the pending wakeup.
        """
        async with self._lock:
            self._changed.clear()
            return ControlStepSettings(
                mode=self._reported_mode(),
                battery_policy=self._battery_policy,
                inverter_policy=self._inverter_policy,
                battery_revision=self._battery_revision,
                inverter_revision=self._inverter_revision,
            )

    async def report_failed_modes(self, step: ControlStepSettings, *, battery: bool, inverter: bool) -> None:
        """
        Record whether each still-current request has an uncertain one-shot outcome.
        """
        async with self._lock:
            if step.battery_revision == self._battery_revision:
                self._battery_failed = battery
            if step.inverter_revision == self._inverter_revision:
                self._inverter_failed = inverter

    @property
    def lock(self) -> OrderedAsyncRLock:
        """
        Expose the settings lock for controller configuration updates.

        Acquire it after the connections lock and before the cache lock.
        """
        return self._lock

    def reset_for_controller_change(self) -> None:
        """
        Reset requested modes and current policies under the caller-held settings lock.

        Advance both request revisions to discard late command outcomes from
        the previous controller. The controller configuration update owns the
        settings snapshot.

        Raises:
            RuntimeError: If the current task does not hold the settings lock.
        """
        require_locks_held(self._lock)
        self._requested = replace(
            self._requested,
            battery_mode=None,
            inverter_mode=None,
            battery_policy='IDLE',
            inverter_policy='IDLE',
        )
        self._battery_policy = IdleBatteryPolicy()
        self._inverter_policy = IdleInverterPolicy()
        self._battery_revision += 1
        self._inverter_revision += 1
        self._battery_failed = self._inverter_failed = False

    def _reported_mode(self) -> ControlMode:
        """
        Copy the requested state and report failed one-shot modes as unknown.
        """
        mode = self._requested.copy()
        if self._battery_failed:
            mode.battery_mode = None
        if self._inverter_failed:
            mode.inverter_mode = None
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
