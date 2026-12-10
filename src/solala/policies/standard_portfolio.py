"""
Build the standard battery and inverter portfolios.
"""

from collections.abc import Mapping
from math import isfinite

from solala.constants import (
    DEFAULT_DISABLE_FEED_IN_PRICE_THRESHOLD,
    DEFAULT_ENABLE_FEED_IN_PRICE_THRESHOLD,
    DEFAULT_FIXED_LIMIT_PCT,
    DEFAULT_START_CHARGE_PRICE_THRESHOLD,
    DEFAULT_STOP_CHARGE_PRICE_THRESHOLD,
)
from solala.control.register_manager import PRICE_STATUS_REGISTER_PREFIX
from solala.modes.modes import BatteryCommand, BatteryMode, FixedLimitInverterMode, InverterCommand, InverterMode
from solala.modes.modes import SimpleInverterMode
from solala.policies.parameters import FloatParameter
from solala.policies.policy import NOCHANGE, BatteryPolicy, InverterPolicy, NoChange
from solala.policies.portfolio import Portfolio
from solala.registers.register_constraint import PERCENTAGE, RegisterConstraint
from solala.registers.types import NUMERIC_REGISTER_TYPES, RegisterValue

BUY_PRICE = f'{PRICE_STATUS_REGISTER_PREFIX}buy_price'
FEED_IN_PRICE = f'{PRICE_STATUS_REGISTER_PREFIX}feed_in_price'
IS_ESTIMATE = f'{PRICE_STATUS_REGISTER_PREFIX}is_estimate'


def manual_key(command: BatteryCommand | InverterCommand) -> str:
    """
    Return the name of a manual entry for a command.
    """
    return f'MANUAL({command.name})'


class IdleBatteryPolicy(BatteryPolicy):
    """
    Keep the previous battery request without reading registers.
    """

    def __init__(self) -> None:
        super().__init__({}, ())

    def execute(self, register_values: Mapping[str, RegisterValue], previous: BatteryMode | None) -> NoChange:
        return NOCHANGE


class IdleInverterPolicy(InverterPolicy):
    """
    Keep the previous inverter request without reading registers.
    """

    def __init__(self) -> None:
        super().__init__({}, ())

    def execute(self, register_values: Mapping[str, RegisterValue], previous: InverterMode | None) -> NoChange:
        return NOCHANGE


class ManualBatteryPolicy(BatteryPolicy):
    """
    Request the battery mode selected by the operator.
    """

    def __init__(self, command: BatteryCommand) -> None:
        super().__init__({}, ())
        self._mode = BatteryMode(command=command)

    def execute(self, register_values: Mapping[str, RegisterValue], previous: BatteryMode | None) -> BatteryMode:
        return self._mode


class ManualInverterPolicy(InverterPolicy):
    """
    Request the simple inverter mode selected by the operator.
    """

    def __init__(self, mode: SimpleInverterMode) -> None:
        super().__init__({}, ())
        self._mode = mode

    def execute(self, register_values: Mapping[str, RegisterValue], previous: InverterMode | None) -> SimpleInverterMode:
        return self._mode


class ManualFixedLimitPolicy(InverterPolicy):
    """
    Request a fixed inverter limit using the current percentage parameter.
    """

    def __init__(self, percent: float) -> None:
        self._limit = FloatParameter(percent, (PERCENTAGE,))
        super().__init__({'fixed_limit_pct': self._limit}, ())

    def execute(
            self,
            register_values: Mapping[str, RegisterValue],
            previous: InverterMode | None,
    ) -> FixedLimitInverterMode:
        return FixedLimitInverterMode(limit_pct=self._limit.value)


class CheapChargePolicy(BatteryPolicy):
    """
    Select battery charging based on the configured price thresholds.
    """

    def __init__(self, start: float, stop: float) -> None:
        """
        Register the charging thresholds and required buy-price inputs.

        Args:
            start: Buy-price threshold below which to force charging.
            stop: Buy-price threshold above which to enable normal battery operation.
        """
        self._start = FloatParameter(start, (_FINITE_PRICE,))
        self._stop = FloatParameter(stop, (_FINITE_PRICE,))
        super().__init__(
            {
                'start_charge_price_threshold': self._start,
                'stop_charge_price_threshold': self._stop,
            }, (BUY_PRICE, IS_ESTIMATE),
        )

    def execute(
            self,
            register_values: Mapping[str, RegisterValue],
            previous: BatteryMode | None,
    ) -> BatteryMode | NoChange:
        """
        Force charging below the start threshold and enable the battery above the stop threshold.

        Args:
            register_values: Published buy price and estimate flag.
            previous: Previous requested mode, or None if no mode has been requested.

        Returns:
            The new requested mode, or NOCHANGE for an estimate or a price in the threshold band.

        Raises:
            ValueError: A reported actual price is invalid.
        """
        if register_values[IS_ESTIMATE] is not False:
            return NOCHANGE
        price = _price(register_values[BUY_PRICE])
        if price < self._start.value:
            return BatteryMode(command=BatteryCommand.FORCE_CHARGE)
        if price > self._stop.value:
            return BatteryMode(command=BatteryCommand.ENABLE)
        return NOCHANGE


class NegFeedInZeroExportPolicy(InverterPolicy):
    """
    Select zero export using the configured feed-in price thresholds.
    """

    def __init__(self, disable: float, enable: float) -> None:
        """
        Register the export thresholds and required feed-in-price inputs.

        Args:
            disable: Feed-in-price threshold below which to request zero export.
            enable: Feed-in-price threshold above which to enable export.
        """
        self._disable = FloatParameter(disable, (_FINITE_PRICE,))
        self._enable = FloatParameter(enable, (_FINITE_PRICE,))
        super().__init__(
            {
                'disable_export_price_threshold': self._disable,
                'enable_export_price_threshold': self._enable,
            }, (FEED_IN_PRICE, IS_ESTIMATE),
        )

    def execute(
            self,
            register_values: Mapping[str, RegisterValue],
            previous: InverterMode | None,
    ) -> InverterMode | NoChange:
        """
        Choose an export mode using the actual feed-in price and previous request.

        Args:
            register_values: Published feed-in price and estimate flag.
            previous: Previous requested mode, or None if no mode has been requested.

        Returns:
            The new requested mode, or NOCHANGE for an estimate or a price in the threshold
            band. A previous fixed limit uses zero export within the threshold band.

        Raises:
            ValueError: A reported actual price is invalid.
        """
        if register_values[IS_ESTIMATE] is not False:
            return NOCHANGE
        price = _price(register_values[FEED_IN_PRICE])
        if price > self._enable.value:
            return SimpleInverterMode(command=InverterCommand.ENABLE)
        if price < self._disable.value or isinstance(previous, FixedLimitInverterMode):
            return SimpleInverterMode(command=InverterCommand.ZERO_EXPORT)
        return NOCHANGE


def _price(value: RegisterValue) -> float:
    """
    Validate a published price before a policy compares it with a threshold.

    Raises:
        ValueError: The register value is nonnumeric, Boolean, or non-finite.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value):
        raise ValueError('A finite price is required')
    return value


def _valid_price(value: RegisterValue) -> bool:
    try:
        _price(value)
    except (ValueError, OverflowError):
        return False
    return True


_FINITE_PRICE = RegisterConstraint(
    description='Finite price', accepts=_valid_price, supported_types=NUMERIC_REGISTER_TYPES,
)


def build_battery_portfolio(
        *,
        start: float = DEFAULT_START_CHARGE_PRICE_THRESHOLD,
        stop: float = DEFAULT_STOP_CHARGE_PRICE_THRESHOLD,
) -> Portfolio[BatteryPolicy]:
    """
    Create independent standard battery policies and parameter registers.
    """
    return Portfolio(
        {
            'IDLE': IdleBatteryPolicy(),
            **{manual_key(command): ManualBatteryPolicy(command) for command in BatteryCommand},
            'CHEAP_CHARGE': CheapChargePolicy(start, stop),
        },
    )


def build_inverter_portfolio(
        *,
        percent: float = DEFAULT_FIXED_LIMIT_PCT,
        disable: float = DEFAULT_DISABLE_FEED_IN_PRICE_THRESHOLD,
        enable: float = DEFAULT_ENABLE_FEED_IN_PRICE_THRESHOLD,
) -> Portfolio[InverterPolicy]:
    """
    Create independent standard inverter policies and parameter registers.
    """
    return Portfolio(
        {
            'IDLE': IdleInverterPolicy(),
            manual_key(InverterCommand.ENABLE): ManualInverterPolicy(SimpleInverterMode(command=InverterCommand.ENABLE)),
            manual_key(InverterCommand.DISABLE): ManualInverterPolicy(SimpleInverterMode(command=InverterCommand.DISABLE)),
            manual_key(InverterCommand.FIXED_LIMIT): ManualFixedLimitPolicy(percent),
            manual_key(InverterCommand.ZERO_EXPORT): ManualInverterPolicy(SimpleInverterMode(command=InverterCommand.ZERO_EXPORT)),
            'NEG_FEED_IN_ZERO_EXPORT': NegFeedInZeroExportPolicy(disable, enable),
        },
    )
