# Solala concrete runtime design

This document specifies the proposed implementation of the [control runtime design](control-runtime-design.md). The [architecture guide](architecture.md), [control guide](control.md), and [error guide](error_handling.md) also describe behaviour in the current application. Use the intended runtime where the two differ. Assumptions and release checks are recorded in the [issue log](implementation-issue-log.md).

## D01. Composition and ownership

Keep one active runtime supervisor, one runtime asyncio event loop, and one Uvicorn worker per process. Construct the runtime at the entry point. The control package serializes checks, claims, and release of run ownership with a process-wide lock, including when callers attempt to start on different threads. A subsequent run must satisfy the prior run's resource release checks.

Solala code may assume that `asyncio.create_task()` succeeds and requires no
recovery path for failure to create a task. Once a task starts, its owner is
responsible for handling failures from the coroutine under the applicable contract.

| Owner and proposed location | State and responsibilities | Interface used by other components |
| --- | --- | --- |
| `solala.runtime` | Composition, local configuration, startup checkpoint, shutdown deadlines, process exit | Starts and stops the three loops. Injects dependencies into them |
| `solala.control.control_loop` | Public control API and composition of the control package | Policy and parameter requests, slot requests, operational snapshots and listener registration, managed register access |
| `solala.control.configuration` | Committed configuration, configuration update admission, exclusive control-step boundary | Synchronous commit within a granted turn, immutable configuration snapshots |
| `solala.control.slots` and `delegate_manager` | Named slot queues, generation identity, delegate preparation, access and retirement | Typed requests by slot, per-generation transaction admission, current slot snapshot and slot listener registration |
| `solala.control.control_loop` and `policies` | Scheduling, policy evaluation, requested and believed modes, command results, heartbeat | Completed-step snapshot and heartbeat. Pure policy evaluator for tests |
| `solala.control.register_manager` and `solala.registers` | Client catalogue, opaque references, managed readings and writes. Register types and definitions | Catalogue names, description and reference lookup, validation, read stream and write |
| `solala.settings` package | Connection description types, versioned snapshot codec and save worker | Validate the whole settings document, offer the newest committed snapshot, checkpoint and drain |
| `solala.database` | Pool lifecycle, measurement scheduling and storage, measurement queries and change notifications | Database reads, measurement database listener and database availability listener registration, quiesce and close. Consumes an injected measurement source |
| `solala.server` | NiceGUI views, browser and page sessions, listener adapters | Consumes control and database APIs and presents lifecycle state |

The composition root supplies the database service to the server. The server calls the control package through its public module API. Control consumes delegate interfaces and a snapshot sink. It has no database or GUI dependency. The database consumes an injected measurement source and shares only value types with control. The control package maps typed descriptions to provider preparation functions. Share `ControlHealth` as an injected reporting service, with keys scoped by role and generation where applicable. Keep models and operation results in their owning packages.

### Interfaces for parallel implementation

| Boundary | Operations and returned data |
| --- | --- |
| Control requests | `connect(slot, description)`, `disconnect(slot)`, `select_policy(device, selection)`, `update_parameters(patch)` await an applied revision, an ignored outcome where defined, or a typed failure/cancellation. Applying a revision confirms a configuration change |
| Control reporting | `control_view()` reads current policy, parameters and device runtime state in one synchronous view. `read_power()`, `read_price()`, `read_price_forecast()`, `read_demand_window(day)`, `read_solar_forecast(day)` and consumer reads yield a value with freshness and generation or an explicit unavailable result |
| Control listener registration | Notify a control listener after each control step. A slot listener registers with one source covering all delegate slots and refreshes from the current slot snapshot |
| Delegate transaction | Internal `submit(operation)` admits a typed action against one manager. The caller awaits a value or failure. Only the manager invokes the operation on the delegate |
| Settings sink | Synchronous `offer(revision, snapshot)` accepts a detached settings value. Independent checkpoint, seal/discard and drain operations implement D06–D07 |
| Database service | `measurements(day)` returns typed rows, or an empty sequence for an empty day, unavailable history, or a handled query failure. Report read admission separately and log query failures. Notify a measurement database listener after a successful insert and a database availability listener when read admission opens or closes. Runtime owns `start`, `quiesce` and `close` |

Use one shared `ChangeListener` protocol for all change notification sources. Its
`async def update(self) -> None` method takes no arguments from the caller. Each source
owns its listener registrations. A source can mark a view stale during a state update.
It dispatches callbacks only after the new state is visible and it has released the locks
and left the admission path for that update. Dispatch schedules callback work separately
from the operation that triggered it. The operation proceeds without waiting for a
callback or refresh. Keep synchronous work in a callback short. Isolate listener failures
from the triggering operation and from other listeners.

- Dispatch a control listener after the control step has released its turn and the
  control loop has released any state locks used to publish the result.
- Dispatch a measurement database listener after the successful insert has completed
  and the database reservation has been returned.
- Dispatch a database availability listener after the change to database read admission
  is visible and the locks protecting that change have been released.
- Dispatch a slot listener after the changed slot state is visible and the configuration
  turn and its state locks have been released. A slot request can still hold its per-slot
  request lock while a retiring delegate drains. Reading the slot snapshot is independent
  of that request lock and the drain.

A current control view can show a committed policy before the next step runs. Carry the last attempt's step and connection identity separately. Reset runtime state in the same commit as controller removal or replacement. The measurement source uses an immutable completed-step view and does not combine a retired controller's completed state with a new controller's telemetry.

## D02. Configuration updates and step admission

Use immutable records for the committed configuration and separate value records for runtime mode and command state. A configuration consists of slot descriptions keyed by role and consumer name, the complete parameter set, and typed battery and inverter policies. A policy in MANUAL includes a concrete mode. Slot availability is live state. During retirement, the previous description stays in the committed configuration until a slot update commits.

A loop-local coordinator grants mutually exclusive turns to the control step and ready updates. Use a FIFO ready-update queue with priority over a new step. Keep preparation, delegate drain and persistence I/O outside the turn. Use an independent controller-retirement barrier, armed as soon as a prepared replacement or an accepted disconnect is ready to retire the controller. That barrier blocks new control steps while the active step finishes and until retirement commits or passes to shutdown. It leaves other ready updates eligible during the delegate drain. A configuration turn never waits for delegate I/O. A control step may await manager operations but never waits for a configuration turn.

When a prepared power controller replacement is ready to retire the old controller, defer requests that select either device's policy. Keep each such request out of the ready-update queue until the slot-replace settles. Preserve request order among deferred requests, and apply the ordinary configuration admission and shutdown rules when making them ready. Requests that change only parameters remain eligible.

Compute and validate a candidate against the latest committed configuration when the turn is granted. For slot requests, validate the description, connection metadata and required register definitions before revocation. Prebuild the state and detached settings value before publishing them. Recheck shutdown eligibility at turn entry. Within one synchronous section, install state and any controller reset, allocate the next revision, and offer exactly one complete snapshot to the settings sink. No event callbacks, task awaits or disk I/O run inside that section. Use a no-fail mailbox assignment for the offer. Deliver notifications after the state is visible. A successful explicit update with the same values is acknowledged and offered as an update. A vacant disconnect is logged and ignored without a revision.

Power tab mode selections and writes of a manual policy key select the corresponding `MANUAL(...)` entry in one update. Validate parameter edits against the merged parameter set, including strict ordering of each threshold pair, finite numbers and fixed limit 0–100 without boolean coercion. Resolve the selected portfolio entries using the validated parameters and publish the resulting policy objects with the settings. A control step captures and evaluates those objects. Parameter and policy requests enter the same queue. Validation failure publishes nothing. Clear policy health for a superseded policy and clear controller-specific health on controller retirement.

## D03. Slot requests and delegate transactions

Use `SlotKey(role, name)` with one key per singleton role and the existing case-sensitive consumer names. Allocate a non-reused connection ID when preparing a delegate. A per-slot FIFO decides connect, replace or disconnect from state at dequeue. Separate slots prepare and drain independently. Public slot views expose vacant, available or retiring, with effective connection details reported separately. Control and GUI receive projections and typed results. The manager retains the actual delegate and its close operation.

| Request state | Ownership and cancellation |
| --- | --- |
| Queued | Caller can withdraw it. No preparation or configuration effect |
| Preparing | Factory owns partially opened resources and returns a fully prepared manager on success. Caller cancellation cancels preparation and releases its resources. Shutdown can request cancellation and track the release as clean-up |
| Prepared or disconnect started | Slot worker owns completion. Caller can stop waiting. Only shutdown can cancel before commit |
| Retiring | Revoke access and cancel queued and active requests. A disconnect commits a vacancy before waiting for active work to release resources, subject to the configuration cut-off. A slot-replace removes the old delegate before installing the new one. It may commit a separate vacancy update before waiting, or do both actions in one update with no observable vacancy. Controller retirement first waits for the active step using the barrier in D02 |
| Committed | After the drain finishes, transfer the old manager to tracked background close. Log close failures independently of request success |

Prepare Modbus discovery and required catalogue validation before the old controller is disturbed. A failed preparation leaves the old generation available. For consumers that discover additional fields on demand, prepare the base status and switch definitions and discover optional fields after publication through the manager. Publish discovery results only for the current available generation. Constructors and preparation are read-only with respect to device controls. Preserve effective defaults, resolved addresses, redacted reports and explicit constructor arguments from the [connection reporting rules](architecture.md#connection-settings-and-reporting).

Each manager admits transactions FIFO, one active at a time, with a private operation task and separate caller result. Queue admission, start and revocation are synchronous state transitions on the event loop. Check the connection ID and phase at actual start. A cancelled waiter removes queued work or abandons its result after start. Retirement calls `Drainable.begin_drain()` to revoke access and reject new requests for status reports, register reads, and register writes. At revocation, withdraw queued work, request cancellation of active work, and deliver cancellation to callers still waiting. Discard results returned after cancellation. Retain the active transaction until it releases its resources. Keep caches and refresh jobs scoped to the generation. Each cache miss, refresh, status read, forecast, discovery, switch and mode command enters the manager, including raw register I/O. Delegate-internal code runs within the transaction and must never acquire the same manager again. Cache a completed result only if the generation is still current and available. Concurrent compatible reads may share a pending result, with cancellation scoped to each waiter.

The power consumer manager serves status and register discovery requests in acceptance order.
A caller joining an existing request keeps its queue position and deadline.

Timeliness is part of a delegate's contract. Set one absolute monotonic deadline when the
delegate manager accepts a request into its queue. It covers queueing and execution. A caller
joining a shared request inherits the original deadline and can cancel its own wait. Check the
deadline before starting work and when recording its outcome. The default is five seconds,
set by `Constants.DELEGATE_REQUEST_TIMEOUT`. Expiry wins if the manager has
no outcome recorded before the deadline, even if the timer callback runs later.

Deliver a timeout error to callers still waiting. Log and report the timeout once per expired
request through `ControlHealth` for the delegate role, operation, and connection generation.
Distinguish timeout while queued from timeout after execution started. A subsequent timely
success for the same operation and generation clears the issue. Withdraw queued work without
dispatch. If work has started, the manager retains its transaction through resource release.
Use late completion as evidence of release when applicable. A dispatched command with an
unknown result remains uncertain.

Review delegate preparation, connection, transactions, cancellation handling and disconnection
through the drivers and libraries they call. Keep synchronous work on the event loop short and
bounded. Use asynchronous I/O for operations that wait, and run blocking work, including synchronous
network or file I/O, outside the event loop. If an operation continues outside the event loop after
timeout or cancellation, its owner tracks it until it stops using its resources. The delegate
manager can deliver an expired request's timeout only while the event loop remains responsive.
Where tests can hold I/O pending, exercise whether unrelated event-loop work can still progress.

Keep existing Modbus transport locks and command-level reservation for direct adapter callers and
wire-level verification. Manager exclusivity covers all controller endpoints and register clients
within the generation. Establish a new transport during replacement and keep its discovery read-only.
Closing the retired transport must not change device configuration.

Provide one in-memory snapshot of all known delegate slots, including vacant named power
consumer slots. Each occupied slot includes its connection ID and redacted connection info.
Reading the snapshot issues no device requests. The delegate publicist signals after a slot
state change becomes visible in the snapshot. Work accepted by a retiring delegate can still
be draining after its slot becomes vacant. The same signal covers any role or named slot,
and listeners can coalesce signals and read the latest snapshot.

## D04. Policies, commands and reporting

Represent requests as typed mode values. Fixed Limit carries a percentage and an unknown mode is an absent request. Keep the controller method vocabulary. Use named policies from the battery and inverter portfolios to declare inputs and evaluate a configuration snapshot. In each step, capture the active configuration and controller identity, collect the union of required inputs, evaluate each device independently, then dispatch battery and inverter commands in that order when due. A vacant controller yields a completed empty step. Aim to start steps on local wall-clock five-second boundaries (`:00`, `:05`, through `:55`) and run at most one step at a time. A delegate slot commit can wait until the next scheduled step. Wake promptly for stop. Record completion only for completed attempts, including handled failures and empty steps. Keep the existing control duration and overdue timing invariant.

| Decision | Concrete rule |
| --- | --- |
| IDLE | Keep the previous requested mode. A due command for an existing request still follows ordinary dispatch rules |
| MANUAL | Select its explicit mode. It has no external inputs |
| Automatic input | Read published registers. Read price fields from one observation per step. The current-price source rejects observations outside their interval. Price policies read `is_estimate` alongside the relevant price and retain the previous request for estimates. Missing or invalid data preserves the affected request. A healthy independent policy still runs |
| Cheap Charge | Below start requests FORCE_CHARGE, above stop requests ENABLE, and equalities and the band keep the previous request |
| Negative Feed-in Zero Export | Below disable requests ZERO_EXPORT, above enable requests ENABLE, and equalities and the band keep the previous request. From FIXED_LIMIT, a valid price at or below enable selects ZERO_EXPORT, otherwise ENABLE |
| Mode dispatch | An absent request yields no command. One-shot is due when requested differs from believed. Keep-alive is due each step and FIXED_LIMIT uses the percentage in the request. Dispatch each as one controller-manager transaction |
| Command result | Success sets that device's believed mode to the request. Any command error sets it to UNKNOWN, leaves its request intact and records a warning. The next step re-evaluates policy and can retry. A success clears the matching warning |
| Controller change | Startup and removal of the old controller set both policies to IDLE and requested and believed modes to UNKNOWN. A slot-replace installs the new controller with those policies and modes, including when removal used a separate vacancy update. Deferred policy selections can take effect in a later configuration update. A slot-connect into a vacant slot preserves the existing policies and modes |

For policy errors, preserve the requested mode and report the affected evaluation failure. Due commands for retained requests follow the ordinary dispatch rule. Check admission at transaction start and before dispatch. A queued command cannot dispatch after configuration is sealed or the absolute deadline elapses, whichever happens first. A command withdrawn before dispatch has no hardware outcome. On cancellation during a dispatched command, record an uncertain outcome if the generation is still relevant. An abandoned step does not publish a completed heartbeat or a late completion report.

The power controller delegate owns fulfilment of the command's documented guarantee and the
safety of repeated attempts. Apply any acknowledgement and readback requirements of that
contract. Log detectable device noncompliance separately from command success. Before enabling
retry on a real controller, exercise each mode's relevant failure paths, including partial
writes across devices and failed verification where the command requires it. Re-read relevant
hardware conditions before repeating a command when needed for safe reconciliation. Report
uncertainty while the delegate cannot proceed safely. Use trustworthy telemetry for ZERO_EXPORT
and retain register transaction and reversion behaviour. Direct writes to controller registers
intentionally leave requested and believed modes alone.

Keep the Power tab's current mode and policy highlights and use the master alarm and System Health for command failures. Keep the existing power telemetry display and fallback values. The Status page shows the believed mode and includes any parameters carried by that mode, such as `FIXED_LIMIT(45)`. Preserve the master alarm, reconnect watchdog and health details.

## D05. Managed register client contract

Keep `Register`, `WritableRegister`, types, constraints and low-level banks for adapter implementations. `RegisterBankAccess.catalog()` returns a snapshot of entries combining catalogue names, opaque references and display metadata, including constraints and enum information for the write dialog. The bank tracks the owning connection and registration for each reference. Preserve identities for unchanged definitions in the same generation. Reject duplicate or conflicting published names before catalogue mutation. Preserve current names and namespaces for existing configurations.

Resolve and validate the reference when preparing the edit and again on write submission and transaction start. Treat a replacement at the same name as stale. Stale references and blocked write admission use `RegisterValueUnavailable` with different diagnostic messages. Keep invalid values and unconfirmed writes distinct. For system control registers, route writes to the same configuration service as the Power tab. Mode registers are read-only and report the believed mode in the same format as the Status page. Writable policy registers report and accept full portfolio keys. Keep controller, pricer and consumer-derived status fields tied to their generation even if served from a cache.

Use per-client subscriptions and managed read streams. Closing a page cancels its queued work and drops active results. A catalogue change invalidates the affected entries. Unchanged entries retain their readings and can deliver results of in-progress operations. Discard results returned after delegate retirement cancels the request, and discard superseded readings. Invalidate pre-write readings after a write attempt that could have reached the device, including an unconfirmed outcome, and support a fresh readback with the existing diagnostics. Keep the Register dialog and page-local token checks. A catalogue change never retries a write. The system settings registration stays live across controller generations.

## D06. Settings format and persistence

The `solala.settings` package preserves existing connection type imports and owns the startup settings codec. A flat JSON settings document contains `format_version`, delegate descriptions, all five effective policy parameter values, and each device's portfolio factory description and selected entry key. Singleton vacancies are null and named consumers form a mapping of occupied slots. Connection descriptions retain the existing type discriminator and option fields. Omit runtime requested and believed modes, command health, effective connection reports and database configuration. Preserve credential-bearing descriptions where required for restore. Store the snapshot as a private local file, restrict directory/file permissions for the deployment OS, keep credentials out of diagnostics and do not emit snapshot content through the GUI. Use one process per settings path.

Use Pydantic to validate the entire saved settings document before selecting it as the startup source. Any extra field, including `database`, invalidates the document. The loader logs the validation error type without settings values. Prefer a validated saved source unless programmatic settings are forced. Fall back to supplied settings when the saved file is absent, unreadable or fails validation. Accepted settings represent the operator's intent. Apply each element as supplied and report an error if it cannot be applied. A failure during application leaves successful elements in place and keeps the selected source.

A single writer holds one active and at most one pending snapshot. Offer replaces pending. While paused, offers only update the pending slot. After checkpoint, attempts occur in revision order. Encode and write off-loop to a unique sibling temporary file, flush and fsync the file, close it, then atomically replace the target on the same filesystem. Sync the parent directory where supported for crash durability. A failed attempt before replace keeps the previous file. A directory-sync failure after replace is logged as a durability uncertainty. Clean up temporary files where possible. Make one save attempt per selected snapshot. Log reported errors with the revision and safe diagnostics. Leave the live configuration and alarm unchanged. Perform no readback verification or retry of that snapshot. Continue processing newer pending revisions. With persistence disabled, the sink consumes offers without file I/O.

### Settings format versioning

`Settings.format_version` defaults to the current version, `version 2`. Every
written snapshot includes that field. Pydantic rejects a declared version other
than the current one. Deployment must provide a current-version settings file or
use the configured fallback.

Bump the version when a format change would invalidate an otherwise valid settings
file or change the meaning of a stored value. Keep the version for additions whose
defaults preserve the meaning of existing settings.

1. Update the `Settings.format_version` literal and default together with the schema.
2. Update affected settings examples and deployment files. Keep a copy of the
   previous settings file for rollback when deploying an incompatible change.
3. Verify that the current format round-trips, the snapshot writer emits the new
   version, and a file declaring the prior version triggers startup fallback.

## D07. Startup and bounded shutdown

Start the control loop and bind the GUI before applying settings. Start with IDLE and UNKNOWN and mutation admission closed. Apply the selected settings source in order. Attempt each delegate independently, apply the merged parameter group in one update, then apply each configured policy independently if the group was valid. Startup internal requests use explicit admission distinct from operator requests. Start the database from local configuration after the control configuration attempts. Treat database startup failure as degraded history and close its partial pool. At the checkpoint, atomically discard the pending snapshot for a restored source, or retain it for programmatic settings, and enable persistence. Open operator policy, slot and register-write admission only if shutdown has yet to start.

Use the event loop's monotonic clock and the shutdown timeouts in `Constants`. Defaults are 30 seconds for the configuration cut-off, 45 seconds for clean-up and 60 seconds for final process exit. Measure all three from the first shutdown request, including time spent waiting for the event loop to act on a process stop signal. Validate strictly ordered deadlines and keep the configuration timeout well above the normal step cadence. Tests can patch the existing clock and timeout sources using scoped patches.

Once accepted, shutdown is irrevocable. A caller can cancel its wait without
changing the shutdown sequence or the deadlines established by the first
accepted request.

| Time | Action |
| --- | --- |
| First shutdown request | Synchronously close GUI mutation, database read and insert admission, and new step admission on the owning event loop. Cancel ordinary queued updates and request cancellation of preparations already in progress. Allow the active step and eligible in-progress updates to reach safe boundaries. Startup settles its remaining attempts before cut-off, skipping new resource preparation and database opening after shutdown begins. It can still reach its checkpoint. Arm the exit watchdog from the first process stop signal or programmatic shutdown request |
| Configuration cut-off | When eligible configuration changes, the active step, and any pending startup checkpoint are settled, or at expiry, seal admission to configuration updates and ordinary delegate and database work. Stop register catalogue rebuilds and publication. Retirement can still withdraw entries. Discard the paused startup snapshot if the checkpoint was missed. Cancel uncommitted changes and report cancellation to waiters. Withdraw queued resource requests, end caller waits with shutdown cancellation, and request cancellation of active ordinary work. A database commit already in progress continues as clean-up under D08. Log a critical error if the step overruns. A committed vacancy stays in effect |
| Clean-up deadline | Log outstanding drain and close work and request cancellation once. Include delegate resources, unfinished preparation, database and HTTP clean-up. Owners retain their release obligations. A close may start once when a resource becomes safe to close after the deadline and the process is still alive. Accepted settings saves can continue |
| Final deadline | The process watchdog uses `os._exit()` if the process remains alive at the deadline. After normal shutdown and runner teardown, the server returns the watchdog. Standalone callers leave it active through interpreter exit. Other callers may disarm the watchdog to release forced process exit. The server disarms it before propagating an exception. The final deadline applies only to the shutting-down run. When restoration is requested, restart attempts to load the configured file and uses the specified fallback if the file is missing or uninterpretable |

For delegate work, check whether configuration is sealed or the absolute deadline has elapsed at transaction admission, at transaction start, and before delivering a result. Request cancellation of active delegate transactions at the cut-off. The delegate handles cancellation within its transaction. A result returned after the cut-off is discarded. Apply the database request boundary in D08. After the cut-off, retain active work only for clean-up, such as waiting for issued I/O, finishing a database commit that started before the cut-off, rollback, connection return, and close after release. Keep each release obligation with its owner even if a waiter has gone. Keep settings persistence separate from both ordinary work and clean-up. Once sealed, shutdown detachment queues no snapshot. The delegate manager settles its close before the control package acquires configuration locks for any remaining slot detachment. Observe and report close and detachment failures separately. A drained but uncommitted replacement is released and produces no snapshot. A preparation completing after it loses eligibility can only transfer to clean-up.

Have the process entry point own shutdown signal handling. The server and database demo use the process watchdog to capture the first stop signal's monotonic timestamp and arm the final deadline independently of the event loop. The runtime supervisor accounts for the elapsed time when it closes admission and coordinates the remaining deadlines. The Uvicorn adapter closes admission before waiting for HTTP activity. Funnel normal stop, server startup failure and unexpected loop exit through the same idempotent supervisor. Keep the watchdog armed through runner and executor teardown. Exercise the actual process exit in subprocess tests. Verify signal behaviour on Windows and the supported deployment platform. An external service manager can bound a process that cannot run its in-process watchdog.

Solala applies shutdown deadlines within the run whose shutdown established
them. Any timing restriction on a subsequent run belongs to the caller,
launcher, or service manager, whether the run starts in the same process or
a replacement process. Resource release still requires confirmation from
the owner.

At the configuration cut-off, stop `RegisterManager` from rebuilding or publishing the live register catalogue. `BankManager` checks publication admission after preparing a replacement catalogue and before installing it. Catalogue lookups may return entries still published. Consumer register discovery completion and delegate clean-up cannot trigger a rebuild. Delegate retirement can still withdraw entries through `BankManager`. Request cancellation of an active register transaction and discard results returned after the cut-off. Keep its original connection as needed for clean-up.

## D08. Database service and presentation

The database service owns measurement collection, scheduling and both database listener
registrations. A measurement database listener receives a change notification after a
successful measurement insert. A database availability listener receives a change
notification when the service starts or stops admitting reads. Dispatch of an availability
notification is independent of whether the service currently admits reads or inserts.

The measurement source returns typed current readings and one coherent completed control-state view. Resolve the sources before borrowing a database connection. Preserve the existing measurement cadence, time-zone handling, field mapping and forecast selection. Use the completed step's believed modes and policies for historical rows. Skip a sample with unavailable essential power and report the failure, then retry on the next scheduled sample. While a power pricer is available, retry estimated or unavailable current prices within the price settlement retry budget. When no actual price covers the sample time, store SQL NULL for the buy price, feed-in price and renewables. When no solar forecast covers the sample time, store SQL NULL for forecast irradiance, temperature, power and weather. Preserve those null values on reads and display a gap for a missing actual price in history graphs. The existing PostgreSQL schema supports these null values, and existing TEXT mode and policy columns accommodate IDLE. Read historical values unchanged.

Let local configuration supply database connection and recording enablement. Keep reservation accounting and prohibit new reservations when closing. Stop admitting new reads and inserts synchronously at shutdown. Previously accepted requests can finish before the configuration cut-off. If a measurement is collecting telemetry at that point, it can finish before the configuration cut-off or be cancelled, and it cannot open a new insert. At the configuration cut-off, end caller waits and request cancellation of remaining ordinary database work, including reads and inserts that have yet to start committing. Start commits only before the configuration cut-off. A commit already in progress may finish as clean-up. Request cancellation once if the commit is still outstanding at the shared clean-up deadline. Keep the reservation through connection return and wait for confirmed release before closing the pool. Work retained for clean-up follows D07. Use the existing health and listener patterns with a database service instance. Return explicit unavailable history on startup failure, usable read-only history when writes are disabled, and recover after transient insert failures.

Preserve existing tabs, visualisations, page-session cleanup, register editor behaviours, alarm precedence and the HTTP and demo launch shape. Use the public control API and the injected database service for state reads and listener registrations.

Refresh the Connection tab from the current slot snapshot. Register its slot listener before
the first read. A page updater can register the same listener with several sources and route
all calls through one page-session adapter. A GUI listener's `update()` requests a refresh
and returns promptly. The page session owns the refresh task independently of the task
that delivers a notification. It runs one refresh at a time for each updater and records one
pending refresh if a signal arrives during a refresh. On close, the page session stops
accepting refresh requests, removes all listener registrations, and cancels and drains its
refresh work before the view is removed. An already queued callback checks that the session
is open before requesting a refresh. Intermediate slot states may be skipped.

On the Graphs tab, register each updater as both a measurement database listener and a
database availability listener before its first history read. Both sources request a
refresh through the same page-session adapter. A refresh queries history for the selected
day and displays the results while the database service admits reads, or an unavailable history state when read admission is closed. A handled query failure is logged and yields the same graph data as an empty day. For example,
if a read-only database starts admitting reads after the tab opens, the availability
notification refreshes the graphs even though no measurements are being inserted.

The Connection tab reports delegate slots and redacted connection details. Operator actions for connecting, replacing and disconnecting delegates using local profiles are tracked separately in [GitHub issue #53](https://github.com/ropeless/solala/issues/53). The typed control API accepts connection descriptions directly.
