"""Executable state-machine specs (issue #1211; pointer in docs/testing.md).

A hidden state machine whose failures come from interleavings, crashes or
retries can carry an explicit-state model of the code, checked exhaustively
within small bounds by `checker.py` (stdlib only, breadth first): named
invariants, step invariants, deadlock, and recoverability ("from every
reachable state a goal stays reachable through ordinary steps"), each with a
shortest counterexample trace. Witness predicates guard against a vacuous
model. Specs run in the ordinary unit shards.

Map: `publication.py` models the publication lifecycle (publish, seal,
swap, sidecar, data and snapshot disposal, the exact reader) with 22 named
properties (14 invariants, 5 step invariants, 3 recoverability goals) plus
deadlock; `tests/test_specs_publication.py` checks it. `doc_completion.py`
models one walked document's points, completion marker and ledger record
across runs, crashes, faults and edits, with the ledger status vocabulary
its consumers read (5 properties: 2 invariants, 2 step invariants, 1
recoverability goal); `tests/test_specs_doc_completion.py` checks it.
`dispose_launcher.py` models the site data-disposal launcher (reader proof,
stop, Job, exit-trap restore, rerun) with 9 properties;
`tests/test_specs_dispose_launcher.py` checks it.

Trace conformance: `conformance.py` records the real publish and dispose code
(a test-side recorder around the storage client's writes, the sidecar and the
audit line; no product change), projects the stored state after every event
onto the model and requires a model step for every change.
`completion_conformance.py` does the same for one tracked document against
`doc_completion.py` (`tests/test_specs_completion_conformance.py`).
`tests/test_specs_conformance.py` runs it on the unit lane (the bounded
publication traces with the storage double, data disposal stopped after each
step) and `tests/test_integration_sim.py` on the pinned Qdrant. The unit lanes
have teeth: the real code with one step skipped or moved in that test must
fail on a named event. A step that changes nothing stored (a read-only
recheck, a guard, the lock) can be skipped and still conform.

Rules:
- The model header maps each step to the functions it stands for and lists
  what the model cannot express.
- A Broken flag re-introduces one real defect, escaped to main or found in
  review, cited with its fix (`publication.BROKEN`), and must be caught by
  exactly the property named for it, plus any declared consequence: a
  recoverability goal broken only through a later guard the entry names.
  Never invent one. A guard mutation that is no past defect is a
  sensitivity probe in the test file, not a flag.
- A violation the model finds on main is pinned as `Config.expected` with its
  issue, never fixed in the model; fixing the code flips the test.
- A change to a modelled machine updates its model, Broken flags and tests in
  the same PR.
- A model and code disagreement found by conformance is reported, not hidden
  by bending the model or the recorder; an environment move the code really
  makes (e.g. the safety snapshot of a direct `swap_alias_to`) is modelled
  behind a Config flag.
"""
