"""
Build and publish the control runtime's combined register catalogue.
"""

from asyncio import get_running_loop
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import aclosing
from dataclasses import dataclass, field as dataclass_field, fields, replace
from inspect import getmembers
from itertools import chain
from typing import get_type_hints

from solala.control.consumer_register import ConsumerRegister
from solala.control.power_consumer_manager import PowerConsumerManager
from solala.control.power_register import PowerRegister
from solala.control.price_register import PriceRegister
from solala.delegates.power_consumer.consumer_status import ConsumerStatus
from solala.delegates.power_controller.power_status import PowerStatus
from solala.delegates.power_pricer.price import Price
from solala.registers.bank_manager import ManagedRegisterConnection
from solala.registers.errors import RegisterValueUnavailable
from solala.registers.register import Register
from solala.registers.register_bank import RegisterBank
from solala.registers.register_bank_access import RegisterBankAccess
from solala.registers.types import RegisterType, RegisterValue, check_type

CONTROLLER_REGISTER_PREFIX = 'controller/'
CONSUMER_REGISTER_PREFIX = 'consumer/'
STATUS_REGISTER_PREFIX = 'status/'
POWER = 'power'
PRICE = 'price'
CONTROL = 'control'
POWER_STATUS_REGISTER_PREFIX = f'{STATUS_REGISTER_PREFIX}{POWER}/'
PRICE_STATUS_REGISTER_PREFIX = f'{STATUS_REGISTER_PREFIX}{PRICE}/'
CONTROL_STATUS_REGISTER_PREFIX = f'{STATUS_REGISTER_PREFIX}{CONTROL}/'


@dataclass(frozen=True)
class _ConsumerRegisters:
    """
    Hold one consumer's register sources and borrow its publication connection.
    """
    manager: PowerConsumerManager
    connection: ManagedRegisterConnection
    status: tuple[tuple[str, Register], ...]


@dataclass(frozen=True)
class _RegisterDefinitions:
    """
    Hold the sources and register instances for a candidate catalogue.
    """
    power_status: tuple[tuple[str, Register], ...]
    price_status: tuple[tuple[str, PriceRegister], ...]
    controller_connection: ManagedRegisterConnection | None = None
    controller_registers: dict[str, Register] = dataclass_field(default_factory=dict)
    consumers: dict[str, _ConsumerRegisters] = dataclass_field(default_factory=dict)


class CatalogueClosed(RuntimeError):
    """
    Reject a rebuild or publication after catalogue admission closes.
    """


type Publish = Callable[
    [RegisterBank, Mapping[str, ManagedRegisterConnection], Callable[[], None]],
    None,
]


class RegisterManager:
    """
    Compose the register bank from system registers and published delegate banks.
    """

    def __init__(
            self,
            *,
            control_registers: RegisterBank,
            get_power_status: Callable[[], Awaitable[PowerStatus]],
            get_price_now: Callable[[], Awaitable[Price]],
            publish: Publish | None = None,
    ) -> None:
        """
        Create a register manager using the given sources for control state,
        power state and pricing.

        Supply each delegate's managed connection when publishing its
        registers. The delegate manager owns retirement and transport close.
        Consumer device definitions appear after the manager discovers them.

        Args:
            control_registers: The bank of writable control settings.
            get_power_status: source for power status registers
            get_price_now: source for price registers
            publish: Optional callback that receives the rebuilt bank, each
                register's owner and the admission check to run at publication.
        """
        self._control_registers = control_registers
        self._get_power_status = get_power_status
        self._get_price_now = get_price_now
        self._publish = publish
        self._definitions = _RegisterDefinitions(
            power_status=self._make_power_status_registers(),
            price_status=self._make_price_status_registers(),
        )
        self._consumer_banks: tuple[tuple[str, RegisterBank | None], ...] = ()
        self._register_bank: RegisterBank | None = None
        self._catalogue_open = True
        self._configuration_deadline: float | None = None

    @property
    def catalogue_open(self) -> bool:
        """
        Return whether a catalogue may be rebuilt and published.
        """
        deadline = self._configuration_deadline
        return self._catalogue_open and (deadline is None or get_running_loop().time() < deadline)

    def set_configuration_deadline(self, deadline: float) -> None:
        """
        Reject rebuilds and publication at an absolute event-loop deadline.

        The deadline also applies while the runtime supervisor is waiting to
        resume and stop catalogue rebuilds.
        """
        self._configuration_deadline = deadline

    def stop_catalogue_rebuilds(self) -> None:
        """
        Stop builds and publication at the configuration cut-off.

        Discard the raw bank cache because it cannot reflect subsequent
        withdrawals. Managed catalogue reads remain available through BankManager.
        """
        self._catalogue_open = False
        self._register_bank = None

    def resume_catalogue_rebuilds(self) -> None:
        """
        Permit catalogue builds and publication for a new runtime.
        """
        self._configuration_deadline = None
        self._catalogue_open = True

    def get_register_bank(self) -> RegisterBank:
        """
        Return the combined bank while catalogue rebuilds are open.
        """
        self._require_catalogue_open()
        definitions = self._definitions
        consumer_banks = _get_consumer_banks(definitions)
        bank = self._register_bank
        if bank is None or consumer_banks != self._consumer_banks:
            bank = self._publish_candidate(definitions, consumer_banks)
        return bank

    async def read_policy_registers(
            self,
            names: tuple[str, ...],
            access: RegisterBankAccess,
    ) -> dict[str, RegisterValue | Exception]:
        """
        Read named published registers for a control step holding the connections lock.

        Read system registers on the caller's task and gather the price registers
        from one observation. Use managed access for device registers so their
        operations go through the owning connection. Omit names absent from the
        catalogue and preserve read failures per register.
        """
        if not names:
            return {}
        bank = self.get_register_bank()
        system = dict(chain(self._control_registers.items(), self._definitions.power_status))
        price_registers = dict(self._definitions.price_status)
        price_batch: dict[str, PriceRegister] = {}
        managed_names: set[str] = set()
        values: dict[str, RegisterValue | Exception] = {}
        for name in names:
            register = bank.get(name)
            if register is None:
                continue
            if isinstance(register, PriceRegister) and price_registers.get(name) is register:
                price_batch[name] = register
            elif system.get(name) is register:
                try:
                    values[name] = await register.get()
                except Exception as error:
                    values[name] = error
            else:
                managed_names.add(name)

        if managed_names:
            references = (entry.reference for entry in access.catalog() if entry.reference.name in managed_names)
            async with aclosing(access.read_many(references)) as readings:
                async for reading in readings:
                    value = reading.value
                    if isinstance(value, (str, int, float, bool)) and access.is_current(reading):
                        values[reading.reference.name] = value
                    else:
                        values[reading.reference.name] = RegisterValueUnavailable(
                            reading.error or f'Register unavailable: {reading.reference.name}',
                        )

        if price_batch:
            try:
                price = await self._get_price_now()
            except Exception as error:
                values.update(dict.fromkeys(price_batch, error))
            else:
                for name, price_register in price_batch.items():
                    values[name] = price_register.value_from_price(price)
        return values

    def refresh_catalogue(self) -> None:
        """
        Refresh published entries if admission is still open.

        Managed readers can continue using the entries already published if
        the deadline expires during a refresh.
        """
        if self.catalogue_open:
            try:
                self.get_register_bank()
            except CatalogueClosed:
                pass

    def publish_controller_registers(
            self,
            connection: ManagedRegisterConnection | None,
            registers: RegisterBank,
    ) -> None:
        """
        Publish prepared controller register definitions without suspension.

        Keep the current definitions and catalogue if publication fails.
        Supply the controller's open managed connection and prepared definitions.
        Supply None and an empty bank when clearing the controller.
        """
        definitions = self._definitions
        self._update_definitions(
            replace(
                definitions,
                controller_connection=connection,
                controller_registers={f'{CONTROLLER_REGISTER_PREFIX}{name}': register for name, register in registers.items()},
                power_status=definitions.power_status if definitions.controller_connection is connection
                else self._make_power_status_registers(),
            ),
        )

    def invalidate_price_status(self) -> None:
        """
        Publish replacement price status registers before installing them.
        """
        self._update_definitions(replace(self._definitions, price_status=self._make_price_status_registers()))

    def discard_price_status(self) -> None:
        """
        Recreate price status definitions for the next catalogue build.
        """
        self._definitions = replace(self._definitions, price_status=self._make_price_status_registers())
        self._register_bank = None

    def publish_consumer_registers(
            self,
            name: str,
            manager: PowerConsumerManager,
            connection: ManagedRegisterConnection,
    ) -> None:
        """
        Publish a consumer's registers using its managed connection.

        Supply the manager and the open connection it will drain on retirement.
        Commit the manager, connection and status registers together after
        successful publication. Subsequent catalogue reads use the manager's
        discovered register definitions with the same connection. Republishing
        the same manager and connection preserves status register identities.
        """
        definitions = self._definitions
        consumer = definitions.consumers.get(name)
        if consumer is None or consumer.manager is not manager or consumer.connection is not connection:
            consumer = _ConsumerRegisters(manager, connection, tuple(_make_consumer_status_registers(name, manager)))
        self._update_definitions(replace(definitions, consumers=definitions.consumers | {name: consumer}))

    def remove_consumer_registers(self, name: str) -> None:
        """
        Remove a consumer's publication and borrowed connection after a successful rebuild.
        """
        definitions = self._definitions
        if name in definitions.consumers:
            consumers = definitions.consumers.copy()
            del consumers[name]
            self._update_definitions(replace(definitions, consumers=consumers))

    def discard_controller_registers(self) -> None:
        """
        Drop controller definitions and invalidate the cached register bank.

        The caller has already revoked access to the controller connection.
        This operation does not publish a register catalogue.
        """
        self._definitions = replace(
            self._definitions,
            controller_connection=None,
            controller_registers={},
            power_status=self._make_power_status_registers(),
        )
        self._register_bank = None

    def discard_consumer_registers(self, name: str) -> None:
        """
        Drop a consumer's definitions and invalidate the cached register bank.

        The caller has already revoked access to the consumer connection.
        This operation does not publish a register catalogue.
        """
        consumers = self._definitions.consumers.copy()
        if name in consumers:
            del consumers[name]
            self._definitions = replace(self._definitions, consumers=consumers)
            self._consumer_banks = ()
            self._register_bank = None

    def _update_definitions(self, definitions: _RegisterDefinitions) -> None:
        """
        Install the candidate only after successful publication.

        Without an external publisher, keep catalogue construction lazy.
        """
        self._require_catalogue_open()
        if self._publish is None:
            self._register_bank = None
            self._definitions = definitions
        else:
            self._publish_candidate(definitions, _get_consumer_banks(definitions))

    def _require_catalogue_open(self) -> None:
        """
        Reject catalogue builds and publication after the cut-off.
        """
        if not self.catalogue_open:
            raise CatalogueClosed('Register catalogue rebuilds are closed')

    def _publish_candidate(
            self,
            definitions: _RegisterDefinitions,
            consumer_banks: tuple[tuple[str, RegisterBank | None], ...],
    ) -> RegisterBank:
        """
        Build and publish a candidate, then install its definitions and cache.
        """
        self._require_catalogue_open()
        owners: dict[str, ManagedRegisterConnection] = {}
        if definitions.controller_connection is not None:
            owners.update(dict.fromkeys(definitions.controller_registers, definitions.controller_connection))
        bank = RegisterBank(
            chain(
                self._control_registers.items(),
                self._get_status_registers(definitions, owners),
                definitions.controller_registers.items(),
                self._get_power_consumer_registers(definitions, consumer_banks, owners),
            ),
        )
        self._require_catalogue_open()
        if self._publish is not None:
            self._publish(bank, owners, self._require_catalogue_open)
        self._definitions = definitions
        self._consumer_banks = consumer_banks
        self._register_bank = bank
        return bank

    def _make_power_status_registers(self) -> tuple[tuple[str, Register], ...]:
        return tuple(
            (
                f'{POWER_STATUS_REGISTER_PREFIX}{field.name}',
                PowerRegister(self._get_power_status, field.name, check_type(field.type)),
            )
            for field in fields(PowerStatus)
        )

    def _make_price_status_registers(self) -> tuple[tuple[str, PriceRegister], ...]:
        return tuple(
            (
                f'{PRICE_STATUS_REGISTER_PREFIX}{field.name}',
                PriceRegister(self._get_price_now, field.name, check_type(field.type)),
            )
            for field in fields(Price) if field.name not in ('start_time', 'end_time')
        )

    @staticmethod
    def _get_status_registers(
            definitions: _RegisterDefinitions,
            owners: dict[str, ManagedRegisterConnection],
    ) -> Iterator[tuple[str, Register]]:
        """
        Yield registers for live status.

        Power controller fields use `status/power/{field}` and current price
        fields use `status/price/{field}`. Consumer status fields and properties
        use `status/power/consumer/{consumer_name}/{field}`. Associate consumer
        registers with the consumer connection so retirement withdraws them.
        """
        yield from definitions.power_status
        for consumer in definitions.consumers.values():
            owners.update(dict.fromkeys((name for name, _ in consumer.status), consumer.connection))
            yield from consumer.status
        yield from definitions.price_status

    @staticmethod
    def _get_power_consumer_registers(
            definitions: _RegisterDefinitions,
            consumer_banks: tuple[tuple[str, RegisterBank | None], ...],
            owners: dict[str, ManagedRegisterConnection],
    ) -> Iterator[tuple[str, Register]]:
        """
        Yield discovered device registers and record their connections in owners.
        """
        for consumer_name, registers in consumer_banks:
            if registers is not None:
                for register_name, register in registers.items():
                    name = f'{CONSUMER_REGISTER_PREFIX}{consumer_name}/{register_name}'
                    owners[name] = definitions.consumers[consumer_name].connection
                    yield name, register


def _get_consumer_banks(definitions: _RegisterDefinitions) -> tuple[tuple[str, RegisterBank | None], ...]:
    """
    Capture the register banks discovered by the candidate's consumer managers.
    """
    return tuple((name, consumer.manager.discovered_registers) for name, consumer in definitions.consumers.items())


def _make_consumer_status_registers(
        consumer_name: str,
        consumer: PowerConsumerManager,
) -> Iterator[tuple[str, Register]]:
    """
    Expose cached status fields and reuse the consumer's actual switch register for on.
    """
    status_fields = chain(
        ((field.name, field.type) for field in fields(ConsumerStatus)),
        _get_dataclass_properties(ConsumerStatus),
    )
    for field_name, field_type in status_fields:
        name = f'{POWER_STATUS_REGISTER_PREFIX}consumer/{consumer_name}/{field_name}'
        if field_name == 'on':
            yield name, consumer.switch_register
            continue
        try:
            reg_type: RegisterType = check_type(field_type)
        except TypeError:
            continue
        yield name, ConsumerRegister(consumer, field_name, reg_type)


def _get_dataclass_properties(dataclass_type: type) -> Iterator[tuple[str, object]]:
    """
    Iterate over properties defined on a class and their return types.

    Args:
        dataclass_type: Class whose properties are to be inspected.

    Yields:
        Property name and annotated getter return type.
    """
    for name, member in getmembers(dataclass_type):
        if isinstance(member, property) and member.fget is not None:
            prop_type = get_type_hints(member.fget)['return']
            yield name, prop_type
