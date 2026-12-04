"""Executable state-machine specs; owner of the practice (docs/testing.md#executable-specs).

`checker.py` (stdlib, breadth first) checks explicit-state models exhaustively
within small bounds: invariants, step invariants, deadlock and recoverability
(a goal stays reachable through ordinary steps), each with a shortest
counterexample; witnesses guard against a vacuous model. Models, each checked
by its `tests/test_specs_<model>.py`:
- `publication.py`: publication lifecycle and disposal;
- `doc_completion.py`: one walked document's points, marker and ledger record;
- `dispose_launcher.py`: the site data-disposal launcher (reader proof, stop,
  Job, exit-trap restore, rerun);
- `serving_gate.py`: the publication model's steps beside agent pods' caches,
  probes and requests;
- `gap_import.py`: the gap release import and its patch ledger across
  crashes, reruns and operators;
- `agent_notes.py`: the agents VM advisor's notes from candidate to relay
  and acknowledgement (docs/agents-vm.md#advisor);
- `agent_start_queue.py`: the agents VM's paced start queue, duplicate
  detection and start's name refusals (docs/agents-vm.md#paced-starts);
- `agent_prune.py`: prune beside live workers, its removal steps across
  crashes and the start free-space guard (docs/agents-vm.md#retention-and-disk);
- `agent_supervise.py`: a worker's supervisor, the processes it adopts and
  who reaps them (docs/agents-vm.md#worker-time-limit).
The agents VM's real-code pins of the defects these models pin on main are
host-run, in `tests/agents_specs_pins_contracts.py`.

Trace conformance (`conformance.py`, `completion_conformance.py`,
`gap_import_conformance.py` for the real gap import shell script; the agents VM's
models share `agents_conformance.py`, their projections live in their
`tests/test_specs_<model>_conformance.py`) records the
real code with a test-side recorder, projects the stored state after every
event onto the model and requires a model step for every change; its unit-lane
mutants (one real step skipped or moved) must fail on a named event. A step
that changes nothing stored (a read-only recheck, a guard, the lock) can be
skipped and still conform.

Rules:
- The model header maps each step to the functions it stands for and lists
  what the model cannot express.
- A Broken flag re-introduces one real defect, escaped to main or found in
  review, with the defect and its fix in words (`publication.BROKEN`), and
  must be caught by exactly the property named for it, plus any consequence
  it declares: a goal broken through a later guard the entry names, or a step
  invariant violated on the same edge.
  Never invent one; a guard mutation that is no past defect is a sensitivity
  probe in the test file.
- A violation the model finds on main is pinned as `Config.expected` with a
  description of the defect, never fixed in the model; fixing the code flips
  the test.
- Flags and expected violations carry no sources: issue, PR and commit
  references go in the PR body only.
- A change to a modelled machine updates its model, Broken flags and tests in
  the same PR.
- A model and code disagreement found by conformance is reported, not hidden
  by bending the model or the recorder; an environment move the code really
  makes (e.g. the safety snapshot of a direct `swap_alias_to`) is modelled
  behind a Config flag.
"""
