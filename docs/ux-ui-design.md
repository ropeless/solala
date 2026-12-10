# UX and UI Design

This guide records the current operator experience and interface. See
[Connection and replacement](#connection-and-replacement) for delegate slot presentation.

## UX

### Forecast access

Operators can open the price and solar forecasts directly from the Power
infographic.

### Date selection

The latest selected date determines which results the view displays. If saved
browser state cannot be read, the view uses default selections. If saving
browser state fails, the selected view continues to load.

### Retrying a mode command

A failed one-shot command leaves the believed mode UNKNOWN. The control loop
retries while the request remains in effect.
See [current command handling](error_handling.md#current-command-handling) for
the control loop's retry rules.

### Alarm behaviour

The master alarm gives ongoing feedback without repeated pop-ups, sounds or
notifications.

| State | Operator meaning | Diagnostic action |
| --- | --- | --- |
| LIVE | Hardware control and reporting appear to be working. This reflects the issues currently reported by Solala. | No action required. |
| CAUTION | Hardware control is believed to be working. Reporting or another noncritical function is impaired. | Inspect the alarm details. |
| WARNING | Hardware control may be partially impaired or its safety is uncertain. | Inspect the alarm details and log. |
| STALLED | Hardware control may have stopped. The browser can reach the server, but the control loop's completion heartbeat is overdue. | Check the Solala log. |
| DISCONNECTED | The browser cannot verify the current state. | Check the network connection. Displayed log data may be stale. |

DISCONNECTED takes precedence whenever the browser loses the server connection
or its server updates become stale. It remains visible after reconnection
until a fresh update arrives. With a fresh connection, an overdue control-loop
heartbeat takes precedence over active issues and displays STALLED. Otherwise,
the highest active issue determines WARNING or CAUTION, with LIVE shown when
there are no active issues.

System Health updates while open as health information changes. Recovered
issues disappear automatically without acknowledgement. During disconnection
an open dialogue may retain its last server-confirmed details while the header
shows DISCONNECTED. Historical details remain available in the log.

### Register editing

Validate register edits as they are entered. Ignore edit actions for references
that are no longer writable, including after a same-name replacement. Refresh
the readings after a successful write. For an unconfirmed write, keep the
dialogue open with the proposed value and diagnostics while rereading the
register. Consumer switch registers use the same failure workflow. Update the
register rows immediately when the catalogue changes. Keep current readings
visible while ordinary refreshes are pending.

## UI

### Power and forecasts

Power is the landing view. Its infographic shows live power flow and pricing.
The grid icon opens the price forecast and the sun icon opens the solar
forecast.

![Solala Power dashboard](images/screenshot%20-%20Power.PNG)

### Mode and parameter controls

Power highlights the reported mode. After a failed one-shot command, Status
shows UNKNOWN and Power omits the failed mode highlight. For a failed
keep-alive command, the interface continues to display the requested
restriction and uses WARNING to communicate uncertainty about the outcome.

Status and Registers show the full selected policy key, such as
`MANUAL(FIXED_LIMIT)`. In Registers, edit the policy row to select a policy.
The battery and inverter mode rows are read-only and show the believed modes,
including any mode parameters. For example, `FIXED_LIMIT(45)` shows a 45% limit
from the last successful command.

Power includes the **FIXED LIMIT** control. Parameters displays the configured
percentage, which operators edit through the writable
`status/control/parameter/fixed_limit_pct` register.
That value supplies the manual Fixed Limit request. An automatic policy
holding an earlier request continues to use the percentage in that request.

### Alarm and System Health

Keep a coloured light and text label in the header across tabs. Use the labels
LIVE, CAUTION, WARNING, STALLED and DISCONNECTED.

Selecting the header alarm opens **System Health**. The dialogue shows
server-confirmed status and active issues in severity order, with descriptions,
first and latest occurrence times, and occurrence counts. It includes **Go to
Log** and **Close** controls.

### Register controls

Place a pencil next to each writable register. The edit dialogue shows the
latest reading, declared type and applicable constraints. Numeric input follows
the declared type, and string input preserves the entered text. Use radio
buttons labelled True and False for Boolean registers and the declared labels
for enumerated registers. Disable invalid choices and preselect the latest
reading when it matches an enabled choice.

## Connection and replacement

An open Connection tab refreshes to show the current state of each delegate slot.
A refresh may skip a brief vacancy during replacement.
Operator actions for connecting, replacing and disconnecting delegates are tracked
in [GitHub issue #53](https://github.com/ropeless/solala/issues/53).

A power controller slot-replace installs the new controller with both policies
set to IDLE. Policy selections made while the prepared replacement is retiring
the old controller or waiting for installation are deferred until the
slot-replace settles. A slot-connect into a slot that was already vacant
preserves the selected policies.

The control runtime design defines
[startup](control-runtime-design.md#startup-sequence) and
[shutdown](control-runtime-design.md#shutdown-sequence) behaviour.
