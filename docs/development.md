Development and Testing
=======================

Solala's source code is under `src/solala/`, demonstration entry points are
under `src/solala_demo/`, and tests are under `tests/`.

When contributing, follow the [Python style policy](python-style.md) and
the [testing protocol](testing-protocol.md).

### Run the tests

Follow [Running the suite](testing-protocol.md#running-the-suite) for dependency
setup and the test commands.

Some integrations communicate with external hardware or services. Use the
dummy implementations for development when those dependencies are unavailable,
and do not assume that running tests exercises real-device behaviour.

### Add a device or service integration

The control loop depends on abstract delegate interfaces. The
[control runtime design](control-runtime-design.md#delegate-ownership-and-lifecycles)
defines intended preparation, transaction and retirement responsibilities. The steps
below describe the current integration entry points.

1. Choose the relevant interface under `src/solala/delegates/`:
   `PowerController` for inverter and battery control, `PowerPricer` for
   electricity prices, `SolarForecaster` for solar predictions, or
   `PowerConsumer` for monitored electrical loads.
2. Implement the interface's methods, including asynchronous operations,
   connection information and resource clean-up. Follow an existing dummy
   or concrete implementation as a reference.
3. Add the corresponding connection configuration and delegate construction
   to the settings and connection-handling code, so the control loop can
   select the implementation. Follow the [connection settings and reporting
   policies](architecture.md#connection-settings-and-reporting) when adding
   constructor arguments, defaults, or connection report fields.
4. Add tests for normal operation, failures and clean-up. Test with dummy
   dependencies before connecting real equipment.

Use the interfaces and method docstrings for the current API. Keep device-specific
protocols inside delegates. When implementing the intended lifecycle, cover preparation
failure and cancellation, queued and active transactions during retirement, and stale
register references after replacement. Use the [testing protocol](testing-protocol.md)
for isolated tests.
