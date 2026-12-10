"""
Expose cached consumer status fields through read-only registers.
"""

from solala.control.power_consumer_manager import PowerConsumerManager
from solala.delegates.power_consumer.consumer_status import ConsumerStatus
from solala.registers.errors import RegisterValueUnavailable
from solala.registers.register import Register
from solala.registers.types import RegisterType, RegisterValue


class ConsumerRegister(Register):
    """
    Expose a consumer status field as a read-only register.
    """

    def __init__(self, consumer: PowerConsumerManager, field_name: str, register_type: RegisterType) -> None:
        self._field_name = field_name
        self._consumer = consumer
        super().__init__(register_type)

    async def get(self) -> RegisterValue:
        status: ConsumerStatus | None = self._consumer.try_get_status()
        if status is None:
            raise RegisterValueUnavailable('consumer status is unavailable')
        else:
            return getattr(status, self._field_name)
