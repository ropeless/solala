"""
Verify when configured delegate failures are injected.
"""

import unittest
from datetime import date
from unittest.mock import AsyncMock, patch

from pydantic import ValidationError

from solala.delegates.solar_forecaster.dummy_solar_forecaster.dummy_solar_forecaster import (
    DummySolarForecaster, FailureLocation,
)
from solala.settings import DummyForecasterFailure, DummySolarForecasterConnection


class DummyFailureInjectorTestCase(unittest.IsolatedAsyncioTestCase):
    """
    Verify dummy solar fault injection and settings validation.
    """

    @staticmethod
    async def test_no_configured_failure() -> None:
        await DummySolarForecaster(9000, 8000).get_forecast(date.today())

    async def test_probability_one_always_fails(self) -> None:
        forecaster = DummySolarForecaster(
            9000, 8000,
            failure=DummyForecasterFailure(
                location=FailureLocation.get_forecast,
                exception=TimeoutError('simulated'),
            ),
        )
        with self.assertRaisesRegex(TimeoutError, 'simulated'):
            await forecaster.get_forecast(date.today())

    async def test_probability_half_respects_random_draw(self) -> None:
        forecaster = DummySolarForecaster(
            9000, 8000,
            failure=DummyForecasterFailure(
                location=FailureLocation.get_forecast,
                probability=0.5,
                exception=TimeoutError('simulated'),
            ),
        )
        with patch('solala.utils.dummy_failure.random.random', return_value=0.8):
            await forecaster.get_forecast(date.today())
        with patch('solala.utils.dummy_failure.random.random', return_value=0.2):
            with self.assertRaises(TimeoutError):
                await forecaster.get_forecast(date.today())

    async def test_max_injections_stops_after_exact_limit(self) -> None:
        forecaster = DummySolarForecaster(
            9000, 8000,
            failure=DummyForecasterFailure(
                location=FailureLocation.get_forecast,
                exception=TimeoutError('simulated'),
                max_injections=2,
            ),
        )
        for _ in range(2):
            with self.assertRaises(TimeoutError):
                await forecaster.get_forecast(date.today())
        await forecaster.get_forecast(date.today())
        await forecaster.get_forecast(date.today())

    async def test_failed_probability_draw_does_not_consume_injection_limit(self) -> None:
        forecaster = DummySolarForecaster(
            9000, 8000,
            failure=DummyForecasterFailure(
                location=FailureLocation.get_forecast,
                probability=0.5,
                exception=TimeoutError('simulated'),
                max_injections=1,
            ),
        )
        with patch('solala.utils.dummy_failure.random.random', side_effect=[0.9, 0.1]):
            await forecaster.get_forecast(date.today())
            with self.assertRaises(TimeoutError):
                await forecaster.get_forecast(date.today())
        await forecaster.get_forecast(date.today())

    async def test_max_injections_settings_round_trip(self) -> None:
        settings = DummySolarForecasterConnection(
            failure=DummyForecasterFailure(
                location=FailureLocation.get_forecast,
                exception=TimeoutError('simulated'),
                max_injections=3,
            ),
        )
        restored = DummySolarForecasterConnection.model_validate_json(settings.model_dump_json())
        failure = restored.failure
        assert failure is not None
        self.assertEqual(failure.max_injections, 3)

    async def test_invalid_max_injections_is_rejected(self) -> None:
        with self.assertRaises(ValidationError):
            DummyForecasterFailure(
                location=FailureLocation.get_forecast,
                exception=TimeoutError('simulated'),
                max_injections=0,
            )

    @staticmethod
    async def test_sleep_without_exception() -> None:
        forecaster = DummySolarForecaster(
            9000, 8000,
            failure=DummyForecasterFailure(
                location=FailureLocation.get_forecast,
                sleep=2.0,
            ),
        )
        with patch('solala.utils.dummy_failure.asyncio.sleep', new_callable=AsyncMock) as sleep:
            await forecaster.get_forecast(date.today())
        sleep.assert_awaited_once_with(2.0)

    async def test_sync_failure_location(self) -> None:
        forecaster = DummySolarForecaster(
            9000, 8000,
            failure=DummyForecasterFailure(
                location=FailureLocation.get_connection_info,
                exception=RuntimeError('simulated'),
            ),
        )
        with self.assertRaisesRegex(RuntimeError, 'simulated'):
            forecaster.get_connection_info()

    async def test_sync_delay_is_rejected(self) -> None:
        with self.assertRaises(ValidationError):
            DummyForecasterFailure(
                location=FailureLocation.get_connection_info,
                sleep=1.0,
            )

    async def test_settings_json_round_trip(self) -> None:
        settings = DummySolarForecasterConnection(
            failure=DummyForecasterFailure(
                location=FailureLocation.get_forecast,
                probability=0.5,
                exception=ConnectionError('simulated'),
                sleep=1.0,
            ),
        )
        restored = DummySolarForecasterConnection.model_validate_json(settings.model_dump_json())
        failure = restored.failure
        assert failure is not None
        self.assertEqual(failure.probability, 0.5)
        self.assertEqual(failure.location, FailureLocation.get_forecast)
        self.assertIs(type(failure.exception), ConnectionError)

    async def test_invalid_configuration(self) -> None:
        for probability in (0.0, 1.5):
            with self.subTest(probability=probability):
                with self.assertRaises(ValidationError):
                    DummyForecasterFailure(
                        location=FailureLocation.get_forecast,
                        probability=probability,
                        exception=RuntimeError('simulated'),
                    )
        with self.assertRaises(ValidationError):
            DummyForecasterFailure.model_validate({'location': 'UNKNOWN', 'exception': RuntimeError('simulated')})
        with self.assertRaises(ValidationError):
            DummyForecasterFailure(location=FailureLocation.get_forecast)


if __name__ == '__main__':
    unittest.main()
