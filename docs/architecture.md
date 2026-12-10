Software Architecture and Design
================================

The [control runtime design](control-runtime-design.md) defines the intended runtime.

The [concrete runtime design](concrete-runtime-design.md) specifies the proposed implementation.
The [design issue log](implementation-issue-log.md) records the assumptions and release checks.

### Runtime design references

- [Delegate ownership and lifecycles](control-runtime-design.md#delegate-ownership-and-lifecycles)
- [Policies and control steps](control-runtime-design.md#current-policies-and-semantics)
- [Managed register access](control-runtime-design.md#registers)
- [Settings and configuration](control-runtime-design.md#settings-and-configurations)
- [Startup sequence](control-runtime-design.md#startup-sequence)
- [Shutdown sequence](control-runtime-design.md#shutdown-sequence)

## Current implementation reference

Solala separates the control policies from the hardware and external services
used to implement them. The main components are:

- **Control loop** (`../src/solala/control`): Coordinates device connections,
  reads system status and electricity prices, evaluates the configured battery
  and inverter policies, and applies the resulting controls. It also provides
  asynchronous APIs used by the web interface.

- **Delegates** (`src/solala/delegates/`): Abstract interfaces isolate the control
  loop from specific devices and providers. `PowerController` manages inverter
  and battery status and commands; `PowerPricer` supplies current and forecast
  electricity prices; `SolarForecaster` supplies weather-based solar forecasts;
  and `PowerConsumer` exposes monitored electrical loads. Concrete
  implementations include Modbus/Fronius, Amber, Open-Meteo, Tesla Wall
  Connector, Tuya and Matter (via Matter Server) integrations, alongside dummy
  implementations for testing and demos.

  The control loop dispatches typed battery and inverter mode requests to
  the corresponding `PowerController` operations. A Fixed Limit request
  carries its output percentage. The loop supplies a reversion duration
  to Disable, Fixed Limit and Zero Export.

  The battery and inverter use named entries in their standard policy
  portfolios. Settings records each portfolio as `{"type": "standard",
  "selected": "IDLE"}` or another entry key. The existing parameter fields
  supply values to the portfolio factories. Parameter registers retain their
  existing names and route edits through control settings validation.

- **Register abstraction** (`src/solala/registers/`): Provides typed,
  asynchronous access to named registers. `CallRegister` accepts synchronous
  and asynchronous readers and requires an explicit register type.
  `solala.registers.types` defines
  `RegisterType`, `RegisterValue`, and their validation helpers. The Modbus
  implementation maps those names to device registers, allowing higher-level code to work
  without hard-coding register addresses throughout the application.
  Register lookups expose the read interface. Callers use `as_writable()` to
  obtain the write interface. Consumer delegates can include a switch register
  in their banks using the `PowerConsumer.switch_register` property. Consumer
  switch registers and Modbus registers are writable when their underlying
  devices support the corresponding writes.
  Writes validate the requested value against the declared register type
  before device I/O. `WritableModbusRegister.set()` forces the write even if
  the value already matches, verifies the readback and logs the diagnostics.
  Unconfirmed writes raise `RegisterWriteError` with diagnostics for the dialog.
  Controller commands continue to choose whether to force each verified write.
  Writable registers accept `constraints` at construction and expose them
  as a read-only tuple. An immutable
  `solala.registers.register_constraint.RegisterConstraint` pairs a
  user-facing description with a synchronous `accepts(value)` predicate.
  A GUI can display the descriptions before accepting input. Both write
  paths check the predicates in order after type validation and raise
  `solala.registers.errors.RegisterConstraintError` with the rejected value
  and the first failing constraint. Predicates check the requested value
  without performing I/O.
  The constraint module provides `POSITIVE_INTEGER`, `NON_NEGATIVE_INTEGER`,
  `NON_NEGATIVE_NUMBER`, `PERCENTAGE`, and `SIGNED_PERCENTAGE`.
  `NON_NEGATIVE_NUMBER` accepts finite integers and floats starting at zero.
  The percentage ranges are 0 through 100 and -100 through 100, inclusive.
  Standard constraints declare their supported register types. Construction
  raises `TypeError` if a constraint is incompatible with the register type.
  Numeric constraints support `int` and `float`, and string choices support
  `str`. Custom constraints default to `ALL_REGISTER_TYPES` when
  `supported_types` is omitted. An empty tuple supports no register types.
  The integer constraints accept
  whole-number floats such as `2.0` when the declared register type permits them.
  The register's type check controls which value types may reach a constraint.
  Boolean registers require `True` or `False`. Integer and float registers
  reject booleans with `TypeError`, and boolean registers reject integer
  values such as `0` and `1`. Float registers also accept integers.
  Use `enum_ints(0, 1)` for plain integer
  choices, `enum_ints_coded(choices)` for labelled integer codes, and
  `enum_strings('auto', 'manual')` for case-sensitive string
  choices. These factories return `EnumeratedRegisterConstraint` with ordered
  `values` and corresponding display `labels`. A writable register can have
  at most one enumerated constraint alongside its other constraints.
  Descriptions are short
  statements of the rule and can be reused in GUI labels and validation errors.
  Pass the desired rules to the writable register, for example
  `constraints=(PERCENTAGE,)`.
  Modbus register access definitions supply write constraints through the
  keyword-only `writable` argument, for example
  `scaled_uint16(addr, scale_addr, writable=(PERCENTAGE,))`.
  Omitting the argument or passing an empty iterable defines read-only access.
  Discovery creates writable registers only for definitions with constraints.
  Application writes go through the writable register interface, which checks
  the declared type and constraints. The low-level Modbus access methods
  retain encoding checks and leave constraint evaluation to that interface.
  The Registers page and power controller share one asynchronous Modbus TCP
  client per endpoint. All device IDs on a client share one lock. A verified
  write holds that lock across its initial read, write, and readback. Controller
  commands await their register operations in order and retain their force
  settings. Connection close waits for the active transaction.
  A controller command reserves its bank's client connections in a consistent
  order through its final register operation. Each connection lock is
  reentrant for the task that owns it, so the command directly awaits its
  register operations in that task. Reads and writes from other tasks wait
  for the affected connection to be released.
  If the control loop is cancelled during a Modbus command, it waits for that
  command to finish before releasing the connections lock and closing the
  transport. A command failure during that wait is logged before cancellation
  propagates. The wait can consume time before delegate cleanup begins.
  SunSpec model 123 uses non-negative integer seconds for timers, a percentage
  for `WMaxLimPct`, and integer choices for `Conn` and `WMaxLim_Ena`.
  Model 124 uses finite non-negative numbers for `WchaMax`, `WchaGra`, and
  `WdisChaGra`, a percentage for `MinRsvPct`, signed percentages for
  `InWRte` and `OutWRte`, and integer choices for `StorCtl_Mod` and `ChaGriSet`.
  Modbus settings and controller construction validate the default battery
  reserve as a finite percentage from 0 to 100 before battery mode commands.
  Settings reject boolean reserve values before numeric coercion.
  The four integer-choice registers use module-level dictionaries that map
  display labels to Modbus codes. `enum_ints_coded()` snapshots the labels and
  codes at construction so the description and accepted values stay in sync
  even if the original dictionary changes.

- **Database service** (`src/solala/database/`): Owns the PostgreSQL pool, database
  loop, measurement queries and change notifications. The server supplies a
  measurement source that reads control data and starts the database service after control
  configuration is applied. Database startup failure leaves live control and
  the GUI running.

- **Web interface** (`src/solala/server/`): Uses NiceGUI to display live power
  flows, forecasts, charts, controls, status, registers and logs. Tab-specific
  updater objects register for control or database change notifications.
  `PageSession` owns the listeners, tasks, timers and clean-up callbacks for
  the currently displayed tab. A transient socket disconnect keeps the page
  session and master alarm alive for reconnect. When NiceGUI deletes the client,
  Solala cancels active builds and refreshes before NiceGUI removes the elements
  and then drains the remaining session resources.

  Initial loads, change notifications and date selections share one listener
  adapter per updater. It runs one refresh at a time and coalesces overlapping
  requests into one pending refresh. Closing the page cancels and drains the
  active refresh and discards pending work, including notifications from stale
  listener snapshots. Concurrent close calls share one cleanup task, which
  continues if a close caller is cancelled. Tab transitions retain the previous
  build and session until they finish cleanup. Page-owned background tasks are
  released on completion. They are cancelled before browser elements are
  removed, and unexpected failures are logged when the tasks finish.

  Date-driven updaters discard results superseded by a newer selection.
  The date navigator assigns dates to the carousel slides before awaiting
  browser state persistence. Each slide schedules its refresh with its page session.
  Browser state write timeouts are logged. See
  [date selection](ux-ui-design.md#date-selection) for operator-facing behaviour.
  Listener failures are logged as refresh errors. A later notification can
  retry, and the control and database loops continue independently.

  A control lock protects each GUI session from accidental changes to the
  current battery or inverter policy or mode and from accidental register
  writes. The GUI server keeps a locked-by-default boolean in `UIState`.
  `TabSelector` owns a monotonic deadline and timer across page transitions
  and transient socket disconnects. A full browser reload starts locked.

  A Controls slider appears above the control buttons on Power and above the
  register table on Registers. A rightward swipe or drag unlocks it and a
  leftward swipe or drag locks it immediately. A tap or click on the unlocked
  slider also locks the controls.
  While locked, selected control buttons are grey and register rows are
  read-only. The GUI server checks the deadline before accepting a control
  button action, opening a write dialog, or submitting a register write.
  Locking closes an open write dialog. An action already submitted follows
  its normal completion path.
  When `Constants.CONTROLS_ENABLED` is false, both pages hide the slider and
  the Registers page stays read-only.

  Unlocking starts an inactivity timeout set by
  `Constants.CONTROL_LOCK_TIMEOUT`, which defaults to 60 seconds. A control
  button action or a validated register write restarts the timeout when
  submitted. Opening a dialog or entering an invalid value leaves the
  deadline alone. Expiry locks the session and updates the visible controls
  immediately.

  Each writable register's pencil carries a page-local token for its register
  reference. The editor validates edits using `WritableRegister.validate_write()`
  without device I/O.
  Submitting checks that the register is still current and uses its normal write
  interface. The managed bank invalidates earlier readings after an unconfirmed
  write because the device may have applied the write. See
  [register editing](ux-ui-design.md#register-editing) and
  [register controls](ux-ui-design.md#register-controls).
  Consumer switch registers use the same failure path. Delegates invalidate
  cached switch data after an attempted command even if the response fails.

  The control loop exposes a managed catalogue through
  `get_register_bank_access()`. `RegisterManager` publishes current register
  definitions using the managed connections supplied when the control loop
  installs each delegate. The catalogue borrows those connections for
  publication. Delegate managers own their retirement and transport close.
  Catalogue publication skips retired connections.
  It builds and publishes the candidate catalogue before installing the
  definitions and cached catalogue. A publication failure leaves the
  previously installed definitions in effect.
  Consumer discovery updates the catalogue when definitions become available.
  Power and price status registers keep their identities while their backing
  controller or pricer remains unchanged.
  The register bank uses `status/power/...` for controller telemetry and
  `status/price/...` for current prices, matching the Status page sections.
  Consumer status registers keep theirs while the same consumer manager is connected.
  Connection teardown retires the affected entries and drains active managed
  reads and writes before closing the delegate. The Registers page uses the
  managed catalogue and streams readings through `RegisterBankAccess`.
  Write dialogs retain the original catalogue reference for validation and
  submission, so a replacement under the same name cannot receive the write.

- **Settings** (`src/solala/settings/`): Defines typed settings documents and
  connection descriptions, decodes saved settings, and persists committed snapshots.

### Conceptual units and information flow

![Solala information flow between the browser, GUI server, control loop,
delegates, database loop, and master alarm](images/solala-information-flow.png)

The browser is the operator's entry point. Through the GUI server, the operator
can view system data and select battery and inverter modes and policies. On each
control step, the loop evaluates the configured policies and sends battery and
inverter commands through the power controller. The current buy and feed-in
prices drive the automatic policies shown here.
See [Control modes and policies](control.md) for more details.

Delegates give Solala a common interface to networked devices and services.
The power controller provides battery and inverter telemetry, the power pricer
provides current and forecast prices, the solar forecaster provides weather-based
solar forecasts, and each named power consumer represents a monitored load.
The Amber power pricer truncates API price interval boundaries to the minute
before returning prices to Solala.
The GUI draws on these sources for live status, forecasts, and register views.
The database loop periodically records measurements in PostgreSQL when logging
is enabled, and the GUI retrieves those measurements for historical views.

The GUI queries history through the database service. The current database
service prompts chart views to refresh after pool acceptance and successful
measurement inserts. The
[planned Graphs tab](concrete-runtime-design.md#d08-database-service-and-presentation)
uses a measurement database listener for inserts and a database availability
listener for changes to read admission. Delegate status and register reads
go through control. The measurement source gathers power telemetry, current
actual prices, completed command state and policies, and solar forecast data
before reserving a PostgreSQL connection. The recorder stores SQL NULL for an
unavailable current actual price or solar forecast. If essential power telemetry
is unavailable, the recorder skips the sample and tries again at the next
scheduled interval.

The health monitoring and master alarm boxes describe responsibilities. The
master alarm is part of the GUI and uses active health issues and the age of the
control-step completion heartbeat. The browser can also detect that its server
connection has dropped. These signals describe what Solala can observe. Actual
equipment behaviour depends on device capabilities and configuration.
See [alarm behaviour](ux-ui-design.md#alarm-behaviour) and the
[health reporting implementation](error_handling.md#system-health-and-master-alarm).

### Caller-held lock contracts

A function that requires its caller to hold locks must use `AsyncRLock` or a
subclass for those locks and call `require_locks_held()` before accessing the
protected state. The helper checks ownership by the current asyncio task and
raises `RuntimeError` if a required lock is free or owned by another task.
The caller acquires and releases the locks. `OrderedAsyncRLock` enforces their
acquisition order.

Plain `asyncio.Lock` remains available for operations that manage locking
internally. It exposes whether the lock is locked, with no task ownership to
check. The register writer uses a plain lock to hand off from the acquiring
caller to the task that performs the write and releases the lock.

### Connection settings and reporting

Delegate factories and the database pool factory must pass every constructor
argument explicitly. Define user-configurable options and their defaults in
the connection settings model. The factory derives any remaining arguments,
such as device roles and resolved addresses, from those settings. Constructor
defaults may still serve callers that instantiate a delegate directly.

`get_connection_info()` must report the effective values passed to the
constructor, including defaults and derived values. Represent connection
objects through their JSON-compatible connection details, such as the Modbus
device map. Omit empty MAC addresses and all secrets, including passwords,
tokens, keys, and secrets nested inside other arguments. Simulated failure
reports include the exception type and omit the exception message.

For example, Modbus settings default `power_control_slaves` to `False`.
PostgreSQL settings default `min_pool_size` to `2` and `max_pool_size` to
`8`. The factories pass these values explicitly, and the connection reports
show the values in use.

Connection reports describe the running delegate with secrets omitted. Connection settings
supply the configuration needed to prepare that delegate, including any required
credentials or references to them.

#### Settings ownership and persistence

- **Control** owns the live configuration and allocates its revisions.
  The [master design's configuration update](control-runtime-design.md#settings-and-configurations)
  applies a change, takes a settings snapshot and queues it for persistence.
  In the current control loop, `_configuration_turn()` guards work with the
  connections lock. `_configuration_update()` wraps paths that apply a change
  whenever their body completes successfully. Other slot paths guard the
  change and call `_queue_settings_snapshot()` explicitly once it takes effect.
  Consumer slot paths prepare a detached snapshot before publishing the change
  and queue it after publication.
- **Settings snapshot** construction belongs to `control.configuration`.
  `take_settings_snapshot()` records connection settings, current policies and
  all effective policy parameters in a complete, detached `Settings` value.
  Command outcomes, reported modes, health and database configuration are
  outside the snapshot. The update assigns its configuration revision and
  passes the detached value to `_queue_settings_snapshot()`. That function
  hands it to `SettingsWriter.offer()` under the same connections lock.
- **Settings** owns the document types and durable representation.
  `settings.connections` defines connection descriptions and
  `settings.models` defines the shared document type for partial startup input
  and complete snapshots. The existing `solala.settings` imports remain
  available. `settings.codec` reads and writes flat JSON with the current
  `format_version` and rejects a file that declares a different version.
  `settings.persistence` accepts detached snapshots and owns the destination,
  save task and pending snapshot.
- **Application lifecycle** supplies the path and startup options. The
  control package selects and applies the source. The runtime supervisor
  coordinates the startup checkpoint and the configuration cut-off. The
  writer starts paused, discards the pending startup snapshot when restoring
  saved settings, and keeps it for supplied settings. The configuration cut-off
  seals the writer and discards any snapshot still paused. Accepted saves
  drain independently of delegate clean-up.

The writer finishes an active save and replaces any waiting snapshot with the
newest revision. A configuration request completes independently of disk I/O.
The worker encodes and flushes the snapshot to a temporary sibling file before
atomically replacing the saved file. Where supported, it syncs the parent
directory. A failure before replacement leaves the previous file in place.
A directory-sync failure after replacement is logged as uncertain crash
durability. The writer makes one attempt per selected snapshot, without
readback verification or retry. A save error leaves the live change in effect.
Save diagnostics identify the revision and error type without including
settings values. When restoration is requested, Solala uses the specified
fallback if the settings file is missing or cannot be interpreted.

Delegate preparation runs outside the connections lock. Each role selects a
provider preparation function from the connection description's class. The
provider constructs and prepares the delegate. The role then captures redacted
connection information, creates the delegate manager and any managed register
connection, and builds the installation operation. For a power controller,
the role reads the required register definitions before the slot worker can
retire the active controller. A failed or cancelled read closes the prepared
delegate and leaves the active slot, its register access and its settings in
place. The control package
finishes a prepared slot change if its caller cancels. The connections lock
holds the controller retirement barrier. The shared `Drain` revokes managed
register access. The slot change commits a vacancy, discards the old
controller's register definitions, and queues a settings snapshot before
waiting for active controller work. Shutdown takes over pending retirements
at the configuration cut-off. A failed replacement publication leaves the
slot vacant. A close failure is logged independently of the slot change.

In `control.control_loop._ControlState`, `set_controller_slot()`,
`set_pricer_slot()` and `set_forecaster_slot()` apply the slot change within
a configuration update and invalidate the affected caches. The callers own
settings snapshot capture and queueing. The controller path captures the
snapshot after the slot change. The current pricer and forecaster paths build
a detached snapshot with the new slot settings before changing the slot.
All three paths queue the snapshot after applying the slot change, under the
same locks and without suspension.

Controller connect, replace and disconnect acquire the connections, control
settings and cache locks in that order and recheck the configuration cut-off
before updating the register catalogue and setting the slot. A vacant
controller slot preserves the selected policies on a slot-connect.
Removal of an old controller resets both policies to IDLE and requested and
believed modes to UNKNOWN. A slot-replace installs the new controller with
those policies and modes. The control package defers policy selections from
the point when the prepared replacement is ready to retire the old
controller until the slot-replace settles. Deferred requests retain their
order and remain subject to shutdown admission. Parameter-only updates can
proceed during the replacement. Shutdown clean-up takes the same locks to
clear the slot without taking or queueing a snapshot. The control package
observes the delegate close outcome before waiting for those locks and reports
any detachment failure separately.

Pricer and forecaster configuration updates take the connections and cache
locks in that order. Retirement stops new delegate refreshes and records active
refreshes in the shared `Drain`. The slot change commits a vacancy and then
waits outside the connections and cache locks before handing resource close
to background clean-up.

#### Delegate retirement and the Drain API

The control loop stores a typed [`DelegateSlot`](../src/solala/control/delegate_slot.py)
for the power controller, the power pricer and the solar forecaster.
It stores consumer slots in `consumer_slots`, keyed by consumer name.
Each occupied slot holds the corresponding manager. The managers live in
`solala.control`. The delegate interfaces and implementations live in
`solala.delegates`.

Each slot tracks occupancy, availability and the retirement handle.
`_change_slot()` submits requests for every delegate role. Each slot's
request lock serializes preparation, retirement and the configuration update.
A connect request replaces the occupant if the slot is occupied when the
request runs. The first connect for a consumer name creates a vacant slot
before submission. Named slots remain for the lifetime of the control state,
including after a failed connect or a disconnect. A disconnect for an
unknown name is ignored without creating a slot. The control package applies slot-specific
configuration changes and queues settings snapshots.

The control package owns one [`Drain`](../src/solala/control/drain.py)
per control state, used on its event loop. A
[`Drainable`](../src/solala/control/drainable.py) represents one
retiring lifetime. Its `begin_drain()` synchronously rejects new requests
for status reports, register reads, and register writes, and cancels requests
queued but not yet started. A caller still awaiting a queued request receives
a cancellation exception. The current implementation can let active requests
finish and return results. The approved design requires delegate retirement
to request cancellation of active work when it revokes access, deliver
cancellation to waiting callers, and discard any results returned after
cancellation. This is a migration requirement. The `Drainable.wait_drained()` method waits for active work to finish,
including any cancellation clean-up. Cancelling a waiter leaves
active work under the delegate owner's control. After a successful handoff,
the clean-up owner calls `close()` even if active work is still draining.
A delegate manager authorizes its lifecycle to close and observes completion.
The lifecycle waits for accepted work to release the resource before starting
provider close and reports the per-resource clean-up outcome.

Each delegate manager uses a [ResourceLifecycle](../src/solala/runtime/resource_lifecycle.py)
to retain close obligations, observe drain, and run the authorized close.
`Drain` retains the retirement handles across slot changes and shutdown.
A drain waiter can finish before background clean-up receives authority
to close the delegate.

The control runtime design requires a slot disconnect to commit a vacancy
after `drain.drain(retiring)` revokes access and before awaiting
`handle.wait_drained()`, subject to the configuration cut-off. A replacement
may commit a vacancy before the wait and installs the replacement after
the drain finishes. A slot request keeps its turn while waiting for the
drain. After committing a vacancy and observing drain, the slot calls
`handle.schedule_close()` to hand resource closure to background clean-up.
The slot can then install a prepared replacement.

The runtime uses this sequence for controller work and managed register
operations, for consumer workers and their managed register connections,
and for pricer and forecaster cache refreshes. A register shares the lifetime
of the connection that owns it. `BankManager.open_connection()` returns a
`ManagedRegisterConnection`. A delegate manager owns register connection
clean-up. The controller and consumer managers use the register connection's
transaction queue for delegate I/O. Managed
register operations use the same queue. A single device read or write takes
its own turn unless the caller already holds a `RegisterBankAccess.transaction()`
turn for that connection. Other connections can continue independently.

The current retirement path unpublishes the old references, cancels queued
transactions, and keeps the original references available to the active
transaction until it finishes. The approved design also cancels the active
request at revocation. The register connection still waits for any issued I/O
before releasing the transaction and allowing transport close. The delegate manager closes the transport after the
accepted work has drained. The lifecycle retains each consumer worker until
it ends. The register connection's `close()` requires revoked admission and
a completed drain before releasing the bank association. Pricer and
forecaster managers use the lifecycle's single-worker queue for refreshes.
A refresh returns all provider access before its callback exits. The lifecycle
confirms that release in the request worker. Requests with separate provider
return work keep an owned return worker until that work settles.

The approved delegate request timeout starts at acceptance, includes queue
time, and requires the delegate manager to log the timeout and report it
through `ControlHealth`. A health report distinguishes a timeout while queued
from a timeout after execution started. The default is five seconds, set by
`Constants.DELEGATE_REQUEST_TIMEOUT`.

A delegate implementation must keep the runtime event loop responsive from
preparation through disconnection, including cancellation handling. Amber
preparation loads certificate trust outside the event loop and registers the
HTTP client's close before the bounded asynchronous site lookup. The Open-Meteo
solar forecaster and Tesla Wall Connector also load certificate trust outside the
event loop, with client cleanup registered before preparation. The Tesla Wall
Connector resolves configured MAC addresses outside the event loop, as Modbus
preparation does.

Slot outcomes are logged. The
[delegate publicist](control-runtime-design.md#delegate-ownership-and-lifecycles)
sends change notifications to a slot listener when any delegate slot changes
state. The Connection tab subscribes before its first read and refreshes from
the current slot snapshot.

`Drain` records pending handoffs by drainable identity. Retrying with the
same instance before handoff returns the existing handle. The scheduler
accepts a clean-up job synchronously and tracks the job for shutdown.
`Drain` moves an accepted record out of the pending handoffs and tracks it
until the clean-up job exits. A scheduling failure leaves the pending
record available for retry, and repeated scheduling after acceptance
has no effect. Callers must never resubmit the same drainable after handoff.

At shutdown start, the control package cancels ordinary queued requests and
delegate preparations. Prepared slot changes and started disconnects remain
eligible to finish before the configuration cut-off. Startup can continue
through the checkpoint within that window. At the cut-off, shutdown seals
configuration and requests cancellation of outstanding slot changes before calling
`drain.take_over_draining()`. Takeover uses the same handoff as
`schedule_close()`. A retirement already handed off stays with clean-up.
For a cancelled slot change, clean-up waits for active work to release its
resources, clears the retiring slot without queueing a settings snapshot,
and closes the delegate.
Revocation schedules no worker. If staging the close worker or scheduling
the handoff fails, the delegate stays unavailable and its retirement remains
pending. At the clean-up deadline, shutdown retries pending handoffs. It calls `Drain.cancel_cleanup()` before handing off any pending
close. Drain forwards the request once to each pending or accepted delegate
retirement. A retirement that starts on a later retry receives the expired
deadline before handoff.
The delegate manager applies cancellation to active work or a provider close
in progress. A deadline before handoff acceptance leaves close authorization
with the handoff. After acceptance, provider close can begin only when active
work has stopped.

The **database pool** manages reusable PostgreSQL connections. A **reservation** tracks a
request from the time Solala accepts it until it returns its database connection or abandons
the request.

Local configuration supplies the database connection and recording flag.
A saved control settings document containing a `database` field fails
validation, and startup uses the configured fallback.

### Current runtime and data flow

The server runs Uvicorn/NiceGUI and the control loop concurrently on a single
`asyncio` event loop. The control loop obtains data through the delegates,
applies the selected control policies, and notifies subscribed UI listeners.
A separate database loop records measurements and notifies listeners that
display historical data. The browser communicates with NiceGUI; it does not
connect directly to the inverter or the database.

The control loop takes a detached control-settings snapshot and acknowledges
the pending wakeup together under the settings lock. It evaluates policies
and issues hardware commands after releasing that lock. A later update leaves
a wakeup pending for the next step. Battery and inverter requests have
separate revisions so a late one-shot failure cannot hide a newer request.
An explicit repeat of a failed mode counts as a new request.

#### Register reads

The GUI reads register values on demand for display. The control loop
does not collect register history.
The register manager composes status registers from
`solala.control.power_register`, `solala.control.price_register`, and
`solala.control.consumer_register`.
Battery and inverter mode registers are read-only. The policy registers show
the full portfolio key, such as `MANUAL(ENABLE)`, and accept any key from the
corresponding portfolio. The numeric `status/control/parameter/...` registers are
writable. The control loop builds them from the portfolio parameter catalogues
using their unqualified names and binds them to `ControlSettings`. The Status
and Parameters pages show configured parameters and the believed modes.
The Power tab and parameter registers write through the same settings service.
Price threshold writes must preserve the ordering of their pair. To update
both thresholds together, submit one `ControlUpdate` with both values. A successful
register write records a control request. The control loop applies and reports
the hardware outcome separately.
The Registers page explicitly requests consumer register discovery.
The Matter and Tuya delegates prefer published types for fields in their
lookup tables. Matter uses the cluster, attribute, and optional struct field
IDs from the [Matter 1.4 data model](https://github.com/project-chip/connectedhomeip/tree/master/data_model/1.4/clusters).
Tuya Cloud uses [status codes](https://developer.tuya.com/en/docs/iot/switch-socket-and-power-strip?id=K9gf7o5prgf7s),
and Tuya LAN uses [smart metering socket DP IDs](https://developer.tuya.com/en/docs/iot/product-standard-function-introduction?id=K9tp15ceh63gr).
The delegates use `resolve_register_type()` to keep a published type even
when the discovery sample disagrees. Reading an incompatible scalar value
through a callable register raises `TypeError`. Later compatible readings
can succeed through the same register.
These registers expose raw telemetry values. For fields without a known type,
including Tesla's local telemetry, a numeric sample declares a float register
that can read integers and floats without converting them.
Register bank lookups use published definitions and reuse the combined bank
until a delegate changes or publishes its definitions.
The `status/power/consumer/{name}/on` entry uses the delegate's switch
register, independently of device register discovery. It reads the switch
through the delegate and supports writes when the delegate can switch.
Other consumer status registers use the manager's cached reading. If no
reading is available, they raise `solala.registers.errors.RegisterValueUnavailable`
and the Registers page displays their names without values or tracebacks.
Consumer health reporting logs completed device failures and recoveries.

#### Consumer workers

Each power consumer manager runs one worker for status reads and register
discovery. The worker waits for client demand and coalesces requests for
the same operation while a read is pending. Callers receive available
results immediately while the worker handles delegate I/O.
Consumer health is updated when a current worker completes a status or
discovery attempt. Pending reads do not raise a health issue. Operational
failures and recovery are logged per consumer and operation.

Disconnecting a consumer revokes access to the consumer worker and managed
registers. The control runtime design requires the disconnect to commit a
vacancy before waiting for active work, subject to the configuration cut-off.
A queued connect for the same name waits for the disconnect to finish
draining. Shutdown takes over any pending drain at the configuration cut-off.

#### Startup

The server, standalone control entry point, and database demo use
`solala.runtime.supervisor.RuntimeSupervisor` for each run. The supervisor starts the
control loop with IDLE policies and UNKNOWN modes before applying settings.
The server binds its HTTP listener after the control loop starts and before
applying settings. The supervisor completes the startup checkpoint after the
control settings and optional database startup attempts. The checkpoint enables
settings persistence and opens operator write admission unless shutdown has
started. Control can run while the database starts. Startup queues a snapshot
when it applies supplied settings. Solala chooses the source before applying
settings. It attempts each delegate independently and retains successful
connections. It validates and applies parameters as a group before attempting
each configured policy separately. If parameter validation fails, the policies
stay at IDLE. When startup uses saved settings, the checkpoint discards the
pending snapshot, including after a partial restore.

Solala enforces shutdown deadlines only for the run whose shutdown
established them. The caller, launcher, or service manager owns any timing
restriction on a subsequent run in the same process or a replacement process.

One active runtime supervisor owns control per process. A process-wide lock
serializes ownership changes across threads. Admission checks also cover
accepted delegate clean-up jobs, including retirements accepted during a deadline
retry. A run on a different event loop creates fresh control state and register
access on its own event loop.

#### Shutdown

Once accepted, shutdown cannot be cancelled. A caller can stop waiting
while shutdown continues under the runtime supervisor.

A first shutdown request synchronously stops new operator changes, managed
register writes, control steps, and database reads and inserts. The server entry point
owns process signal handling through runner teardown. The Uvicorn adapter
schedules a shutdown request on a signal and requests shutdown before draining
HTTP. The FastAPI lifespan and the serving fallback can both join the same
shutdown task.

The runtime supervisor measures the deadlines from a first shutdown request
using the event loop's monotonic clock. A process watchdog captures stop signals
for the server and database demo and arms the final deadline independently of
the event loop. The supervisor counts any time already elapsed since the signal.
The control package, database service, and Uvicorn own their respective clean-up.

1. The **configuration cut-off** occurs when the active control step, admitted
   configuration changes, and the startup checkpoint finish, or after 30
   seconds. Solala closes admission to configuration updates and snapshots
   and requests cancellation of outstanding configuration work. If the
   startup checkpoint has yet to occur, Solala discards the pending startup
   snapshot and leaves persistence paused. If the checkpoint already enabled
   persistence, accepted saves can still proceed. If a control step is still running, Solala
   logs a critical error and requests cancellation. Commands already sent may
    have taken effect. Shutdown takes over pending delegate retirements
    through `Drain.take_over_draining()`. A committed vacancy stays in
    effect. Shutdown clears any remaining retiring occupant without queueing
    a settings snapshot.

   Configuration commits and the startup checkpoint check the absolute
   deadline before taking effect, even if the supervisor is still waiting
   to run after the timeout.

   `RegisterManager` checks the absolute configuration deadline before
   rebuilding the catalogue. `BankManager` checks publication admission again
   after preparing metadata and immediately before installing the managed
   catalogue. The control package also closes
   catalogue admission at the configuration cut-off before requesting
   cancellation of an overdue control step. `BankManager` can still withdraw
   entries as delegate connections retire. The current implementation can
   let an active register transaction finish on its original connection.
   Under the approved contract, Solala ends caller waits for ordinary
   delegate and database requests at the configuration cut-off and requests
   cancellation of active ordinary work. A database commit that has already
   started can finish as clean-up. A commit may start only before the
   configuration cut-off.
   Delegate transaction admission, start, and result delivery must respect
   the absolute deadline even if shutdown has yet to seal admission. A
   delegate handles cancellation within its active transaction. Its manager
   keeps the transaction only for resource release and discards late results.
   Managed catalogue lookups read entries still published. A raw register
   bank lookup is unavailable after the cut-off. Startup reopens catalogue
   rebuilds.

2. The shared **clean-up deadline** is 45 seconds from shutdown start. Database
   clean-up retains reservations through commit and connection return, and
   closes the pool after the reservations release. The database service
   requests cancellation once of a commit still in progress at the shared
   clean-up deadline. Each delegate
   can close as soon as its own work drains. Detaching a retiring occupant
   still requires the slot's locks. Uvicorn uses the remaining time for its
   HTTP drain, and the application lifespan uses the same deadline for GUI
   teardown. The lifespan joins runtime shutdown separately so persistence
   can continue after the shared deadline. At expiry Solala
   logs outstanding clean-up and requests cancellation of the work.
   Under the approved contract, each owner requests cancellation once and
   retains its release obligations. A resource that becomes safe to close
   after the deadline may receive one close attempt while the process is
   alive. Accepted settings writes can continue after the clean-up deadline.
3. At the **final deadline**, 60 seconds from shutdown start, a watchdog on a
   daemon thread calls `os._exit(1)` if the process is still alive. After normal
   shutdown and runner teardown, `run_server()` returns the watchdog. Standalone
   entry points leave it active through interpreter exit. Other callers can
   disarm forced process exit with `cancel()` on the returned watchdog. If `run_server()` raises,
   it disarms the watchdog before propagating the exception. The final deadline applies only
   to the shutting-down run.

### Design principles

- **Provider independence:** Control policies depend on delegate interfaces
  rather than on individual vendor APIs. Dummy delegates permit operation
  without physical hardware.

- **Asynchronous coordination:** Device access, forecasting, database operations
  and UI updates use asynchronous interfaces. The server and control loop share
  one event loop rather than requiring separate application threads.

- **Explicit lifecycle management:** Connections are opened and closed through
  the control-loop APIs. UI subscriptions and background tasks are tied to a
  page session and cleaned up when the user switches tabs or NiceGUI deletes the client.

- **Typed data and configuration:** Python type annotations, dataclasses and
  Pydantic models describe register values, measurements and settings.

### Error handling and recovery

Tuya Cloud HTTP requests use explicit connect and read timeouts. Matter
applies one deadline to connection setup and the full command exchange,
including time spent processing unrelated events.

See [Error Handling and Recovery](error_handling.md) for delegate command
verification requirements and [UX and UI Design](ux-ui-design.md) for alarm behaviour.
