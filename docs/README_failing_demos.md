# Failing Solala demo servers

These scenarios describe the current implementation. The
[control runtime design](control-runtime-design.md) defines the intended behaviour.

Follow [Getting Started](getting_started.md#prerequisites-and-installation) to
install dependencies. Use [Run without hardware](getting_started.md#run-without-hardware)
to create `local_config.py` and set `PYTHONPATH` to `src`. From the repository root,
run one failure scenario at a time in place of the standard dummy server. For example:

**PowerShell**

```powershell
$env:PYTHONPATH = 'src'
poetry run python -m solala_demo.failing_servers.solar_forecast_failure
```

**POSIX shell**

```sh
PYTHONPATH=src poetry run python -m solala_demo.failing_servers.solar_forecast_failure
```

See [alarm behaviour](ux-ui-design.md#alarm-behaviour) for the current health and
alarm meanings.

## Connection status demos

Run one demo at a time from the repository root with `PYTHONPATH=src` and the
same local configuration as the dummy server. Each listens at `127.0.0.1` on
`SERVER_PORT`, uses in-memory settings, and needs no hardware or PostgreSQL.
Open the dashboard and select **Connection**. The demo controls appear above
the live report. The controls are also available at `/connection-demo`.

```powershell
$env:PYTHONPATH = 'src'
poetry run python -m solala_demo.connection_servers.delegate_slots
```

1. On the dashboard, open **Connection**. The three singleton delegate slots
   and `example_consumer` start `available`.
2. Click **Disconnect** for any role. Its slot becomes `vacant`. The named
   power consumer stays listed after disconnecting.
3. Click **Connect or replace** for a vacant slot. It becomes `available` with
   a connection ID. Click the button again while the slot is occupied and
   verify the connection ID changes. For the power pricer, the reported
   connection details stay the same.
4. With the power pricer connected, click **Start shutdown to observe retirement**.
   The power pricer shows `retiring` with its existing connection ID for about
   six seconds, then becomes `vacant`. The dashboard stays open for about fifteen
   seconds from the start of shutdown. Restart the demo to repeat this step.

```powershell
poetry run python -m solala_demo.connection_servers.database_availability
```

1. Open **Connection** and verify the database shows `disconnected`. To watch
   history change as you use the controls, open the dashboard in a second
   browser tab and select **Graphs**. Verify history is unavailable there.
2. Click **Open read-only history**. **Connection** reports `demo history`,
   and **Graphs** displays synthetic measurements for the selected day.
3. Click **Withdraw history reads**. **Connection** reports `disconnected`
   again and **Graphs** returns to its unavailable history display. Restart
   the demo to repeat the cycle. Press **Ctrl+C** to stop either server.

## Failure scenarios

- `solar_forecast_failure`: persistent solar forecast timeout
- `intermittent_solar_failure`: 50% chance of solar forecast timeout on each request
- `controller_failure`: persistent power controller status timeout
- `recovering_controller`: first ten controller status reads fail, then recover
- `pricer_failure`: persistent current-price timeout
- `consumer_failure`: persistent example-consumer status timeout
- `combined_failure`: simultaneous controller and example-consumer status timeouts
- `command_failure_keep_alive`: persistent inverter disable timeout; exercises repeated keep-alive WARNING
- `command_failure_one_shot`: persistent battery disable timeout; exercises one-shot WARNING and recovery
- `stalled_control_loop`: 18-second battery disable delay; exercises STALLED and recovery
- `modbus_write_failure`: acknowledged Modbus write with a mismatched readback in the Registers dialog

Each module has a `main()` entry point. For scenarios that use the common runner, it forces the
scenario settings so existing saved dummy settings do not override them.
The runner disables database writes but can still save dummy settings. Before
starting a scenario, [disable dummy settings persistence](getting_started.md#run-without-hardware)
or use a disposable settings path to protect your usual dummy settings. Stop
any server already using the configured port.

For `stalled_control_loop`, start the server, wait for LIVE, then select
**Disable** for the battery in the Power tab. The dummy controller delays
that command asynchronously for 18 seconds, after which the control loop
resumes. The web server should remain responsive during the delay.

For `recovering_controller`, open the Power tab to request controller status.
The first ten reads fail and produce CAUTION. Keep the System Health dialogue
open and continue observing; after a successful read, the issue clears and
the alarm returns to LIVE without restarting the server. Status requests
are driven by the UI and control-loop listeners, so recovery timing varies.

For `intermittent_solar_failure`, the demo shortens the forecast cache durations
to 5 seconds fresh and 20 seconds maximum age. Each request to the dummy
forecaster has a 50% chance of failure. Open the Solar tab and watch the forecast
and server log for several refresh cycles. After a failed refresh, the cached forecast can remain
visible and the alarm can stay LIVE if no other issue is active. See the
[health-reporting explanation](error_handling.md#implementation-responsibilities).

For `command_failure_one_shot`, select **Disable** for the battery. The request
fails and the reported battery mode becomes UNKNOWN. Leave **Disable** selected
and watch the occurrence count increase in System Health as the control loop
retries. Select **Enable** and verify that the reported battery mode updates
and the command warning clears.

## Controller replacement preparation failure

With the dummy-server local configuration in place, run the following from the
repository root in PowerShell. The check disables dummy settings persistence.

```powershell
$env:PYTHONPATH = 'src'
poetry run python -m solala_demo.failing_servers.controller_preparation_failure
```

1. Open the dashboard and wait for LIVE. Select a manual battery policy and
   verify that values are available for `controller/` registers.
2. In another tab, open `/replacement-check` on the same server and click
   **Try failing replacement**. Confirm that the server logs the simulated
   register discovery timeout.
3. Return to the dashboard. Confirm that the selected policy remains in effect,
   live power data continues to refresh, and the same controller registers
   remain readable.

## Power pricer and solar forecaster disconnect

With the dummy-server local configuration in place, start one demo at a time.
Both demos disable settings persistence.

```powershell
$env:PYTHONPATH = 'src'
poetry run python -m solala_demo.failing_servers.power_pricer_disconnect
```

For the solar forecaster, start this demo instead.

```powershell
poetry run python -m solala_demo.failing_servers.solar_forecaster_disconnect
```

After startup, send a POST request to the running demo. Substitute your configured
host and port if they differ.

```powershell
Invoke-RestMethod -Method Post http://127.0.0.1:8089/disconnect-check
```

Expect `background_close_pending_at_disconnect` to be true, along with
`pricer_slot_vacant` for the power pricer demo or `forecaster_slot_vacant` for
the solar forecaster demo. Each check holds the selected delegate's close open
until the disconnect request has returned, then releases clean-up. Restart
the demo to repeat the check.

## Modbus write failure

Set these values in your [local configuration](examples/example_local_config.py).

| Setting | Purpose |
| --- | --- |
| `SERVER_HOST` | Address the demo binds to, such as `127.0.0.1` |
| `SERVER_PORT` | Port the demo listens on, such as `8089` |
| `APP_LOG_LEVEL` | Terminal log level, such as `'INFO'` |
| `DEMO_LOG_FORMAT` | Python logging format, such as `'%(levelname)s: %(message)s'` |

From the repository root, run the standalone demo in the project environment.

```powershell
$env:PYTHONPATH = 'src'
poetry run python -m solala_demo.failing_servers.modbus_write_failure
```

1. Open the configured host and port in your browser. For example, use
   `http://127.0.0.1:8089` if you chose the values above.
2. Click the pencil beside `controller/demo/WMaxLimPct`.
3. Replace the current value **10** with **25**, then click **Write**.
4. The dialog stays open and shows **Write not confirmed**. Expand **Details**
   to see `10 -> 25 checked 10 FAILED`. The terminal also logs that diagnostic.

The demo uses a fake Modbus device that acknowledges writes and always returns
**10**. It runs without hardware or a database. Press **Ctrl+C** to stop it.
