from collections.abc import Awaitable, Callable, Iterator, Mapping
from dataclasses import fields
from inspect import getmembers
from itertools import chain
from typing import get_type_hints

from solala.control.consumer_register import ConsumerRegister
from solala.control.power_consumer_manager import PowerConsumerManager
from solala.control.power_register import PowerRegister
from solala.control.price_register import PriceRegister
from solala.delegates.power_consumer.consumer_status import ConsumerStatus
from solala.delegates.power_controller.power_controller import PowerController
from solala.delegates.power_controller.power_status import PowerStatus
from solala.delegates.power_pricer.price import Price
from solala.registers.register import Register
from solala.registers.register_bank import RegisterBank
from solala.registers.types import RegisterType, check_type


type RegisterOwner = PowerController | PowerConsumerManager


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
            publish: Callable[[RegisterBank, Mapping[str, RegisterOwner]], None] | None = None,
    ) -> None:
        """
        Create a register manager using the given sources for control state,
        power state and pricing.

        Call `update_controller()` to load controller register definitions and
        `update_consumers()` to track the active consumer managers. Consumer
        definitions appear after the managers publish them.

        Args:
            control_registers: The bank of writable control settings.
            get_power_status: source for power status registers
            get_price_now: source for price registers
            publish: Optional callback for a rebuilt bank and its device owners.
        """
        self._control_registers = control_registers
        self._get_power_status = get_power_status
        self._get_price_now = get_price_now
        self._power_status_registers = self._make_power_status_registers()
        self._price_status_registers = self._make_price_status_registers()
        self._publish = publish
        self._controller: PowerController | None = None
        self._power_controller_registers: dict[str, Register] = {}
        self._power_consumers: dict[str, PowerConsumerManager] = {}
        self._consumer_status_registers: dict[str, tuple[tuple[str, Register], ...]] = {}
        self._consumer_banks: tuple[tuple[str, RegisterBank | None], ...] = ()
        self._register_bank: RegisterBank | None = None

    def get_register_bank(self) -> RegisterBank:
        """
        Return the combined bank for the current published register definitions.
        """
        consumer_banks = tuple(
            (name, consumer.discovered_registers) for name, consumer in self._power_consumers.items())
        bank = self._register_bank
        if bank is None or consumer_banks != self._consumer_banks:
            owners: dict[str, RegisterOwner] = {}
            if self._controller is not None:
                owners.update(dict.fromkeys(self._power_controller_registers, self._controller))
            bank = RegisterBank(
                chain(
                    self._control_registers.items(),
                    self._get_status_registers(owners),
                    self._power_controller_registers.items(),
                    self._get_power_consumer_registers(consumer_banks, owners),
                )
            )
            if self._publish is not None:
                self._publish(bank, owners)
            self._register_bank = bank
            self._consumer_banks = consumer_banks
        return bank

    async def update_controller(self, controller: PowerController | None) -> None:
        """
        Replace the controller register definitions.
        """
        if controller is None:
            self._power_controller_registers = {}
        else:
            controller_registers: RegisterBank = await controller.get_registers()
            self._power_controller_registers = {
                f'controller/{name}': register
                for name, register in controller_registers.items()
            }
        if self._controller is not controller:
            self._power_status_registers = self._make_power_status_registers()
            self._controller = controller
        self._invalidate_register_bank()

    def invalidate_price_status(self) -> None:
        """
        Replace the price status registers when the backing pricer changes.
        """
        self._price_status_registers = self._make_price_status_registers()
        self._invalidate_register_bank()

    def update_consumers(self, consumers: dict[str, PowerConsumerManager]) -> None:
        """
        Replace the set of active consumer managers.
        """
        self._consumer_status_registers = {
            name: self._consumer_status_registers[name] if self._power_consumers.get(name) is consumer
            else tuple(_make_consumer_status_registers(name, consumer))
            for name, consumer in consumers.items()
        }
        self._power_consumers = consumers.copy()
        self._consumer_banks = ()
        self._invalidate_register_bank()

    def _invalidate_register_bank(self) -> None:
        self._register_bank = None
        if self._publish is not None:
            self.get_register_bank()

    def _make_power_status_registers(self) -> tuple[tuple[str, Register], ...]:
        return tuple(
            (f'status/power/{field.name}', PowerRegister(self._get_power_status, field.name, check_type(field.type)))
            for field in fields(PowerStatus)
        )

    def _make_price_status_registers(self) -> tuple[tuple[str, Register], ...]:
        return tuple(
            (f'status/power/{field.name}', PriceRegister(self._get_price_now, field.name, check_type(field.type)))
            for field in fields(Price) if field.name not in ('start_time', 'end_time')
        )

    def _get_status_registers(self, owners: dict[str, RegisterOwner]) -> Iterator[tuple[str, Register]]:
        """
        Yield registers for live status.

        Power controller and current price fields
        share `status/power/{field}`. Consumer status fields and properties
        use `status/power/consumer/{consumer_name}/{field}`.
        """
        yield from self._power_status_registers
        for consumer_name, consumer in self._power_consumers.items():
            owners[f'status/power/consumer/{consumer_name}/on'] = consumer
            yield from self._consumer_status_registers[consumer_name]
        yield from self._price_status_registers

    def _get_power_consumer_registers(
            self, consumer_banks: tuple[tuple[str, RegisterBank | None], ...], owners: dict[str, RegisterOwner],
    ) -> Iterator[tuple[str, Register]]:
        for consumer_name, registers in consumer_banks:
            if registers is not None:
                for register_name, register in registers.items():
                    name = f'consumer/{consumer_name}/{register_name}'
                    owners[name] = self._power_consumers[consumer_name]
                    yield name, register


def _make_consumer_status_registers(
        consumer_name: str, consumer: PowerConsumerManager,
) -> Iterator[tuple[str, Register]]:
    status_fields = chain(
        ((field.name, field.type) for field in fields(ConsumerStatus)),
        _get_dataclass_properties(ConsumerStatus),
    )
    for field_name, field_type in status_fields:
        name = f'status/power/consumer/{consumer_name}/{field_name}'
        if field_name == 'on':
            yield name, consumer.switch_register
            continue
        try:
            reg_type: RegisterType = check_type(field_type)
        except TypeError:
            continue
        yield name, ConsumerRegister(consumer, field_name, reg_type)


def _get_dataclass_properties(cls: type) -> Iterator[tuple[str, object]]:
    """
    Iterate over properties defined on a class and their return types.

    Args:
        cls: Class whose properties are to be inspected.

    Yields:
        Property name and annotated getter return type.
    """
    for name, member in getmembers(cls):
        if isinstance(member, property) and member.fget is not None:
            prop_type = get_type_hints(member.fget)['return']
            yield name, prop_type
