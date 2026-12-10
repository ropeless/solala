# Solala control runtime design

This document describes the intended behaviour of the Solala control runtime. Some of this
behaviour is planned.

In the sections below, important defined terms are shown in **bold** when first introduced.
When the design says Solala logs an event or outcome, Solala sends a message to the Solala logger.

### Solala components

- **Purpose.** The purpose of Solala is to allow an **operator** to configure and monitor the
  inverters, batteries and power consumers of a home solar energy system, collectively called the
  **devices**. Solala uses **information services** to provide information to support the operator
  (such as solar forecasts and electricity prices).

- **Top-level processes.** Solala uses a **control loop** to control the devices. A **database
  loop** manages writes to a database capturing historical data. A **GUI server** makes a user
  interface available to the user. Each of these processes is a loop that continues to iterate
  until the application shuts down.

  One active runtime supervisor owns these processes per process. A later
  run can claim ownership after the previous run releases it, subject to
  the resource release rules in the shutdown sequence.

- **Listener.** A listener is a recipient registered to receive notifications from a source.
  A **change notification** asks a listener to refresh from current state. A listener for
  change notifications implements `ChangeListener`, whose `update()` method takes no
  arguments. A listener may register with several sources and coalesce notifications into
  one refresh. A refresh may skip intermediate states.

  A notification source may record that a view has changed while updating state. Before
  dispatching a change notification, the source releases the locks that protect that
  update and lets readers see the new state. The source proceeds independently of the
  listener's refresh. A GUI page session owns its refresh task and cancels and drains
  that task when the session closes.

  - A **control listener** is a `ChangeListener` registered for notifications after each
    control step.
  - A **measurement database listener** is a `ChangeListener` registered for notifications
    after each successful measurement insert.
  - A **database availability listener** is a `ChangeListener` registered for notifications
    when the database service starts or stops admitting reads.
  - A **slot listener** is a `ChangeListener` registered for notifications when any
    delegate slot changes state.

- **Modes, policies, and parameters.** A **mode** is an operating state for the battery and
  inverter devices. From Solala's perspective, the battery and inverter are each always in some
  mode, but that mode may be unknown to Solala. A **policy** determines how a mode is selected. A
  **manual policy** means that a mode is set explicitly. An **automatic policy** means the mode
  can be selected based on dynamically available information (such as grid electricity prices).
  Modes and policies may depend on the values of **parameters**. The values of parameters are set
  by the operator (so long as the values are valid and consistent). The control loop is
  responsible for recording and interpreting the policy requested by the operator, for setting the
  device modes and for commanding the devices. See "Current policies and semantics" below.
  Presently no Solala unit is responsible for using telemetry to infer the current mode of the
  battery or inverter. A successful command records that the delegate fulfilled its command
  contract. The believed mode records Solala's command outcome. Actual device behaviour may
  differ.

- **Control loop.** The control loop repeats a **control step** followed by an asynchronous
  sleep. On a five-second cadence, the control step aims to start on local wall-clock boundaries
  from `:00` through `:55`. A delegate slot change can be evaluated on the next
  scheduled step. The control step checks the requested
  policy, collects information needed to execute the policy,
  uses the policy to determine the right inverter and battery modes, then commands the devices
  according to the determined modes. Some commands are **one-shot** meaning the command is sent to
  the device and the device is expected to stay in that mode. Some commands are **keep-alive**
  meaning that the device needs to continually receive the command, once per control step.

- **Delegates.** The control loop communicates with devices and information services using
  **delegate objects**. The GUI and database loops can also use the available delegate objects for
  collecting, storing and presenting information about the home solar energy system. Each delegate
  object instantiates a **delegate class** which encapsulates how to interact with a specific
  device or information service. Each delegate class is a subclass of one of four **abstract
  delegate classes**. The four abstract delegate classes are: **power controller** (reads
  power-system measurements and commands the battery and inverter), **power pricer** (supplies
  current and forecast electricity prices), **solar forecaster** (estimates solar generation) and
  **power consumer** (a named, monitored load whose delegate reports the load status and, where
  supported, can switch it on or off). The set of available delegates is dynamic and can change at
  any time. The operator can connect and disconnect delegates. Connected delegates may be found
  online or offline depending on network and device operability. All delegates are responsible for
  reporting **connection info**, which describes how the connection is made to the device or
  service, including delegate configuration information (connection info is constant for the
  lifetime of the delegate object). All delegates are responsible for reporting snapshot
  information (e.g., status, prices, forecasts, etc). Snapshot information is provided in a
  standard data structure for a given abstract delegate class. For example, a power controller
  provides a power status and a power consumer provides a consumer status.

### Delegates

- **Delegate connection.** A delegate object is **connected** when it is fully constructed and
  made known to the control loop for use. A connect request for an occupied slot invokes
  slot-replace. The old delegate becomes unavailable for new requests before the prepared
  replacement becomes available. The slot may be temporarily vacant between removal of the old
  delegate and installation of the replacement. See
  [Delegate ownership and lifecycles](#delegate-ownership-and-lifecycles) below.

  Many delegates communicate with physical hardware over a network. A connected delegate is
  **online** when that communication is working and **offline** when it is unavailable.

  A delegate implementation must keep the runtime event loop responsive. Keep synchronous
  work on the event loop short and bounded. Use asynchronous I/O for operations that wait,
  and run work that can block the event loop outside it. This applies to preparation and
  connection, transactions, cancellation handling, and disconnection. The delegate manager
  retains ownership of an active transaction until its work has stopped using its resources,
  including work that continues outside the event loop after a caller stops waiting.

- **Delegate command.** A delegate command succeeds when the delegate fulfils the command's
  documented guarantee. A normal return reports that success. Obtain an acknowledgement or
  readback when the guarantee requires it. A delegate may complete without dispatch when its
  contract permits it and the delegate establishes that no command is needed. If the delegate
  cannot fulfil the guarantee, it reports failure. If it fulfils the guarantee and detects that
  the device did not comply, log the device behaviour separately from the successful command
  outcome.

- **Delegate transaction.** A delegate transaction is a sequence of actions on one delegate that
  runs as a unit and cannot overlap another transaction on that delegate.

- **Delegate request timeout.** Timeliness is part of a delegate's contract. The delegate
  manager starts the timeout when it accepts a request. Time in the queue and time executing
  both count toward the same limit. Later callers sharing the request inherit its remaining
  time. Joining or leaving the wait does not change the deadline. The delegate manager must
  record the outcome before the deadline for it to be timely.

  At expiry, the delegate manager delivers a timeout error to the callers still waiting,
  logs the timeout once for the request, and reports it to the operator through `ControlHealth`.
  The health report distinguishes a timeout while queued from a timeout after execution started.
  A later timely success for the same operation and connection generation clears that issue.
  The delegate manager withdraws queued work and retains ownership of an active transaction
  through resource release. Late completion can provide evidence of release. A dispatched
  command whose result is unknown has an uncertain outcome.

- **Health reports.** Solala's record of operational problems, such as a failed consumer status
  read, and their recovery.

- **Power controller.** A power controller provides a **power status** and registers (explained
  below). A power controller accepts defined commands to configure batteries and inverters for
  particular modes.

- **Power pricer.** A power pricer provides a **price now** and **price forecast**. These reports
  include important price-related information such as **demand windows** and **actual price**
  versus **estimated price**.

- **Solar forecaster.** A solar forecaster provides a **daily forecast** for a requested date. The
  key information in a daily forecast is an hour-by-hour forecast of the expected solar
  generation.

- **Power consumer.** A power consumer provides a **consumer status** and registers (explained
  below). A power consumer may also accept "on/off" commands, depending on the device and delegate
  capabilities.

### Delegate ownership and lifecycles

- **Control package.** The control package is responsible for the control loop, managing the life
  cycle of delegate objects, and making the functionality of connected delegate objects available
  to other clients. The control package is explicitly not responsible for the database loop or the
  GUI.

- **Delegate slots.** The control package maintains delegate slots. There is one power controller
  slot, one power pricer slot, and one solar forecaster slot. There is an unbounded namespace for
  power consumers. The first connect request for a consumer name creates a vacant slot before
  the request is submitted. That slot remains for the lifetime of the control state, including
  after a failed connect or a disconnect. A disconnect request for an unknown name is logged and
  ignored without creating a slot, including during startup and shutdown. Each delegate slot is either
  **occupied** or **vacant**. An occupied slot holds a delegate that is either **connected and
  available** for new requests or **retiring and unavailable** for new requests. Retirement
  revokes access before the slot stops holding the delegate. A vacant slot holds no delegate.

- **Slot requests.** Each delegate slot holds at most one delegate object. Solala processes
  connect and disconnect requests in first-in, first-out order for each slot. A replacement holds
  its turn from preparation until installation succeeds or fails, including any interval when the
  slot is vacant. While preparation runs, clients can continue using the existing delegate.
  A disconnect holds its turn until the outgoing delegate finishes draining, including while
  the slot is vacant. Requests for different slots can proceed independently.

  Solala chooses the configuration action using the slot state when it begins processing the
  request.

  | Operator action | Slot state | Slot configuration functions |
  | --- | --- | --- |
  | Connect | Vacant | slot-connect |
  | Connect | Occupied | slot-replace |
  | Disconnect | Vacant | log and ignore |
  | Disconnect | Occupied | slot-disconnect |

  The **slot configuration functions** are: slot-connect, which prepares and connects a
  delegate, slot-replace, which prepares the new delegate, retires the old one, and connects the
  new one, and slot-disconnect, which retires the delegate and leaves the slot vacant.

  A caller may withdraw a queued slot request before processing begins. Once processing begins, a
  caller may cancel slot-connect or slot-replace only during delegate preparation. Cancelled
  preparation releases the resources it opened. Once preparation succeeds, the control package
  continues the slot function even if the caller stops waiting. The caller cannot cancel
  slot-disconnect. Shutdown cancellation follows the separate rules in the
  [Shutdown sequence](#shutdown-sequence).

  A successful slot-connect or slot-disconnect produces one **configuration update**.
  Slot-replace always removes the old delegate before installing the prepared delegate. Removal
  and installation may share one configuration update, with no observable vacancy, or use
  separate updates, with a vacancy between them. An ignored request or failed preparation
  produces no update. Each committed update and its
  queued snapshot remain in effect. Solala logs notification and background clean-up failures
  separately from the configuration update.

- **Delegate publication.** The control package owns one **delegate publicist** covering all
  delegate slots. A slot listener registers with this source and reads the current delegate
  slot snapshot when notified. The snapshot includes vacant slots and distinguishes an occupied
  slot whose delegate is available from one whose delegate is retiring. Creating a named power
  consumer slot, revoking access, committing a vacancy, and installing a delegate all change
  the slot snapshot. A replacement changes the connection identity, even when the effective
  connection info is identical. The delegate publicist signals after the changed state is
  visible. One notification can cover several changes.

- **Slot connect.** This is the action of connecting a delegate object to a vacant delegate slot.
  The steps are:

  1. Conduct **delegate preparation**. Only continue if preparation was successful.

  2. Perform a **configuration update** to set the delegate slot to the prepared delegate.

- **Slot disconnect.** This is the action of disconnecting a delegate object from a delegate slot.
  The steps are:

  1. Revoke access and cancel queued and active requests.

  2. Perform a **configuration update** to mark the delegate slot vacant as soon as access is
     revoked, subject to the configuration cut-off.

  3. Wait for any active delegate transaction to release its resources, subject to the
     configuration cut-off during shutdown.

  4. Initiate a background clean-up task to close the old delegate's resources.

- **Slot replace.** This is the action of connecting a delegate object to an occupied delegate
  slot. The steps are:

  1. Conduct **delegate preparation**. Only continue if preparation was successful.

  2. Revoke access to the old delegate and cancel queued and active requests.

  3. Wait for any active transaction to release the old connection, subject to the configuration
     cut-off during shutdown. The update that removes the old delegate also removes its register
     definitions. If removal uses a separate update, it may leave the slot visibly vacant during
     this wait.

  4. After the old transaction releases its resources, install the prepared replacement by a
     **configuration update**. For a power controller slot-replace, removing the old controller
     resets the inverter and battery's requested and believed modes to UNKNOWN and both policies
     to IDLE. The new controller is installed with those policies and modes. From the point when
     a prepared replacement is ready to retire the old power controller, defer policy selections
     for the inverter or battery until the slot-replace settles. Defer a request containing
     such a selection as a whole. Deferred requests remain subject to the normal configuration
     admission and shutdown rules. If installation fails after retirement begins, finish
     removing the old delegate and leave the slot vacant, subject to the configuration cut-off.

  5. Initiate a background clean-up task to close the old delegate's resources.

- **Delegate preparation.** The control package is responsible for preparing a delegate object
  from a description provided by the operator (e.g. via startup settings). Preparation constructs
  a delegate object and performs any setup it requires. **Connection** makes a fully constructed
  delegate available to the control loop and other clients, and this is performed via a
  **configuration update**. Until connection, preparation owns clean-up. After connection, the
  control package owns it through the **delegate manager** described below. Preparation can be
  cancelled, e.g., by application shutdown. If preparation is invalidated or cancelled, it
  releases its resources. The delegate cannot connect or become available to the control loop or
  other clients. Once a delegate is prepared, there should be no exceptions expected from
  connecting it. Preparation completes the setup needed for connection, and connection proceeds
  only while the prepared delegate is still eligible to connect. If a preparation does not
  successfully complete, this outcome is reported to its caller.

- **Delegate manager.** Each prepared delegate will be given a delegate manager. The delegate
  manager is owned by the control package and is given responsibilities of managing access to the
  delegate's resources and information. The delegate manager is also responsible for **delegate
  retirement** (discussed below).

  Every operation that uses a connected delegate's resources must go through its delegate
  manager.

- **Delegate retirement.** Slot disconnect and slot replace retire the old delegate. Solala
  revokes access. At revocation, the delegate manager stops accepting new requests, withdraws
  queued requests, and requests cancellation of active work. This applies to status reports,
  register reads, and register writes. Solala informs still-waiting callers that retirement
  cancelled their requests and discards any results returned after cancellation. The delegate
  manager retains the active transaction until it releases its resources. A replacement becomes
  available after that release. Background clean-up closes the old delegate's resources after
  removal and drain completion.

### Current modes and semantics

The control loop keeps track of the **requested mode** and the **believed mode** for each of the
inverter and battery. These are all initialised to UNKNOWN when the control loop starts up and
when the power controller is disconnected. Connecting a power controller does not change the
requested mode or believed mode (they all should be UNKNOWN due to the prior disconnected power
controller).

A policy can set the requested mode (for an inverter or battery) to any mode listed below. A
policy cannot request a mode to be UNKNOWN.

For each device, the control step sends no mode commands while its requested mode is UNKNOWN.

A **one-shot** mode means that if the requested mode and believed mode are different, then the
control step asks the power controller to put the device into the requested mode. On command
success, Solala sets the believed mode to the requested mode. On failure, it sets the believed
mode to UNKNOWN.

A **keep-alive** mode means that the control step sends a command each iteration to effect the
requested mode. On command success, Solala sets the believed mode to the requested mode. On
failure, it sets the believed mode to UNKNOWN.

If a command fails, only that device's believed mode becomes UNKNOWN. On the next step, the
control loop performs policy evaluation which may update the requested modes. The control step
then responds to the requested modes.

| Inverter Mode | Control Step | Semantics |
| --- | --- | --- |
| ENABLE | one-shot | Allow normal operation for grid import and export. |
| DISABLE | keep-alive | Stop the inverter from producing power. |
| FIXED_LIMIT | keep-alive | Cap inverter output at the percentage carried by the requested mode. |
| ZERO_EXPORT | keep-alive | The inverter is controlled to minimise export to the grid. |

| Battery Mode | Control Step | Semantics |
| --- | --- | --- |
| ENABLE | one-shot | The battery is configured for normal operation, charge and discharge. |
| DISABLE | one-shot | The battery is logically disconnected, no charge or discharge. |
| FORCE_CHARGE | one-shot | The battery is configured to force charge to its maximum charge. |
| FORCE_DISCHARGE | one-shot | Force discharge the battery to its minimum charge. |
| CHARGE_ONLY | one-shot | Allow the battery to charge but not discharge. |
| DISCHARGE_ONLY | one-shot | Allow the battery to discharge but not charge. |

### Current policies and semantics

The control loop keeps track of the **current policy** for the inverter and the battery. Both
policies are set to IDLE at startup and when the power controller is disconnected. Connecting a
power controller preserves the current policies.

The operator may set the current policy even when the power controller slot is vacant. During
a power controller slot-replace, Solala defers policy selections from the point when a prepared
replacement is ready to retire the old controller until the slot-replace settles, including
any visible vacancy. Policy changes take effect between control steps and follow the startup
and shutdown restrictions for configuration changes. Solala issues device commands only while
a power controller is available.

While the power controller slot is vacant, the control step does nothing. It does not gather
policy inputs, evaluate policies, change modes, or issue device commands.

The control step evaluates both policies when the power controller is available. If a policy
parameter changes, the next evaluation uses the new value.

If a policy fails, there is no change in the current policy or requested mode. A manual policy
should never fail as it only changes the requested mode.

#### Policy evaluation inputs and result

A policy definition declares the names of the published registers it needs. The control step
gathers the union of those registers and passes each policy its required values.
For example, IDLE and MANUAL need no external information, while NEG_FEED_IN_ZERO_EXPORT
needs the current feed-in price. The control step can gather information shared by both policies
once per step.

The selected portfolio entry evaluates the supplied inputs and its configured
parameters without fetching information itself.

A policy parameter uses its unqualified name in the policy, its portfolio,
operator-facing status, parameter registers, and settings. Parameter names
must be unique across the policies in a portfolio.

```text
Policy.execute(register_values, previous) -> new_requested_mode | NOCHANGE
```

`previous` is the previous requested mode or None. `NOCHANGE` leaves the
complete request unchanged, including any mode parameters. If
required information cannot be gathered or evaluation fails, the affected policy and its requested
mode stay unchanged. The other policy can still be evaluated if its inputs are available.

#### Inverter policies

- **IDLE.** Do not change the requested mode.

- **MANUAL(ENABLE).** Request the inverter in ENABLE mode.

- **MANUAL(DISABLE).** Request the inverter in DISABLE mode.

- **MANUAL(FIXED_LIMIT).** Request inverter FIXED_LIMIT mode with the current fixed_limit_pct
  in the request. If another policy keeps that request, keep-alives use the percentage already
  carried by the request.

- **MANUAL(ZERO_EXPORT).** Request the inverter in ZERO_EXPORT.

- **NEG_FEED_IN_ZERO_EXPORT.** Request the inverter in ENABLE or ZERO_EXPORT mode, depending
  on
  electricity price now and parameters disable_export_price_threshold and
  enable_export_price_threshold.

#### Battery policies

- **IDLE.** Do not change the requested mode.

- **MANUAL(ENABLE).** Request the battery in ENABLE mode.

- **MANUAL(DISABLE).** Request the battery in DISABLE mode.

- **MANUAL(FORCE_CHARGE).** Request the battery in FORCE_CHARGE mode.

- **MANUAL(FORCE_DISCHARGE).** Request the battery in FORCE_DISCHARGE mode.

- **MANUAL(CHARGE_ONLY).** Request the battery in CHARGE_ONLY mode.

- **MANUAL(DISCHARGE_ONLY).** Request the battery in DISCHARGE_ONLY mode.

- **CHEAP_CHARGE.** Request the battery in ENABLE or FORCE_CHARGE mode, depending on
  electricity
  price now and parameters start_charge_price_threshold and stop_charge_price_threshold.

### Registers

- **Register.** A register is a value Solala can read and, in some cases, write. It can represent
  a device data field, a Solala status value, or a control setting. A **register bank** is a
  collection of registers, each with a unique name in the register bank.

  Writes to registers representing Solala control settings follow the same validation and startup
  and shutdown restrictions as other configuration change requests. On success, they use the same
  configuration update path and queue a settings snapshot for persistence. Solala accepts new
  client requests to write to registers once the startup checkpoint is reached and until shutdown
  begins. Accepted writes to device registers follow the delegate's transaction and retirement
  rules. Writes to Solala control settings follow the configuration update rules.

- **Register transaction.** A register transaction is a sequence of reads and writes that requires
  exclusive access to a power controller’s registers. A register transaction is a specific kind of
  delegate transaction. While the transaction is active, other clients wait before accessing any
  registers of the power controller. If a transaction fails, write operations that reached the
  device may already have taken effect.

- **Register catalogue.** A register catalogue is a list of register names only, providing no
  access to the actual named registers.

- **Managed register access.** Managed register access associates each read or write with the
  requesting client and the delegate that provides the register. Clients can continue other work
  while an operation is pending. Each operation reports a result or failure to the requesting
  client. When delegate retirement revokes access, managed register access rejects new
  operations for that delegate, cancels queued and active requests, and discards results returned
  after cancellation. It retains issued I/O until it has released the connection. A client that
  no longer needs a result, such as a GUI page that has closed, can cancel a pending request or
  stop waiting for an operation already in progress. A write operation that reached the device
  may still take effect.

  Catalogue changes invalidate the affected entries. An unchanged entry retains
  its reference and may still deliver results from requests already in progress.
  A catalogue change never causes a write to be retried automatically.

  A prepared write to a device register stays tied to the delegate connection that provided the
  register when the write operation was prepared. If that connection has retired by submission,
  Solala rejects the write operation. The client must obtain a current register reference before
  attempting another write.

  A direct client write to a power controller register may make Solala's believed inverter or
  battery mode inaccurate. Solala does not reconcile its believed modes after such a write
  operation. The control loop continues its normal policy and command processing, which may
  overwrite the register value.

- **Register discovery.** Register discovery is the process of producing a register catalogue for
  a delegate object (power controller or power consumer). This typically involves interrogating
  the hardware device when the delegate is constructed, connected or used (depending on the
  implementation).

### Settings and configurations

- **Solala configuration.** A Solala configuration consists of:

  - The delegate objects that occupy the delegate slots.

  - The policy parameter values.

  - The current policy for each of the inverter and battery.

- **Solala settings.** Solala settings describe all or part of a Solala configuration in a
  serialisable form. Partial settings can be used to request a configuration update. Complete
  settings describe the configuration at a point in time.

- **Connection settings.** This part of Solala settings defines the configuration of a delegate
  and provides all the information needed to prepare it.

- **Settings snapshot.** A settings snapshot records the complete Solala settings at a point in
  time so that Solala can restore the operator's configuration on restart. The **settings
  package** attempts to save snapshots in revision order. It never attempts to replace a newer
  revision with an older one. When restoration is requested, Solala tries to load the settings
  snapshot at the configured path. Solala validates the entire settings document before using it.
  If the file is absent, unreadable, or fails validation, Solala uses the specified fallback.

  The settings package keeps at most one pending snapshot. A newly queued snapshot replaces any
  snapshot still waiting to be saved. If a save is already in progress, it finishes before the
  next save begins.

- **Configuration update.** A change to the Solala configuration is called a configuration update.
  Configuration updates must not overlap. Preparation takes place outside the update. When a slot
  configuration function retires a delegate, Solala revokes access before removing the old
  delegate and drains the old delegate before installing a replacement. A disconnect marks the
  slot vacant after revoking access and before waiting for the drain to finish. When a power
  controller disconnect or replacement is ready to retire the old controller, Solala starts no
  new control steps against it. Solala lets the active
  control step finish before revoking access to that controller. The update changes the slot, and
  background clean-up closes the old delegate afterward.

  Every configuration update waits for the active control step to finish, if there is one. When an
  update is ready to proceed, Solala lets it finish before starting another control step. The wait
  happens before the update begins. Configuration updates do not overlap one another. The
  configuration update covers:

  1. changing a delegate slot, parameter value, or current policy,

  2. taking a settings snapshot,

  3. queuing the settings snapshot for persistence.

  All three steps run synchronously without suspension and are atomic with respect to the shutdown
  cut-off. The cut-off can occur before the update begins or after it queues the snapshot.
  Persistence proceeds separately.

  A successful configuration update means the change is applied and its snapshot has been queued
  for persistence. The settings package makes one save attempt per snapshot selected by the
  writer. Solala logs any error reported by that attempt and leaves the applied configuration
  in effect. It performs no readback verification and makes no retry of the same snapshot.
  The writer can attempt newer snapshots.

- **Local configuration.** Local configuration tells startup where to obtain Solala settings, if
  available, and how to configure the database and database loop.

### Startup sequence

1. The control loop starts with current policies set to IDLE and requested and believed modes
   set to UNKNOWN.

2. The GUI server starts and holds UI state on behalf of connected browsers. The GUI server can
   serve information and status, but it does not allow the operator to make changes until the
   **startup checkpoint** is reached (see below).

   Once the control loop and GUI server start, the application continues running even if applying
   startup settings or starting the database fails in whole or in part.

3. Local configuration determines whether Solala settings are restored from persistence or
   supplied at startup. A saved settings document must pass validation as a whole before Solala
  applies any of its elements. Extra fields, including `database`, fail validation.
  After source selection, the control package makes best efforts to
   apply the settings in this order:

   - Connect each delegate as a separate configuration element. If a requested delegate fails to
     connect, Solala still attempts to connect the other delegates and proceeds to the subsequent
     configuration steps.

   - Validate the set of policy parameter values together and, if valid, apply them together as
     one configuration element.

   - Request a policy for each device as a separate configuration element. If applying policy
     parameters fails, skip all configured policy requests and leave the current policies at
     IDLE.

   The validated settings represent the operator's intent. Each configuration element applies
   the supplied settings in full or reports an error without leaving a partial change. On
   failure, Solala logs the error, cleans up the affected component, and continues applying the
   remaining elements. Successfully applied elements stay in effect.

4. The database is connected and the database loop is started. Local configuration manages the
   database and database loop. If database connection or database-loop startup fails, Solala logs
   the error and continues running without access to historical data or the ability to record new
   history.

5. At the **startup checkpoint**, the settings package enables persistence. Before enabling it,
   Solala discards the pending startup snapshot if startup restored settings from persistence. If
   settings were supplied programmatically, Solala keeps the pending snapshot so the settings
   package can save the configuration that took effect. The GUI server then accepts operator
   changes unless shutdown has already begun.

   Startup configuration updates can queue snapshots before the checkpoint, but the settings
   package leaves persistence paused until the checkpoint is reached.

### Shutdown sequence

Once Solala accepts a shutdown request, shutdown cannot be cancelled and the
same run cannot resume. The first accepted request establishes the shutdown
deadlines. Cancelling a caller's wait leaves shutdown in effect.

At the start of shutdown, the GUI server stops accepting new control requests and the database
service stops accepting new reads and inserts. Previously accepted database work can finish
before the configuration cut-off. The control loop starts no new control steps and lets any active
step finish. Solala cancels ordinary configuration requests that are still queued and reports
cancellation to their callers. Configuration work already in progress may continue under the
shutdown cancellation rules and within the time allowed before the configuration cut-off. The
startup sequence may still reach its checkpoint. Shutdown may cancel a slot replacement before
the installation update begins, even if preparation and draining the old delegate have both
finished. Any vacancy already committed stays in effect. Solala releases the prepared delegate
through clean-up.

Shutdown distinguishes three kinds of work:

- **Configuration change tasks** apply changes to delegate slots, policy parameters, or current
  policies. A configuration update is a configuration change task. Delegate preparation happens
  before an update. Shutdown may cancel preparation without waiting for it to finish.

- **Clean-up tasks** drain work and release resources. They include closing a retired delegate in
  the background, releasing resources from cancelled preparation, and draining outstanding
  database reservations before closing the pool. During shutdown, clean-up can finish draining
  and closing a delegate even if the slot change is cancelled.

- **Persistence tasks** save settings snapshots already queued by configuration updates.

Shutdown has three time points, in this order:

1. **Configuration cut-off.** Shutdown waits for the configuration change tasks permitted to
   finish, any active control step, and the startup checkpoint if startup is still in progress.
   The cut-off is reached when those conditions are met or when the allotted time expires,
   whichever comes first. If the cut-off comes before the startup checkpoint, Solala leaves
   persistence paused and discards the pending startup snapshot. The allotted time is much longer
   than a control step is expected to take. If it expires while the step is still active, Solala
   logs a critical error, requests cancellation of the step, and continues shutdown.
   At the cut-off, Solala cancels pending configuration change tasks and reports cancellation
   to their callers. Solala records no more configuration changes and takes or queues no more
   settings snapshots. Solala stops rebuilding and publishing the live register catalogue.
   Delegate retirement can still withdraw entries from the live register catalogue.

   Ordinary delegate and database requests must finish before the cut-off. Close their
   admission, withdraw queued work, end any remaining caller waits with shutdown cancellation,
   and request cancellation of active work. Enforce the absolute deadline even if the shutdown
   task has yet to seal admission. For delegate work, the delegate manager checks admission
   at transaction start and withholds results once the cut-off is reached. It requests
   cancellation of active transactions. How a delegate handles cancellation inside its
   transaction is an implementation detail. A command withdrawn before dispatch has no
   hardware outcome. A command already dispatched may have taken effect, so its outcome
   may be uncertain.

   After the cut-off, a delegate manager or database service retains ownership of work still
   holding resources. It may wait for transactions and issued I/O to settle, roll back a
   transaction, return a connection, and close a resource once active work has released it.
   These actions are clean-up. A database commit that started before the configuration cut-off
   may also finish as clean-up. A commit may start only before the configuration cut-off.
   If a commit is still in progress when the shared clean-up deadline is reached, the
   database service requests cancellation once and retains the reservation through connection
   return. Solala still ends the caller's wait at the configuration cut-off.

   A slot change may wait for an active transaction only until this cut-off. If the transaction
   is still active, Solala cancels the uncommitted slot change. A vacancy already committed
   stays in effect, and the old delegate remains unavailable to clients. Shutdown tracks the
   remaining drain and close as clean-up and releases any prepared replacement through clean-up.
   The control package retires any remaining delegates. Clean-up and persistence can proceed
   concurrently.

2. **Clean-up deadline.** This is a later deadline measured from the start of shutdown. If
   clean-up is still incomplete, Solala logs the outstanding work and requests cancellation
   once. The owner retains responsibility for outstanding resource release. If a resource
   becomes safe to close only after this deadline, its owner may make one close attempt while
   the process is alive. Accepted settings saves can continue after this deadline.

3. **Final deadline.** This is the latest time a standalone Solala process may remain alive.
   If the process is still alive at the deadline, the watchdog uses `os._exit()` as a last
   resort. After normal server shutdown, the caller receives the watchdog and owns the decision
   to cancel it. Standalone launchers leave the watchdog active through normal interpreter
   exit. Other callers may disarm the watchdog to release forced process exit. If the server
   raises an exception, it disarms the watchdog before propagating the exception.

   Solala enforces shutdown deadlines only for the run whose shutdown established them.
   Responsibility for any timing restriction on a subsequent run belongs to the caller,
   launcher, or service manager. This applies to subsequent runs in the same process and in
   a replacement process. Resource release still requires confirmation from the owner.
   When restoration is requested, restart follows the settings snapshot and fallback rules.

### Appendix. Runtime tasks and processes

The tables use the wording of the preceding sections. A dash means the design specifies
no sub-tasks, wait, or cancellation rule. An entry does not imply a separately scheduled task.

#### Task composition

Slot-replace also uses delegate publication. Removal precedes connection. They may share one
configuration update, with no observable vacancy, or use separate updates with a vacancy
between them. Each configuration update queues a settings snapshot. Changes to a parameter value or current policy also use a configuration
update. Shutdown retirement records no configuration change.

| Task or process | Composing sub-tasks |
| --- | --- |
| Startup sequence | Control loop, GUI server, slot-connect, database loop, startup checkpoint |
| Control loop | control step, asynchronous sleep |
| control step | policy evaluation, mode commands |
| GUI server | slot requests, managed register access |
| Slot requests | slot-connect, slot-disconnect, slot-replace |
| slot-connect | delegate preparation, configuration update, delegate publication |
| slot-disconnect | delegate retirement, configuration update, delegate publication |
| slot-replace | delegate preparation, delegate retirement, configuration update |
| Delegate retirement | revoke access, cancel delegate requests, background clean-up task |
| Managed register access | register transaction, reads and writes |
| Register transaction | reads and writes |
| Configuration change tasks | configuration update |
| Configuration update | changing a delegate slot, taking a settings snapshot |
| Shutdown sequence | configuration cut-off, clean-up tasks, persistence tasks |
| Clean-up tasks | delegate retirement, release of outstanding database reservations, closing the database pool |
| Persistence tasks | save settings snapshots |
| startup checkpoint | — |
| database loop | — |
| asynchronous sleep | — |
| policy evaluation | — |
| mode commands | — |
| delegate preparation | — |
| delegate publication | — |
| revoke access | — |
| cancel delegate requests | — |
| background clean-up task | — |
| register discovery | — |
| delegate transaction | — |
| reads and writes | — |
| changing a delegate slot | — |
| taking a settings snapshot | — |
| save settings snapshots | — |
| configuration cut-off | — |
| completion of an in-progress database commit | — |
| release of outstanding database reservations | — |
| closing the database pool | — |

#### Leaf-task waits and cancellation

The final deadline can interrupt or abandon remaining work during shutdown.

| Leaf task | Waits for or requires | Cancellation or stop condition |
| --- | --- | --- |
| startup checkpoint | Startup settings and database startup attempts | Configuration cut-off [5] |
| database loop | Database connection | No new database reads or inserts at shutdown [9] |
| asynchronous sleep | Time for next control step | No new steps at shutdown [6] |
| policy evaluation | Inputs required by the policy | With the active control step [6] |
| mode commands | Power controller available and command due | With the active control step [6] |
| delegate preparation | Required setup | Caller during preparation or shutdown [7] |
| delegate publication | Changed delegate slot state is visible [1] | — |
| revoke access | Active control step finishes for controller changes [6] | — |
| cancel delegate requests | Access revoked | — |
| background clean-up task | Active work releases the resource before close [2] | Cancellation requested at the clean-up deadline |
| register discovery | Device response, if needed | — |
| delegate transaction | No other active transaction on the delegate | Request timeout or delegate retirement. Configuration cut-off ends ordinary work [2] |
| delegate and database reads and writes | Delegate transaction or database reservation [3] | Configuration cut-off ends ordinary work. Delegate requests also follow their request timeout and retirement rules |
| changing a delegate slot | Active control step and other updates finished | Atomic update [4] |
| taking a settings snapshot | Change applied | Atomic update [4] |
| save settings snapshots | Pending snapshot and prior save finished [5] | Final deadline |
| configuration cut-off | Eligible changes, active step, checkpoint if pending | Time expires |
| completion of an in-progress database commit | Commit started before the configuration cut-off | Cancellation requested at the clean-up deadline |
| release of outstanding database reservations | Issued database work has settled | Cancellation requested at the clean-up deadline |
| closing the database pool | Outstanding database reservations have released | Cancellation requested at the clean-up deadline |

1. **Delegate publication.** A change notification can be sent while an active delegate
   transaction is still draining. Its delivery is independent of the handoff to background
   clean-up and resource closure.

2. **Delegate retirement.** At the configuration cut-off, Solala cancels a slot change still
   waiting for an active transaction. Only resource release can continue as clean-up. At the
   clean-up deadline, Solala logs unfinished clean-up and requests cancellation once. If a
   resource becomes safe to close after that deadline, its owner may attempt closure while the
   process is alive. During an ordinary disconnect or replacement, background closure follows
   the slot update.

3. **Managed register access.** Solala accepts new client writes from the startup checkpoint until
   shutdown begins. A device write requires access to its original delegate connection.
   A separate device register write waits while a transaction holds exclusive access to the
   controller's registers. The client or retirement can cancel a queued write. A client can
   stop waiting for an active read or write. At access revocation, delegate retirement cancels
   active reads and writes and discards any results returned after cancellation. A write
   already sent to a device may take effect.

4. **Configuration update.** A slot request may include delegate preparation, which occurs
   before the configuration update and is not a configuration change task. Shutdown can cancel
   work waiting to update at the cut-off. After the update starts, applying the change,
   taking the snapshot, and queuing it run together
   without suspension. The cut-off occurs before or after the whole update. Shutdown may cancel
   a replacement before installation starts, even after preparation and draining finish. Solala
   leaves any committed vacancy in effect and releases the prepared delegate through clean-up.

5. **Persistence.** A new snapshot can replace the single pending snapshot before saving
   starts. Persistence stays paused until the startup checkpoint. Solala discards the pending
   snapshot at the checkpoint when restoring saved settings and keeps it when settings were
   supplied programmatically. If the cut-off arrives before the checkpoint, Solala discards the
   pending startup snapshot and leaves persistence paused.

6. **Control step.** A vacant controller slot means no policy input collection, evaluation,
   mode changes, or commands. If one policy lacks its inputs, the other can still be evaluated.
   A controller disconnect or replacement waits for the active step before revoking access and
   blocks new steps against that controller. At shutdown, Solala lets any active step finish
   until the configuration cut-off. If time expires first, Solala logs a critical error,
   requests cancellation of the step, and prevents new device commands.

7. **Slot requests.** A disconnect request for a vacant slot is logged
   and ignored. It produces no configuration update. A caller can withdraw a queued slot
   request and can cancel slot-connect or slot-replace only during preparation. After
   preparation succeeds, those functions continue even if the caller stops waiting. The caller
   cannot cancel slot-disconnect once processing starts. Shutdown follows the separate cut-off
   rules.

8. **Shutdown sequence.** Solala stops accepting new GUI control requests and client register
   writes. It starts no new control steps and accepts no new database reads or inserts. It cancels ordinary queued
   configuration requests and reports cancellation to their callers.

9. **Database loop.** If connecting to the database or starting its loop fails,
   Solala logs the error and continues without access to history or the ability to record it.
