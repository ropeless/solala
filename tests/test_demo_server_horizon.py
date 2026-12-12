"""
Verify the hardware demo's required horizon settings.
"""

from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from solala.constants import Constants
from solala_demo import demo_server


class DemoServerHorizonSettingsTests(TestCase):
    """
    Exercise demo startup without requiring a running server or hardware.
    """

    def test_demo_requires_both_local_cutoffs(self) -> None:
        # Both cutoff angles must be configured and passed to the server.
        values = {
            'APP_LOG_LEVEL': 'INFO',
            'APP_NAME_POSTFIX': '',
            'MASTER_INVERTER_ADDR': 'localhost',
            'SLAVE_INVERTER_ADDR': 'localhost',
            'POWER_CONTROL_SLAVES': False,
            'AMBER_API_TOKEN': 'example-token',
            'NMI': '4109999999',
            'LATITUDE': -33.0,
            'LONGITUDE': 151.0,
            'PANEL_ORIENTATION': 0,
            'PANEL_TILT': 30,
            'PANEL_CAPACITY': 9000,
            'PANEL_TEMPERATURE_COEFFICIENT': -0.004,
            'INVERTER_LIMIT': 8000,
            'INVERTER_EFFICIENCY': 0.97,
            'EASTERN_HORIZON_CUTOFF': 35,
            'WESTERN_HORIZON_CUTOFF': 41,
            'SERVER_HOST': 'localhost',
            'SERVER_PORT': 8080,
            'SETTINGS_PATH': None,
            'FORCE_SETTINGS': False,
            'DATABASE_APP_ROLE': 'solala',
            'DATABASE_APP_PASSWORD': 'example-password',
            'DATABASE_HOST': 'localhost',
            'DATABASE_PORT': 5432,
            'DATABASE_NAME': 'solala',
            'DATABASE_WRITE': False,
            'SOLALA_STORAGE_SECRET': 'example-secret',
        }
        for missing_setting in (None, 'EASTERN_HORIZON_CUTOFF', 'WESTERN_HORIZON_CUTOFF'):
            configured = {name: value for name, value in values.items() if name != missing_setting}
            local_config = SimpleNamespace(**configured, get=configured.get)
            with (
                self.subTest(missing_setting=missing_setting),
                patch.object(demo_server, 'config', local_config),
                patch.object(demo_server, 'configure_logger'),
                patch.object(Constants, 'APP_NAME', 'Solala'),
                patch.object(demo_server.server, 'run_server') as run_server,
            ):
                if missing_setting is not None:
                    with self.assertRaisesRegex(AttributeError, missing_setting):
                        demo_server.main()
                    run_server.assert_not_called()
                    continue

                demo_server.main()
                run_server.assert_called_once()
                forecaster = run_server.call_args.kwargs['settings'].forecaster
                self.assertEqual(forecaster.eastern_horizon_cutoff, 35.0)
                self.assertEqual(forecaster.western_horizon_cutoff, 41.0)
