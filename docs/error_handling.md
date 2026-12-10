Error Handling and Recovery Policy
==================================

## Scope

The [control runtime design](control-runtime-design.md) defines intended behaviour.
This guide covers failure handling and describes current command behaviour, UI and
timing as exercised by the [failure demos](README_failing_demos.md).

### Current status

The control loop isolates handled failures, and `ControlHealth` tracks the
operational issues that callers report. Lifecycle caches manage refresh
failures, and the master alarm displays the status derived from health
reports, heartbeat freshness and browser connectivity.

Each hardware delegate must satisfy its documented command guarantee,
including verification and reconciliation when the contract requires them.
Log detectable device noncompliance separately from a command that fulfils
its guarantee. The master alarm reflects the evidence available to Solala.

Purpose and principles
----------------------

Solala controls real electrical equipment. A failure must not silently turn
an uncertain system state into an apparently successful control operation.

1. **Isolate failure.** A failed operation must not unnecessarily prevent
   independent operations from continuing.
2. **Protect against inconsistency.** Do not confuse requested, attempted,
   confirmed and unknown device states.
3. **Do no harm.** When essential inputs or control outcomes cannot be
   trusted, avoid actions that could make the situation less safe.
4. **Make best efforts.** Continue useful work and retry recoverable
   operations when it is safe to do so.
5. **Reassure the user.** Make normal operation immediately apparent, while
   clearly identifying degraded or unsafe conditions.
6. **Provide details on demand.** Keep the primary interface quiet and
   concise, with diagnostic detail accessible when requested.

Failure handling
----------------

The control loop isolates handled operational failures so that independent
work can continue within an iteration. A failed subsystem does not by itself
prevent unrelated work: for
example, a failed battery command should not prevent an independent inverter
command from being attempted when that command is safe.

Errors in individual consumers, forecasts, price services, measurement
persistence and UI listeners are handled at their respective
operation boundaries. Recoverable database failures are handled without
terminating the database loop. A reporting failure is not evidence of a
valid zero measurement or a successful hardware operation.

Normal shutdown and asyncio task cancellation are not operational failures.
Cancellation must propagate, and background tasks and connections must be
cleaned up reliably. Unexpected exceptions should be logged with enough
context to diagnose them, whether the control loop continues or not.

In the intended shutdown sequence, ordinary delegate and database requests
end at the configuration cut-off. A queued command withdrawn before dispatch
has no hardware outcome. A command already dispatched may have taken effect.
Resource owners retain work only as needed to release resources after the
cut-off. See the [shutdown sequence](control-runtime-design.md#shutdown-sequence).

Control consistency and safety
------------------------------

Solala must distinguish the **requested mode**, the **command attempted**,
the **outcome of that attempt**, and the **last confirmed hardware state**.
These are not interchangeable. A command that raises an exception, times out
or completes only partially must not be recorded as confirmed successful.

Multi-register and multi-device operations can leave hardware in an
intermediate state. Their failure handling must preserve uncertainty and
reconcile actual state before retrying whenever necessary. Retrying a
command must be safe under the delegate's contract; blindly repeating a
partially completed sequence is not always sufficient.

Control decisions must not use invalid, expired or fabricated inputs as
though they were current measurements. Cached data may support reporting
when clearly marked as stale, but its use for control must satisfy the
specific safety requirements of the policy. In particular, zero-export
control requires trustworthy measurements. Apply the verification requirements
of the delegate's command contract. Actual export remains a property of the
equipment and its operating conditions.

When a requested action cannot be completed safely, Solala should retain
the user's intent where appropriate, report the failure, and continue other
safe operations. It must not claim that the physical system has reached the
requested state.

## One-shot commands and keep-alive commands

The control runtime design defines the intended
[command rules](control-runtime-design.md#current-modes-and-semantics) and
[register write rules](control-runtime-design.md#registers).

### Current command handling

The current implementation uses the retry and reporting rules in this subsection.

Battery mode commands and inverter ENABLE are **one-shot commands**. A command
is due when the requested mode is known and differs from the believed mode.
If a command fails, the control loop records a **WARNING**, sets the believed
mode to **UNKNOWN**, and retains the requested mode and selected policy.
Physical device state is measured separately. See [mode and parameter controls](ux-ui-design.md#mode-and-parameter-controls)
for how the operator sees these outcomes.

On the next control step, the control loop evaluates the policy again. If the
requested mode is still the same and the believed mode is UNKNOWN, the command
is due again. Each failure increases the issue's occurrence count. A successful
command sets the believed mode to the requested mode and clears its warning.
`ControlSettings` reports an outcome only for the request revision the step
attempted.

Inverter DISABLE, FIXED_LIMIT and ZERO_EXPORT require **keep-alive commands**
reissued on each control-loop iteration. A failed command leaves the request
in effect, so the loop continues attempting the restriction. Status and
Registers show the believed mode as UNKNOWN until a command succeeds.
FIXED_LIMIT retains the requested percentage and includes it in the failure
diagnostic. The command health issue remains at
WARNING while those attempts fail, and its occurrence count increases with
each failure. A successful keep-alive clears that issue.

This also applies when a manual policy reports **UNKNOWN** after a
failed ENABLE command. An explicit manual keep-alive selection supersedes the
earlier one-shot request. If the first keep-alive attempt fails, Solala retains
the new mode and its parameters, reports the uncertain outcome, and attempts
the command again on the next iteration. A later mode selection supersedes
that request. One-shot failure tracking applies only to the request that failed.

Recovery and logging
--------------------

Recoverable operations are retried according to their control-loop or cache
schedule. Rate-limited services require provider-appropriate retry behaviour;
not every delegate implements exponential backoff. A successful recovery
clears the corresponding active health issue when that operation reports success.

`ControlHealth` identifies active issues by stable keys and records severity,
message, first and latest occurrence times, and occurrence count. Repeated
reports increment the count; a successful operation removes its active issue.
Callers use the return value from `report_failure()` to suppress unchanged
error messages where appropriate. The log remains the detailed diagnostic
record, including traceback context for unexpected exceptions.

In the intended runtime, a delegate manager reports a timeout once per
request, even when callers share it. A later timely success for the same
operation and connection generation clears the timeout issue.

System health and master alarm
------------------------------

To observe alarm conditions and recovery without hardware, run one of the
[failure demos](README_failing_demos.md).

Operation code reports outcomes with a stable issue key, severity, and
user-facing message. `ControlHealth` tracks active issues, logs new or changed
failures and recovery, and provides immutable snapshots. Diagnostic log
messages and tracebacks are supplied separately from the displayed message.
Health updates and snapshot reads are synchronous on the control event loop.

The master alarm uses the browser connection, the control-step completion
heartbeat and active health severity. The server reports a stalled state when
the next expected completion is overdue by more than
`Constants.OVERDUE_THRESHOLD`. Otherwise it reports the highest active severity
or a healthy state if there are no active issues. The server sends updates every
two seconds. The browser checks response freshness every second and uses a
6.5-second watchdog measured from the last received update.

See [alarm behaviour](ux-ui-design.md#alarm-behaviour) for display precedence,
reconnection behaviour and operator guidance.

Control-loop heartbeat and timing
---------------------------------

The current control-loop heartbeat records completion of a **control-step attempt**,
not the start of the attempt and not proof of successful hardware control.
Update it after a control step finishes, including when an operational failure
has been caught and reported through ControlHealth. Do not update it for an
unfinished or cancelled step. Retain the iteration-start timestamp separately
for control-loop scheduling.

Heartbeat freshness is assessed independently of the control-step task, so a
suspended control step cannot refresh its own heartbeat. The existing overdue
hysteresis is intentional: a short delay need not immediately change the
displayed state. Use `Constants.OVERDUE_THRESHOLD` instead of coupling the
overdue test to `Constants.LOOP_TIME`:

```python
if overdue > Constants.OVERDUE_THRESHOLD.total_seconds():
    # The control-loop heartbeat is overdue.
```

The current configuration is `LOOP_TIME = 5 seconds`,
`OVERDUE_THRESHOLD = 5 seconds` and `CONTROL_DURATION = 11 seconds`.
The timing configuration satisfies the invariant:

```text
LOOP_TIME + OVERDUE_THRESHOLD < CONTROL_DURATION
```

The overdue calculation accounts for the normal loop interval and the
completion-based heartbeat. A long-running step or scheduling delay can make
the heartbeat overdue while hardware control continues. Once STALLED is
reported, the server retains it
while the heartbeat remains overdue, until the control loop catches up.

In the intended runtime, the completion heartbeat can be current while the controller
slot is vacant or while the GUI is holding operator changes until the startup checkpoint.
See [planned presentation](ux-ui-design.md#planned-presentation) for the display design.
[Startup](control-runtime-design.md#startup-sequence)
[Shutdown](control-runtime-design.md#shutdown-sequence)

Implementation responsibilities
-------------------------------

- **Control loop:** Decides which actions are safe, isolates operation
  failures, preserves user intent, reports outcomes, and records completion
  of control-step attempts as a heartbeat even when a handled failure occurs.
- **Delegates:** Report genuine failures and enforce their command and
  verification contracts; they must not conceal errors with fabricated
  success values.
- **ControlHealth:** Tracks active issues, severity, repetition and recovery
  without making hardware control decisions. It does not detect a stalled
  control loop or browser disconnection.
- **Server:** Reports current operational health and heartbeat freshness.
- **Browser/GUI:** Detects socket disconnection and stale server responses,
  overriding the server state with DISCONNECTED when necessary. Presents the
  persistent alarm and its details.
- **Log:** Retains technical failure and recovery details.

**Scope of health reporting:** `ControlHealth` receives explicit failure and
recovery reports from operational call sites. A failed solar forecast refresh
handled by `LifecycleCache` does not automatically create a CAUTION issue:
an unexpired cached forecast may remain available, and cache failures are
logged separately. The master alarm is not an exhaustive inventory of every
transient service error.

Solala logs errors reported during a settings save and leaves the applied
configuration in effect. The writer makes no readback check or retry of
that snapshot.
A failed save does not create a system health issue or affect the master alarm.
[Configuration updates](control-runtime-design.md#settings-and-configurations)
[Shutdown cut-off](control-runtime-design.md#shutdown-sequence)

**Hardware safety boundary:** Severity assignments, retry schedules and
command reconciliation depend on each operation and delegate. The safety requirements
above continue to apply to hardware integrations.

