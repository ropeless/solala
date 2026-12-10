"""
Demonstrate a consumer failure while the server is running.
"""

from solala.delegates.power_consumer.dummy_power_consumer.dummy_power_consumer import (
    FailureLocation,
)
from solala.settings import DummyConsumerFailure
from solala_demo.failing_servers._common import run_failing_server


def main() -> None:
    """
    Demonstrate persistent example consumer status failures.
    """
    run_failing_server(
        'consumer status timeout',
        consumer_failure=DummyConsumerFailure(
            location=FailureLocation.get_status,
            exception=TimeoutError('Simulated consumer status timeout'),
        ),
    )


if __name__ == '__main__':
    main()
