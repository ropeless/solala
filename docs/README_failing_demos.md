# Failing Solala demo servers

Run one scenario at a time from the project environment, for example:

```bash
python -m solala_demo.failing_servers.solar_forecast_failure
```

Available scenarios:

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
It disables database writes, but uses the configured dummy settings path;
run only in a development/demo environment. Stop the running server before
starting another scenario on the same port.

The intermittent scenario is probabilistic; a successful request is not
guaranteed immediately after a failure. The master alarm's behaviour depends
on the control loop's error handling and recovery policy.

For `stalled_control_loop`, start the server, wait for LIVE, then select
**Disable** for the battery in the Power tab. The dummy controller delays
that command asynchronously for 18 seconds, after which the control loop
resumes. The web server should remain responsive during the delay.

For `recovering_controller`, open the Power tab to request controller status.
The first ten reads fail and produce CAUTION. Keep the System Health dialogue
open and continue observing; after a successful read, the issue clears and
the alarm returns to LIVE without restarting the server. Status requests
are driven by the UI and control-loop listeners, so recovery timing varies.

For `intermittent_solar_failure`, the forecast cache is deliberately shortened
(5 seconds fresh, 20 seconds maximum age) to make retries observable without
waiting an hour. Open the Solar tab and watch the forecast and server log for
several refresh cycles. Failed refreshes may continue serving a cached forecast;
a forecast failure does **not** itself create a master-alarm CAUTION issue.
The alarm should remain LIVE unless another health problem occurs. This
scenario uses random 50% failures, so individual outcomes are not guaranteed.
These cache durations apply only to this demo process.

For `command_failure_one_shot`, select **Disable** for the battery. The
command fails once, the reported mode becomes UNKNOWN, and WARNING persists
without automatic retries. Select a different battery mode to verify that a
successful command restores the reported mode and clears the warning.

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
