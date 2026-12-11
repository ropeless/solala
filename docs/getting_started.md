Getting Started
===============

### Prerequisites and installation

Solala requires **Python 3.13 or later**. The repository uses Poetry to manage
dependencies (see `pyproject.toml`); Poetry is configured for dependency
management but not for packaging the project as an installable distribution.

Clone the repository and install its dependencies:

```sh
git clone https://github.com/ropeless/solala.git
cd solala
poetry install
```

The demonstration scripts are under `src/`. Include that directory in
`PYTHONPATH` when running them from the repository checkout.

### Run without hardware

The dummy server simulates an inverter, electricity prices, a power consumer,
and a solar forecast. It runs without hardware, service credentials, or a database.

1. Save this example as `local_config.py` in the checkout root, next to
   `pyproject.toml`. Back up any existing `local_config.py` before replacing it.
   Keep your local configuration out of version control.

   ```python
   from secrets import token_hex

   SERVER_HOST = '127.0.0.1'
   SERVER_PORT = 8080
   SOLALA_STORAGE_SECRET = token_hex(32)

   PANEL_CAPACITY = 9360
   INVERTER_LIMIT = 8000

   DUMMY_SETTINGS_PATH = None
   FORCE_SETTINGS = False

   APP_LOG_LEVEL = 'INFO'
   DEMO_LOG_FORMAT = '%(levelname)s: %(message)s'
   ```

   Set `DUMMY_SETTINGS_PATH` to `None` to disable dummy settings persistence, as
   shown here. To save dummy settings, supply a file path. The example also
   generates a fresh storage secret each time the server starts.

2. Start the server from the checkout root.

   **PowerShell**

   ```powershell
   $env:PYTHONPATH = 'src'
   poetry run python -m solala_demo.demo_dummy_server
   ```

   **POSIX shell**

   ```sh
   PYTHONPATH=src poetry run python -m solala_demo.demo_dummy_server
   ```

3. Open [http://127.0.0.1:8080/](http://127.0.0.1:8080/) in your browser.
   Press Ctrl+C in the terminal to stop the server.

### Run with real hardware and services

A real-hardware demonstration is provided by `src/solala_demo/demo_server.py`.
Its sample configuration connects to
Fronius inverters over Modbus, Amber for electricity pricing, Open-Meteo
for solar forecasting, Tesla, Tuya and Matter power consumers, and
PostgreSQL for historical data.

Copy the [full configuration template](examples/example_local_config.py) to a directory
on your Python path as `local_config.py`. Replace the sample values with your
inverter addresses, Amber API token and NMI, solar installation parameters,
and any consumer or database credentials. Set `SOLALA_STORAGE_SECRET` to a
fresh random value, such as the output of `secrets.token_hex(32)`. The demos
also read environment variables for settings absent from `local_config.py`.
Keep your populated configuration out of version control. Edit
`demo_server.py` if your system does not use all of these integrations.

Set `PANEL_ORIENTATION` in degrees clockwise from true north. Use 0 for north,
90 for east, 180 for south, and 270 for west. Solala converts this value when
sending the forecast request to Open-Meteo.

For a fixed solar array with hills or trees along its skyline, set
`eastern_horizon_cutoff` and `western_horizon_cutoff` on `OpenMeteoConnection`.
Each setting is a solar elevation in degrees above horizontal (0 to 90).
Zero disables shading on that side and is the default for existing connections.
A cutoff reduces direct sunlight before the solar forecaster calculates power.
The model retains diffuse and ground-reflected irradiance and accounts for the
portion of an hour spent in shade. It uses the unadjusted forecast when
Open-Meteo does not supply the required radiation components.

The hardware demo requires both `EASTERN_HORIZON_CUTOFF` and
`WESTERN_HORIZON_CUTOFF` in local configuration, including when you reuse an
existing settings file. Set a cutoff to `0` to disable shading on that side.
When the demo restores saved settings, the saved cutoffs take precedence
unless `FORCE_SETTINGS` is enabled.

To estimate cutoffs from historical measurements, run
`solala_demo.estimate_solar_horizon` as a module with the same environment as
the demo server. Use a history window recorded with both cutoffs disabled and
the correct panel azimuth. Set `HISTORY_END_UTC` in the estimator to select a
window ending before horizon shading was enabled.

For Matter devices, run a compatible Matter Server separately and commission
its devices before starting Solala. Set `MATTER_SERVER_HOST` and
`MATTER_SERVER_PORT` to the Matter Server WebSocket endpoint, and configure
`MATTER_DEVICE_IDS` as a dictionary mapping commissioned node IDs to Solala
consumer names, for example:

```python
MATTER_SERVER_HOST = '192.168.0.203'
MATTER_SERVER_PORT = 5580
MATTER_DEVICE_IDS = {1: 'plug_1'}
```

Run it from the repository checkout.

**PowerShell**

```powershell
$env:PYTHONPATH = 'src'
poetry run python -m solala_demo.demo_server
```

**POSIX shell**

```sh
PYTHONPATH=src poetry run python -m solala_demo.demo_server
```

The current real-hardware demo tries saved settings at `SETTINGS_PATH` first
unless `FORCE_SETTINGS` is true. If the saved settings file is unavailable or
cannot be read as a settings document, the demo uses the supplied `Settings`.
A delegate connection failure leaves the chosen settings source in effect and
startup continues with the other elements. An existing snapshot can contain active
control policies, so check which settings will be applied before starting with
real equipment.

To supply a policy in startup settings, pass a portfolio description such as
`inverter_portfolio={'type': 'standard', 'selected': 'MANUAL(FIXED_LIMIT)'}`.
Use `battery_portfolio` for battery entries, such as `CHEAP_CHARGE`.
See the [control guide](control.md) for the available selections.
If upgrading from a settings file with separate mode and policy fields,
start with supplied portfolio settings and save a fresh file.

The real-hardware demo builds its inverter, price, forecast and database connections
from the template and adds consumers based on the configured devices. Remove unused
consumer entries or customise the demo's settings construction as appropriate.
`DATABASE_WRITE` governs measurement recording, independently of saving Solala settings.
Set it to false to read existing history without recording new measurements.
The demo passes database credentials from local configuration directly to the
database service. If the connection fails, the app continues with history unavailable.

The `scripts/run_solala.sh` script is an example deployment script with
machine-specific paths and an automatic `git pull`; review and adapt it
before use.

**Caution:** The real-hardware demo can send commands that change inverter
and battery operation. Confirm device settings and control policies before
enabling automatic control.

### Setting the fixed limit

The current default for `fixed_limit_pct` is 10 percent and valid values are 0
through 100. To set the startup value, pass `fixed_limit_pct` to the demo's
`Settings` constructor and account for saved settings precedence. To change it
in a running demo, use the writable `status/control/parameter/fixed_limit_pct` register.
An edit updates the cap while manual Fixed Limit is selected. If an automatic
policy is holding an earlier Fixed Limit request, its cap stays at the
percentage carried by that request.
See [mode and parameter controls](ux-ui-design.md#mode-and-parameter-controls).
The template's `INVERTER_LIMIT` configures the solar forecast.

### Using the web interface

Use the Power infographic to open the [price and solar forecasts](ux-ui-design.md#power-and-forecasts).
Select the [header alarm](ux-ui-design.md#alarm-and-system-health) to open System
Health. See [alarm behaviour](ux-ui-design.md#alarm-behaviour) for the meaning of
each alarm state.

The control runtime design describes the intended
[startup](control-runtime-design.md#startup-sequence) and
[shutdown](control-runtime-design.md#shutdown-sequence) sequences.
