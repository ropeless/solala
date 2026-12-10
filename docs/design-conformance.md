# Runtime design conformance

## Authority and terminology

[Control runtime design](control-runtime-design.md) is the authoritative
design for the Solala runtime. All other runtime design documents elaborate
its concepts and requirements. If a design document conflicts with the master,
follow the master and flag the conflict so the documents can be reconciled.

Use the master design's terms in code identifiers, docstrings, and supporting
design documents. Use the applicable subordinate design's terms for concepts
the master leaves to that design. Keep one name for each design concept.

## Implementation and contracts

- Make every design concept in scope identifiable in code by using the designed named
  owner or entry point. When multiple code units implement a concept, then document
  where the concept begins and where each required step happens.
- Give every public or private function, method, or class that implements a
  design element a docstring. Name the design element, state the code unit's
  contract in unambiguous prose, and explain how it enforces each design
  guarantee it owns. State any obligations the caller must satisfy. Identify
  the responsible code unit when a guarantee is enforced elsewhere.
- Be particularly careful with anaphora in docstring (like "it", "its", "them", etc) as
  anaphora can be ambiguous.
- During migration, use the design's terminology and state which parts of the
  design the current implementation fulfils and which are still missing.

## Review

Trace each affected design concept from its code entry point through the steps
required by the design. Check that identifiers and docstrings use the design
terms, that contracts identify responsibilities and caller obligations, and
that the code enforces the stated guarantees. Record discrepancies as review
findings with the relevant design requirement and code location.
