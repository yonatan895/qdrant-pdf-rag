"""Executable model of per-document completion (the second specs model; the contract
is docs/ingest.md "Completeness, publication and writer coordination").

What is modelled is main's code. The machine
is one walked path's three stored facts: its points in the build being
written, the completion marker that certifies them, and the latest JSONL
ledger record (``inventory.jsonl``) that every later run reads first. A step
is one storage call or one ledger append wherever a crash between two of
them leaves a different stored state. Every step of a run can be followed by
a crash (no record is appended, the run lock is released), and an injected
fault can follow the steps that call storage or a worker.

Actors and the code each step stands for
----------------------------------------
Ingest run ``R`` (``run_ingest._run_publish_locked`` -> ``_run_impl``):
  start     ``acquire_run_lock`` and the publish lock; inputs equal to
            live's are the read-only steady rerun (no step: nothing the
            model distinguishes is read or written); else ``ensure_staging``
            resumes the recorded staging or clones live (data, and live's
            markers, which name live: ``anc`` here).
  plan      ``_plan``: ``load_inventory`` (latest record per path), the
            lineage map ``lineage_by_path`` (``source_rev`` of the latest
            record, whatever its status), ``should_skip`` plus
            ``record.source_rev``, then the bound skip (``find_completion``
            for this staging + ``verify_doc``/``verify_doc_points``) or the
            carry (``carry_marker`` + ``verify_marker``; only while
            ``_carry_ancestor``'s seal guard holds: staging data unchanged).
  carry     ``_write_carries``: ``write_completion(carried_from=...)``, then
            ``delete_superseded_completions`` (two steps).
  work      the worker phase starts; the other changed documents of this
            corpus are written (only the effect on the carry guard is kept).
  parse     ``_parse_one`` in the process pool (parse, chunk, embed); its
            failure is an ``error`` record without ``source_rev``.
  u0..u5    ``_upsert_one`` under the revision lock: u0 ``is_doc_complete``
            (and the ``empty`` policy) then ``plan_refresh_deletes``
            (``stored_doc_revisions``, ``_revision_stored``,
            ``is_revision_committed``); u1 ``delete_completion`` +
            ``delete_revision_completions``; u2 ``delete_by_revision``; u3/u4
            ``upsert_chunks`` (first batch, the rest); u5 ``verify_doc_points``
            + ``write_completion``. A failure keeps the parsed record's
            ``source_rev``; its status becomes ``error``.
  append    the worker loop's ``append_record`` (the parent alone appends).
  end       rc 1 on any failed document; else the coverage gate
            ``verify_all_complete`` (``verify_searchable_coverage``: the
            walked path's latest record, its status, its marker and points;
            ``audit_unmarked_residue``: every stored revision must be the
            record's), then the cutover. The cutover (snapshot, swap,
            sidecar) is ONE step here; ``tests/specs/publication.py`` owns it.
Environment (not code): an edit of the walked file (a new revision, a
reissue printed under another form number, a zero-chunk revision, or a
revert to an earlier one), a change elsewhere in the corpus (a new build
whose other documents are written), another document failing, an injected
storage or worker fault, an operator losing the progress file, a dry run
with the same progress file, and an operator re-pointing the alias back to
the previous build by hand.

Ledger status vocabulary (``InventoryRecord.status``) and who reads it:
``VOCABULARY`` below. Every consumer that decides "complete" accepts exactly
``upserted`` and ``skipped`` (``dry`` only in a dry run); the lineage map
reads every status. The model's planner, worker loop, coverage and residue
decisions read that table.

Abstractions (what the model cannot express)
- one walked path; other documents are one abstract actor (their failure
  fails the run, their writes disable carry on a resume). Sound for one
  document's stored facts written by real runs: the run lock admits one run
  per progress directory, the identity gate gives a walk distinct doc_ids
  and revisions (``_gate_planned_entries``), ``_DocLocks`` serializes one
  revision, and only a run's parent appends. Two limits: a dry run takes no
  lock and appends ``dry`` records (modelled as one environment step, in
  its own configuration), and two progress directories for one alias are
  excluded only by operator discipline (``publish_lock_path``). Coexisting
  same-doc_id siblings, duplicate elections and lineage across two paths
  (sibling sweeps, orphan markers) are not modelled. Nor is another
  document's own stuck state: a changed other document whose failure record
  erases its lineage keeps the shared build refused, which the abstract
  other actor cannot express (conformance pins it as a disagreement);
- the code refuses a changed corpus while a build is recorded, until the
  operator removes its sidecar (publish.py ``resolve_publish_staging``);
  the model edits only with no build recorded, so that refusal is no state,
  and ``abandon`` stands for the operator's removal. For an empty revision
  NextIngestCutsOver means "the run recorded it ``empty``", not a cutover;
- no rules version, representation contract, label triple or forced build
  (``--reingest``, checkpoint resume, carry revocation); generation identity
  is the revision; content is not modelled, so verification fails only on
  missing or partial points or a missing marker. Hence u1 never meets the
  document's own marker (own and complete means u0 already said
  ``skipped``): a refresh over an own marker that no longer verifies is not
  explored, and the invalidation_failure_ignored flag reaches its defect through the inherited
  ancestor marker instead;
- the seal guard (``changed``), the own/ancestor split at the clone and
  the no-lineage residue sweep are modelled but no property depends on
  them: markers bound to a foreign build, the carry's seal-guard safety and
  the "never overwrite a committed
  sibling" rule are not checked here;
- u1's two deletes and u2's per-revision deletes are one step each; a
  marker bound to neither the staging nor its ancestor is dropped at clone
  (it certifies nothing);
- the clone (sidecar, data copy, completions copy) is one step, and the
  gate is one residue guard where the code has two (the coverage gate's
  residue audit and the source catalog's revision-to-marker match);
- the cutover is one step (no swap/sidecar crash windows, no live-moved
  refusal: corpus edits and hand moves happen only with no build recorded);
- ``State.recorded`` is a history variable: the ledger's older complete
  lines, which ``load_inventory`` discards and no modelled action reads;
  only the lineage probes in the test file read it;
- retirement (``--retire-doc``, ``commit_retired_inventory``) is not
  modelled; its vocabulary rows are checked against the code.

Trace conformance: tests/specs/completion_conformance.py records the real
run against this model (tests/test_specs_completion_conformance.py).

A change to a modelled function updates this model, its Broken flags and
their tests in the same PR (docs/testing.md, executable specs).
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from typing import Any, NamedTuple

from tests.specs.checker import CRASH, ENV, STEP, Spec, Step

NONE, PART, FULL = 0, 1, 2  # points of one revision in one build

STATUSES = ("upserted", "skipped", "dry", "error", "empty", "retired")
COMPLETE = frozenset({"upserted", "skipped"})
# Consumer -> (the code, the statuses it accepts). The "complete" consumers
# agree; the lineage map is the one that reads every status.
VOCABULARY: dict[str, tuple[str, frozenset[str]]] = {
    "should_skip": ("inventory.should_skip (planner; dry only when allow_dry)", COMPLETE),
    "worker_binding": ("run_ingest worker loop: bind the generation, count files_ok", COMPLETE),
    "coverage": ("publish.verify_searchable_coverage", COMPLETE),
    "residue": ("publish.audit_unmarked_residue valid_pairs", COMPLETE),
    "approvals": ("publish._inventory_approvals (--retire-doc authority)", COMPLETE),
    "retire_commit": ("publish.commit_retired_inventory", COMPLETE),
    "lineage": ("run_ingest._plan lineage_by_path (source_rev of the latest record)", frozenset(STATUSES)),
}


class Rev(NamedTuple):
    doc: int = 0  # printed doc_id: 0 the original form number, 1 a reissue's
    empty: bool = False  # zero chunks: the ``empty`` policy outcome


class Slot(NamedTuple):
    points: int = NONE
    own: bool = False  # a marker bound to this build certifies the revision
    anc: bool = False  # a marker bound to the build's ancestor (cloned from live)


class Rec(NamedTuple):
    status: str
    hashed: int  # the revision whose bytes the record's sha256 names
    stamped: int | None  # its source_rev (None: a parse-stage failure)


class Run(NamedTuple):
    pc: str
    lineage: tuple[int, ...] = ()  # the revisions lineage names (code: at most one)
    outcome: str | None = None  # skip | carry | upserted | skipped | error | empty
    stamped: int | None = None  # source_rev of the record the worker returns
    dels: tuple[int, ...] = ()
    others: tuple[int, ...] = ()
    other_failed: bool = False


Build = tuple[Slot, ...]
Inputs = tuple[int, int]  # (walked revision, corpus epoch elsewhere)


class State(NamedTuple):
    revs: tuple[Rev, ...]
    file: int  # the revision the walk hashes now
    epoch: int  # changes elsewhere in the corpus
    live: Build
    live_inputs: Inputs
    older: Build | None  # the previous live build, retained
    older_inputs: Inputs | None
    staging: Build | None  # the recorded build (sidecar), if any
    staging_inputs: Inputs | None
    changed: bool  # staging data differs from live's sealed content (carry guard)
    ledger: Rec | None  # the latest record of the path (load_inventory)
    recorded: frozenset[int]  # revisions any complete record of the path stamped (older lines)
    run: Run | None


@dataclass(frozen=True)
class Config:
    name: str
    max_revs: int = 2
    reissue: bool = False  # an edit may print a new form number (new doc_id)
    empty_revs: bool = False  # an edit may yield a zero-chunk revision
    reverts: bool = False  # an edit may restore an earlier revision's bytes
    max_epoch: int = 0  # changes elsewhere in the corpus
    crashes: bool = True
    parse_faults: bool = False
    store_faults: tuple[str, ...] = ()  # pcs whose storage call may fail
    other_failures: bool = False
    lost_ledger: bool = False
    rollback: bool = False
    dry_runs: bool = False  # a dry run appends records with the same progress file
    abandon: bool = False  # the operator removes a recorded build's sidecar
    broken: frozenset[str] = frozenset()
    skip: frozenset[str] = frozenset()
    # Known violations on main: property -> what tracks the fix.
    expected: tuple[tuple[str, str], ...] = ()
    witnesses: tuple[str, ...] = ()
    max_states: int = 200_000


def _put(items: tuple, i: int, value: object) -> tuple:
    return items[:i] + (value,) + items[i + 1:]


def initial(cfg: Config) -> State:
    """Revision 0 is published and its ledger record is complete."""
    live = (Slot(FULL, own=True),)
    return State((Rev(),), 0, 0, live, (0, 0), None, None, None, None, False, Rec("upserted", 0, 0),
                 frozenset({0}), None)


# --- what the code reads -------------------------------------------------------


def _complete(b: Build, r: int) -> bool:
    """``is_doc_complete`` / ``verify_doc``: a marker bound to this build
    whose points verify."""
    return b[r].own and b[r].points == FULL


def _committed(b: Build, r: int) -> bool:
    """``is_revision_committed``: a marker bound to the build or its
    ancestor whose points verify (committed siblings)."""
    return (b[r].own or b[r].anc) and b[r].points == FULL


def _should_skip(cfg: Config, rec: Rec | None, r: int) -> bool:
    accepted = {"upserted"} if "skip_rule_rejects_skipped" in cfg.broken else VOCABULARY["should_skip"][1]
    return rec is not None and rec.hashed == r and rec.status in accepted


def lineage(s: State) -> tuple[int, ...]:
    """``lineage_by_path``: the source_rev of the path's latest record,
    whatever its status (None for a parse-stage failure)."""
    rec = s.ledger
    if rec is None or rec.status not in VOCABULARY["lineage"][1] or rec.stamped is None:
        return ()
    return (rec.stamped,)


def _refresh_deletes(cfg: Config, s: State, b: Build, r: int, lineage: tuple[int, ...]) -> tuple[int, ...]:
    """``plan_refresh_deletes`` for revision r of the walked path."""
    doc = s.revs[r].doc
    named = {x for x, slot in enumerate(b) if slot.points != NONE and s.revs[x].doc == doc}
    dels = {r} & named
    if lineage:
        for rev in lineage:
            stored = rev in named if "lineage_only_under_new_doc_id" in cfg.broken else b[rev].points != NONE
            if rev != r and stored:
                dels.add(rev)
        return tuple(sorted(dels))
    dels |= {x for x in named - {r} if not _committed(b, x)}
    return tuple(sorted(dels))


def _gate(s: State) -> bool:
    """``verify_all_complete`` on the staging: coverage of the walked path
    (its latest record, the record's marker and points) and no residue."""
    rec, b = s.ledger, s.staging
    assert b is not None
    if rec is None or rec.hashed != s.file or rec.status not in VOCABULARY["coverage"][1] or rec.stamped is None:
        return False
    if not _complete(b, rec.stamped):
        return False
    return all(slot.points == NONE for x, slot in enumerate(b) if x != rec.stamped)


def _clone(live: Build) -> Build:
    """``ensure_staging`` + ``_transfer_staging_metadata``: live's markers
    now name the ancestor; markers bound elsewhere certify nothing (dropped)."""
    return tuple(Slot(slot.points, own=False, anc=slot.own) for slot in live)


def _inputs(s: State) -> Inputs:
    return (s.file, s.epoch)


# --- the ingest run ---------------------------------------------------------------


def run_steps(cfg: Config, s: State) -> Iterator[Step[State]]:
    run = s.run
    if run is None:
        if s.staging is not None:
            yield Step("R: lock; resume the recorded build", s._replace(run=Run("plan")))
        elif _inputs(s) != s.live_inputs:
            yield Step("R: lock; clone live into a new build",
                       s._replace(staging=_clone(s.live), staging_inputs=_inputs(s), changed=False,
                                  run=Run("plan")))
        return
    b = s.staging
    assert b is not None
    r = s.file

    def go(state: State, pc: str, **change: Any) -> State:
        return state._replace(run=run._replace(pc=pc, **change))

    def slot(state: State, x: int, **change: Any) -> State:
        assert state.staging is not None
        return state._replace(staging=_put(state.staging, x, state.staging[x]._replace(**change)))

    def fail(why: str, stamped: int | None) -> Step[State]:
        return Step(f"fault: {why}", go(s, "append", outcome="error", stamped=stamped), ENV)

    if run.pc == "plan":
        rec = s.ledger
        named = lineage(s)
        candidate = _should_skip(cfg, rec, r) and rec is not None and rec.stamped is not None
        if candidate and b[r].own:
            if _complete(b, r):
                yield Step(f"R: plan: record and marker of {r} verify: skip",
                           go(s, "work", lineage=named, outcome="skip"))
            else:
                yield Step(f"R: plan: marker of {r} does not verify: parse", go(s, "work", lineage=named))
        elif candidate and not s.changed and _committed(b, r):
            yield Step(f"R: plan: ancestor marker of {r} verifies: carry", go(s, "carry", lineage=named))
        else:
            yield Step(f"R: plan: parse {r} (lineage {list(named)})", go(s, "work", lineage=named))
    elif run.pc == "carry":
        yield Step(f"R: carried marker of {r} written", go(slot(s, r, own=True), "carry2"))
    elif run.pc == "carry2":
        yield Step(f"R: ancestor marker of {r} deleted", go(slot(s, r, anc=False), "work", outcome="carry"))
    elif run.pc == "work":
        state = s._replace(changed=s.changed or s.epoch != s.live_inputs[1])
        if run.outcome is not None:
            yield Step("R: worker phase (other changed documents written)", go(state, "end"))
        else:
            yield Step("R: worker phase; parse submitted", go(state, "parse"))
    elif run.pc == "parse":
        yield Step(f"R: {r} parsed and embedded", go(s, "u0", stamped=r))
        if cfg.parse_faults:
            yield fail(f"parse or embed of {r} fails", None)
    elif run.pc == "u0":
        if s.revs[r].empty:
            yield Step(f"R: {r} has no chunks: empty", go(s, "append", outcome="empty"))
        elif _complete(b, r) or ("upsert_skip_on_any_point" in cfg.broken and b[r].points != NONE):
            yield Step(f"R: upsert stage: {r} already complete: skipped", go(s, "append", outcome="skipped"))
        else:
            dels = _refresh_deletes(cfg, s, b, r, run.lineage)
            others = (set(dels) | set(run.lineage)) - {r}
            yield Step(f"R: refresh {r}: delete {list(dels)}",
                       go(s, "u1", dels=dels, others=tuple(sorted(others))))
        if "u0" in cfg.store_faults:
            yield fail(f"completion read of {r} fails", r)
    elif run.pc == "u1":
        state = s
        for x in (r, *run.others):
            state = slot(state, x, own=False, anc=False)
        yield Step(f"R: markers of {[r, *run.others]} invalidated", go(state, "u2"))
        if "u1" in cfg.store_faults:
            if "invalidation_failure_ignored" in cfg.broken:
                kept = s  # the swallowed failure leaves this revision's markers
                for x in run.others:
                    kept = slot(kept, x, own=False, anc=False)
                yield Step(f"fault: invalidation of {r} fails (swallowed)", go(kept, "u2"), ENV)
            else:
                yield fail(f"invalidation of {r} fails", r)
    elif run.pc == "u2":
        state = s
        for x in run.dels:
            state = slot(state, x, points=NONE)
        yield Step(f"R: points of {list(run.dels)} deleted",
                   go(state._replace(changed=s.changed or bool(run.dels)), "u3"))
        if "u2" in cfg.store_faults:
            yield fail(f"delete of {list(run.dels)} fails", r)
    elif run.pc == "u3":
        yield Step(f"R: first batch of {r} upserted", go(slot(s, r, points=PART)._replace(changed=True), "u4"))
        if "u3" in cfg.store_faults:
            yield fail(f"upsert of {r} fails", r)
    elif run.pc == "u4":
        yield Step(f"R: remaining batches of {r} upserted", go(slot(s, r, points=FULL), "u5"))
        if "u4" in cfg.store_faults:
            yield fail(f"upsert of {r} fails after a batch", r)
    elif run.pc == "u5":
        yield Step(f"R: {r} verified; marker written", go(slot(s, r, own=True), "append", outcome="upserted"))
        if "u5" in cfg.store_faults:
            yield fail(f"marker write of {r} fails", r)
    elif run.pc == "append":
        recorded = s.recorded | ({r} if run.outcome in COMPLETE else set())
        yield Step(f"R: ledger: {run.outcome} ({r}, {run.stamped})",
                   go(s._replace(ledger=Rec(str(run.outcome), r, run.stamped), recorded=recorded), "end"))
    elif run.pc == "end":
        ok = run.outcome in ("skip", "carry", *VOCABULARY["worker_binding"][1]) and not run.other_failed
        if not ok:
            yield Step("R: a document failed: rc 1; unlock", s._replace(run=None))
        elif _gate(s):
            assert s.staging_inputs is not None
            yield Step(f"R: coverage passes; cut over to {r}; unlock",
                       s._replace(older=s.live, older_inputs=s.live_inputs, live=b,
                                  live_inputs=s.staging_inputs, staging=None, staging_inputs=None,
                                  changed=False, run=None))
        else:
            yield Step("R: coverage refuses (incomplete or residue); unlock", s._replace(run=None))
    if run.pc != "end" and cfg.other_failures and not run.other_failed:
        yield Step("fault: another document fails", s._replace(run=run._replace(other_failed=True)), ENV)
    if cfg.crashes:
        yield Step(f"R: crash at {run.pc}", s._replace(run=None), CRASH)


# --- environment -----------------------------------------------------------------


def environment(cfg: Config, s: State) -> Iterator[Step[State]]:
    if s.run is not None:
        return
    if s.staging is None:
        if cfg.reverts:
            for x in range(len(s.revs)):
                if x != s.file:
                    yield Step(f"E: the file reverts to {x}", s._replace(file=x), ENV)
        if len(s.revs) < cfg.max_revs:
            n, cur = len(s.revs), s.revs[s.file]
            kinds = [("edit", Rev(cur.doc))]
            if cfg.reissue:
                kinds.append(("reissue", Rev(1 - cur.doc)))
            if cfg.empty_revs:
                kinds.append(("empty", Rev(cur.doc, empty=True)))
            for what, kind in kinds:
                yield Step(f"E: {what}: the file becomes {n}",
                           s._replace(revs=s.revs + (kind,), file=n, live=s.live + (Slot(),),
                                      older=None if s.older is None else s.older + (Slot(),)), ENV)
        if s.epoch < cfg.max_epoch:
            yield Step("E: another document changes", s._replace(epoch=s.epoch + 1), ENV)
        if cfg.rollback and s.older is not None and s.older_inputs is not None:
            yield Step("E: operator re-points the alias to the previous build",
                       s._replace(live=s.older, live_inputs=s.older_inputs, older=s.live,
                                  older_inputs=s.live_inputs), ENV)
    elif cfg.abandon:
        yield Step("E: operator removes the recorded build's sidecar",
                   s._replace(staging=None, staging_inputs=None, changed=False), ENV)
    if cfg.dry_runs and not (s.ledger is not None and s.ledger.hashed == s.file
                            and s.ledger.status in (*COMPLETE, "dry")):
        # ``_run_impl`` with dry_run: no lock; should_skip(allow_dry=True)
        # skips a complete or dry record of these bytes, else parse + append.
        yield Step(f"E: a dry run records {s.file} dry", s._replace(ledger=Rec("dry", s.file, s.file)), ENV)
    if cfg.lost_ledger and s.ledger is not None:
        yield Step("E: operator loses the progress file", s._replace(ledger=None, recorded=frozenset()), ENV)


def successors(cfg: Config, s: State) -> Iterator[Step[State]]:
    yield from run_steps(cfg, s)
    yield from environment(cfg, s)


# --- properties --------------------------------------------------------------------


def quiescent(s: State) -> bool:
    return s.run is None


def _builds(s: State) -> Iterator[Build]:
    yield from (b for b in (s.staging, s.live, s.older) if b is not None)


def _serves_exactly(b: Build, r: int) -> bool:
    return _complete(b, r) and all(slot.points == NONE for x, slot in enumerate(b) if x != r)


INVARIANTS = {
    # Every marker in every build certifies points that are all stored: a
    # refresh invalidates before it deletes, and writes the marker last
    # ("a failed refresh must leave NO valid completion").
    "MarkerCertifiesStoredPoints": lambda s: all(
        not (slot.own or slot.anc) or slot.points == FULL for b in _builds(s) for slot in b),
    # A document the run counts complete (planner skip, carry, upsert-stage
    # skipped, upserted) has all its points and a marker bound to this build.
    "CountedCompleteIsStored": lambda s: s.run is None or s.run.outcome not in (
        "skip", "carry", "skipped", "upserted") or (s.staging is not None and _complete(s.staging, s.file)),
}


def _planned_parse(s: State, st: Step[State]) -> bool:
    t = st.target.run
    return s.run is not None and s.run.pc == "plan" and t is not None and t.pc == "work" and t.outcome is None


TRANSITIONS = {
    # The planner honours what the writer counted complete: a record the
    # worker loop binds as ok for these bytes, over a completion this build
    # holds or may carry, is never parsed again.
    "SkipHonoursCompleteLedger": lambda s, st: not _planned_parse(s, st) or not (
        s.ledger is not None and s.ledger.status in VOCABULARY["worker_binding"][1]
        and s.ledger.hashed == s.file and s.ledger.stamped is not None and s.staging is not None
        and (_complete(s.staging, s.file) or (not s.changed and _committed(s.staging, s.file)))),
    # An ordinary step that changes what serves installs exactly the walked
    # revision, complete and certified.
    "CutoverServesWalkedRevision": lambda s, st: st.kind != STEP or st.target.live == s.live or (
        _serves_exactly(st.target.live, s.file)),
}


def converged(s: State) -> bool:
    """Nothing recorded or running, and live serves exactly the walked
    revision under the walked inputs. An empty revision is never published
    (policy): there, the run has recorded it ``empty``."""
    if s.revs[s.file].empty:
        return quiescent(s) and s.ledger is not None and s.ledger == Rec("empty", s.file, s.file)
    return quiescent(s) and s.staging is None and s.live_inputs == _inputs(s) and _serves_exactly(s.live, s.file)


# After any crash, fault or edit, ordinary runs alone cut over to the walked revision.
RECOVERABLE = {"NextIngestCutsOver": converged}


def _at(s: State, pc: str) -> bool:
    return s.run is not None and s.run.pc == pc


WITNESSES = {
    "planner-skip": lambda s: s.run is not None and s.run.outcome == "skip",
    "carry": lambda s: s.run is not None and s.run.outcome == "carry",
    "upserted": lambda s: s.run is not None and s.run.outcome == "upserted",
    "upsert-stage-skipped": lambda s: s.ledger is not None and s.ledger.status == "skipped",
    "marker-without-record": lambda s: s.run is None and s.staging is not None and _complete(s.staging, s.file)
    and (s.ledger is None or s.ledger.hashed != s.file or s.ledger.status not in COMPLETE),
    "lineage-replaced": lambda s: _at(s, "u1") and any(x != s.file and x in s.run.dels for x in s.run.lineage),
    "reissue-replaced": lambda s: _at(s, "u1") and any(
        x in s.run.dels and s.revs[x].doc != s.revs[s.file].doc for x in s.run.lineage),
    "residue-swept": lambda s: _at(s, "u1") and not s.run.lineage and any(x != s.file for x in s.run.dels),
    "partial-points": lambda s: s.run is None and s.staging is not None and any(
        slot.points == PART for slot in s.staging),
    "cutover-after-edit": lambda s: converged(s) and s.older is not None and s.file != 0,
    "error-record": lambda s: s.ledger is not None and s.ledger.status == "error",
    "error-record-without-revision": lambda s: s.ledger is not None and s.ledger.status == "error"
    and s.ledger.stamped is None,
    "empty-record": lambda s: s.ledger is not None and s.ledger.status == "empty",
    "resume-after-other-failure": lambda s: _at(s, "plan") and s.changed,
    "rolled-back": lambda s: s.older is not None and s.staging is None and s.live_inputs != _inputs(s)
    and s.ledger is not None and s.ledger.hashed == s.file and s.ledger.status in COMPLETE,
    "lost-ledger-refresh": lambda s: _at(s, "u1") and s.ledger is None,
    "dry-record": lambda s: s.ledger is not None and s.ledger.status == "dry",
}

# On main the refresh lineage is the latest ledger record's source_rev,
# whatever its status: a failed, empty, dry or rolled-back record of a
# changed document drops the old revision from lineage.
_LINEAGE = "lineage read from the latest record of any status"

CONFIGS = {
    # Edits, reverts and changes elsewhere; a crash after every step.
    "edit": Config("edit", max_revs=3, reverts=True, max_epoch=1,
                   witnesses=("planner-skip", "carry", "upserted", "upsert-stage-skipped",
                              "marker-without-record", "lineage-replaced", "partial-points",
                              "cutover-after-edit")),
    # A reissue prints a new form number: lineage crosses doc_ids.
    "reissue": Config("reissue", max_revs=3, reissue=True, witnesses=("reissue-replaced", "cutover-after-edit")),
    # Worker and storage faults and another failing document. Expected on
    # main: the failure record of a changed document replaces the lineage
    # the next run needs (a parse failure stamps no source_rev; a storage
    # failure before the lineage delete stamps the new one), so the old
    # revision stays as a committed sibling and coverage refuses every rerun.
    "faults": Config("faults", parse_faults=True, store_faults=("u0", "u1", "u2", "u3", "u4", "u5"),
                     other_failures=True, abandon=True, expected=(("NextIngestCutsOver", _LINEAGE),),
                     witnesses=("error-record", "error-record-without-revision", "resume-after-other-failure",
                                "planner-skip", "upserted")),
    # A zero-chunk revision, then an edit that fixes it: the same violation.
    "empty": Config("empty", max_revs=3, empty_revs=True, abandon=True, expected=(("NextIngestCutsOver", _LINEAGE),),
                    witnesses=("empty-record", "lineage-replaced")),
    # An operator loses the progress file; marker invalidation may fail.
    # NextIngestCutsOver does not apply: a lineage-less run adds revisions,
    # and the documented recovery is an operator's (docs/ingest.md).
    "lost-ledger": Config("lost-ledger", max_epoch=1, lost_ledger=True, store_faults=("u1",),
                          skip=frozenset({"NextIngestCutsOver"}),
                          witnesses=("lost-ledger-refresh", "residue-swept", "error-record")),
    # A hand rollback of the alias, then the ordinary ingest of the current
    # corpus: the record names a revision the new build lacks, so the served
    # one is never replaced. The same violation.
    "rollback": Config("rollback", rollback=True, expected=(("NextIngestCutsOver", _LINEAGE),),
                       witnesses=("rolled-back",)),
    # A dry run with the same progress file between an edit and the real run
    # (no lock, no fault): its ``dry`` record names the new revision. The
    # same violation; kept out of the flag configurations.
    "dry": Config("dry", max_revs=3, max_epoch=1, dry_runs=True, expected=(("NextIngestCutsOver", _LINEAGE),),
                  witnesses=("dry-record", "carry", "upserted")),
}


@dataclass(frozen=True)
class Broken:
    """A reproduction of a real past defect: the change it undoes, the
    configuration that reaches it, the property that must catch it, where it
    was found and fixed. A consequence is a recoverability goal the defect
    also breaks only through a later guard, which the source names."""

    config: str
    catches: str
    source: str
    fixed_in: str
    consequences: tuple[str, ...] = ()
    extra: frozenset[str] = field(default_factory=frozenset)


BROKEN = {
    "skip_rule_rejects_skipped": Broken(
        "edit", "SkipHonoursCompleteLedger",
        "escaped to main: should_skip accepted only `upserted`, so a "
        "document whose latest record was `skipped` was parsed again on every run",
        "e1b3e3a4 should_skip treats `skipped` like `upserted`"),
    "lineage_only_under_new_doc_id": Broken(
        "reissue", "NextIngestCutsOver",
        "escaped to main: lineage was looked up only under the new doc_id, so a reissue "
        "kept the old revision and every ordinary publication refused as residue",
        "1288bee8 plan_refresh_deletes deletes the lineage revision wherever it is stored"),
    "invalidation_failure_ignored": Broken(
        "lost-ledger", "MarkerCertifiesStoredPoints",
        "found before merge: _upsert_one swallowed every delete_completion failure, "
        "leaving a stale marker beside the refreshed points. The historical defect left the document's own "
        "marker, which this model cannot reach (u1 never meets one); the flag reaches the same line through "
        "the ancestor marker of a re-parsed cloned document, after a lost ledger",
        "19741e07 only a 404 is tolerated; real failures fail the document"),
    "upsert_skip_on_any_point": Broken(
        "edit", "CountedCompleteIsStored",
        "escaped to main: a single surviving point marked a partial ingest complete; then the "
        "partial document was served. The NextIngestCutsOver consequence is today's coverage gate "
        "(verify_all_complete) refusing that build, composed with the old skip",
        "d5c94dc0 every skip needs a valid completion marker and verified points",
        consequences=("NextIngestCutsOver",)),
}


def spec(cfg: Config) -> Spec[State]:
    return Spec(
        name=cfg.name + ("" if not cfg.broken else " +" + ",".join(sorted(cfg.broken))),
        initial=(initial(cfg),),
        successors=lambda s: successors(cfg, s),
        invariants={k: v for k, v in INVARIANTS.items() if k not in cfg.skip},
        quiescent=quiescent,
        transition_invariants={k: v for k, v in TRANSITIONS.items() if k not in cfg.skip},
        recoverable={k: v for k, v in RECOVERABLE.items() if k not in cfg.skip},
        witnesses={k: WITNESSES[k] for k in cfg.witnesses},
        max_states=cfg.max_states,
    )


def broken_config(flag: str) -> Config:
    b = BROKEN[flag]
    return replace(CONFIGS[b.config], broken=frozenset({flag}) | b.extra)
