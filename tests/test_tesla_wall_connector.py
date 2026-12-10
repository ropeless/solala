"""
Tests for Tesla Wall Connector lifetime energy reporting.
"""

import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch

import httpx

from solala.delegates.power_consumer.tesla_wall_connector.tesla_wall_connector import TeslaWallConnector


def vitals() -> dict:
    """
    Build a representative three-phase vitals response.
    """
    return {
        'grid_v': 240.0,
        'voltageA_v': 240.0, 'currentA_a': 10.0,
        'voltageB_v': 240.0, 'currentB_a': 0.0,
        'voltageC_v': 240.0, 'currentC_a': 0.0,
        'contactor_closed': True,
    }


def response(data: dict, status_code: int = 200) -> Mock:
    """
    Build a mock HTTP response.
    """
    result = Mock()
    result.json.return_value = data
    if status_code >= 400:
        result.raise_for_status.side_effect = httpx.HTTPStatusError(
            'error', request=httpx.Request('GET', 'http://tesla.example/api/1/lifetime'),
            response=httpx.Response(status_code),
        )
    return result


class TeslaLifetimeEnergyTestCase(unittest.IsolatedAsyncioTestCase):
    """
    Verify device-owned accumulated energy and independent response caches.
    """

    async def asyncSetUp(self) -> None:
        self.consumer = await self._make_consumer(cache_duration=0)

    async def _make_consumer(self, **options: float) -> TeslaWallConnector:
        self.client = AsyncMock(spec=httpx.AsyncClient)
        consumer = TeslaWallConnector('tesla.example', **options)
        self.addAsyncCleanup(consumer.close)
        with (
            patch('httpx.create_ssl_context', return_value=object()),
            patch('httpx.AsyncClient', return_value=self.client),
        ):
            await consumer.prepare()
        return consumer

    async def test_lifetime_energy_is_reported_in_wh(self) -> None:
        self.client.get.side_effect = [
            response(vitals()), response({'energy_wh': 123456.5}),
        ]
        status = await self.consumer.get_status()
        self.assertEqual(status.accumulated_energy, 123456.5)
        self.assertEqual(status.power, 2400)
        self.assertEqual(status.current, 10)
        self.assertTrue(status.on)
        self.assertEqual(
            [call.args[0].split('/')[-1] for call in self.client.get.await_args_list],
            ['vitals', 'lifetime'],
        )

    async def test_both_endpoints_share_cache_duration_but_not_cache(self) -> None:
        consumer = TeslaWallConnector('tesla.example', cache_duration=60)
        self.addAsyncCleanup(consumer.close)
        client = AsyncMock(spec=httpx.AsyncClient)
        client.get.side_effect = [
            response(vitals()), response({'energy_wh': 100}),
        ]
        with (
            patch('httpx.create_ssl_context', return_value=object()),
            patch('httpx.AsyncClient', return_value=client) as client_factory,
        ):
            statuses = await asyncio.gather(*(consumer.get_status() for _ in range(4)))
        self.assertEqual([status.accumulated_energy for status in statuses], [100] * 4)
        self.assertEqual(client.get.await_count, 2)
        client_factory.assert_called_once()

    async def test_new_lifetime_reading_is_used_after_cache_expiry(self) -> None:
        self.client.get.side_effect = [
            response(vitals()), response({'energy_wh': 100}),
            response(vitals()), response({'energy_wh': 125}),
        ]
        self.assertEqual((await self.consumer.get_status()).accumulated_energy, 100)
        self.assertEqual((await self.consumer.get_status()).accumulated_energy, 125)

    async def test_new_instance_reads_existing_lifetime_total(self) -> None:
        self.client.get.side_effect = [
            response(vitals()), response({'energy_wh': 500000}),
        ]
        self.assertEqual((await self.consumer.get_status()).accumulated_energy, 500000)

    async def test_missing_or_invalid_energy_returns_none(self) -> None:
        for lifetime in ({}, {'energy_wh': -1}, {'energy_wh': float('nan')},
                         {'energy_wh': float('inf')}, {'energy_wh': True},
                         {'energy_wh': 'invalid'}):
            with self.subTest(lifetime=lifetime):
                self.client.get.side_effect = [
                    response(vitals()), response(lifetime),
                ]
                with self.assertLogs('solala', level='WARNING') as captured:
                    self.assertIsNone((await self.consumer.get_status()).accumulated_energy)
                self.assertIn('lifetime energy unavailable', captured.output[0])

    async def test_lifetime_http_failure_preserves_vitals(self) -> None:
        self.client.get.side_effect = [
            response(vitals()), httpx.ConnectError('lifetime unavailable'),
        ]
        with self.assertLogs('solala', level='WARNING') as captured:
            status = await self.consumer.get_status()
        self.assertIn('ConnectError', captured.output[0])
        self.assertEqual(status.power, 2400)
        self.assertIsNone(status.accumulated_energy)

    async def test_lifetime_http_status_failure_preserves_vitals(self) -> None:
        self.client.get.side_effect = [
            response(vitals()), response({}, status_code=503),
        ]
        with self.assertLogs('solala', level='WARNING') as captured:
            self.assertIsNone((await self.consumer.get_status()).accumulated_energy)
        self.assertIn('HTTPStatusError', captured.output[0])

    async def test_vitals_failure_propagates(self) -> None:
        self.client.get.side_effect = httpx.ConnectError('offline')
        with self.assertRaises(httpx.ConnectError):
            await self.consumer.get_status()
        self.client.get.assert_awaited_once()

    async def test_vitals_http_status_failure_propagates(self) -> None:
        self.client.get.side_effect = [
            response(vitals(), status_code=503),
            response(vitals()), response({'energy_wh': 10}),
        ]
        with self.assertRaises(httpx.HTTPStatusError):
            await self.consumer.get_status()
        self.assertEqual((await self.consumer.get_status()).accumulated_energy, 10)
        self.assertEqual(self.client.get.await_count, 3)

    async def test_lifetime_registers_are_exposed_with_prefixes(self) -> None:
        self.client.get.side_effect = [
            response(vitals()), response({'energy_wh': 1200, 'contactor_cycles': 7}),
            response({'energy_wh': 1250, 'contactor_cycles': 8}),
        ]
        bank = await self.consumer.get_registers()
        self.assertIn('vital/grid_v', bank)
        self.assertIn('lifetime/energy_wh', bank)
        self.assertIn('lifetime/contactor_cycles', bank)
        self.assertEqual(await bank['lifetime/energy_wh'].get(), 1250)
        self.assertEqual(self.client.get.await_count, 3)

    async def test_discovered_numeric_register_accepts_a_fractional_sample(self) -> None:
        self.client.get.side_effect = [
            response(vitals()), response({'energy_wh': 1200}),
            response({'energy_wh': 1250}), response({'energy_wh': 1250.5}),
        ]
        bank = await self.consumer.get_registers()
        register = bank['lifetime/energy_wh']
        self.assertIs(type(await register.get()), int)
        self.assertIs(await self.consumer.get_registers(), bank)
        self.assertEqual(await register.get(), 1250.5)
        self.assertIs(register.reg_type, float)
        self.assertIs(bank['vital/contactor_closed'].reg_type, bool)

    async def test_lifetime_failure_is_retried(self) -> None:
        self.client.get.side_effect = [
            response(vitals()), httpx.ConnectError('offline'),
            response(vitals()), response({'energy_wh': 900}),
        ]
        with self.assertLogs('solala', level='WARNING') as captured:
            self.assertIsNone((await self.consumer.get_status()).accumulated_energy)
        self.assertIn('ConnectError', captured.output[0])
        self.assertEqual((await self.consumer.get_status()).accumulated_energy, 900)

    async def test_no_background_task_created(self) -> None:
        self.client.get.side_effect = [
            response(vitals()), response({'energy_wh': 42}),
        ]
        with patch('asyncio.create_task', side_effect=AssertionError('background task created')):
            self.assertEqual((await self.consumer.get_status()).accumulated_energy, 42)

    async def test_default_cache_duration_is_tenth_second(self) -> None:
        with patch('solala.delegates.power_consumer.tesla_wall_connector.tesla_wall_connector.AsyncMicroCache') as cache:
            await self._make_consumer()
            self.assertEqual(cache.call_count, 2)
            self.assertEqual([call.args[1] for call in cache.call_args_list], [0.1, 0.1])


if __name__ == '__main__':
    unittest.main()
