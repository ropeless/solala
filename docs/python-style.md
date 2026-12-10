# Python style policy

## IDE inspections

Follow the [PyCharm inspection workflow](../AGENTS.md#pycharm-inspections)
after changing Python code. Use a suppression directive only after proving
that the warning is a false positive. If in doubt, flag the issue for the
developer.

## Public function and method type hints

Always provide parameter and return type hints for public functions and methods.
Use `-> None` for callables with no return value.

## Private function and method type hints

Provide parameter and return type hints for private functions and methods
when they are non-trivial or when the type hints clarify the contract.

## Type hints

Always leave receiver parameters `self` and `cls` without type hints.

Prefer to use type identifiers and avoid writing types as strings.
Use `from __future__ import annotations` if necessary.

Use `typing.Self` as a class method’s return type hint when the method
guarantees an instance of the class it was called on, including when called
on a subclass. If the method always returns a specific class, use that class
as the return type hint.

## Interface design

Keep interfaces scoped to the needs of production callers. Do not expand an
interface solely to support a test. For example, do not add a test-only
parameter or make a function, method, or class public solely so a test can
call it. Use existing entry points, fixtures, or scoped patches in tests.

## Function and method ordering

In general, place public functions before private functions in a module and
public methods before private methods in a class. Within each group, place
higher-level operations before the lower-level helpers that support them.

## Function and method signatures

Keep the entire signature on one line when it fits. When a signature spans
multiple lines, put each parameter on its own line, including `self` or
`cls`.

## String literals

Prefer single quotes for ordinary string literals. Use double quotes when
they avoid escaping an embedded single quote.

Use f-strings for string interpolation throughout the project, including log
messages. If an f-string makes the code dense or hard to read, compute
intermediate values separately or use a clearer formatting form.

## Docstrings

Put the opening triple double quotes and the summary on separate lines. Put
the closing triple double quotes on their own line, even when the summary is
the entire docstring.

A docstring should present the following in order.

- State the unit's intent.
- State its contract.
- Explain how the unit works if the reader needs that detail.
- Include any applicable Google-style sections.

Use these rules to decide which sections apply to a function or method.

- Omit `Args:` when the signature has no parameters other than `self` or `cls`.
- Omit `Returns:` when the function or method returns only `None`.
- Omit `Raises:` when no explicitly raised exception can reach the caller.
  Consider exceptions explicitly raised by the function or method and by any
  function it calls, directly or indirectly. An exception handled before it
  reaches the caller does not belong in `Raises:`.

Document every non-trivial function, method, constructor, class, and module.
Describe its purpose and what callers can rely on.

Document test functions and methods with `#` comments. The test runner includes
test docstrings in its console output.

## Argument passing defaults and restrictions.

Keep distinct responsibilities in separate functions. Avoid using an omitted
argument, `None`, or a flag to make a function perform an additional operation
that the caller could invoke explicitly. For example, a function that queues a
snapshot should require a completed snapshot. The caller decides when to take it.

Require explicit arguments for private functions and methods. Convenience
alone does not justify a default. A default is justified when omission has a
safe meaning defined by the design.

For example, an update helper may use a sentinel default when omission means
“leave the field unchanged” and `None` means “clear it.” The docstring should
state both meanings.

Use `/` only when an existing external interface requires positional-only
parameters.

Use a bare `*` to make subsequent parameters keyword-only when naming the
argument clarifies the caller’s choice or prevents arguments from being swapped.
Keyword-only parameters can be required or have a default. For example,
`checkpoint(*, discard_pending: bool)` requires the caller to make the choice
explicitly and name it at the call site.
