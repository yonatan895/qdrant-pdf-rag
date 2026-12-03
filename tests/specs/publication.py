"""Executable model of the publication lifecycle (issue #1211, specs pilot).

What is modelled is main's code. A step is a Qdrant call or a local file
write wherever a crash between two of them leaves a different stored state;
calls whose intermediate states the model does not distinguish share a step
(listed under Abstractions). Every step of a writer can be followed by a crash: the
process stops, its fcntl lock is released, the sidecar and everything stored
in Qdrant stay. The checker (`tests/specs/checker.py`) explores every
interleaving of the actors of a configuration.

Actors and the code each step stands for
----------------------------------------
Publisher `P<i>` (`run_ingest._run_publish` -> `_run_publish_locked`):
  lock+resolve  `acquire_publish_lock`; `_resolve_publication`
                (`resolve_live_collection`, `read_publish_state`,
                `require_published_binding` on live, `resolve_publish_staging`);
                `_build_and_cut_over` `write_publish_state` (build id,
                staging, previous). A recorded build that already serves goes
                to `_recertify_live`.
  clone         `ensure_staging`: `clone_collection` of live's data (skipped
                when the staging data exists: "reused"/"repaired")
  stage         `_transfer_staging_metadata` (control clone + manifest re-key)
                and the build (`_run_impl`), or a sealed candidate's
                `verify_publication_seal`/`verify_build_catalog`
  recheck       the pre-swap `resolve_live_collection` recheck (#405 R2)
  seal          `write_source_catalog`, `write_publication_metadata` and
                `verify_publication_receipt` (#827, #1298)
  snapshot      `swap_alias_to`: immutable-alias guard, `snapshot_collection`
                of the predecessor
  swap          `swap_alias_to`: alias re-read compared with the planned
                predecessor (#1019), then one `update_collection_aliases`
                (serving alias + both immutable build aliases). ONE step: the
                code documents a read-to-call gap that is not compare-and-swap;
                the publish lock is the primary control.
  finish        `commit_retired_inventory`, `clear_publish_state`, unlock
  recertify     `_certify_live`, `clear_publish_state`, unlock
Operator `D` (`ingest.generations` CLI):
  dispose       `disposal.dispose_data`: `require_bound_inventory`,
                `_publish_lock`, S0 (`read_registry`, `assess`, `keep_guard`,
                `_target_reasons`, `E_RETIRING_PENDING`, resume gate), then
                `step_tombstone` (S1), `step_alias` (S2), `step_snapshots`
                (S3), `step_collection` (S4), `step_retired` (S5),
                `_record_retired_once`; `delete_safe` before each delete.
                `--recovery-ref` is an operator input refused when absent
                (`require_recovery_ref`, also on a resume); the plan digest
                and reader-stop attestation (`parse_dispose_inputs`) are
                always given here.
  already retired  the `STATE_RETIRED` branch of `dispose_data`
  dispose-snapshots `generations.dispose_snapshots`: plan, `_recheck` +
                `delete_snapshot_on_peer`, then the DONE re-listing (#1408)
Reader `R` (`agent.evidence` `_pinned_build` -> `_refuse_tombstoned`):
  aliases, tombstone lookup, data read. The reader runs beside disposal on
  purpose: the contract stops readers (reader-stop attestation), and the
  tombstone check is the defence in depth this models.
Environment (not code): an operator snapshot of a control collection, an
operator re-pointing the serving alias by hand, a lookup fault, and (trace
conformance only) an operator snapshot of a data collection, which a direct
`swap_alias_to` re-point takes (the lifecycle oracle's rollback).

Abstractions (what the model cannot express; see the PR record of #1211)
- one node: no per-peer snapshot listing, consensus delay or unreachable peer;
  "a snapshot is listed" is one flag per collection, so S3 deletes them in
  one step and dispose-snapshots likewise;
- `_transfer_staging_metadata` (control clone, re-key, inherited receipt
  delete) is one step, and so is the build; catalog then receipt is one step
  (a crash between them leaves no receipt, which the model already has);
- the inherited tombstone point a staging clone copies from a live build
  that holds one (#1393 review N2, parked on #588) is not modelled;
- ADR-0016's snapshot restore and administrative rollback (#1373 PR 5) are
  not modelled; the hand alias move stands for the documented manual one;
- "newest" orders builds by allocation; the code orders by the newest
  completion-marker `finished_at` (ties and missing times protect);
- content is not modelled: seal and catalog checks always pass, so the
  kept-set seal verification, plan digest and N8 (#1393 review) are out;
- corpus identity is not modelled beyond "fresh" or "suffixed" allocation
  (a derived name that collides with an existing generation: rollback by
  republish or a forced repair of live);
- the publish lock is per progress directory, as in the code: directory 0 is
  the alias's inventory, 1 a second progress directory (unsupported), 2 an
  unrelated `--progress` file;
- a publish run's inputs are "new" (allocate), "the same as live" (the steady
  rerun, read-only), or, with a sidecar, "the recorded ones" (resume) or
  "others" (refused until the operator removes the sidecar,
  `resolve_publish_staging`). NextPublishSucceeds is the same-input rerun;
  abandoning a recorded build by removing its sidecar is not modelled;
- the S3 snapshot deletes are planned ones; in the exhaustive configurations
  no operator data snapshot is made after a plan, so S4's E_NOT_CONVERGED
  refusal is not exercised there.

A change to a modelled function updates this model, its Broken flags and
their tests in the same PR (docs/testing.md, executable specs).
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any, NamedTuple

from tests.specs.checker import CRASH, ENV, STEP, Spec, Step

RETIRING, RETIRED = "retiring", "retired"
MAIN, SECOND, STRAY = 0, 1, 2  # progress directories: lock + sidecar each


class Build(NamedTuple):
    data: bool = False  # data collection exists
    control: bool = False  # __completions control collection exists
    sealed: bool = False  # publication receipt (catalog + content seal) stored
    dalias: bool = False  # immutable data build alias
    calias: bool = False  # immutable control build alias
    published: bool = False  # the build was cut over once (history)
    tomb: str | None = None  # retirement tombstone stored in the control collection
    dsnap: bool = False  # a snapshot of the data collection is listed
    csnap: bool = False  # a snapshot of the control collection is listed
    audit: int = 0  # "retired" lines in the data-disposal audit record
    ref: bool = False  # the tombstone records a recovery reference (S1 and the S5 completion)


class Sidecar(NamedTuple):
    staging: int
    previous: int | None
    suffixed: bool  # allocated as <derived>_N because the derived name was taken


class Pub(NamedTuple):
    pc: str = "idle"
    staging: int | None = None
    previous: int | None = None


class Op(NamedTuple):
    pc: str = "idle"
    target: int | None = None
    ref: bool = False  # --recovery-ref given


class Rd(NamedTuple):
    pc: str = "idle"
    build: int | None = None
    data_alias: bool = False
    tomb_at_check: str | None = None  # the stored tombstone when the lookup ran


class State(NamedTuple):
    builds: tuple[Build, ...]
    serving: int | None
    sidecars: tuple[Sidecar | None, ...]
    locks: tuple[str | None, ...]
    pubs: tuple[Pub, ...]
    op: Op
    rd: Rd
    ghosts: frozenset[str]  # observations of history the invariants judge


@dataclass(frozen=True)
class Config:
    name: str
    retained: int = 2  # superseded builds at the start; build `retained` serves
    max_builds: int = 4  # allocation bound, the initial builds included
    publishers: int = 1
    second_dir: bool = False  # publisher 1 uses its own progress directory (unsupported)
    dispose: bool = False
    dispose_snapshots: bool = False
    reader: bool = False
    reader_faults: bool = False
    control_snapshots: bool = False
    data_snapshots: bool = False  # an operator snapshot of a published data collection (trace conformance)
    hand_alias_moves: bool = False
    crashes: bool = True
    keep: int = 1
    broken: frozenset[str] = frozenset()
    skip: frozenset[str] = frozenset()  # properties that do not apply (reason in CONFIGS)
    # Known violations on main: property name -> the issue that tracks the fix.
    # The test requires exactly these, so fixing the code (and this model) flips it.
    expected: tuple[tuple[str, str], ...] = ()
    serving: bool = True  # False: nothing is published yet (first publication)
    witnesses: tuple[str, ...] = ()
    max_states: int = 400_000


def _put(items: tuple, i: int, value: object) -> tuple:
    return items[:i] + (value,) + items[i + 1:]


def _build(s: State, i: int, **change: Any) -> State:
    return s._replace(builds=_put(s.builds, i, s.builds[i]._replace(**change)))


def _named(s: State, d: int, i: int) -> bool:
    sc = s.sidecars[d]
    return sc is not None and i in (sc.staging, sc.previous)


def _sidecar_names(s: State, d: int, i: int) -> bool:
    """The disposal guard: the sidecar beside `--progress` names the build
    (SIDECAR_STAGING / SIDECAR_PREVIOUS, `delete_safe`'s E_SIDECAR)."""
    return _named(s, d, i)


def _retained(s: State, i: int) -> bool:
    """`build_phase` == retained, no tombstone, data present (`read_registry`)."""
    b = s.builds[i]
    return (b.data and b.control and b.sealed and b.dalias and b.calias and b.tomb is None
            and s.serving is not None and s.serving != i)


def _kept(cfg: Config, s: State) -> set[int]:
    return _newest(s, cfg.keep)


def _newest(s: State, keep: int) -> set[int]:
    """`keep_guard` / `assess`: the newest `keep` retained builds, or every
    retained build when there are fewer."""
    ordered = sorted((i for i in range(len(s.builds)) if _retained(s, i)), reverse=True)
    return set(ordered[:keep])


def initial(cfg: Config) -> State:
    old = Build(data=True, control=True, sealed=True, dalias=True, calias=True, published=True, dsnap=True)
    builds = tuple(old for _ in range(cfg.retained)) + (old._replace(dsnap=False),)
    serving: int | None = cfg.retained
    if not cfg.serving:
        builds, serving = (), None
    return State(builds, serving, (None, None, None), (None, None, None),
                 tuple(Pub() for _ in range(max(1, cfg.publishers))), Op(), Rd(), frozenset())


# --- publisher ---------------------------------------------------------------


def _pub_dir(cfg: Config, i: int) -> int:
    return SECOND if i == 1 and cfg.second_dir else MAIN


def publisher(cfg: Config, s: State, i: int, *, unbounded: bool = False) -> Iterator[Step[State]]:
    p, d, me = s.pubs[i], _pub_dir(cfg, i), f"P{i}"

    def go(state: State, pc: str, **change: Any) -> State:
        return state._replace(pubs=_put(state.pubs, i, p._replace(pc=pc, **change)))

    def end(state: State) -> State:
        return state._replace(pubs=_put(state.pubs, i, Pub()), locks=_put(state.locks, d, None))

    def refuse(why: str) -> Step[State]:
        return Step(f"{me}: refuse ({why}); unlock", end(s))

    if p.pc == "idle":
        if s.locks[d] is not None:
            return  # a held lock refuses before anything is read: nothing changes
        live, sc = s.serving, s.sidecars[d]
        held = s._replace(locks=_put(s.locks, d, me))
        if live is not None:
            b = s.builds[live]
            if not (b.sealed and b.dalias and b.calias):
                yield Step(f"{me}: refuse (live build controls or immutable aliases inconsistent)", s)
                return
        if sc is not None:
            if sc.staging == live:
                yield Step(f"{me}: lock; recorded build {sc.staging} already serves",
                           go(held, "recertify", staging=sc.staging, previous=sc.previous))
            elif sc.previous != live:
                yield Step(f"{me}: refuse (recorded predecessor {sc.previous} no longer serves)", s)
            elif sc.suffixed and "suffixed_resume_refused" in cfg.broken:
                yield Step(f"{me}: refuse (recorded staging {sc.staging} is not the derived name)", s)
            else:
                yield Step(f"{me}: lock; resume recorded build {sc.staging}",
                           go(held, "recorded", staging=sc.staging, previous=sc.previous))
            if not unbounded:
                yield Step(f"{me}: refuse (sidecar records build {sc.staging} for other inputs)", s)
            return
        if len(s.builds) < cfg.max_builds or unbounded:
            n = len(s.builds)
            for suffixed in (False, True):
                how = "suffixed (derived name taken)" if suffixed else "fresh"
                state = held._replace(builds=held.builds + (Build(),),
                                      sidecars=_put(held.sidecars, d, Sidecar(n, live, suffixed)))
                yield Step(f"{me}: lock; allocate {how} build {n}; sidecar (staging {n}, previous {live})",
                           go(state, "recorded", staging=n, previous=live))
                if unbounded:
                    return
        if live is not None:
            # resolve_publish_staging: inputs equal to live's -> the read-only steady rerun.
            yield Step(f"{me}: lock; inputs match live {live}: steady rerun",
                       go(held, "recertify", staging=live, previous=live))
        return
    staging, prev = p.staging, p.previous
    assert staging is not None
    b = s.builds[staging]
    if p.pc == "recorded":
        if b.sealed:
            if b.dalias or b.calias:
                yield refuse("candidate was already published")
            else:
                yield Step(f"{me}: sealed candidate {staging} verifies", go(s, "staged"))
        elif b.data:
            yield Step(f"{me}: staging data {staging} exists (reused)", go(s, "cloned"))
        elif prev is None:
            yield Step(f"{me}: no live build: create staging {staging} (fresh)", go(_build(s, staging, data=True), "cloned"))
        else:
            yield Step(f"{me}: clone live data into {staging}", go(_build(s, staging, data=True), "cloned"))
    elif p.pc == "cloned":
        yield Step(f"{me}: transfer live controls into {staging}, build, verify",
                   go(_build(s, staging, control=True), "staged"))
    elif p.pc == "staged":
        if s.serving != prev:
            yield refuse("live moved during publication")
        else:
            yield Step(f"{me}: pre-swap recheck: live is still {prev}", go(s, "checked"))
    elif p.pc == "checked":
        yield Step(f"{me}: catalog + receipt written and read back for {staging}",
                   go(_build(s, staging, sealed=True), "sealed"))
    elif p.pc == "sealed":
        if b.dalias or b.calias:
            yield refuse("immutable build alias already exists")
        elif prev is not None and not s.builds[prev].data:
            yield refuse("predecessor snapshot failed")
        else:
            state = s if prev is None else _build(s, prev, dsnap=True)
            yield Step(f"{me}: safety snapshot of {prev}", go(state, "snapshotted"))
    elif p.pc == "snapshotted":
        state = s
        if s.serving != prev and "swap_skips_predecessor_check" not in cfg.broken:
            yield refuse("live moved during publication")
            return
        if any(x.tomb == RETIRED for x in s.builds):
            state = state._replace(ghosts=state.ghosts | {"published-after-retired"})
        state = _build(state._replace(serving=staging), staging, dalias=True, calias=True, published=True)
        yield Step(f"{me}: atomic alias swap {prev} -> {staging}", go(state, "swapped"))
    elif p.pc in ("swapped", "recertify"):
        state = s._replace(sidecars=_put(s.sidecars, d, None))
        what = "commit inventory, clear sidecar" if p.pc == "swapped" else "re-certify live, clear sidecar"
        yield Step(f"{me}: {what}; unlock", end(state))
    if cfg.crashes:
        yield Step(f"{me}: crash after {p.pc}", end(s), CRASH)


def publish_succeeds(cfg: Config, s: State) -> bool:
    """The next ordinary publish (or the rerun of a recorded one) by P0, alone,
    with no allocation bound, runs to completion without a refusal."""
    state = s
    for _ in range(16):
        steps = [st for st in publisher(cfg, state, 0, unbounded=True) if st.kind == STEP]
        if not steps or "refuse" in steps[0].label:
            return False
        state = steps[0].target
        if state.pubs[0].pc == "idle":
            return True
    return False


# --- operator: data disposal and snapshot disposal ---------------------------


def _op_dir(cfg: Config) -> int:
    return STRAY if "progress_unbound" in cfg.broken else MAIN


def _delete_safe(s: State, t: int, d: int) -> bool:
    b = s.builds[t]
    return (s.serving is not None and s.serving != t and b.calias and not _sidecar_names(s, d, t)
            and b.tomb == RETIRING)


def operator(cfg: Config, s: State) -> Iterator[Step[State]]:
    d = _op_dir(cfg)
    if s.op.pc != "idle":
        yield from _run(cfg, s, d)
        return
    if s.locks[d] is not None:
        return  # a held lock refuses (E_LOCK_REFUSED): nothing changes
    kept = _kept(cfg, s)
    if cfg.dispose:
        # require_recovery_ref refuses --execute without --recovery-ref before
        # anything is read, on a resume too: every run that starts carries one.
        yield from _start(cfg, s, s._replace(locks=_put(s.locks, d, "D"), op=Op(ref=True)), d, kept)
    if cfg.dispose_snapshots:
        held = s._replace(locks=_put(s.locks, d, "D"))
        for t, b in enumerate(s.builds):
            if (b.dsnap or b.csnap) and _retained(s, t) and not _sidecar_names(s, d, t) and t not in kept:
                yield Step(f"D: lock; plan dispose-snapshots of {t}", held._replace(op=Op("SN", t)))


def _start(cfg: Config, s: State, held: State, d: int, kept: set[int]) -> Iterator[Step[State]]:
    """S0 of `dispose_data` under the lock, for each build an operator can name."""
    ref = held.op.ref
    for t, b in enumerate(s.builds):
        if any(x.tomb == RETIRING for j, x in enumerate(s.builds) if j != t):
            continue  # E_RETIRING_PENDING, checked first
        if b.tomb == RETIRED:
            if b.audit == 0 and "retired_rerun_skips_audit" not in cfg.broken:
                yield Step(f"D: dispose {t}: already retired; write the missing audit line",
                           _build(s, t, audit=1))
        elif b.tomb == RETIRING:
            if s.serving not in (None, t) and not _sidecar_names(s, d, t):
                yield Step(f"D: lock; resume dispose of {t} from its tombstone",
                           held._replace(op=Op("S1", t, ref)))
        elif _retained(s, t) and not _sidecar_names(s, d, t) and t not in kept:
            yield Step(f"D: lock; plan dispose of {t} (kept {sorted(kept)})", held._replace(op=Op("S1", t, ref)))


def _run(cfg: Config, s: State, d: int) -> Iterator[Step[State]]:
    o = s.op
    assert o.target is not None
    t = o.target
    b = s.builds[t]

    def go(state: State, pc: str) -> State:
        return state._replace(op=o._replace(pc=pc))

    def end(state: State) -> State:
        return state._replace(op=Op(), locks=_put(state.locks, d, None))

    unsafe = Step(f"D: refuse before {o.pc} (delete_safe); unlock", end(s))
    if o.pc == "S1":
        state = s if b.tomb is not None else _build(s, t, tomb=RETIRING, ref=o.ref)
        yield Step(f"D: S1 tombstone retiring stored in control of {t}", go(state, "S2"))
    elif o.pc == "S2":
        if not _delete_safe(s, t, d):
            yield unsafe
        else:
            yield Step(f"D: S2 data build alias of {t} deleted", go(_build(s, t, dalias=False), "S3"))
    elif o.pc == "S3":
        if not b.data:
            yield Step(f"D: S3 collection {t} already gone", go(s, "S4"))
        elif not b.dsnap:
            yield Step(f"D: S3 no snapshot of {t} planned, none listed", go(s, "S4"))
        elif not _delete_safe(s, t, d):  # once per planned snapshot
            yield unsafe
        else:
            yield Step(f"D: S3 snapshots of {t} deleted, none listed", go(_build(s, t, dsnap=False), "S4"))
    elif o.pc == "S4":
        if not b.data:
            yield Step(f"D: S4 collection {t} absent", go(s, "S5"))
        elif not _delete_safe(s, t, d) or b.dsnap:
            yield unsafe
        else:
            yield Step(f"D: S4 data collection {t} deleted", go(_build(s, t, data=False), "S5"))
    elif o.pc == "S5":
        # The retired rewrite carries this run's completion (its own recovery ref).
        yield Step(f"D: S5 tombstone of {t} retired", go(_build(s, t, tomb=RETIRED, ref=b.ref and o.ref), "audit"))
    elif o.pc == "audit":
        state = s if b.audit else _build(s, t, audit=1)
        yield Step(f"D: retired audit line for {t}; unlock", end(state))
    elif o.pc == "SN":
        if not (b.dalias and b.calias and s.serving not in (None, t)):
            yield unsafe
        else:
            yield Step(f"D: data snapshots of {t} deleted", go(_build(s, t, dsnap=False), "SNdone"))
    elif o.pc == "SNdone":
        # DONE states what a fresh listing of every peer shows (#1408); the
        # defect claimed that no snapshot of the named build remained.
        listed = (b.dsnap, b.csnap)
        claim = (False, False) if "done_claim_ignores_control_snapshots" in cfg.broken else listed
        state = s if claim == (b.dsnap, b.csnap) else s._replace(ghosts=s.ghosts | {"done-claim-false"})
        yield Step(f"D: DONE for {t} from a fresh listing; unlock", end(state))
    if cfg.crashes:
        yield Step(f"D: crash before {o.pc}", end(s), CRASH)


# --- reader ------------------------------------------------------------------


def reader(cfg: Config, s: State) -> Iterator[Step[State]]:
    r = s.rd
    if r.pc == "idle":
        for i, b in enumerate(s.builds):
            if b.dalias or b.calias:
                yield Step(f"R: aliases of build {i} read", s._replace(rd=Rd("aliased", i, b.dalias)))
        return
    assert r.build is not None
    i = r.build
    b = s.builds[i]
    if r.pc == "aliased":
        if b.tomb is not None:
            yield Step(f"R: tombstone {b.tomb} of {i}: 404", s._replace(rd=Rd()))
        elif not r.data_alias:
            yield Step(f"R: {i} lacks its data alias: 503", s._replace(rd=Rd()))
        else:
            yield Step(f"R: no tombstone in control of {i}", s._replace(rd=r._replace(pc="checked")))
        if cfg.reader_faults and r.data_alias:
            if "reader_missing_control_reads_as_no_tombstone" in cfg.broken:
                yield Step(f"R: control of {i} reported missing, read as no tombstone",
                           s._replace(rd=r._replace(pc="checked", tomb_at_check=b.tomb)), ENV)
            else:
                yield Step(f"R: control of {i} reported missing: 503", s._replace(rd=Rd()), ENV)
    elif r.pc == "checked":
        if b.data:
            state = s._replace(rd=Rd())
            if r.tomb_at_check is not None:
                state = state._replace(ghosts=state.ghosts | {"served-tombstoned"})
            yield Step(f"R: data of {i} served", state)
        else:
            yield Step(f"R: data of {i} gone: 503", s._replace(rd=Rd()))


# --- environment -------------------------------------------------------------


def environment(cfg: Config, s: State) -> Iterator[Step[State]]:
    for i, b in enumerate(s.builds):
        if cfg.control_snapshots and b.published and b.control and not b.csnap:
            yield Step(f"operator snapshots the control collection of {i}", _build(s, i, csnap=True), ENV)
        if cfg.data_snapshots and b.published and b.data and not b.dsnap:
            yield Step(f"operator snapshots the data collection of {i}", _build(s, i, dsnap=True), ENV)
        if cfg.hand_alias_moves and b.published and b.data and b.control and s.serving != i:
            yield Step(f"operator re-points the serving alias to {i} by hand", s._replace(serving=i), ENV)


def successors(cfg: Config, s: State) -> Iterator[Step[State]]:
    for i in range(cfg.publishers):
        yield from publisher(cfg, s, i)
    if cfg.dispose or cfg.dispose_snapshots:
        yield from operator(cfg, s)
    if cfg.reader:
        yield from reader(cfg, s)
    yield from environment(cfg, s)


# --- properties --------------------------------------------------------------


def quiescent(s: State) -> bool:
    return (all(p.pc == "idle" for p in s.pubs) and s.op.pc == "idle" and s.rd.pc == "idle"
            and all(lock is None for lock in s.locks))


def _serving(s: State) -> Build | None:
    return None if s.serving is None else s.builds[s.serving]


def _writers(s: State) -> int:
    return sum(p.pc != "idle" for p in s.pubs) + (s.op.pc != "idle")


INVARIANTS = {
    # The serving alias names a complete, sealed, published, non-retired build.
    "ServingIsSealedPublished": lambda s: (b := _serving(s)) is None or (
        b.data and b.control and b.sealed and b.dalias and b.calias),
    "ServingNotTombstoned": lambda s: (b := _serving(s)) is None or b.tomb is None,
    # Nothing deletes the data a serving alias names (delete_safe before each delete).
    "ServingDataPresent": lambda s: (b := _serving(s)) is None or (b.data and b.control),
    # Control collection, control alias and receipt of a published build are never deleted.
    "ControlsKept": lambda s: all(not b.published or (b.control and b.calias and b.sealed) for b in s.builds),
    # Data alias or data collection of a published build go only after a tombstone.
    "TombstoneBeforeDataDelete": lambda s: all(
        not b.published or (b.dalias and b.data) or b.tomb is not None for b in s.builds),
    # A collection delete orphans its snapshot files: snapshots go first.
    "SnapshotsBeforeCollection": lambda s: all(not b.published or b.data or not b.dsnap for b in s.builds),
    "AtMostOneRetiring": lambda s: sum(b.tomb == RETIRING for b in s.builds) <= 1,
    # Keep-N >= 1: once anything is retired, a retained rollback build remains.
    "KeepFloor": lambda s: not any(b.tomb for b in s.builds) or any(
        _retained(s, i) for i in range(len(s.builds))),
    # One writer at a time on an alias: the publish lock excludes publishers and disposals.
    "WriterExclusion": lambda s: _writers(s) <= 1,
    # Every unpublished collection pair is the build a sidecar records (resumable, never stray).
    "EveryStagingRecorded": lambda s: all(
        b.published or not (b.data or b.control) or any(sc is not None and sc.staging == i for sc in s.sidecars)
        for i, b in enumerate(s.builds)),
    # A read whose tombstone lookup ran after the tombstone was stored never returns data.
    "ReaderRefusesTombstoned": lambda s: "served-tombstoned" not in s.ghosts,
    # A DONE line states only what the fresh listing shows (#1408).
    "DoneReportTruthful": lambda s: "done-claim-false" not in s.ghosts,
    "AuditAtMostOnce": lambda s: all(b.audit <= 1 for b in s.builds),
    # Every tombstone, and the retired completion, records a recovery reference.
    "DisposalCarriesRecoveryRef": lambda s: all(b.tomb is None or b.ref for b in s.builds),
}

_TOMB_MOVES = {(None, None), (None, RETIRING), (RETIRING, RETIRING), (RETIRING, RETIRED), (RETIRED, RETIRED)}

def _content(b: Build) -> tuple:
    return (b.data, b.control, b.sealed, b.dalias, b.calias, b.tomb)


def _disposes(a: Build, b: Build) -> bool:
    """The step tombstones the build or deletes its data alias, data or snapshots."""
    return ((a.tomb is None and b.tomb is not None) or (a.dalias and not b.dalias)
            or (a.data and not b.data) or (a.dsnap and not b.dsnap))


TRANSITIONS = {
    # #1019: an alias swap happens only while the serving build is the
    # predecessor the publisher planned against (pc snapshotted -> swapped).
    "CutoverAgainstPlannedPredecessor": lambda s, st: all(
        not (a.pc == "snapshotted" and b.pc == "swapped") or s.serving == a.previous
        for a, b in zip(s.pubs, st.target.pubs, strict=True)),
    # A build the alias's own sidecar names (staging or previous) is never
    # tombstoned or loses data, data alias or snapshots, whatever --progress named.
    "SidecarNamedNeverDisposed": lambda s, st: all(
        not (_named(s, MAIN, i) and _disposes(a, b))
        for i, (a, b) in enumerate(zip(s.builds, st.target.builds, strict=False))),
    # The build that serves is never written: no clone, receipt, alias or
    # tombstone change lands on it (snapshots read it).
    "ServingNeverWritten": lambda s, st: s.serving is None or s.serving != st.target.serving
    or _content(s.builds[s.serving]) == _content(st.target.builds[s.serving]),
    # retiring -> retired only; a tombstone is never removed or rewritten back.
    "TombstoneMonotonic": lambda s, st: all(
        (a.tomb, b.tomb) in _TOMB_MOVES for a, b in zip(s.builds, st.target.builds, strict=False)),
    # A published build's collection name is never filled again (old ids never read new data).
    "RetiredNameNeverRefilled": lambda s, st: all(
        not (a.published and not a.data and b.data) for a, b in zip(s.builds, st.target.builds, strict=False)),
}


def recoverable(cfg: Config) -> dict:
    return {
        # AGENTS.md lifecycle rule: after any stop, the next ordinary publish succeeds.
        "NextPublishSucceeds": lambda s: quiescent(s) and publish_succeeds(cfg, s),
        # A started disposal can always finish.
        "RetiringConverges": lambda s: all(b.tomb != RETIRING for b in s.builds),
        # Every retired build ends with exactly one retired audit line.
        "RetiredAuditConverges": lambda s: all(b.tomb != RETIRED or b.audit == 1 for b in s.builds),
    }


WITNESSES = {
    "build-retired": lambda s: any(b.tomb == RETIRED for b in s.builds),
    "publish-after-retired": lambda s: "published-after-retired" in s.ghosts,
    "retiring-left-by-crash": lambda s: s.op.pc == "idle" and any(b.tomb == RETIRING for b in s.builds),
    "sidecar-left-by-crash": lambda s: s.pubs[0].pc == "idle" and s.sidecars[MAIN] is not None,
    "swapped-not-cleared": lambda s: s.pubs[0].pc == "idle" and s.sidecars[MAIN] is not None
    and s.sidecars[MAIN].staging == s.serving,
    "first-publication": lambda s: s.serving == 0 and s.pubs[0].pc == "swapped",
    "steady-rerun": lambda s: s.pubs[0].pc == "recertify" and s.sidecars[MAIN] is None,
    "stale-sidecar-names-disposable": lambda s: any(
        _named(s, d, i) and _retained(s, i) and i not in _newest(s, 1)
        for d in (MAIN, SECOND) for i in range(len(s.builds))),
    "suffixed-recorded": lambda s: any(sc is not None and sc.suffixed for sc in s.sidecars),
    "second-publisher-resumes": lambda s: len(s.pubs) > 1 and s.pubs[1].pc == "recorded"
    and s.builds[s.pubs[1].staging].data,
    "predecessor-overtaken": lambda s: any(
        sc is not None and sc.previous != s.serving and sc.staging != s.serving for sc in s.sidecars),
    "publish-while-retiring": lambda s: s.pubs[0].pc != "idle" and any(b.tomb == RETIRING for b in s.builds),
    "read-of-retiring-refused": lambda s: s.rd.pc == "aliased" and s.builds[s.rd.build].tomb == RETIRING,
    "read-served-during-disposal": lambda s: s.rd.pc == "checked" and s.op.pc != "idle",
    "done-with-control-snapshot": lambda s: s.op.pc == "SNdone" and s.builds[s.op.target].csnap,
    "serving-moved-onto-retiring": lambda s: (b := _serving(s)) is not None and b.tomb == RETIRING,
    "serving-moved-after-alias-delete": lambda s: (b := _serving(s)) is not None and b.tomb == RETIRING
    and not b.dalias and b.data,
}

_RECOVERY = ("NextPublishSucceeds", "RetiringConverges", "RetiredAuditConverges")

CONFIGS = {
    # Publication alone; a crash after every step; fresh and suffixed builds.
    "publish": Config("publish", retained=0, max_builds=3,
                      witnesses=("sidecar-left-by-crash", "swapped-not-cleared", "suffixed-recorded",
                                 "steady-rerun")),
    # Nothing published yet: the first publication (no predecessor, no
    # snapshot, an alias create without a delete half), then one more.
    "first-publish": Config("first-publish", retained=0, max_builds=2, serving=False,
                            witnesses=("first-publication", "steady-rerun")),
    # Two publishers sharing the alias's progress directory: the lock admits
    # one; the other resumes whatever the first recorded and left.
    "two-publishers-one-lock": Config("two-publishers-one-lock", retained=0, max_builds=3, publishers=2,
                                      witnesses=("second-publisher-resumes", "sidecar-left-by-crash")),
    # Two publishers from two progress directories: unsupported (docs/ingest.md
    # writer coordination) but the cutover must fail closed (#1019). Two locks
    # by construction (WriterExclusion), and an overtaken publisher refuses
    # until the operator removes its sidecar (NextPublishSucceeds).
    "two-progress-dirs": Config("two-progress-dirs", retained=0, max_builds=3, publishers=2, second_dir=True,
                                skip=frozenset({"WriterExclusion", "NextPublishSucceeds"}),
                                witnesses=("predecessor-overtaken",)),
    # Disposal beside publishers from two progress directories: a stale sidecar
    # in directory 0 can name a retained build outside the kept set, the one
    # place where the disposal's sidecar guard is load-bearing.
    "two-dirs-dispose": Config("two-dirs-dispose", retained=1, max_builds=4, publishers=2, second_dir=True,
                               dispose=True, skip=frozenset({"WriterExclusion", "NextPublishSucceeds"}),
                               witnesses=("stale-sidecar-names-disposable", "build-retired")),
    # Data and snapshot disposal beside a publisher, operator control snapshots.
    "dispose-publish": Config("dispose-publish", retained=2, max_builds=4, dispose=True, dispose_snapshots=True,
                              control_snapshots=True,
                              witnesses=("build-retired", "publish-after-retired", "retiring-left-by-crash",
                                         "publish-while-retiring", "done-with-control-snapshot")),
    # Data disposal beside an exact reader with lookup faults.
    "dispose-read": Config("dispose-read", retained=2, max_builds=3, dispose=True, reader=True, reader_faults=True,
                           witnesses=("build-retired", "read-of-retiring-refused", "read-served-during-disposal")),
    # An operator re-points the serving alias by hand during a disposal (the
    # review of #1393). The docs forbid moving it onto a retiring build, so the
    # serving-alias shape and recovery properties are the operator's, not the
    # code's; what the code still owes is never deleting what serves.
    # ServingNeverWritten is an expected violation on main (#1420): S1
    # (`step_tombstone`) does not recheck the serving alias, so a hand move onto
    # the planned target between S0 and S1 tombstones the serving build (exact
    # reads 404; S2 refuses, nothing is deleted). The fix flips the test.
    "hand-alias-move": Config("hand-alias-move", retained=2, max_builds=3, dispose=True, hand_alias_moves=True,
                              skip=frozenset({"ServingIsSealedPublished", "ServingNotTombstoned", *_RECOVERY}),
                              expected=(("ServingNeverWritten", "#1420"),),
                              witnesses=("serving-moved-onto-retiring", "serving-moved-after-alias-delete",
                                         "build-retired")),
}


@dataclass(frozen=True)
class Broken:
    """A reproduction of a real past defect: the code change it undoes, the
    configuration that reaches it, the property that must catch it, where it
    was found and where it was fixed."""

    config: str
    catches: str
    source: str
    fixed_in: str
    extra: frozenset[str] = field(default_factory=frozenset)


BROKEN = {
    "swap_skips_predecessor_check": Broken(
        "two-progress-dirs", "CutoverAgainstPlannedPredecessor",
        "#1019 (red-team S2-19, on main): a stale publisher reverted a newer publication; red test 70966eab",
        "d7be7fd4 swap_alias_to re-reads the alias before the atomic call"),
    "suffixed_resume_refused": Broken(
        "publish", "NextPublishSucceeds",
        "#409 review B1 (pre-merge): a crash-retry of a suffixed build refused until the sidecar was deleted",
        "267ebc60 resolve_publish_staging resumes the recorded staging"),
    "progress_unbound": Broken(
        "dispose-publish", "WriterExclusion",
        "#1393 review N3 (pre-merge): another existing --progress file let dispose run beside a held publish lock",
        "544bce4b require_bound_inventory (E_PROGRESS_UNBOUND)"),
    "reader_missing_control_reads_as_no_tombstone": Broken(
        "dispose-read", "ReaderRefusesTombstoned",
        "#1398 review N1 (pre-merge): one false collection_exists answer served a retiring build",
        "536626c7 _refuse_tombstoned refuses control_missing"),
    "retired_rerun_skips_audit": Broken(
        "dispose-publish", "RetiredAuditConverges",
        "#1398 review N3 (pre-merge): a run stopped after S5 left no retired audit line; the rerun added none",
        "536626c7 _record_retired_once on the already-retired rerun"),
    "done_claim_ignores_control_snapshots": Broken(
        "dispose-publish", "DoneReportTruthful",
        "#1408 (on main, 1335a9f7 upgrade rehearsal V14): DONE said no snapshot remained while control "
        "snapshots stayed",
        "98c67227 DONE re-lists data and control snapshots on every peer"),
}


def spec(cfg: Config) -> Spec[State]:
    goals = recoverable(cfg)
    return Spec(
        name=cfg.name + ("" if not cfg.broken else " +" + ",".join(sorted(cfg.broken))),
        initial=(initial(cfg),),
        successors=lambda s: successors(cfg, s),
        invariants={k: v for k, v in INVARIANTS.items() if k not in cfg.skip},
        quiescent=quiescent,
        transition_invariants={k: v for k, v in TRANSITIONS.items() if k not in cfg.skip},
        recoverable={k: v for k, v in goals.items() if k not in cfg.skip},
        witnesses={k: WITNESSES[k] for k in cfg.witnesses},
        max_states=cfg.max_states,
    )


def broken_config(flag: str) -> Config:
    from dataclasses import replace

    b = BROKEN[flag]
    base = CONFIGS[b.config]
    return replace(base, broken=frozenset({flag}) | b.extra)
