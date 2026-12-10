Control Modes and Policies
==========================

The control runtime design defines the intended
[mode](control-runtime-design.md#current-modes-and-semantics) and
[policy](control-runtime-design.md#current-policies-and-semantics) rules.

### Current controls and reporting

This section describes the current application, including the existing price-policy
transition rules and status reporting. See the [error guide](error_handling.md) for current
retry behaviour.

Solala distinguishes between a **mode**, which describes the operating state
requested for a device, and a **policy**, which determines whether that mode
is selected manually or adjusted automatically.

Battery and inverter modes and policies are configured independently:

- **Battery modes:** Enable (normal charging and discharging), Disable,
  Force Charge, Force Discharge, Charge Only and Discharge Only.
- **Inverter modes:** Enable (normal operation), Disable (stop solar power
  production), Fixed Limit (cap inverter output at a configured percentage
  of rated power) and Zero Export (minimise power exported to the grid).
- **Manual policies:** Each concrete mode has a named entry such as
  `MANUAL(ENABLE)`. Selecting a mode on the Power tab selects that entry.
- **IDLE:** Keeps the current request, including any keep-alive it requires.
  The policy registers offer IDLE for both devices.
- **Automatic battery policy — Cheap Charge:** Switches to Force Charge
  when the electricity purchase price is sufficiently low, and stops forced
  charging when the price rises above a separate threshold.
- **Automatic inverter policy — Negative Feed-in Zero Export:** Selects
  Zero Export when the feed-in price falls below the configured threshold,
  and re-enables normal operation when it rises above a separate threshold.

The Power tab's **FIXED LIMIT** button selects the manual Fixed Limit mode.
The manual policy reads `fixed_limit_pct` and puts the percentage in the mode
request. Solala reapplies that request on each control-loop iteration while
the mode is active.
See [Getting Started](getting_started.md#setting-the-fixed-limit) for configuration.

The separate start/stop and disable/enable price thresholds allow policies
to avoid repeatedly switching modes when prices fluctuate near a boundary.
For example, a negative feed-in tariff can trigger Zero Export without
requiring the user to disable the inverter manually.

Both automatic policies require current, actual prices. Solala checks each
required price independently and retains the affected request if the price
is unavailable or invalid.

When switching from **Fixed Limit** to **Negative Feed-in Zero Export**, Solala
keeps applying the active cap until it has a valid feed-in price.
It then starts in Enable if the price is above the enable threshold, or Zero
Export otherwise. Subsequent prices use the normal hysteresis rules.

`control_loop.get_control_mode()` reports the current control state. Under an
automatic policy, it reports the mode from the last completed step when
that step used the active policy.
Manual control and automatic policies awaiting a matching step use the
reported settings. Hardware telemetry reports physical measurements. See
[current command handling](error_handling.md#current-command-handling) and
[mode and parameter controls](ux-ui-design.md#mode-and-parameter-controls).

Each device selects a named policy from its portfolio. The control loop
evaluates the selection and dispatches the typed mode it returns through
`PowerController`. A retained Fixed Limit request carries its original
percentage until a policy or operator selects a new request.
Actual device behaviour depends on the inverter and battery capabilities
and configuration.
