# Copy this template to a directory on your Python path and replace the
# sample values for your installation. The demos also read operating system
# environment variables when a setting is absent from local_config.py.

"""
Show example local settings for Solala's delegates and database.
"""

APP_NAME_POSTFIX = ' ***DEMO***'

# ============================== Delegates

MASTER_INVERTER_ADDR = '192.168.0.200'
SLAVE_INVERTER_ADDR = '192.168.0.201'
POWER_CONTROL_SLAVES = False

AMBER_API_TOKEN = 'psk_k56thisisnotarealapitokenlm5t0adf0f'
NMI = '4109999999'

# Open-Meteo configuration
LATITUDE = -33.72
LONGITUDE = 151.08
PANEL_ORIENTATION = 0  # degrees clockwise from true north
PANEL_TILT = 30
PANEL_CAPACITY = 9360
PANEL_TEMPERATURE_COEFFICIENT = -0.0038
INVERTER_LIMIT = 8000
INVERTER_EFFICIENCY = 0.976
EASTERN_HORIZON_CUTOFF = 12
WESTERN_HORIZON_CUTOFF = 34

# ============================== Consumer Devices

# Tesla Wall Connector
TESLA_WALL_CONNECTOR_NAME = 'tesla_charger'
TESLA_WALL_CONNECTOR_ADDR = '192.168.0.202'

# Tuya device via Tuya cloud
POWER_POINT_NAME = 'outlet_charger_cloud'
POWER_POINT_DEVICE = 'kjhasgdfkjhgaskdjhfgkashdgf'
POWER_POINT_ACCESS_ID = 'jfkaskdjfh87193456ka8g'
POWER_POINT_ACCESS_SECRET = 'aflsknotarealsecretdsafjpa127859'

# Tuya device via LAN
TUYA_LOCAL_NAME = 'outlet_charger_local'
TUYA_LOCAL_HOST = '192.168.0.50'
TUYA_LOCAL_DEVICE_ID = '8943590223534598089345'
TUYA_LOCAL_KEY = '90klm8*(OPnl)*('
TUYA_LOCAL_VERSION = 3.5

# for Tapo model P110M via LAN using kasa
TAPO_NAME = 'plug_1_kasa'
TAPO_HOST = '192.168.0.51'
TAPO_USERNAME = 'a_person@devnull.com'
TAPO_PASSWORD = 'rifo;jajfoie0rtj;as'

# for Tapo model P110M via a local Mater server
MATTER_SERVER_HOST = '192.168.0.203'
MATTER_SERVER_PORT = 5580
MATTER_DEVICE_IDS: dict[int, str] = {1: 'plug_1'}

# ============================== End of Delegates


SERVER_HOST = 'localhost'
SERVER_PORT = 8080
SOLALA_STORAGE_SECRET = 'some-large-random-string'  # e.g. use `openssl rand -hex 32` to generate one

# Replace this sample path with an output directory for your installation.
OUT = '/users/demo_user/output'
HISTORY_FILE = f'{OUT}/history.csv'
SETTINGS_PATH = f'{OUT}/settings.json'
DUMMY_SETTINGS_PATH = f'{OUT}/settings_dummy.json'

DATABASE_ADMIN_PASSWORD = 'YOUR_PASSWORD'
DATABASE_APP_PASSWORD = 'YOUR_PASSWORD'
DATABASE_HOST = 'localhost'
DATABASE_PORT = 5432
DATABASE_ADMIN_ROLE = 'postgres'
DATABASE_APP_ROLE = 'solala'
DATABASE_NAME = 'solala'
# Controls measurement history writes independently of settings persistence.
DATABASE_WRITE = False

# Set to True to use the demo's supplied settings ahead of a saved snapshot.
FORCE_SETTINGS: bool = False
DEMO_LOG_FORMAT: str = '%(asctime)s %(levelname)s: %(name)s %(message)s'
APP_LOG_LEVEL = 'INFO'
