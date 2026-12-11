"""
Define connection settings for delegate preparation.

The role unions select the connection settings model by its type discriminator.
The control package consumes validated descriptions to prepare delegates.
"""

from datetime import time
import math
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from solala.constants import (
    DEFAULT_EASTERN_HORIZON_CUTOFF,
    DEFAULT_INVERTER_EFFICIENCY,
    DEFAULT_INVERTER_LIMIT,
    DEFAULT_PANEL_TEMPERATURE_COEFFICIENT,
    DEFAULT_WESTERN_HORIZON_CUTOFF,
)
from solala.delegates.solar_forecaster.dummy_solar_forecaster import dummy_solar_forecaster
from solala.delegates.power_consumer.dummy_power_consumer import dummy_power_consumer
from solala.delegates.power_pricer.dummy_power_pricer import dummy_power_pricer
from solala.delegates.power_controller.dummy_power_controller import dummy_power_controller
from solala.utils.dummy_failure import DummyFailure


class _ConnectionDescription(BaseModel):
    """
    Reject unknown fields in a delegate's connection settings.
    """

    model_config = ConfigDict(extra='forbid')


class DummyControllerFailure(DummyFailure):
    """
    Restrict simulated controller failures to supported operations.
    """

    location: dummy_power_controller.FailureLocation


class DummyControllerConnection(_ConnectionDescription):
    """
    Configure a simulated power controller and its power limits.

    Attributes:
        inverter_limit: Maximum simulated inverter output in watts.
        house_power: Simulated household power consumption in watts.
        max_charge_param: Maximum battery charging power in watts.
        max_discharge_param: Maximum battery discharging power in watts.
        failure: Optional simulated failure configuration.
    """
    type: Literal['dummy'] = 'dummy'

    inverter_limit: float = 8000
    house_power: float = 3000
    max_charge_param: float = 3000
    max_discharge_param: float = 3000
    failure: DummyControllerFailure | None = None


class DummyPricerFailure(DummyFailure):
    """
    Restrict simulated price failures to supported operations.
    """

    location: dummy_power_pricer.FailureLocation


class DummyPricerConnection(_ConnectionDescription):
    """
    Configure a simulated electricity pricer and an optional demand window.

    Attributes:
        buy_price_min: Lower bound for simulated electricity purchase prices.
        buy_price_max: Upper bound for simulated electricity purchase prices.
        feed_in_price_discount_min: Lower bound for the simulated feed-in price discount.
        feed_in_price_discount_max: Upper bound for the simulated feed-in price discount.
        cur_price_is_estimate: Whether the current simulated price is marked as estimated.
        demand_window: Optional start and end times of a demand window.
        failure: Optional simulated failure configuration.
    """
    type: Literal['dummy'] = 'dummy'

    buy_price_min: float = 1
    buy_price_max: float = 20
    feed_in_price_discount_min: float = 2
    feed_in_price_discount_max: float = 5
    cur_price_is_estimate: bool = False
    demand_window: tuple[time, time] | None = None
    failure: DummyPricerFailure | None = None


class DummyConsumerFailure(DummyFailure):
    """
    Restrict simulated consumer failures to supported operations.
    """

    location: dummy_power_consumer.FailureLocation


class DummyConsumerConnection(_ConnectionDescription):
    """
    Configure a simulated power consumer.

    Attributes:
        voltage: Simulated supply voltage in volts.
        current: Simulated current in amperes.
        power: Active power in watts. Defaults to voltage multiplied by
                current when omitted. If not None, then must be <= voltage * current.
        on: Is the device switched on. Defaults to True.
        failure: Optional simulated failure configuration.
        can_switch: Whether the simulated consumer supports switching.
        include_accumulated_energy: Whether to expose simulated accumulated energy.
    """
    type: Literal['dummy'] = 'dummy'

    voltage: float = 240
    current: float = 0
    power: float | None = None
    on: bool = True
    failure: DummyConsumerFailure | None = None
    can_switch: bool = True
    include_accumulated_energy: bool = True


class DummyForecasterFailure(DummyFailure):
    """
    Restrict solar forecast fault injection to supported operations.
    """
    location: dummy_solar_forecaster.FailureLocation


class DummySolarForecasterConnection(_ConnectionDescription):
    """
    Configure a simulated solar forecaster.

    Attributes:
        panel_capacity: Rated solar panel capacity in watts.
        inverter_limit: Maximum inverter output in watts.
        failure: Optional configured simulated failure.
    """
    type: Literal['dummy'] = 'dummy'

    panel_capacity: float = 9000
    inverter_limit: float = 8000
    failure: DummyForecasterFailure | None = None


class ModbusControllerConnection(_ConnectionDescription):
    """
    Configure Modbus power controller.

    Attributes:
        address: Master and optional slave MAC or IP addresses, in that order,
            separated by commas, semicolons, ampersands, or whitespace.
        master_device_id: Modbus device identifier for the master inverter.
        meter_device_id: Modbus device identifier for the meter.
        slave_device_id: Modbus device identifier for the slave inverter.
        power_control_slaves: Whether to apply inverter power curtailment to
            slave inverters as well as the master.
        default_MinRsvPct: Default minimum battery reserve from 0 to 100 percent.
        default_WMaxLimPct_RvrtTms: Default inverter control reversion time in seconds.
    """
    type: Literal['modbus'] = 'modbus'

    address: str  # The MAC or IP address of the master then slave controllers, separated by commas, semicolons, ampersands, or whitespace.
    master_device_id: int = 1
    meter_device_id: int = 200
    slave_device_id: int = 1
    power_control_slaves: bool = False
    default_MinRsvPct: float = Field(default=7.0, ge=0, le=100, allow_inf_nan=False)
    default_WMaxLimPct_RvrtTms: int = 11

    @field_validator('default_MinRsvPct', mode='before')
    @classmethod
    def _reject_boolean_reserve(cls, value: object) -> object:
        """
        Reject booleans before numeric coercion of the battery reserve.
        """
        if isinstance(value, bool):
            raise ValueError('Battery reserve must be a numeric percentage')
        return value


class AmberPricerConnection(_ConnectionDescription):
    """
    Configure Amber electricity pricing API access.

    Attributes:
        api_token: Amber API authentication token.
        nmi: National Metering Identifier for the electricity connection.
    """
    type: Literal['amber'] = 'amber'

    api_token: str
    nmi: str


class TeslaWallConnectorConnection(_ConnectionDescription):
    """
    Configure a Tesla Wall Connector using its MAC or IP address.

    Attributes:
        address: MAC or IP address of the connector.
        cache_duration: Lifetime of each cached API response in seconds.
        timeout: HTTP timeout in seconds.
    """
    type: Literal['tesla'] = 'tesla'

    address: str  # MAC or IP address
    cache_duration: float = Field(default=0.1, ge=0, allow_inf_nan=False)
    timeout: float = Field(default=5.0, gt=0, allow_inf_nan=False)


class TuyaCloudConnection(_ConnectionDescription):
    """
    Configure Tuya API access and electrical measurement scaling.

    Attributes:
        access_id: Tuya API access identifier.
        access_secret: Tuya API authentication secret.
        device_id: Identifier of the Tuya device.
        voltage_scale_factor: Multiplier applied to reported voltage values.
        current_scale_factor: Multiplier applied to reported current values.
        power_scale_factor: Multiplier applied to reported power values.
        calibration_factor: Multiplier correcting measured current and power.
        cache_duration: How long to cache the device status. Use this to reduce how often the
            API is called. The default value is 300 seconds (5 minutes).
        include_accumulated_energy: Whether to use Tuya's 'add_ele' as accumulated energy in Wh.
        connect_timeout: Seconds to allow for establishing an HTTP connection.
        read_timeout: Seconds to wait for incoming data before timing out.
    """
    type: Literal['tuya_cloud'] = 'tuya_cloud'

    access_id: str
    access_secret: str
    device_id: str

    voltage_scale_factor: float = 0.1
    current_scale_factor: float = 0.001
    power_scale_factor: float = 0.1
    calibration_factor: float = 1.0
    cache_duration: float = 300
    include_accumulated_energy: bool = False
    connect_timeout: float = Field(default=5.0, gt=0, allow_inf_nan=False)
    read_timeout: float = Field(default=10.0, gt=0, allow_inf_nan=False)

    @field_validator('calibration_factor')
    @classmethod
    def validate_calibration_factor(cls, value: float) -> float:
        """
        Require a positive, finite calibration factor.
        """
        if not math.isfinite(value) or value <= 0:
            raise ValueError('calibration_factor must be positive and finite')
        return value


class TuyaLocalConnection(_ConnectionDescription):
    """
    Configure a Tuya smart plug accessed directly over the LAN.

    Attributes:
        host: Device IP address or hostname.
        device_id: Tuya device identifier.
        local_key: Local encryption key.
        version: Tuya protocol version.
        calibration_factor: Multiplier correcting measured current and power.
        timeout: Socket timeout in seconds.
        cache_duration: Lifetime of a cached LAN status response in seconds.
    """
    type: Literal['tuya_local'] = 'tuya_local'

    host: str
    device_id: str
    local_key: str
    version: float = 3.5
    calibration_factor: float = 1.0
    timeout: float = 5.0
    cache_duration: float = Field(default=0.1, ge=0, allow_inf_nan=False)

    @field_validator('calibration_factor')
    @classmethod
    def validate_calibration_factor(cls, value: float) -> float:
        """
        Require a positive, finite calibration factor.
        """
        if not math.isfinite(value) or value <= 0:
            raise ValueError('calibration_factor must be positive and finite')
        return value


class MatterConnection(_ConnectionDescription):
    """
    Configure a Matter power consumer through a Matter Server.

    Attributes:
        host: Matter Server hostname or IP address.
        port: Matter Server WebSocket port.
        node_id: Commissioned Matter node identifier.
        endpoint_id: Endpoint containing the power consumer.
        token: Optional bearer token for server authentication.
        secure: Whether to use a TLS-protected WebSocket.
        timeout: Seconds allowed for WebSocket setup, sending the command, and
            receiving its matching reply after acquiring the request lock.
        cache_duration: How long to reuse node attributes, in seconds.
    """
    type: Literal['matter'] = 'matter'

    host: str
    port: int
    node_id: int
    endpoint_id: int = 1
    token: str | None = None
    secure: bool = False
    timeout: float = 30
    cache_duration: float = Field(default=0.1, ge=0, allow_inf_nan=False)


class OpenMeteoConnection(_ConnectionDescription):
    """
    Configure the Open-Meteo solar forecast and photovoltaic system model.

    Attributes:
        latitude: Site latitude in degrees.
        longitude: Site longitude in degrees.
        panel_orientation: Panel azimuth in degrees clockwise from true north (0 north, 90 east).
        panel_tilt: Panel inclination in degrees.
        panel_capacity: Rated photovoltaic panel capacity in watts.
        panel_temperature_coefficient: Panel power temperature coefficient.
        inverter_limit: Maximum inverter output in watts.
        inverter_efficiency: Inverter conversion efficiency as a fraction.
        eastern_horizon_cutoff: Elevation below which the eastern horizon blocks direct sunlight.
        western_horizon_cutoff: Elevation below which the western horizon blocks direct sunlight.

    Both cutoffs are in degrees above horizontal. Zero disables shading on that side.
    """
    type: Literal['open_meteo'] = 'open_meteo'

    latitude: float
    longitude: float
    panel_orientation: float
    panel_tilt: float
    panel_capacity: float
    panel_temperature_coefficient: float = DEFAULT_PANEL_TEMPERATURE_COEFFICIENT
    inverter_limit: float = DEFAULT_INVERTER_LIMIT
    inverter_efficiency: float = DEFAULT_INVERTER_EFFICIENCY
    eastern_horizon_cutoff: float = Field(default=DEFAULT_EASTERN_HORIZON_CUTOFF, ge=0, le=90)
    western_horizon_cutoff: float = Field(default=DEFAULT_WESTERN_HORIZON_CUTOFF, ge=0, le=90)


# =====================================================================================
#  Generic connection types
# =====================================================================================

type ControllerConnection = Annotated[
    DummyControllerConnection | ModbusControllerConnection,
    Field(discriminator='type')
]

type PricerConnection = Annotated[
    DummyPricerConnection | AmberPricerConnection,
    Field(discriminator='type')
]

type ConsumerConnection = Annotated[
    DummyConsumerConnection | TeslaWallConnectorConnection | TuyaCloudConnection | TuyaLocalConnection | MatterConnection,
    Field(discriminator='type')
]

type ForecasterConnection = Annotated[
    DummySolarForecasterConnection | OpenMeteoConnection,
    Field(discriminator='type')
]
