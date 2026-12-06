Software Architecture and Design
================================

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
  propagates. This wait precedes the delegate cleanup budget.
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

- **Persistence** (`src/solala/database/`): Uses PostgreSQL via asynchronous
  Psycopg connections to store power measurements.
  Database access is kept separate from the UI and device implementations.

- **Web interface** (`src/solala/server/`): Uses NiceGUI to display live power
  flows, forecasts, charts, controls, status, registers and logs. Tab-specific
  updater objects subscribe to control-loop or database notifications.
  `PageSession` owns the listeners, tasks, timers and clean-up callbacks for
  the currently displayed tab. A transient socket disconnect keeps the page
  session and master alarm alive for reconnect. When NiceGUI deletes the client,
  Solala cancels active builds and refreshes before NiceGUI removes the elements
  and then drains the remaining session resources.

  Initial loads, loop notifications and date selections share one listener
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
  A browser state read timeout falls back to defaults. A write timeout is logged
  and the selected view continues to build.
  Listener failures are logged as refresh errors. A later notification can
  retry, and the control and database loops continue independently.

  A control lock protects each GUI session from accidental changes to the
  current battery or inverter policy or mode and from accidental register
  writes. The GUI server keeps a locked-by-default boolean in `UIState`.
  `TabSelector` owns a monotonic deadline and timer across page transitions
  and transient socket disconnects. A full browser reload starts locked.

  A Controls slider appears above the control buttons on Power and above the
  register table on Registers. A rightward swipe or drag unlocks it and a
  leftward swipe or drag locks it immediately. A tap or click has no effect.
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

  The Registers page opens a write dialog from a writable register's pencil.
  Each pencil carries a page-local token for its register reference. Clicks
  for references that are no longer writable in the current catalogue are ignored,
  including when a replacement has the same name.
  The dialog displays the latest register reading, declared type and applicable
  constraint descriptions and uses
  `WritableRegister.validate_write()` to check each edit without device I/O.
  Numeric input uses the declared numeric type, and string input preserves
  the entered text. The dialog uses radio buttons for boolean and enumerated
  registers, showing True and False or the enumeration's own labels.
  Choices that fail write validation are disabled. The dialog
  preselects the latest displayed value when it matches an enabled choice.
  Submitting checks that the register is still current and calls its normal
  write interface. The page refreshes the register readings after success.
  After an unconfirmed write, the dialogue retains the proposed value and
  diagnostics and rereads that register. The managed bank invalidates
  earlier readings because the device may have applied the write.
  Consumer switch registers use the same failure path. Delegates invalidate
  cached switch data after an attempted command even if the response fails.

  The control loop exposes a managed catalogue through
  `get_register_bank_access()`. `RegisterManager` publishes current register
  definitions and identifies the connections that own direct device registers.
  Consumer discovery updates the catalogue when definitions become available.
  Power and price status registers keep their identities while their backing
  controller or pricer remains unchanged.
  Consumer status registers keep theirs while the same consumer manager is connected.
  Connection teardown retires the affected entries and drains active managed
  reads and writes before closing the delegate. The Registers page uses the
  managed catalogue and streams readings through `RegisterBankAccess`.
  Catalogue changes update the rows immediately. Current readings stay visible
  while the page waits for fresh readings, including during periodic refreshes.
  Write dialogs retain the original catalogue reference for validation and
  submission, so a replacement under the same name cannot receive the write.

- **Configuration** (`src/solala/settings.py`): Defines typed connection and
  application settings, including the selected delegate implementations.

### Conceptual units and information flow

![Solala information flow between the browser, GUI server, control loop,
delegates, database loop, and master alarm](images/solala-information-flow.png)

The browser is the operator's entry point. Through the GUI server, the operator
can view system data and select battery and inverter modes and policies. A mode
specifies the requested operating state. A policy determines whether the
operator selects that state manually or Solala selects it automatically. On
each control step, the loop evaluates the configured policies and sends battery
and inverter commands through the power controller. The current buy and feed-in
prices drive the automatic policies shown here.
See [Control modes and policies](control.md) for more details.

Delegates give Solala a common interface to networked devices and services.
The power controller provides battery and inverter telemetry, the power pricer
provides current and forecast prices, the solar forecaster provides weather-based
solar forecasts, and each named power consumer represents a monitored load.
The GUI draws on these sources for live status, forecasts, and register views.
The database loop periodically records measurements in PostgreSQL when logging
is enabled, and the GUI retrieves those measurements for historical views.

The arrows summarise information flow. The GUI fetches data through the control
API, including database history, and loop notifications prompt subscribed views
to refresh. Register values are read on demand. Each stored measurement combines
power readings, current prices, the previous control mode and policies, and
selected solar forecast data. The forecast views use separate requests for
price and solar forecasts.

The health monitoring and master alarm boxes describe responsibilities. The
master alarm is part of the GUI and uses active health issues and the age of the
control-step completion heartbeat. The browser can also detect that its server
connection has dropped. These signals describe what Solala can observe. Actual
equipment behaviour depends on device capabilities and configuration.
See [Error handling and recovery](error_handling.md#system-health-and-master-alarm) for more details.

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

Control settings updates and controller, pricer, and forecaster connection
changes capture settings under the connections and control-settings locks and
queue each snapshot before releasing the connections lock. A queued save waits
for earlier saves and writes the file in a worker thread. Callers wait for their
write attempts without holding either state lock.
The control loop binds `ControlSettings` to this persistence context for its
own state. `ControlSettings.update(ControlUpdate(...))` validates the merged
settings before publishing them. Startup restores saved settings through the
same validation and accepts saved `UNKNOWN` modes. The saved JSON format is
unchanged. A failed mode can appear as `UNKNOWN` in a later snapshot, and
reporting the failure alone does not queue a save.
Successful replacement writes the replacement once. Explicit disconnect saves
the disconnected configuration. Controller connection and Modbus discovery run
outside the connections lock, so the current controller can keep running while a
replacement is prepared. Installation rechecks the request generation under the
lock and closes a prepared controller superseded by another connection request,
disconnect, or shutdown.
Once installation starts changing active state, cancellation waits for the mode
reset, status cache invalidation, and settings save to finish.
If closing a controller fails during disconnect or replacement, the control
loop still detaches it, removes its registers, and
saves the disconnected state before reporting the close error. If replacement
register discovery fails after the old controller is detached, the recovery path
also saves the disconnected state before reporting the replacement failure.

Database connection changes queue the settings snapshot after draining the old
pool. The database lifecycle lock serializes pool changes through capture and
queueing. It is released before the write, so shutdown can close the pool while
the write is pending.

Startup uses the same write path for its final save. It enables persistence
after the saved or supplied configuration has been applied successfully.

Consumer registration prepares its settings snapshot before publishing the
manager, then writes it off the event loop after releasing the connections
lock. The registered consumer owns its worker while the save is in progress.
Explicit consumer disconnect also writes off the event loop after releasing
the connections lock. The consumer name remains reserved through the save
and manager close.

Shutdown captures pending explicit removals before disabling persistence and
detaching the remaining delegates. Settings writes run outside the connections
lock and may overlap resource cleanup. The deadline limits the wait for
resource cleanup, including cancellation of pending controller discovery outside
the connections lock. The connection caller and shutdown share one cancellation
request so overlapping cancellations let discovery finish closing its clients.
Shutdown waits for pending settings writes before returning, even if that
deadline expires.

### Runtime and data flow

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
The battery and inverter mode and policy registers and the numeric
`status/parameter/...` registers are writable. The control loop gives the
register manager a prebuilt bank bound to `ControlSettings`. The GUI and
registers use the same mode request and update API. Mode writes accept case-sensitive enum
names other than `UNKNOWN` and switch the corresponding policy to `MANUAL`
in the same update. Policy and parameter writes update only the selected field.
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

Disconnecting a consumer removes it from the active connections before
waiting for its worker to close. The wait happens outside the shared
connections lock. Connecting with an active or closing name fails. The
client must wait for disconnect to complete before reusing a name.

#### Startup

Startup defers settings writes until a complete configuration succeeds. If
applying saved settings fails and fallback settings are available, startup
closes the open connections before applying the fallback.

#### Shutdown

Control-loop shutdown stops the database logging task, closes consumer workers
concurrently, and waits for any disconnects already in progress. It also closes
the controller, pricer, forecaster, and database pool. The pool stops accepting
new borrows and drains existing ones. Shutdown logs each close outcome and
keeps the saved configuration for the next run.

The server owns the control-loop task. During graceful shutdown, the FastAPI
lifespan stops and awaits it before Uvicorn replays the termination signal.
If Uvicorn exits before lifespan shutdown, the server cancels and awaits the
control-loop task before the event loop closes.

The HTTP server uses its grace period to decide when to request cancellation
of the control-loop task. The control loop has a separate ten-second budget
solely for closing delegate connections and stopping database logging.
Control-loop housekeeping, including acquiring the connections lock and
detaching delegates, happens before this timer starts. Pending settings writes
are drained outside the budget, before the control loop returns. If the
delegate cleanup budget expires, Solala requests cancellation and logs the
closes that are still pending. Blocking I/O in a worker thread can outlive the
deadline. Tuya LAN limits each request to one connection attempt, uses its
configured socket timeout, and avoids resending the payload to reduce drain
time.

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

The control loop isolates handled failures and reports operational issues
through `ControlHealth`. The master alarm uses those reports, the control-loop
heartbeat and the browser's connection status. Each hardware integration
must verify command outcomes and reconcile uncertain device state before
retrying when necessary. See [Error Handling and Recovery](error_handling.md)
for the current behaviour and integration requirements.
