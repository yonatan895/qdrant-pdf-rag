"""The scheduled site evaluation's night (eval.site_night): state derived from append-only files,
the stop rules, the rehearsal, the allow-list. Fakes stand at the three seams only: the identity
reading, the question generator and the agent process; the files, the stop rules and the records
are the module's own."""

from __future__ import annotations

import dataclasses
import functools
import hashlib
import json
import math
import os
import shutil
import stat
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from mainframe_rag.eval import site_night as sn

CANARY = "CANARY-SITE-EVAL-TEXT-5d1e"
DAY = 1440
BASE_MINUTE = 29_000_000  # a scheduled minute in 2025; nights are days after it


@pytest.fixture(autouse=True)
def _no_disk_sync() -> Iterator[None]:
    """Kills here are raised exceptions, not power loss: a sync per write only costs time. Its
    own patch, so a test's monkeypatch.undo() between kills does not bring the sync back."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(os, "fsync", lambda _fd: None)
        yield


def job(day: int, minute_of_day: int = 90) -> str:
    return f"rag-site-eval-{BASE_MINUTE + day * DAY + minute_of_day}"


def _u(*parts: object) -> float:
    return int(hashlib.sha256("|".join(map(str, parts)).encode()).hexdigest()[:8], 16) / 0xFFFFFFFF


class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds

    def at_job(self, name: str, late_s: float = 0.0) -> None:
        minute = sn.scheduled_minute(name)
        self.t = (minute * 60 if minute is not None else self.t) + late_s


@dataclass
class World:
    """Everything the three fakes share: the model's call count, faults, the clock."""

    clock: Clock = field(default_factory=Clock)
    release: str = "r1"
    build: str = "build-a"
    model_down: bool = False
    servable: bool = True
    kept_rate: float = 0.6
    gold_all_errors: bool = False
    gen_fail: set[int] = field(default_factory=set)   # generator call numbers that fail
    gen_calls: int = 0
    corpus: int = 100_000                             # passages in the sample order
    unlisted: bool = False
    agent_dead: bool = False
    wrong_settings: bool = False
    error_asks: set[int] = field(default_factory=set)
    build_changes_at: int | None = None
    asks: int = 0
    real_calls: int = 0
    settings: tuple[str, ...] = ("ANSWER_HIT_LIMIT=16", "QDRANT_API_KEY")
    bad_seeds: set[int] = field(default_factory=set)  # sample orders that keep no row
    poison: set[int] = field(default_factory=set)     # positions whose calls always fail
    gen_fails: Any = None                             # predicate on the generator call number
    ask_fails: Any = None                             # predicate on the answer number
    ask_s: float = 12.0                               # seconds one answer takes
    ask_calls: int = 3                                # model calls one ok answer makes
    start_calls: int = 0                              # model calls one agent start makes
    positions: bool | None = True                     # the generation stores reading positions
    # Every call the fakes make: (start, end, failed, step), the arrival-recording endpoint.
    log: list[tuple[float, float, bool, str]] = field(default_factory=list)


class FakeIdentity:
    def __init__(self, world: World) -> None:
        self.w = world

    def read(self) -> sn.Identity:
        if self.w.model_down:
            raise sn.Unreachable
        if self.w.unlisted:
            raise sn.ModelNotListed
        if not self.w.servable:
            return sn.Identity(servable=False)
        return sn.Identity(servable=True, release=self.w.release, build=self.w.build,
                           model="m1", settings=self.w.settings)

    def build(self) -> str | None:
        return self.w.build

    def positions(self) -> bool | None:
        return self.w.positions


class GenFailed(Exception):
    """A failed generator call (the real model raises gold_candidates.ModelCallError)."""


class FakeGenerator:
    def __init__(self, world: World) -> None:
        self.w = world

    def _call(self, gate: sn.CallGate, position: int) -> bool:
        """One generator call through the night's gate, as the real generator's model makes it."""
        def call() -> bool:
            start = self.w.clock.t
            self.w.gen_calls += 1
            self.w.real_calls += 1
            self.w.clock.t += 6
            ok = (not self.w.gold_all_errors and self.w.gen_calls not in self.w.gen_fail
                  and position not in self.w.poison
                  and not (self.w.gen_fails is not None and self.w.gen_fails(self.w.gen_calls)))
            self.w.log.append((start, self.w.clock.t, not ok, "gold"))
            if not ok:
                raise GenFailed
            return True

        try:
            return bool(gate.call(call, 1))
        except GenFailed:
            return False

    def part(self, *, seed: int, positions: Any, want: int | None, seen: set[str],
             gate: sn.CallGate) -> sn.GoldPart:
        if self.w.model_down:
            raise sn.Unreachable
        rows: list[dict[str, Any]] = []
        asked: list[int] = []
        failed: list[int] = []
        stopped = None
        chosen = [p for p in positions if p < self.w.corpus]
        try:
            for i in chosen:
                if want is not None and len(rows) >= want:
                    break
                ok = self._call(gate, i) and self._call(gate, i)
                asked.append(i)
                if not ok:
                    failed.append(i)
                    continue
                if seed in self.w.bad_seeds or _u("keep", seed, i) >= self.w.kept_rate:
                    continue
                rows.append({
                    "id": "GEN-" + hashlib.sha256(f"{seed}-{i}".encode()).hexdigest()[:12],
                    "query": f"question {i} {CANARY}", "query_class": "diagnostic",
                    "expected_behavior": "answer", "expected_doc_ids": ["DOC"],
                    "gold_chunk_ids": [f"chunk-{seed}-{i}"], "status": "candidate",
                    "source": "generated", "lexical_overlap": round(_u("ov", i), 3)})
        except sn.GateStop as stop:
            stopped = stop.reason
        dropped = {"model_error": len(failed), "not_answerable": len(asked) - len(failed) - len(rows)}
        manifest = {"seed": seed, "rules_version": "v1", "counts": {
            "sampled": len(asked), "kept": len(rows), "dropped": dropped}}
        return sn.GoldPart(rows=rows, manifest=manifest, asked=asked, failed=failed,
                           exhausted=stopped is None and len(asked) == len(chosen) < len(list(positions)),
                           stopped=stopped)


class FakeAgent:
    def __init__(self, world: World, run: str) -> None:
        self.w = world
        self.run = run
        self.settings = (("UNEXPECTED=1",) if world.wrong_settings else world.settings)
        self.stopped = False

    def ask(self, row: dict[str, Any]) -> dict[str, Any]:
        self.w.asks += 1
        start = self.w.clock.t
        self.w.clock.t += self.w.ask_s
        if self.w.build_changes_at == self.w.asks:
            self.w.build = "build-b"
        failed = self.w.asks in self.w.error_asks or (
            self.w.ask_fails is not None and self.w.ask_fails(self.w.asks))
        self.w.log.append((start, self.w.clock.t, failed, "ask"))
        if failed:
            self.w.real_calls += 1
            return {"error": "upstream_error", "seconds": 1.0, "answer": CANARY}
        self.w.real_calls += self.w.ask_calls
        rid = row["id"]
        flaky = _u("flaky", rid) < 0.1
        cited = _u("flip", rid, self.run) < 0.5 if flaky else _u("base", rid) < 0.6
        return {"verdict": "pass" if cited else "fail", "gold_packed": cited or _u("p", rid) < 0.3,
                "gold_cited": cited, "refused": (not cited) and _u("r", rid) < 0.2,
                "finish": "length" if _u("len", rid) < 0.05 else "stop",
                "state": "accepted" if cited else "unverified_draft",
                "prompt_tokens": 9000 + int(1000 * _u("tok", rid)), "completion_tokens": 600,
                "reasoning_tokens": 0, "seconds": 11.5,
                "answer": f"an answer {CANARY}", "excerpt": CANARY, "query": row["query"]}

    def stop(self) -> None:
        self.stopped = True


class FakeAgents:
    def __init__(self, world: World) -> None:
        self.w = world
        self.started: list[str] = []

    def start(self, run: str) -> FakeAgent | None:
        self.started.append(run)
        if self.w.start_calls:           # the start-up prompt count (LLM_TOKEN_COUNT_SOURCE=auto)
            start = self.w.clock.t
            self.w.clock.t += 0.1
            self.w.real_calls += self.w.start_calls
            self.w.log.append((start, self.w.clock.t, False, "start"))
        if self.w.agent_dead:
            return None
        return FakeAgent(self.w, run)


PLAN = sn.Plan(rows=48, window_minutes=240, max_calls=5000, pause_s=1.0, unit_calls=3,
               passage_calls=2)
# The fake clock's seconds for one generated part: two calls of 6 s per passage, a pause each.
PART_S = sn.PART_PASSAGES * 2 * (6 + PLAN.pause_s)


def sim_batch(world: World) -> Any:
    """A batch of answers on the fake clock: every call of the batch arrives at the batch's
    start, each in its own slot (its answer, then its pause), and the batch ends with its
    slowest slot. Calls run one after another, so the fakes need no lock."""
    def run_batch(calls: list[Any]) -> list[Any]:
        start, ends, out = world.clock.t, [], []
        for call in calls:
            world.clock.t = start
            out.append(call())
            ends.append(world.clock.t)
        world.clock.t = max(ends)
        return out
    return run_batch


def night(root: Path, world: World, name: str, plan: sn.Plan = PLAN) -> sn.Night:
    return sn.Night(root=root, job=name, plan=plan, identity=FakeIdentity(world),
                    generator=FakeGenerator(world), agents=FakeAgents(world),
                    now=world.clock.now, sleep=world.clock.sleep, batch=sim_batch(world))


def run(root: Path, world: World, name: str, plan: sn.Plan = PLAN, late_s: float = 0.0) -> int:
    world.clock.at_job(name, late_s)
    return night(root, world, name, plan).run()


def nights(root: Path) -> list[dict[str, Any]]:
    return [r for r in sn.read_lines(root / sn.LEDGER)[0] if r.get("kind") == "night"]


def last(root: Path) -> dict[str, Any]:
    return nights(root)[-1]


def comparisons(root: Path) -> list[dict[str, Any]]:
    return [r for r in sn.read_lines(root / sn.LEDGER)[0]
            if r.get("kind") == "comparison" and r.get("state") != "open"]


def rehearsed(root: Path, world: World, day: int = 0) -> None:
    assert run(root, world, job(day)) == 0
    assert (last(root)["state"], last(root)["reason"]) == ("ran", "rehearsed")


def text_files(root: Path) -> list[Path]:
    return [p for p in root.rglob("*") if p.is_file() and "gold" not in p.parts]


def measured(calls: list[tuple[float, float, bool, str]]) -> tuple[int, int]:
    """(most calls in flight at any call's start, most failed calls in a row) over calls as the
    arrival-recording endpoint saw them. Calls that started at the same instant may have run in
    any order: their failures are counted both at the end of the run before them and at the
    start of the run after them, so the count is the worst order's."""
    flight = max((sum(1 for s2, e2, _, _ in calls if s2 <= s < e2) for s, _, _, _ in calls), default=0)
    groups: dict[float, list[bool]] = {}
    for start, _, failed, _ in calls:
        groups.setdefault(start, []).append(failed)
    run = most = 0
    for start in sorted(groups):
        failures = sum(groups[start])
        if failures == len(groups[start]):
            run += failures
        else:
            most = max(most, run + failures)
            run = failures
        most = max(most, run)
    return flight, most


# ---- the ordinary path --------------------------------------------------------------------

def test_first_night_rehearses_then_a_comparison_completes_then_nights_idle(tmp_path: Path) -> None:
    world = World()
    rehearsed(tmp_path, world, 0)
    first = last(tmp_path)
    assert first["units"] == "4/4" and first["kept"] == 2 and first["calls"] <= 40 + 12
    assert run(tmp_path, world, job(1)) == 0
    assert (last(tmp_path)["state"], last(tmp_path)["reason"]) == ("ran", "complete")
    assert last(tmp_path)["units"] == "96/96"
    [closed] = comparisons(tmp_path)
    assert (closed["state"], closed["reason"], closed["rows"]) == ("closed", "complete", 48)
    assert closed["gold"] == "generated, unreviewed"
    assert closed["differ"]["gold_cited"] >= 1 and closed["resolution"] is not None
    assert set(closed["bands"]) == {"low", "medium", "high"}
    # Later nights spend nothing and exit 0.
    calls = world.real_calls
    assert run(tmp_path, world, job(2)) == 0
    assert (last(tmp_path)["state"], last(tmp_path)["reason"]) == ("idle", "idle_no_arm")
    assert world.real_calls == calls


def test_every_finished_night_run_twice_changes_no_byte(tmp_path: Path) -> None:
    world = World()
    for day in range(3):
        code = run(tmp_path, world, job(day))
        before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
        calls = world.real_calls
        assert run(tmp_path, world, job(day)) == code
        after = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
        assert after == before and world.real_calls == calls


# ---- kills --------------------------------------------------------------------------------

class Kill(BaseException):
    """A killed pod: nothing after it runs and nothing is cleaned up."""


def _arm_kill(monkeypatch: pytest.MonkeyPatch, at: int) -> list[int]:
    """Kill the process at the at-th write to the claim (counting from 1), before it lands."""
    count = [0]
    real_append, real_gold = sn.append_line, sn.write_gold

    def guard() -> None:
        count[0] += 1
        if count[0] == at:
            raise Kill

    def append(path: Path, record: dict[str, Any]) -> None:
        guard()
        real_append(path, record)

    def gold(path: Path, data: bytes) -> None:
        guard()
        real_gold(path, data)

    monkeypatch.setattr(sn, "append_line", append)
    monkeypatch.setattr(sn, "write_gold", gold)
    return count


def _arm_kill_when(monkeypatch: pytest.MonkeyPatch, chosen: Any) -> list[int]:
    """Count the writes and record (as [count, index]) the first one whose path chosen picks."""
    count = [0, 0]
    real_append, real_gold = sn.append_line, sn.write_gold

    def note(path: Path) -> None:
        count[0] += 1
        if not count[1] and chosen(path):
            count[1] = count[0]

    def append(path: Path, record: dict[str, Any]) -> None:
        note(path)
        real_append(path, record)

    def gold(path: Path, data: bytes) -> None:
        note(path)
        real_gold(path, data)

    monkeypatch.setattr(sn, "append_line", append)
    monkeypatch.setattr(sn, "write_gold", gold)
    return count


def _closing(root: Path) -> list[dict[str, Any]]:
    return [{k: v for k, v in c.items() if k != "night"} for c in comparisons(root)]


# A small plan for the kill harnesses: every write of a whole night is killed in turn.
SMALL = sn.Plan(rows=6, window_minutes=240, max_calls=5000, pause_s=1.0, unit_calls=3,
                passage_calls=2)


@pytest.mark.parametrize("width", [1, 2, 4])
def test_a_kill_at_every_write_then_the_same_night_closes_with_the_same_numbers(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, width: int) -> None:
    plan = sn.Plan(**{**SMALL.__dict__, "concurrency": width})
    seed_root = tmp_path / "seed"
    rehearsed(seed_root, World(), 0)
    clean = tmp_path / "clean"
    shutil.copytree(seed_root, clean)
    counter = _arm_kill(monkeypatch, at=10**9)
    assert run(clean, World(), job(1), plan) == 0
    writes = counter[0]
    expected = _closing(clean)
    assert writes > 40 and expected
    monkeypatch.undo()
    for at in range(1, writes + 1):
        root = tmp_path / f"k{at}"
        shutil.copytree(seed_root, root)
        world = World()
        _arm_kill(monkeypatch, at)
        with pytest.raises(Kill):
            run(root, world, job(1), plan)
        monkeypatch.undo()
        world.asks = 0
        assert run(root, world, job(1), plan) == 0, at   # the replacement pod, same Job, same window
        if last(root)["reason"] == "endpoint_pressure":
            # Killed between a batch's charge and its settlement: its answers count as failed,
            # and at width >= the stop that ends the night; the next one finishes the same.
            assert width >= plan.stop_after_failures, at
            assert run(root, world, job(2), plan) == 0, at
        assert _closing(root) == expected, at
        assert last(root)["reason"] == "complete", at
        shutil.rmtree(root)


def test_a_lost_night_is_marked_interrupted_by_the_next(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = World()
    rehearsed(tmp_path, world)
    _arm_kill(monkeypatch, at=30)
    with pytest.raises(Kill):
        run(tmp_path, world, job(1))
    monkeypatch.undo()
    assert run(tmp_path, world, job(2)) == 0
    states = {(r["night"], r["state"], r["reason"]) for r in nights(tmp_path)}
    assert (job(1), "failed", "interrupted") in states
    assert last(tmp_path)["night"] == job(2)


def _binding_scenario(root: Path, phase: str) -> tuple[World, sn.Plan]:
    """A rehearsed claim and a night whose ceiling binds in question generation or in asking,
    with a third of the calls of that step failing."""
    world = World()
    rehearsed(root, world)
    if phase == "asking":     # the questions are on file and the comparison open: it only asks
        world.agent_dead = True
        assert run(root, world, job(1), sn.Plan(**{**SMALL.__dict__, "rows": 12})) == 3
        assert last(root)["reason"] == "agent_not_started"
        world.agent_dead = False
    world.gen_calls = world.asks = 0
    if phase == "gold":
        world.gen_fails = lambda n: n % 3 == 0
    else:
        world.ask_fails = lambda n: n % 3 == 0
    return world, sn.Plan(**{**SMALL.__dict__, "rows": 12, "max_calls": 50})


def _arm_kill_charged(monkeypatch: pytest.MonkeyPatch, at: int) -> list[int]:
    """Kill at the at-th write the worst way for the limits: a settlement before it lands (the
    calls were made, their outcome is lost), any other write after it lands (a charge with no
    call, a unit with no settlement after it)."""
    count = [0]
    real_append, real_gold = sn.append_line, sn.write_gold

    def append(path: Path, record: dict[str, Any]) -> None:
        count[0] += 1
        if count[0] != at:
            return real_append(path, record)
        if record.get("kind") != "settle":
            real_append(path, record)
        raise Kill

    def gold(path: Path, data: bytes) -> None:
        count[0] += 1
        real_gold(path, data)
        if count[0] == at:
            raise Kill

    monkeypatch.setattr(sn, "append_line", append)
    monkeypatch.setattr(sn, "write_gold", gold)
    return count


@pytest.mark.parametrize("phase", ["gold", "asking"])
@pytest.mark.parametrize("width", [1, 2, 4])
def test_a_kill_at_every_write_keeps_the_ceiling_the_stop_and_the_width_at_every_key_value(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str, width: int) -> None:
    """At a binding ceiling, a pod killed at each write of the night and replaced: over both
    pods of the night the calls the endpoint saw never
    exceed the ceiling, never more were in flight than the key, never more failed in a row
    than the key. Each call is charged before it starts, so a kill can only lose a charged
    call; the calls made again after a kill are at most one part (generation) or one batch."""
    stop = 3
    seed = tmp_path / "seed"
    world, base = _binding_scenario(seed, phase)
    plan = sn.Plan(**{**base.__dict__, "concurrency": width, "stop_after_failures": stop})
    state = {k: v for k, v in world.__dict__.items() if k != "log"}
    name = job(2)
    clean = tmp_path / "clean"
    shutil.copytree(seed, clean)
    counter = _arm_kill_charged(monkeypatch, 10**9)
    w = World(**{**state, "clock": Clock(), "log": []})
    run(clean, w, name, plan)
    monkeypatch.undo()
    writes, uninterrupted = counter[0], w.real_calls - state["real_calls"]
    assert writes > 20 and last(clean)["reason"] in ("call_ceiling", "endpoint_pressure")
    again = 0
    for at in range(1, writes + 1):
        root = tmp_path / f"k{at}"
        shutil.copytree(seed, root)
        w = World(**{**state, "clock": Clock(), "log": []})
        _arm_kill_charged(monkeypatch, at)
        with pytest.raises(Kill):
            run(root, w, name, plan)
        monkeypatch.undo()
        killed_at = w.clock.t
        night(root, w, name, plan).run()            # the replacement pod: same Job, later, same window
        made = w.real_calls - state["real_calls"]
        flight, in_row = measured(w.log)
        assert made <= plan.max_calls, (at, made)
        assert flight <= width and in_row <= stop, (at, flight, in_row)
        assert last(root)["calls"] <= plan.max_calls, at
        _one_terminal_per_night_and_no_duplicate_unit(root)
        again = max(again, made - uninterrupted)
        assert killed_at <= w.clock.t
        shutil.rmtree(root)
    bound = sn.PART_PASSAGES * plan.passage_calls if phase == "gold" else width * plan.unit_calls
    assert again <= bound


def test_a_night_ends_interrupted_after_its_pods_started_max_pod_starts_times(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The Job ignores disruptions, so the night bounds its own pods: each killed one, then
    one more start ends it failed / interrupted with no call, and the next night is ordinary."""
    world = World()
    rehearsed(tmp_path, world)
    world.clock.at_job(job(1))
    for _ in range(sn.MAX_POD_STARTS):
        _arm_kill(monkeypatch, at=12)                   # each pod killed in its generation
        with pytest.raises(Kill):
            night(tmp_path, world, job(1)).run()
        monkeypatch.undo()
    calls = world.real_calls
    assert night(tmp_path, world, job(1)).run() == 3
    record = last(tmp_path)
    assert (record["state"], record["reason"], record["starts"]) == (
        "failed", "interrupted", sn.MAX_POD_STARTS + 1)
    assert world.real_calls == calls
    _until_complete(tmp_path, world, 2)


def _arm_kill_mode(monkeypatch: pytest.MonkeyPatch, at: int, mode: str) -> list[int]:
    """Kill at the at-th write: before it lands, torn (half its bytes written), or after it."""
    count = [0]
    real_append, real_gold = sn.append_line, sn.write_gold

    def append(path: Path, record: dict[str, Any]) -> None:
        count[0] += 1
        if count[0] != at:
            return real_append(path, record)
        if mode == "torn":
            line = json.dumps(record, sort_keys=True).encode()
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "ab") as fh:
                fh.write(line[: len(line) // 2])
        elif mode == "after":
            real_append(path, record)
        raise Kill

    def gold(path: Path, data: bytes) -> None:
        count[0] += 1
        if count[0] != at:
            return real_gold(path, data)
        if mode == "torn":
            real_gold(path, data[: len(data) // 2])
        elif mode == "after":
            real_gold(path, data)
        raise Kill

    monkeypatch.setattr(sn, "append_line", append)
    monkeypatch.setattr(sn, "write_gold", gold)
    return count


def _void_scenario(kind: str, root: Path) -> tuple[World, str, sn.Plan]:
    """A seeded claim and the night that closes its comparison void for `kind`."""
    world = World()
    rehearsed(root, world)
    if kind == "gold_too_small":
        world.kept_rate = 0.05
        assert run(root, world, job(1), SMALL) == 3
        return world, job(2), SMALL              # the second void: the wait starts after it
    if kind == "corpus_changed":
        world.asks, world.build_changes_at = 0, 10
        return world, job(1), SMALL
    plan = sn.Plan(**{**SMALL.__dict__, "max_calls": 30})
    run(root, world, job(1), plan)              # the comparison stays open: ceiling
    assert last(root)["reason"] == "call_ceiling"
    world.release = "r2"                        # identity_changed, then the new release's rehearsal
    return world, job(2), SMALL


def _one_terminal_per_night_and_no_duplicate_unit(root: Path) -> None:
    ended = [n["night"] for n in nights(root)]
    assert len(ended) == len(set(ended)), ended
    for path in (root / "nights").glob("*/units.jsonl"):
        keys = [(u["row"], u["run"], u["comparison"]) for u in sn.read_lines(path)[0]]
        assert len(keys) == len(set(keys)), path


@pytest.mark.parametrize("kind", ["gold_too_small", "corpus_changed", "identity_changed"])
@pytest.mark.parametrize("mode", ["before", "torn", "after"])
def test_a_kill_at_the_last_writes_of_a_void_close_then_the_same_night_closes_the_same(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, mode: str) -> None:
    seed = tmp_path / "seed"
    world, name, plan = _void_scenario(kind, seed)
    world_state = dict(world.__dict__)
    clean = tmp_path / "clean"
    shutil.copytree(seed, clean)
    counter = _arm_kill_mode(monkeypatch, 10**9, "before")
    expected_code = run(clean, World(**{**world_state, "clock": Clock()}), name, plan)
    monkeypatch.undo()
    writes, expected = counter[0], _closing(clean)
    expected_last = {k: last(clean)[k] for k in ("state", "reason")}
    for at in range(max(1, writes - 6), writes + 1):
        root = tmp_path / f"{mode}{at}"
        shutil.copytree(seed, root)
        w = World(**{**world_state, "clock": Clock()})
        _arm_kill_mode(monkeypatch, at, mode)
        with pytest.raises(Kill):
            run(root, w, name, plan)
        monkeypatch.undo()
        w.asks = 0
        assert run(root, w, name, plan) == expected_code, at
        _one_terminal_per_night_and_no_duplicate_unit(root)
        first = [c for c in _closing(root) if c["comparison"] == expected[0]["comparison"]]
        assert [c["state"] for c in first] == ["void"], at          # closed once
        if kind == "corpus_changed" and first[0]["reason"] == "identity_changed":
            # Killed before the close landed: the replacement pod reads the new build first,
            # so the same comparison closes void as a changed identity, and a new one runs.
            continue
        assert _closing(root) == expected, at
        assert {k: last(root)[k] for k in ("state", "reason")} == expected_last, at


# ---- each closed reason, then an ordinary night -----------------------------------------------

def _until_complete(root: Path, world: World, start_day: int, limit: int = 4) -> None:
    for day in range(start_day, start_day + limit):
        run(root, world, job(day))
        if last(root)["reason"] == "complete":
            return
    raise AssertionError(f"no complete night: {[(n['state'], n['reason']) for n in nights(root)]}")


@pytest.mark.parametrize(("fault", "expected", "code"), [
    ("model_down", ("failed", "model_unreachable"), 3),
    ("unlisted", ("failed", "model_not_listed"), 3),
    ("not_servable", ("skipped", "corpus_not_servable"), 3),
    ("agent_dead", ("failed", "agent_not_started"), 3),
    ("wrong_settings", ("failed", "config_mismatch"), 3),
    ("pressure", ("ran", "endpoint_pressure"), 0),
    ("gold_errors", ("ran", "endpoint_pressure"), 0),
    ("corpus_changed", ("ran", "corpus_changed"), 0),
    ("window", ("ran", "window_closed"), 0),
    ("ceiling", ("ran", "call_ceiling"), 0),
])
def test_each_stop_reason_is_followed_by_an_ordinary_night(tmp_path: Path, fault: str,
                                                          expected: tuple[str, str], code: int) -> None:
    world = World()
    rehearsed(tmp_path, world)
    plan = PLAN
    if fault == "model_down":
        world.model_down = True
    elif fault == "unlisted":
        world.unlisted = True
    elif fault == "not_servable":
        world.servable = False
    elif fault == "agent_dead":
        world.agent_dead = True
    elif fault == "wrong_settings":
        world.wrong_settings = True
    elif fault == "pressure":
        world.asks, world.error_asks = 0, {5, 6, 7}
    elif fault == "gold_errors":
        world.gold_all_errors = True
    elif fault == "corpus_changed":
        world.asks, world.build_changes_at = 0, 10
    elif fault == "window":
        plan = sn.Plan(**{**PLAN.__dict__, "window_minutes": 30})
    elif fault == "ceiling":
        plan = sn.Plan(**{**PLAN.__dict__, "max_calls": 200})
    assert run(tmp_path, world, job(1), plan) == code
    assert (last(tmp_path)["state"], last(tmp_path)["reason"]) == expected
    if fault == "pressure":
        assert last(tmp_path)["errors"] == {"upstream_error": 3}
    if fault == "corpus_changed":
        assert comparisons(tmp_path)[-1]["reason"] == "corpus_changed"
    world.model_down = world.agent_dead = world.wrong_settings = world.gold_all_errors = False
    world.unlisted = False
    world.servable, world.error_asks, world.build_changes_at = True, set(), None
    _until_complete(tmp_path, world, 2)


def test_a_failed_call_is_a_unit_never_asked_again(tmp_path: Path) -> None:
    world = World()
    rehearsed(tmp_path, world)
    world.asks, world.error_asks = 0, {4}
    run(tmp_path, world, job(1))
    units = sn.read_lines(tmp_path / "nights" / job(1) / "units.jsonl")[0]
    errors = [u for u in units if u["error"] is not None]
    assert len(errors) == 1 and errors[0]["verdict"] is None and errors[0]["gold_cited"] is None
    keys = [(u["row"], u["run"]) for u in units]
    assert len(keys) == len(set(keys))
    assert comparisons(tmp_path)[-1]["errors"]["base-1"] == 1


def _new_path_scenario(kind: str, root: Path) -> tuple[World, str]:
    """A seeded claim and the night whose writes walk one of the paths this round added."""
    world = World()
    rehearsed(root, world)
    if kind in ("probe", "wait"):
        world.kept_rate = 0.0
        last_day = 2 if kind == "wait" else 2 + sn.IDLE_NIGHTS_BEFORE_PROBE
        _days(root, world, range(1, last_day + 1), SMALL)
        return world, job(last_day + 1)
    if kind == "pressure_part":
        world.gen_fail = {world.gen_calls + n for n in (1, 2, 3)}
        return world, job(1)
    return world, job(1)                                  # refuse


def _act(kind: str, root: Path, world: World, name: str) -> int:
    if kind == "refuse":
        world.clock.at_job(name)
        return night(root, world, name, SMALL).refuse("failed", "config_mismatch")
    return run(root, world, name, SMALL)


@pytest.mark.parametrize("kind", ["probe", "wait", "pressure_part", "refuse"])
@pytest.mark.parametrize("mode", ["before", "torn", "after"])
def test_a_kill_at_every_write_of_a_probe_a_wait_a_pressure_part_or_a_refusal(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, mode: str) -> None:
    """The probe's open and close, a waiting night, a generation part settled under endpoint
    pressure and a refused configuration: killed at each write, the same night run again
    ends as the uninterrupted one did, with one terminal record and no duplicate unit."""
    seed = tmp_path / "seed"
    world, name = _new_path_scenario(kind, seed)
    state = dict(world.__dict__)
    clean = tmp_path / "clean"
    shutil.copytree(seed, clean)
    counter = _arm_kill_mode(monkeypatch, 10**9, "before")
    code = _act(kind, clean, World(**{**state, "clock": Clock()}), name)
    monkeypatch.undo()
    writes, expected = counter[0], _closing(clean)
    ended = {k: last(clean)[k] for k in ("state", "reason")}
    assert ended == {"probe": {"state": "skipped", "reason": "gold_too_small"},
                     "wait": {"state": "idle", "reason": "idle_gold_too_small"},
                     "pressure_part": {"state": "ran", "reason": "endpoint_pressure"},
                     "refuse": {"state": "failed", "reason": "config_mismatch"}}[kind]
    if kind == "probe":
        assert any(r.get("probe") for r in sn.read_lines(clean / sn.LEDGER)[0])
    for at in range(1, writes + 1):
        root = tmp_path / f"{mode}{at}"
        shutil.copytree(seed, root)
        w = World(**{**state, "clock": Clock()})
        _arm_kill_mode(monkeypatch, at, mode)
        with pytest.raises(Kill):
            _act(kind, root, w, name)
        monkeypatch.undo()
        w.asks, w.gen_calls = 0, state["gen_calls"]     # the replacement pod meets the same faults
        got = _act(kind, root, w, name)
        _one_terminal_per_night_and_no_duplicate_unit(root)
        if kind == "probe" and (last(root)["state"], last(root)["reason"]) == ("ran", "call_ceiling"):
            # Killed between a part's charge and its settlement: the lost part's calls count
            # against the probe's own bound, which runs out before 20 passages are answered.
            # Void either way, and the wait starts over as after the uninterrupted night.
            assert got == 0, at
            [closed] = [c for c in comparisons(root) if c.get("probe")]
            assert (closed["state"], closed["reason"]) == ("void", "call_ceiling"), at
            assert run(root, w, job(sn.IDLE_NIGHTS_BEFORE_PROBE + 4), SMALL) == 0
            assert last(root)["reason"] == "idle_gold_too_small", at
            continue
        assert got == code, at
        assert _closing(root) == expected, at
        assert {k: last(root)[k] for k in ("state", "reason")} == ended, at


def _days(root: Path, world: World, days: range, plan: sn.Plan = PLAN) -> list[tuple[int, str, str]]:
    out = []
    for day in days:
        code = run(root, world, job(day), plan)
        out.append((code, last(root)["state"], last(root)["reason"]))
    return out


def test_gold_too_small_twice_then_nights_wait_idle_and_spend_nothing_until_a_probe(
        tmp_path: Path) -> None:
    world = World()
    rehearsed(tmp_path, world)
    world.kept_rate = 0.05     # answered, and too few usable: 576 answered passages keep ~29 of 48
    assert _days(tmp_path, world, range(1, 3)) == [(3, "skipped", "gold_too_small")] * 2
    voided = comparisons(tmp_path)
    assert [c["reason"] for c in voided] == ["gold_too_small"] * 2
    assert all(c["answered"] >= PLAN.passage_budget and c["kept"] < PLAN.rows for c in voided)
    calls = world.real_calls
    waiting = _days(tmp_path, world, range(3, 3 + sn.IDLE_NIGHTS_BEFORE_PROBE))
    assert waiting == [(0, "idle", "idle_gold_too_small")] * sn.IDLE_NIGHTS_BEFORE_PROBE
    assert world.real_calls == calls
    assert [n.get("waited") for n in nights(tmp_path)[-sn.IDLE_NIGHTS_BEFORE_PROBE:]] == list(
        range(1, sn.IDLE_NIGHTS_BEFORE_PROBE + 1))
    # The probe: one bounded comparison. The model still keeps nothing: closed too small
    # after PROBE_PASSAGES answered passages, then the wait starts again.
    world.kept_rate = 0.0
    day = 3 + sn.IDLE_NIGHTS_BEFORE_PROBE
    assert _days(tmp_path, world, range(day, day + 1)) == [(3, "skipped", "gold_too_small")]
    probe = comparisons(tmp_path)[-1]
    assert (probe["reason"], probe["answered"], probe["kept"]) == ("gold_too_small", sn.PROBE_PASSAGES, 0)
    assert world.real_calls - calls <= sn.PROBE_PASSAGES * PLAN.passage_calls
    assert _days(tmp_path, world, range(day + 1, day + 2)) == [(0, "idle", "idle_gold_too_small")]
    world.kept_rate, world.build = 0.6, "build-c"   # a new identity opens a comparison at once
    _until_complete(tmp_path, world, day + 2)


def test_a_model_that_writes_unusable_questions_recovers_without_a_person(tmp_path: Path) -> None:
    """Bad nights, the wait, then a healthy model: the probe becomes a comparison that completes."""
    world = World()
    rehearsed(tmp_path, world)
    world.kept_rate = 0.0
    _days(tmp_path, world, range(1, 3 + sn.IDLE_NIGHTS_BEFORE_PROBE))
    assert last(tmp_path)["reason"] == "idle_gold_too_small"
    world.kept_rate = 0.6
    day = 3 + sn.IDLE_NIGHTS_BEFORE_PROBE
    assert run(tmp_path, world, job(day)) == 0
    assert (last(tmp_path)["state"], last(tmp_path)["reason"]) == ("ran", "complete")
    closed = comparisons(tmp_path)[-1]
    assert (closed["state"], closed["reason"], closed["rows"]) == ("closed", "complete", PLAN.rows)
    assert run(tmp_path, world, job(day + 1)) == 0
    assert last(tmp_path)["reason"] == "idle_no_arm"


def test_failed_generator_calls_never_count_toward_a_comparison_being_too_small(tmp_path: Path) -> None:
    """Two thirds of the generator's calls fail (never three in a row): every passage fails,
    so nothing is answered; nights end at the ceiling, no comparison is voided, and the same
    comparison completes once the model is healthy."""
    world = World()
    rehearsed(tmp_path, world)
    plan = sn.Plan(**{**PLAN.__dict__, "max_calls": 600})
    world.gen_fail = {n for n in range(world.gen_calls + 1, world.gen_calls + 20_000)
                      if (n - world.gen_calls) % 3}
    for code, state, reason in _days(tmp_path, world, range(1, 6), plan):
        assert (code, state, reason) == (0, "ran", "call_ceiling")
        assert last(tmp_path)["answered"] == 0 and last(tmp_path)["rate"] is None
    assert not comparisons(tmp_path)
    assert last(tmp_path)["errors"]["model_error"] > 0
    world.gen_fail = set()
    _until_complete(tmp_path, world, 6, limit=6)
    assert [c["reason"] for c in comparisons(tmp_path)] == ["complete"]


@pytest.mark.parametrize("start_calls", [0, 1])
def test_three_failed_calls_in_a_row_end_the_night_across_the_two_runs(
        tmp_path: Path, start_calls: int) -> None:
    """The count of failed calls belongs to the night, not to one agent process: two failed
    answers at the end of base-1 and one at the start of base-2 end it, also when each agent
    start is charged its start-up count (a start is no evidence that the endpoint recovered)."""
    plan = dataclasses.replace(PLAN, **({"start_calls": start_calls} if start_calls else {}))
    world = World(start_calls=start_calls)
    rehearsed(tmp_path, world)
    world.asks, world.error_asks = 0, {PLAN.rows - 1, PLAN.rows, PLAN.rows + 1}
    assert run(tmp_path, world, job(1), plan) == 0
    assert (last(tmp_path)["reason"], last(tmp_path)["errors"]) == (
        "endpoint_pressure", {"upstream_error": 3})
    assert world.asks == PLAN.rows + 1
    assert not comparisons(tmp_path)    # the comparison stays open


def test_the_failed_calls_in_a_row_survive_a_kill_and_the_replacement_pods_agent_start(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Two failed answers, then the pod is killed before its next batch: the replacement pod
    restores the two, its agent start (charged its start-up count) does not clear them, and
    the next failed answer ends the night at the key."""
    plan = dataclasses.replace(PLAN, start_calls=1)
    world = World(start_calls=1)
    rehearsed(tmp_path, world)
    world.asks, world.error_asks = 0, {5, 6, 7}
    real_append = sn.append_line

    def append(path: Path, record: dict[str, Any]) -> None:
        if record.get("kind") == "charge" and record.get("step") == "ask" and world.asks == 6:
            raise Kill
        real_append(path, record)

    world.clock.at_job(job(1))
    monkeypatch.setattr(sn, "append_line", append)
    with pytest.raises(Kill):
        night(tmp_path, world, job(1), plan).run()
    monkeypatch.undo()
    assert night(tmp_path, world, job(1), plan).run() == 0
    assert (last(tmp_path)["reason"], last(tmp_path)["errors"]) == (
        "endpoint_pressure", {"upstream_error": 3})
    assert world.asks == 7


@pytest.mark.parametrize("stop", [1, 3, 5])
def test_failed_answers_in_a_row_end_the_night_at_the_key_two_at_a_time(tmp_path: Path, stop: int) -> None:
    """Two answers at a time: with f failed calls in a row, at most stop - f are in flight, so
    the night ends at exactly the key's count of failed calls and makes no other."""
    plan = sn.Plan(**{**PLAN.__dict__, "concurrency": 2, "stop_after_failures": stop})
    world = World()
    rehearsed(tmp_path, world)
    first = 11
    world.asks, world.error_asks = 0, set(range(first, first + 20))
    assert run(tmp_path, world, job(1), plan) == 0
    record = last(tmp_path)
    assert (record["reason"], record["errors"]) == ("endpoint_pressure", {"upstream_error": stop})
    assert world.asks == first + stop - 1           # a batch is never wider than the stop allows
    units = sn.read_lines(tmp_path / "nights" / job(1) / "units.jsonl")[0]
    assert len(units) == first - 1 + stop
    assert measured(world.log)[1] == stop


def test_two_answers_at_a_time_on_real_threads_close_the_comparison_as_one_at_a_time(
        tmp_path: Path) -> None:
    """Real threads at two: never more than two answers in flight, both slots used, and the
    comparison closes with the same numbers as the same nights one at a time."""
    import threading
    import time as real_time

    class Threaded(FakeAgents):
        def __init__(self, world: World) -> None:
            super().__init__(world)
            self.lock = threading.Lock()
            self.busy = 0
            self.most = 0

        def start(self, run: str) -> FakeAgent | None:
            agent = super().start(run)
            if agent is not None:
                inner = agent.ask

                def ask(row: dict[str, Any]) -> dict[str, Any]:
                    with self.lock:
                        self.busy += 1
                        self.most = max(self.most, self.busy)
                    real_time.sleep(0.01)
                    with self.lock:
                        self.busy -= 1
                        return inner(row)

                agent.ask = ask  # type: ignore[method-assign]
            return agent

    closings = {}
    for width in (1, 2):
        root = tmp_path / f"w{width}"
        world = World()
        plan = sn.Plan(**{**PLAN.__dict__, "concurrency": width, "pause_s": 0.0})
        agents = Threaded(world)
        for day in range(3):
            world.clock.at_job(job(day))
            sn.Night(root=root, job=job(day), plan=plan, identity=FakeIdentity(world),
                     generator=FakeGenerator(world), agents=agents, now=world.clock.now,
                     sleep=world.clock.sleep).run()
            if comparisons(root):
                break
        assert agents.most == width
        _one_terminal_per_night_and_no_duplicate_unit(root)
        closings[width] = [{k: v for k, v in c.items() if k not in ("night", "at")}
                           for c in comparisons(root)]
    assert closings[1] and closings[1] == closings[2]


@pytest.mark.parametrize("raw", [{"SITE_EVAL_CONCURRENCY": "0"}, {"SITE_EVAL_CONCURRENCY": "5"},
                                 {"SITE_EVAL_CONCURRENCY": "2.0"}, {"SITE_EVAL_STOP_AFTER_FAILURES": "0"},
                                 {"SITE_EVAL_STOP_AFTER_FAILURES": "11"}])
def test_the_two_load_keys_are_bounded(raw: dict[str, str]) -> None:
    from types import SimpleNamespace

    plain = SimpleNamespace(llm_stream=False, answer_select_enabled=True, request_max_concurrent=0)
    with pytest.raises(sn.PlanError):
        sn.plan_from_env(raw, plain)
    assert sn.plan_from_env({}, plain) == sn.Plan()
    got = sn.plan_from_env({"SITE_EVAL_CONCURRENCY": "4", "SITE_EVAL_STOP_AFTER_FAILURES": "10"}, plain)
    assert (got.concurrency, got.stop_after_failures) == (4, 10)


def test_more_answers_in_flight_than_the_agent_admits_is_refused() -> None:
    """The night's own agent would refuse an answer beyond REQUEST_MAX_CONCURRENT, and a
    refusal counts as a failed call: such a plan does not load (0 admits any number)."""
    from types import SimpleNamespace

    def settings(admitted: int) -> Any:
        return SimpleNamespace(llm_stream=False, answer_select_enabled=True,
                               request_max_concurrent=admitted)

    with pytest.raises(sn.PlanError):
        sn.plan_from_env({"SITE_EVAL_CONCURRENCY": "3"}, settings(2))
    assert sn.plan_from_env({"SITE_EVAL_CONCURRENCY": "2"}, settings(2)).concurrency == 2
    assert sn.plan_from_env({"SITE_EVAL_CONCURRENCY": "4"}, settings(0)).concurrency == 4


def test_the_receipt_and_the_page_tell_ran_failed_skipped_and_idle_apart(tmp_path: Path) -> None:
    world = World()
    rehearsed(tmp_path, world)
    _until_complete(tmp_path, world, 1)
    for day in range(2, 6):
        assert run(tmp_path, world, job(day)) == 0
    receipt = json.loads(sn.receipt(tmp_path))
    assert (receipt["state"], receipt["reason"]) == ("idle", "idle_no_arm")
    assert {k: receipt[f"{k}_nights"] for k in sn.STATES} == {
        "ran": 2, "failed": 0, "skipped": 0, "idle": 4}
    world.model_down = True
    assert run(tmp_path, world, job(6)) == 3
    world.model_down, world.servable = False, False
    assert run(tmp_path, world, job(7)) == 3
    receipt = json.loads(sn.receipt(tmp_path))
    assert {k: receipt[f"{k}_nights"] for k in sn.STATES} == {
        "ran": 2, "failed": 1, "skipped": 1, "idle": 4}
    page = sn.page(tmp_path)
    for line in ("nights ran: 2", "nights failed: 1", "nights skipped: 1", "nights idle: 4"):
        assert line + "\n" in page


def test_an_upgrade_closes_the_open_comparison_void_and_rehearses_again(tmp_path: Path) -> None:
    world = World()
    rehearsed(tmp_path, world)
    plan = sn.Plan(**{**PLAN.__dict__, "max_calls": 200})
    run(tmp_path, world, job(1), plan)   # the comparison stays open: ceiling
    world.release = "r2"
    assert run(tmp_path, world, job(2)) == 0
    assert (last(tmp_path)["reason"], comparisons(tmp_path)[-1]["reason"]) == (
        "rehearsed", "identity_changed")
    _until_complete(tmp_path, world, 3)


# ---- time: the window belongs to the scheduled Job -------------------------------------------

def test_a_late_start_ends_with_the_scheduled_window(tmp_path: Path) -> None:
    world = World()
    rehearsed(tmp_path, world)
    plan = sn.Plan(**{**PLAN.__dict__, "window_minutes": 60})
    since = len(world.log)
    run(tmp_path, world, job(1), plan, late_s=45 * 60)
    assert last(tmp_path)["reason"] == "window_closed"
    end = sn.scheduled_minute(job(1)) * 60 + 60 * 60
    # No call starts at or after the end; the last one started before it ends within its length.
    assert world.log[since:] and all(start < end for start, _, _, _ in world.log[since:])
    assert world.clock.t <= end + 12 + PLAN.pause_s


@pytest.mark.parametrize("minute_of_day", [90, 1410])   # 01:30, and 23:30 (crosses midnight)
def test_a_replaced_pod_gets_the_rest_of_the_scheduled_window(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, minute_of_day: int) -> None:
    world = World()
    rehearsed(tmp_path, world)
    name = job(1, minute_of_day)
    plan = sn.Plan(**{**PLAN.__dict__, "window_minutes": 60})
    _arm_kill(monkeypatch, at=25)
    with pytest.raises(Kill):
        run(tmp_path, world, name, plan)
    monkeypatch.undo()
    killed_at = world.clock.t
    world.clock.t = sn.scheduled_minute(name) * 60 + 40 * 60   # replaced 40 minutes in
    assert killed_at < world.clock.t
    since = len(world.log)
    night(tmp_path, world, name, plan).run()
    assert last(tmp_path)["reason"] == "window_closed"
    end = sn.scheduled_minute(name) * 60 + 60 * 60
    assert all(start < end for start, _, _, _ in world.log[since:])
    assert world.clock.t <= end + 12 + PLAN.pause_s


def test_three_jobs_on_one_day_each_leave_a_record(tmp_path: Path) -> None:
    world = World()
    names = [job(0, m) for m in (90, 600, 1200)]
    for name in names:
        run(tmp_path, world, name)
    assert [n["night"] for n in nights(tmp_path)] == names


def test_the_job_name_parses_as_scheduled_only_in_the_cronjob_form() -> None:
    # Kubernetes' CronJob controller names a Job <cronjob>-<scheduled time in Unix minutes>.
    assert sn.scheduled_minute("rag-site-eval-29420160") == 29420160
    for name in ("rag-site-eval-rehearse-20261208203000", "rag-site-eval-", "other-29420160",
                 "rag-site-eval-29420160-x", sn.HAND_JOB):
        assert sn.scheduled_minute(name) is None
    assert sn.job_name({"SITE_EVAL_JOB": "Bad Name"}) == sn.HAND_JOB
    assert sn.job_name({}) == sn.HAND_JOB


# ---- the rehearsal -------------------------------------------------------------------------

def test_the_rehearsal_fails_is_killed_passes_and_runs_again_after_a_release(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = World(agent_dead=True)
    assert run(tmp_path, world, job(0)) == 3
    assert (last(tmp_path)["reason"], last(tmp_path)["phase"]) == ("agent_not_started", "rehearsal")
    world.agent_dead = False
    probe_root = tmp_path.parent / f"{tmp_path.name}-count"
    shutil.copytree(tmp_path, probe_root)
    counter = _arm_kill_when(monkeypatch, lambda path: path.name == "units.jsonl")
    run(probe_root, World(), job(1))
    monkeypatch.undo()
    _arm_kill(monkeypatch, at=counter[1])                # killed at its first unit's write
    with pytest.raises(Kill):
        run(tmp_path, world, job(1))
    monkeypatch.undo()
    calls = world.real_calls
    assert night(tmp_path, world, job(1)).run() == 0
    assert last(tmp_path)["reason"] == "rehearsed" and world.real_calls - calls <= 4 * 3
    assert all(n["calls"] <= 20 * 2 + 4 * 3 for n in nights(tmp_path) if "calls" in n)
    world.release = "r2"
    run(tmp_path, world, job(2))
    assert last(tmp_path)["reason"] == "rehearsed"
    run(tmp_path, world, job(3))
    assert last(tmp_path)["reason"] == "complete"


def test_a_job_started_by_hand_only_ever_rehearses(tmp_path: Path) -> None:
    world = World()
    rehearsed(tmp_path, world)
    for stamp in ("20261208100000", "20261208110000"):
        name = f"rag-site-eval-rehearse-{stamp}"
        world.clock.t += 3600
        assert night(tmp_path, world, name).run() == 0
        assert (last(tmp_path)["night"], last(tmp_path)["reason"]) == (name, "rehearsed")
    assert not comparisons(tmp_path)
    assert all(u["comparison"] == 0 for p in (tmp_path / "nights").glob("*/units.jsonl")
               for u in sn.read_lines(p)[0])


# ---- the lock ------------------------------------------------------------------------------

def test_a_second_process_is_refused_by_the_lock_and_writes_nothing(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = World()
    rehearsed(tmp_path, world)
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    receipt = tmp_path.parent / f"{tmp_path.name}-termination"
    monkeypatch.setenv("SITE_EVAL_JOB", job(1))
    with sn.ledger_lock(tmp_path) as held:
        assert held
        assert sn.main(["--root", str(tmp_path), "--termination-log", str(receipt)]) == 3
    after = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    assert after == before
    assert json.loads(receipt.read_text()) == {"v": 1, "state": "lock_held", "night": job(1)}


# ---- text-free records ---------------------------------------------------------------------

def test_no_question_answer_or_excerpt_text_reaches_a_record_the_page_or_the_output(
        tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    world = World()
    world.error_asks = {3}
    for day in range(3):
        run(tmp_path, world, job(day))
    page, receipt = sn.page(tmp_path), sn.receipt(tmp_path)
    print(page, receipt)
    captured = capsys.readouterr()
    for path in text_files(tmp_path):
        assert CANARY not in path.read_text(encoding="utf-8"), path
    assert CANARY not in page and CANARY not in receipt
    assert CANARY not in captured.out + captured.err
    assert len(receipt.encode()) <= sn.RECEIPT_MAX_BYTES
    assert page.startswith(sn.PAGE_HEAD + "\n")
    gold = list((tmp_path / "gold").glob("*"))
    assert gold and any(CANARY in p.read_text(encoding="utf-8") for p in gold)
    for path in gold:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600, path
    for unit in (u for p in (tmp_path / "nights").glob("*/units.jsonl") for u in sn.read_lines(p)[0]):
        assert set(unit) == set(sn.UNIT_FIELDS)


def test_a_torn_last_ledger_line_is_isolated_and_counted(tmp_path: Path) -> None:
    world = World()
    rehearsed(tmp_path, world)
    with open(tmp_path / sn.LEDGER, "ab") as fh:
        fh.write(b'{"kind": "night", "night": "x", "sta')
    run(tmp_path, world, job(1))
    _, torn = sn.read_lines(tmp_path / sn.LEDGER)
    assert torn == 1 and last(tmp_path)["reason"] == "complete"
    assert "ledger lines that could not be read: 1" in sn.page(tmp_path)
    assert json.loads(sn.receipt(tmp_path))["torn"] == 1


def test_an_orphan_gold_part_is_counted_never_read_never_deleted(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = World()
    rehearsed(tmp_path, world)
    real = sn.write_gold
    calls = [0]

    def manifest_dies(path: Path, data: bytes) -> None:
        calls[0] += 1
        if path.name.endswith(".manifest.json") and calls[0] == 4:
            raise Kill
        real(path, data)

    monkeypatch.setattr(sn, "write_gold", manifest_dies)
    with pytest.raises(Kill):
        run(tmp_path, world, job(1))
    monkeypatch.undo()
    orphan = next(p for p in (tmp_path / "gold").glob("c1-p*.jsonl")
                  if not p.with_name(p.name + ".manifest.json").exists())
    night(tmp_path, world, job(1)).run()
    assert orphan.exists()
    assert "question parts without a matching manifest (never read): 1" in sn.page(tmp_path)
    assert last(tmp_path)["reason"] == "complete"


# ---- nothing a golden reader can load; no baseline ------------------------------------------

def test_no_file_the_night_writes_is_loadable_by_a_golden_reader(tmp_path: Path) -> None:
    from mainframe_rag.eval.datasets import DatasetError, load_golden

    world = World()
    for day in range(3):
        run(tmp_path, world, job(day))
    files = [p for p in tmp_path.rglob("*.jsonl")]
    assert {p.parent.name for p in files} >= {"gold", job(1)}
    for path in files:
        with pytest.raises((SystemExit, DatasetError)):   # the golden readers' refusals, unchanged
            load_golden(path)
    names = {p.relative_to(tmp_path).parts[0] for p in tmp_path.rglob("*") if p.is_file()}
    assert names <= {sn.LEDGER, "nights", "gold"}


def test_the_night_has_no_golden_input_and_no_baseline_writer() -> None:
    source = Path(sn.__file__).read_text(encoding="utf-8")
    for forbidden in ("--golden", "resolve_golden_paths", "load_golden", "baseline.json",
                      "promotion", "write_summary", "build_export"):
        assert forbidden not in source, forbidden


# ---- the agent process's environment --------------------------------------------------------

# Each serving integration the night switches off, in the form the serving pod carries it:
# the switch and everything that depends on it.
SERVING_SWITCHES = {
    "feedback": {"FEEDBACK_ENABLED": "true", "FEEDBACK_URL": "http://rag-feedback:8080",
                 "FEEDBACK_API_KEY": "k"},
    "metrics": {"METRICS_ENABLED": "true"},
    "trace_export": {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://otel:4318",
                     "OTEL_EXPORTER_OTLP_HEADERS": "h"},
    "zos_reads": {"ZOWE_MCP_ENABLED": "true", "ZOWE_MCP_BASE_URL": "http://rag-mcp-ftp:8081",
                  "ZOWE_MCP_AUTH_TOKEN": "t", "ZOWE_MCP_PIPE_SECRET": "p", "ZOWE_MCP_DRY_RUN": "false"},
    "tool_research": {"TOOL_RESEARCH_ENABLED": "true", "TOOL_RESEARCH_TOOLS": "manuals_search",
                      "TOOL_RESEARCH_MAX_STEPS": "4"},
}
SERVING_BASE = {"ANSWER_HIT_LIMIT": "24", "REQUEST_DEADLINE_S": "270", "RESEARCH_MODE_ENABLED": "true",
                "SITE_EVAL_ROWS": "200", "PATH": os.environ.get("PATH", "")}


def _serving(*switches: str) -> dict[str, str]:
    pod = dict(SERVING_BASE)
    for name in switches:
        pod.update(SERVING_SWITCHES[name])
    if "tool_research" in switches and "zos_reads" in switches:
        pod["TOOL_RESEARCH_TOOLS"] = "dataset_read,manuals_search"
    return pod


@pytest.mark.parametrize("switches", [(name,) for name in SERVING_SWITCHES] + [tuple(SERVING_SWITCHES)],
                         ids=[*SERVING_SWITCHES, "all"])
def test_every_serving_switch_on_leaves_no_trace_in_the_agent_process(
        switches: tuple[str, ...]) -> None:
    """Each integration on in the serving pod, alone and together: the serving settings load,
    the agent process's environment carries the switch off and nothing of its family, and the
    expected start-up list is the one of a pod without the integration."""
    from mainframe_rag.config import Settings

    pod = _serving(*switches)
    with sn._environ(pod):
        Settings()                                  # the serving configuration itself loads
    env = sn.child_env(pod)
    for name, value in sn.CHILD_SWITCHES.items():
        assert env[name] == value
    assert not [k for k in env if k.startswith(sn.CHILD_FAMILIES) and k not in sn.CHILD_SWITCHES]
    expected = sn.expected_settings(pod)
    assert expected == sn.expected_settings(dict(SERVING_BASE))
    assert "ANSWER_HIT_LIMIT=24" in expected and "RESEARCH_MODE_ENABLED=true" in expected
    assert not [s for s in expected if s.startswith(sn.CHILD_FAMILIES)]


def test_the_switch_families_name_settings_and_the_start_up_line_is_read_back() -> None:
    from mainframe_rag.config import Settings

    names = {n.upper() for n in Settings.model_fields}
    assert set(sn.CHILD_SWITCHES) <= names
    for family in sn.CHILD_FAMILIES:
        assert any(n.startswith(family) for n in names), family
    assert sn.startup_settings(
        'x {"action":"settings_away_from_default","settings":["A=1","B"],"level":"INFO"}\n'
    ) == ("A=1", "B")
    assert sn.startup_settings("no line\n") is None


@pytest.mark.parametrize("bad", [
    {"REQUEST_MAX_BODY_BYTES": "200", "REQUEST_BODY_BUDGET_BYTES": "100"},   # Settings refuses
    {"SITE_EVAL_MAX_CALLS": "99"}, {"SITE_EVAL_MAX_CALLS": "0"}, {"SITE_EVAL_ROWS": "1e2"},
    {"SITE_EVAL_WINDOW_MINUTES": "240.5"}, {"SITE_EVAL_PAUSE_S": "x"}, {"SITE_EVAL_PAUSE_S": "61"},
    {"SITE_EVAL_CONCURRENCY": "7"}, {"SITE_EVAL_STOP_AFTER_FAILURES": "13"},
    {"SITE_EVAL_CONCURRENCY": "3", "REQUEST_MAX_CONCURRENT": "2"},        # more than its agent admits
    {"SITE_EVAL_ARMS": "TOOL_RESEARCH_ENABLED:true"},    # past validate: an integration is never an arm
])
def test_a_configuration_that_does_not_load_ends_the_night_with_a_record_and_a_receipt(
        tmp_path: Path, capsys: pytest.CaptureFixture[str], bad: dict[str, str]) -> None:
    root, receipt = tmp_path / "lab", tmp_path / "termination"
    env = {"PATH": os.environ.get("PATH", ""), "SITE_EVAL_JOB": job(1), **bad}
    assert sn._main(root, receipt, env) == 3
    assert (last(root)["state"], last(root)["reason"]) == ("failed", "config_mismatch")
    assert [r["kind"] for r in sn.read_lines(root / sn.LEDGER)[0]] == ["start", "night"]
    got = json.loads(receipt.read_text())
    assert (got["state"], got["reason"], got["failed_nights"]) == ("failed", "config_mismatch", 1)
    out = capsys.readouterr()
    for value in bad.values():
        assert f"={value}" not in out.out + out.err and "REQUEST_BODY" not in out.out + out.err
    before = (root / sn.LEDGER).read_bytes()
    assert sn._main(root, receipt, env) == 3                 # run again: nothing changes
    assert (root / sn.LEDGER).read_bytes() == before


def _counting(source: str = "auto", stream: bool = False, served: bool = True) -> Any:
    """The night's agent settings as call_bounds reads them: selection on, a gateway and a
    model configured (served False: neither), prompt counts from source."""
    from types import SimpleNamespace

    return SimpleNamespace(llm_stream=stream, answer_select_enabled=True,
                           llm_token_count_source=source, request_max_concurrent=0,
                           llm_base_url="http://gateway.invalid" if served else "",
                           llm_model_reasoning="m" if served else "")


def test_the_smallest_call_ceiling_lets_a_rehearsal_finish_at_its_upper_bound() -> None:
    """MIN_CALLS is the rehearsal's worst case (LLM_STREAM, selection and prompt counts through
    completions on, one start-up count per agent process), so any ceiling validate accepts can
    pass a rehearsal and generate a part; one below it never could. Every surface that carries
    the floor carries this number."""
    from types import SimpleNamespace

    from scripts.airgap import model_config, operator_keys

    # 20 passages x 4 (two generator calls, each with its streamed recovery) + 2 rows x 2 runs
    # x 5 (selection x 2, one prompt count, the answer, its recovery) + 2 agent starts x 1.
    assert sn.MIN_CALLS == 20 * 4 + 2 * 2 * 5 + 2 * 1 == 102
    worst = sn.plan_from_env({}, _counting("auto", stream=True))
    assert (worst.passage_calls, worst.unit_calls, worst.start_calls) == (4, 5, 1)
    assert sn.PART_PASSAGES * worst.passage_calls <= sn.MIN_CALLS
    assert model_config.SITE_EVAL_INTEGER_FIELDS["SITE_EVAL_MAX_CALLS"][1] == sn.MIN_CALLS
    key = operator_keys.OPERATOR_KEYS_BY_NAME["SITE_EVAL_MAX_CALLS"]
    assert key.min_value == sn.MIN_CALLS and f"({sn.MIN_CALLS}..20000)" in key.description
    schema = json.loads((Path(__file__).resolve().parents[1] / "charts" / "mainframe-rag"
                         / "values.schema.json").read_text(encoding="utf-8"))
    assert schema["properties"]["siteEval"]["properties"]["maxCalls"]["minimum"] == sn.MIN_CALLS
    plain = SimpleNamespace(llm_stream=False, answer_select_enabled=True)
    assert sn.plan_from_env({"SITE_EVAL_MAX_CALLS": "102"}, plain).max_calls == 102
    with pytest.raises(sn.PlanError):
        sn.plan_from_env({"SITE_EVAL_MAX_CALLS": "101"}, plain)
    assert sn.plan_from_env({}, plain) == sn.Plan()
    assert sn.plan_from_env({"SITE_EVAL_PAUSE_S": "1e-07"}, plain).pause_s == 1e-07
    for raw in ("99", "101", "20001", "-1", "1e3", "600.0"):
        with pytest.raises(sn.PlanError):
            sn.plan_from_env({"SITE_EVAL_MAX_CALLS": raw}, plain)


@pytest.mark.parametrize(("source", "served", "count", "start"), [
    ("auto", True, 1, 1), ("completion_usage", True, 1, 0), ("tokenize", True, 0, 0),
    ("estimate", True, 0, 0), ("auto", False, 0, 0), ("completion_usage", False, 0, 0)])
def test_a_prompt_count_that_can_go_through_a_completion_is_charged(
        source: str, served: bool, count: int, start: int) -> None:
    """One prompt count per answer when the agent can count through a completion (auto once
    /tokenize is not served, which the night cannot know; completion_usage always), and auto's
    one start-up count per agent process; tokenize, estimate or no model configured never."""
    plan = sn.plan_from_env({}, _counting(source, served=served))
    assert (plan.unit_calls, getattr(plan, "start_calls", 0)) == (3 + count, start)


@pytest.mark.parametrize(("listed", "raised"), [(None, sn.Unreachable), (False, sn.ModelNotListed)])
def test_a_listing_that_lacks_the_model_is_not_an_unreachable_endpoint(
        monkeypatch: pytest.MonkeyPatch, listed: bool | None, raised: type[Exception]) -> None:
    from mainframe_rag.eval import gold_candidates as gc

    monkeypatch.setattr(gc, "_endpoint_lists_model", lambda _settings: listed)
    with pytest.raises(raised):
        sn.SiteIdentity(object(), (), "r").read()


def test_the_sample_order_is_the_same_prefix_for_any_count() -> None:
    """A part is a slice of one sample order at its position, so the order must not depend on
    how many passages are drawn."""
    from mainframe_rag.eval import gold_candidates as gc
    from tests.test_gold_candidates import ReaderDouble, _grid

    ids = gc.scan_identities(ReaderDouble(_grid(per=30)), "c")  # type: ignore[arg-type]
    whole = gc.stratified_sample(ids, count=len(ids), classes=["diagnostic"], seed=4)
    assert len(whole) == len(ids)
    for count in (1, 10, 37, 100):
        assert gc.stratified_sample(ids, count=count, classes=["diagnostic"], seed=4) == whole[:count]


# ---- the load envelope, with the real generator ------------------------------------------

class ArrivalModel:
    """The generator's model: records each call's arrival time and outcome on the shared clock,
    takes GEN_CALL_S per call, and fails the calls `fail` selects (by call number)."""

    GEN_CALL_S = 5.0

    def __init__(self, world: World, fail: Any, seconds: float | None = None, inner: Any = None) -> None:
        from tests.test_gold_candidates import ModelDouble

        self.w = world
        self.fail = fail
        self.inner = inner if inner is not None else ModelDouble()
        self.seconds = self.GEN_CALL_S if seconds is None else seconds
        self.n = 0
        self.log: list[tuple[float, float, bool]] = []    # (arrival, seconds, failed)

    def complete(self, system: str, user: str) -> str:
        from mainframe_rag.eval import gold_candidates as gc

        self.n += 1
        failed = bool(self.fail(self.n))
        self.log.append((self.w.clock.t, self.seconds, failed))
        self.w.log.append((self.w.clock.t, self.w.clock.t + self.seconds, failed, "gold"))
        self.w.clock.t += self.seconds
        if failed:
            raise gc.ModelCallError("model call failed")
        return str(self.inner.complete(system, user))


class TimedAgents(FakeAgents):
    """FakeAgents whose answers are logged with their arrival time, like the model's calls."""

    def __init__(self, world: World, log: list[tuple[float, float, bool]]) -> None:
        super().__init__(world)
        self.log = log

    def start(self, run: str) -> FakeAgent | None:
        agent = super().start(run)
        if agent is not None:
            ask = agent.ask

            def timed(row: dict[str, Any]) -> dict[str, Any]:
                arrival = self.w.clock.t
                answer = ask(row)
                self.log.append((arrival, self.w.ask_s, answer.get("error") is not None))
                return answer

            agent.ask = timed  # type: ignore[method-assign]
        return agent


def _gen_settings() -> Any:
    from types import SimpleNamespace

    return SimpleNamespace(qdrant_collection="c", llm_model_reasoning="m1",
                           llm_reasoning_effort_simple="low", llm_base_url="",
                           model_request_args=lambda: SimpleNamespace(effort_transport="body",
                                                                      extra_body={}))


def _real_generator_nights(root: Path, world: World, model: Any, days: range,
                           plan: sn.Plan, client: Any = None,
                           until: str | None = None) -> list[dict[str, Any]]:
    """Nights with the real SiteGenerator (sampler, prompts, filters) over a reader double;
    per night: its record, the calls in arrival order, every call the endpoint saw (since)
    and the real model calls made. until: stop after the first night with that reason."""
    from tests.test_gold_candidates import ReaderDouble, _grid

    client = client if client is not None else ReaderDouble(_grid(per=400))
    out = []
    for day in days:
        since = len(world.log)
        name = job(day)
        world.clock.at_job(name)
        answers: list[tuple[float, float, bool]] = []
        start_gen, start_real = len(model.log), world.real_calls
        code = sn.Night(root=root, job=name, plan=plan, identity=FakeIdentity(world),
                        generator=sn.SiteGenerator(_gen_settings(), per_call=1, client=client,
                                                   model=model),
                        agents=TimedAgents(world, answers), now=world.clock.now,
                        sleep=world.clock.sleep, batch=sim_batch(world)).run()
        calls = sorted(model.log[start_gen:] + answers)
        out.append({"code": code, "record": last(root), "calls": calls, "log": world.log[since:],
                    "name": name,
                    "real": len(model.log) - start_gen + world.real_calls - start_real})
        if until is not None and last(root)["reason"] == until:
            break
    return out


def _in_flight(calls: list[tuple[float, float, bool]], pause_s: float) -> list[int]:
    """At each call's arrival: the other calls still running or within their pause."""
    return [sum(1 for j, (other, seconds, _) in enumerate(calls)
                if j != i and other <= arrival < other + seconds + pause_s - 1e-9)
            for i, (arrival, _, _) in enumerate(calls)]


def _assert_envelope(night: dict[str, Any], plan: sn.Plan) -> None:
    calls = night["calls"]
    # Never more than plan.concurrency slots busy, and a slot's pause follows each of its calls
    # (at one: one at a time, the pause after every call).
    assert max(_in_flight(calls, plan.pause_s), default=0) < plan.concurrency
    assert night["real"] <= plan.max_calls                                # counted before it is made
    assert night["record"]["calls"] <= plan.max_calls
    # Calls of one batch arrive together: counted in their worst order, never more than the key.
    assert measured([(a, a + s, f, "") for a, s, f in calls])[1] <= plan.stop_after_failures


ENVELOPE_PLANS = {
    "defaults": sn.Plan(),
    "two at a time": sn.Plan(concurrency=2),
    "two at a time, stop after one": sn.Plan(concurrency=2, stop_after_failures=1),
    "stop after five": sn.Plan(stop_after_failures=5),
}


@pytest.mark.parametrize("plan_name", list(ENVELOPE_PLANS))
@pytest.mark.parametrize("fails", ["a third", "two thirds"])
def test_generation_obeys_the_load_envelope_at_the_defaults(
        tmp_path: Path, fails: str, plan_name: str) -> None:
    """The real generator under a model that fails a third (every third call) or two thirds
    (two of every three) of its calls, at the default plan and at other values of the two load
    keys: never more answers in flight than the key allows and the pause after every call in
    its slot (generation always one at a time), the night within its ceiling, failed calls
    never counted toward a comparison being too small, and the same comparison completes once
    the model is healthy."""
    plan = ENVELOPE_PLANS[plan_name]
    world = World()
    state = {"failing": False}

    def fail(n: int) -> bool:
        if not state["failing"]:
            return False
        return n % 3 == 0 if fails == "a third" else n % 3 != 0

    model = ArrivalModel(world, fail)
    [rehearsal] = _real_generator_nights(tmp_path, world, model, range(1), plan)
    assert rehearsal["record"]["reason"] == "rehearsed"
    state["failing"] = True
    degraded = _real_generator_nights(tmp_path, world, model, range(1, 5), plan)
    assert any(failed for _, _, failed in degraded[0]["calls"])
    for night in degraded:
        _assert_envelope(night, plan)
        assert night["code"] == 0 and night["record"]["state"] in ("ran", "idle")
    assert not [c for c in comparisons(tmp_path) if c["reason"] == "gold_too_small"]
    if fails == "two thirds":   # every passage has a failed call: nothing is answered
        assert all(n["record"].get("answered") == 0 for n in degraded)
    state["failing"] = False
    healthy = _real_generator_nights(tmp_path, world, model, range(5, 14), plan)
    for night in healthy:
        _assert_envelope(night, plan)
    assert [c["reason"] for c in comparisons(tmp_path)] == ["complete"]
    assert any(n["record"]["reason"] == "complete" for n in degraded + healthy)
    generated = [(s, e - s, f) for s, e, f, step in world.log if step == "gold"]
    assert max(_in_flight(generated, plan.pause_s)) == 0           # generation: one at a time
    busy = max(_in_flight([c for n in degraded + healthy for c in n["calls"]], plan.pause_s))
    # The key's width is used, never wider than the stop allows (stop 1: one at a time).
    assert busy == min(plan.concurrency, plan.stop_after_failures) - 1


@pytest.mark.parametrize("stop", [sn.PRESSURE_STOP, 1, 5])
def test_three_failed_generator_calls_in_a_row_end_the_night_and_leave_the_comparison_open(
        tmp_path: Path, stop: int) -> None:
    """The default three, and the key's other values: the night ends at exactly that many."""
    plan = sn.Plan(stop_after_failures=stop)
    world = World()
    state = {"from": 10**9}
    model = ArrivalModel(world, lambda n: state["from"] <= n < state["from"] + stop)
    _real_generator_nights(tmp_path, world, model, range(1), plan)
    state["from"] = model.n + 25
    [night] = _real_generator_nights(tmp_path, world, model, range(1, 2), plan)
    _assert_envelope(night, plan)
    assert (night["code"], night["record"]["state"], night["record"]["reason"]) == (
        0, "ran", "endpoint_pressure")
    assert model.n == state["from"] + stop - 1                   # no call after the last
    assert night["record"]["errors"] == {"model_error": stop}
    assert not comparisons(tmp_path)
    # The part the stop cut keeps the passages finished before it, failed ones included.
    calls = sn.read_lines(tmp_path / "nights" / job(1) / "calls.jsonl")[0]
    assert sum(r["failed"] for r in calls if r["kind"] == "settle") == stop
    healthy = _real_generator_nights(tmp_path, world, model, range(2, 9), plan)
    assert any(n["record"]["reason"] == "complete" for n in healthy)


def test_the_answer_fields_join_packed_excerpts_to_gold_chunks_by_index() -> None:
    entry = {"gold_chunk_ids": ["g1", "g2"]}
    row = {"verdict": "pass", "answer": "x", "finish_reason": "stop",
           "verification_state": "accepted", "prompt_tokens": 10, "completion_tokens": 2,
           "reasoning_tokens": 0, "elapsed_ms": 1500,
           "final_hits": [{"chunk_id": "o1", "doc_id": "D"}, {"chunk_id": "g2", "doc_id": "D"}],
           "supplied_evidence_meta": [{"index": 1, "doc_id": "D", "cited": True},
                                      {"index": 2, "doc_id": "D", "cited": False}]}
    fields = sn.answer_fields(row, entry)
    assert (fields["gold_packed"], fields["gold_cited"], fields["seconds"]) == (True, False, 1.5)
    row["supplied_evidence_meta"][1]["cited"] = True
    assert sn.answer_fields(row, entry)["gold_cited"] is True
    row["supplied_evidence_meta"][1]["cited"] = None
    assert sn.answer_fields(row, entry)["gold_cited"] is None
    row["supplied_evidence_meta"][1]["doc_id"] = "OTHER"     # the index names another hit
    assert sn.answer_fields(row, entry)["gold_packed"] is False
    # A selection call the bound cut: its terminal frame names the reason (only while the key
    # is set); any other reason, or none, counts 0.
    timeouts = [sn.answer_fields(row, entry, final)["select_timeouts"] for final in (
        {"select_fallback": "timeout"}, {"select_fallback": "model_error"}, {})]
    assert timeouts == [1, 0, 0]
    error = sn.answer_fields({"verdict": "error", "failures": ["HTTP 503 (overloaded)"],
                              "elapsed_ms": 10}, entry)
    assert error["error"] == "overloaded"
    assert sn.error_code("stream error (something_new)") == "other"
    assert sn.error_code("request error") == "request_error"


def test_the_resolution_shrinks_with_rows_and_grows_with_flips() -> None:
    a, b, c = sn.resolution(96, 0.1), sn.resolution(200, 0.1), sn.resolution(200, 0.2)
    assert a is not None and b is not None and c is not None
    assert a > b and c > b
    assert 0.05 < b < 0.15


# ---- the real agent app at the agent seam (in process; the subprocess form is the sim tier) ----

class _CitingLLM:
    def __init__(self, cite: str) -> None:
        self.cite = cite

    def chat(self, messages: Any, *args: Any, **kwargs: Any) -> Any:
        from mainframe_rag.ports import ChatResult, TokenUsage

        return ChatResult(content=f"Answer {CANARY}.\n\nCitations:\n- {self.cite}\n",
                          finish_reason="stop", usage=TokenUsage(prompt_tokens=50, completion_tokens=7))


def test_the_real_agent_reports_its_settings_and_its_streamed_final_frame_joins_gold(
        monkeypatch: pytest.MonkeyPatch, servable_representation_gate: Any,
        capfd: pytest.CaptureFixture[str]) -> None:
    from mainframe_rag.agent import app as app_mod
    from mainframe_rag.eval.answers import run_query
    from tests.helpers_agent_local import agent_client, agent_hit

    gold = agent_hit(text=f"IEA500I gold passage {CANARY}", chunk_id="gold-chunk",
                     doc_id="SA22-0000-00")
    other = agent_hit(text=f"IEA501I other passage {CANARY}", chunk_id="other-chunk",
                      doc_id="SA22-1111-11", heading="Chapter 3 > IEA501I")

    def search(*_args: Any, **_kwargs: Any) -> Any:
        return [other, gold], "nl", {"embed_ms": 1, "qdrant_ms": 2}

    with agent_client(monkeypatch, llm=_CitingLLM(gold.cite), search=search,
                      env={"ANSWER_SELECT_ENABLED": "false", "ANSWER_EXPAND_ENABLED": "false"}) as c:
        # The app's own JSON log output, as the night reads it from the process's file.
        logged = capfd.readouterr()
        read_back = sn.startup_settings(logged.out + logged.err)
        assert read_back == tuple(app_mod.settings.away_from_default())
        assert read_back == sn.expected_settings(dict(os.environ))
        row = {"id": "GEN-0123456789ab", "query": f"why IEA500I {CANARY}", "query_class": "diagnostic",
               "expected_behavior": "answer", "expected_doc_ids": ["SA22-0000-00"],
               "gold_chunk_ids": ["gold-chunk"]}
        judged = run_query(c, row, temperature=0.0, stream=True)
        fields = sn.answer_fields(judged, row)
        missed = sn.answer_fields(run_query(c, {**row, "gold_chunk_ids": ["absent"]},
                                            temperature=0.0, stream=True), row | {"gold_chunk_ids": ["absent"]})
        after = capfd.readouterr()
    assert CANARY not in after.out + after.err   # the agent process's own log holds no text
    assert judged["verdict"] in ("pass", "fail")
    assert [h["chunk_id"] for h in judged["final_hits"]] == ["other-chunk", "gold-chunk"]
    assert (fields["gold_packed"], fields["gold_cited"], fields["finish"]) == (True, True, "stop")
    assert (missed["gold_packed"], missed["gold_cited"]) == (False, False)
    assert fields["prompt_tokens"] == 50 and CANARY not in json.dumps(fields)



def test_the_real_agent_shows_each_arm_kind_in_its_final_frame_within_its_charged_calls(
        monkeypatch: pytest.MonkeyPatch, servable_representation_gate: Any) -> None:
    """The night's own asking (SiteAgent.ask over the real app): streamed /v1/answer with a
    neighbour hit counts it; a research turn over /v1/chat counts its searches; a plain chat
    turn with research mode off is answered. Each makes no more model calls than the night
    charges for its route."""
    from mainframe_rag.agent import app as app_mod
    from mainframe_rag.ports import ChatResult
    from mainframe_rag.retrieve.query import NeighbourHit
    from tests.helpers_agent_local import agent_client, agent_hit

    gold = agent_hit(text=f"IEA500I gold passage {CANARY}", chunk_id="gold-chunk", doc_id="SA22-0000-00")
    near = NeighbourHit(**agent_hit(text=f"IEA500I next passage {CANARY}", chunk_id="near-chunk",
                                    doc_id="SA22-0000-00").model_dump(), neighbour_of="gold-chunk")
    row = {"id": "GEN-0123456789ab", "query": f"why IEA500I {CANARY}", "query_class": "diagnostic",
           "expected_behavior": "answer", "expected_doc_ids": ["SA22-0000-00"], "gold_chunk_ids": ["gold-chunk"]}

    class CountingLLM:
        """Plans one follow-up search, then stops, on a research turn; answers citing gold."""

        def __init__(self, research: bool = False) -> None:
            self.calls, self.research = 0, research

        def chat(self, messages: Any, *args: Any, **kwargs: Any) -> Any:
            self.calls += 1
            if self.research and self.calls == 1:
                return ChatResult(content='{"query": "IEA500I next"}', finish_reason="stop")
            if self.research and self.calls == 2:
                return ChatResult(content='{"done": true}', finish_reason="stop")
            return ChatResult(content=f"Answer {CANARY}.\n\nCitations:\n- {gold.cite}\n", finish_reason="stop")

    def asker(client: Any, route: str) -> Any:
        agent = object.__new__(sn.SiteAgent)
        agent._client, agent._route, agent._cut, agent.settings = client, route, None, ()
        return agent

    with agent_client(monkeypatch, search=lambda *a, **k: ([gold, near], "nl", {}),
                      env={"ANSWER_SELECT_ENABLED": "false", "ANSWER_EXPAND_ENABLED": "false"}) as c:
        for route, research in (("answer", False), ("chat", False), ("research", True)):
            llm = CountingLLM(research)
            monkeypatch.setattr(app_mod, "llm", llm)
            monkeypatch.setattr(app_mod.settings, "research_mode_enabled", research)
            monkeypatch.setattr(app_mod.settings, "request_deadline_s", 270.0 if research else 0.0)
            got = asker(c, route).ask(row)
            assert got.get("error") is None and got["gold_packed"] is True, (route, got)
            assert (got["packed"], got["docs"], got["neighbours"]) == (2, 1, 1), (route, got)
            assert got["research"] == (2 if research else 0), (route, got)
            assert CANARY not in json.dumps(got)
            assert llm.calls <= sn.call_bounds(app_mod.settings, research=research)[0], (route, llm.calls)


def test_the_real_agent_counts_selection_the_window_and_whole_reading_in_its_final_frame(
        monkeypatch: pytest.MonkeyPatch, servable_representation_gate: Any) -> None:
    """Producer to row over the real app: the terminal frame of /v1/answer carries the
    candidates offered to the selection call, and of a research turn over /v1/chat the same
    count (selection kept on the research turn); the window chunks added and the documents read
    whole reach the row from the retrieval result. A frame without a count reads as 0."""
    import dataclasses as dc

    from mainframe_rag.agent import app as app_mod
    from mainframe_rag.agent.answer_research import PLAN_SYSTEM_PROMPT
    from mainframe_rag.agent.answer_whole import WholeOutcome
    from mainframe_rag.ports import ChatResult
    from tests.helpers_agent_local import agent_client, agent_hit

    gold = agent_hit(text=f"IEA500I gold passage {CANARY}", chunk_id="gold-chunk", doc_id="SA22-0000-00")
    other = agent_hit(text=f"IEA501I other passage {CANARY}", chunk_id="other-chunk",
                      doc_id="SA22-1111-11", heading="Chapter 3 > IEA501I")
    row = {"id": "GEN-0123456789ab", "query": f"how is the widget restarted {CANARY}",
           "query_class": "procedural", "expected_behavior": "answer",
           "expected_doc_ids": ["SA22-0000-00"], "gold_chunk_ids": ["gold-chunk"]}

    class StagedLLM:
        def __init__(self) -> None:
            self.selections = 0

        def chat(self, messages: Any, *args: Any, **kwargs: Any) -> Any:
            system = messages[0].content
            if system.startswith("You choose which manual excerpts"):
                self.selections += 1
                return ChatResult(content="[1]", finish_reason="stop")
            if system == PLAN_SYSTEM_PROMPT:
                return ChatResult(content='{"done": true}', finish_reason="stop")
            return ChatResult(content=f"Answer {CANARY}.\n\nCitations:\n- {gold.cite}\n", finish_reason="stop")

    def asker(client: Any, route: str) -> Any:
        agent = object.__new__(sn.SiteAgent)
        agent._client, agent._route, agent._cut, agent.settings = client, route, None, ()
        return agent

    real = app_mod.retrieve_for_answer

    async def window_and_whole(*args: Any, **kwargs: Any) -> Any:
        found = await real(*args, **kwargs)
        return dc.replace(found, window_added=3,
                          read_whole=WholeOutcome("read", found=1, units=(("gold-chunk",),)))

    with agent_client(monkeypatch, search=lambda *a, **k: ([gold, other], "nl", {}),
                      env={"ANSWER_SELECT_ENABLED": "true", "ANSWER_HIT_LIMIT": "1",
                           "ANSWER_SELECT_CANDIDATES": "2", "ANSWER_EXPAND_ENABLED": "false"}) as c:
        llm = StagedLLM()
        monkeypatch.setattr(app_mod, "llm", llm)
        plain = asker(c, "answer").ask(row)
        monkeypatch.setattr(app_mod, "retrieve_for_answer", window_and_whole)
        staged = asker(c, "answer").ask(row)
        monkeypatch.setattr(app_mod, "retrieve_for_answer", real)
        monkeypatch.setattr(app_mod.settings, "research_mode_enabled", True)
        monkeypatch.setattr(app_mod.settings, "request_deadline_s", 270.0)
        bypassed = asker(c, "research").ask(row)
        monkeypatch.setattr(app_mod.settings, "research_select_enabled", True)
        kept = asker(c, "research").ask(row)
    for got in (plain, staged, bypassed, kept):
        assert got.get("error") is None and CANARY not in json.dumps(got), got
    assert (plain["offered"], plain["window"], plain["whole"]) == (2, 0, 0)
    assert (staged["offered"], staged["window"], staged["whole"]) == (2, 3, 1)
    assert (bypassed["research"], bypassed["offered"]) == (1, 0)     # research turns bypass selection
    assert (kept["research"], kept["offered"]) == (1, 2)
    assert llm.selections == 3


_FAKE_AGENT = """
import http.server, json, sys
port = int(sys.argv[sys.argv.index("--port") + 1])
if "--silent" not in sys.argv:
    print(json.dumps({"request_id": "lifespan", "action": "settings_away_from_default",
                      "settings": ["ANSWER_HIT_LIMIT=24"]}), flush=True)
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200 if self.path == "/livez" else 404)
        self.end_headers()
    def log_message(self, *args):
        pass
http.server.HTTPServer(("127.0.0.1", port), H).serve_forever()
"""


def test_the_agent_process_starts_on_loopback_with_its_output_in_a_file(
        tmp_path: Path, capfd: pytest.CaptureFixture[str]) -> None:
    import sys

    env = {"PATH": os.environ.get("PATH", ""), "FEEDBACK_ENABLED": "true"}
    agents = sn.SiteAgents(env, tmp_path, start_s=20, argv=[sys.executable, "-c", _FAKE_AGENT])
    agent = agents.start("base-1")
    assert agent is not None and agent.settings == ("ANSWER_HIT_LIMIT=24",)
    [log] = list(tmp_path.glob("site-eval-agent-base-1-*.log"))
    assert "settings_away_from_default" in log.read_text()
    agent.stop()
    assert not log.exists()
    silent = sn.SiteAgents(env, tmp_path, start_s=2,
                           argv=[sys.executable, "-c", _FAKE_AGENT, "--silent"])
    assert silent.start("base-2") is None          # no start-up line in time
    assert not list(tmp_path.glob("*.log"))
    captured = capfd.readouterr()
    assert "settings_away_from_default" not in captured.out + captured.err   # never the pod log


_STUBBORN_AGENT = """
import http.server, json, signal, subprocess, sys
signal.signal(signal.SIGTERM, signal.SIG_IGN)          # a server that drains: SIGTERM is not enough
port = int(sys.argv[sys.argv.index("--port") + 1])
pidfile = sys.argv[sys.argv.index("--pidfile") + 1]
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
open(pidfile, "w").write(str(child.pid))
if "--silent" not in sys.argv:
    print(json.dumps({"request_id": "lifespan", "action": "settings_away_from_default",
                      "settings": ["ANSWER_HIT_LIMIT=24"]}), flush=True)
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200 if self.path == "/livez" else 404)
        self.end_headers()
    def log_message(self, *args):
        pass
http.server.HTTPServer(("127.0.0.1", port), H).serve_forever()
"""


def _gone(pid: int, within_s: float) -> bool:
    import time

    until = time.monotonic() + within_s
    while time.monotonic() < until:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        try:                                   # a zombie of the killed child: reap it
            if os.waitpid(pid, os.WNOHANG)[0] == pid:
                return True
        except ChildProcessError:
            pass
        time.sleep(0.05)
    return False


def test_the_agent_process_and_its_children_are_killed_at_the_window_end_even_ignoring_sigterm(
        tmp_path: Path) -> None:
    """The real launcher: armed at spawn, SIGKILL to the process group at the end, start-up
    included; an answer asked after the cut comes back as cut, not as a failed call."""
    import sys
    import time

    env = {"PATH": os.environ.get("PATH", "")}
    pidfile = tmp_path / "child.pid"
    argv = [sys.executable, "-c", _STUBBORN_AGENT, "--pidfile", str(pidfile)]
    agents = sn.SiteAgents(env, tmp_path, start_s=20, argv=argv)
    end = time.time() + 1.5
    agents.stop_at(end, time.time)
    agent = agents.start("base-1")
    assert agent is not None
    proc = agent._proc
    assert proc.wait(timeout=5) == -9 and time.time() - end < 1.5   # killed, not drained
    assert _gone(int(pidfile.read_text()), 3.0)                       # its children too
    row = {"id": "GEN-000000000001", "query": "q", "query_class": "diagnostic",
           "expected_behavior": "answer", "gold_chunk_ids": ["c"]}
    assert agent.ask(row) == {"cut": True}
    agent.stop()
    # Cut while it is still starting: no agent, and the night reads the window, not a failure.
    silent = sn.SiteAgents(env, tmp_path, start_s=20, argv=[*argv, "--silent"])
    silent.stop_at(time.time() + 0.5, time.time)
    began = time.monotonic()
    assert silent.start("base-2") is None and time.monotonic() - began < 5


class Cut(Exception):
    pass


class RequestModel:
    """The gateway as the platform sees it: every request the night's agent sends (completions
    and /tokenize), with when it started and ended on the fake clock and its kind."""

    def __init__(self) -> None:
        self.log: list[tuple[float, float, str]] = []


class RequestAgents:
    """An agent process whose answers retrieve first (no model call), then send the model
    requests the real agent can: prompt counts through completions when the gateway does not
    serve /tokenize (rounds of them, plus one at start-up), selection, the answer. Killed at
    the end the night arms (stop_at): a dead process starts nothing, and a request in flight
    is cut there."""

    def __init__(self, world: World, model: RequestModel, tokenize: bool, call_s: float,
                 rounds: int = 2, retrieval_s: float = 0.5, recovery: bool = False) -> None:
        self.w, self.model, self.tokenize, self.call_s = world, model, tokenize, call_s
        self.rounds, self.retrieval_s, self.recovery = rounds, retrieval_s, recovery
        self.end = math.inf

    def stop_at(self, end: float, now: Any) -> None:
        self.end = end

    def request(self, kind: str, length: float) -> None:
        start = self.w.clock.t
        if start >= self.end:
            raise Cut
        self.model.log.append((start, min(start + length, self.end), kind))
        self.w.clock.t = min(start + length, self.end)
        if start + length > self.end:
            raise Cut

    def start(self, run: str) -> Any:
        try:
            self.request("tokenize" if self.tokenize else "count", 0.1)   # the start-up check
        except Cut:
            return None
        launcher = self

        class Agent:
            settings = launcher.w.settings

            def ask(self, row: dict[str, Any]) -> dict[str, Any]:
                try:
                    launcher.w.clock.t += launcher.retrieval_s
                    for _ in range(launcher.rounds):
                        launcher.request("tokenize" if launcher.tokenize else "count", 1.0)
                    launcher.request("select", launcher.call_s)
                    launcher.request("answer", launcher.call_s)
                    if launcher.recovery:          # its one permitted recovery request
                        launcher.request("recovery", launcher.call_s)
                except Cut:
                    return {"cut": True}
                return {"verdict": "pass", "gold_packed": True, "gold_cited": True, "refused": False,
                        "finish": "stop", "state": "accepted", "prompt_tokens": 9000,
                        "completion_tokens": 600, "reasoning_tokens": 0, "seconds": 11.5}

            def stop(self) -> None:
                pass

        return Agent()


@pytest.mark.parametrize("tokenize", [True, False], ids=["tokenize", "no tokenize"])
@pytest.mark.parametrize("width", [1, 2, 3, 4])
@pytest.mark.parametrize("admitted_s", [1.0, 8.0])
def test_no_request_of_the_nights_agent_starts_after_the_window(
        tmp_path: Path, width: int, tokenize: bool, admitted_s: float) -> None:
    """Counted from the endpoint's side: an answer admitted admitted_s before the window's end
    (its batch as wide as the key), retrieval first, then prompt counts (through completions
    when the gateway does not serve /tokenize), selection and the answer: no request starts at
    or after the end. Answers cut there leave no unit and no failed call, and the next night
    asks their rows once."""
    plan = sn.Plan(**{**SMALL.__dict__, "concurrency": width, "pause_s": 1.0})
    world = World()
    rehearsed(tmp_path, world)
    world.agent_dead = True
    assert run(tmp_path, world, job(1), plan) == 3          # the questions on file, nothing asked
    world.agent_dead = False
    model = RequestModel()
    agents = RequestAgents(world, model, tokenize, call_s=10.0)
    name = job(2)
    end = sn.scheduled_minute(name) * 60 + plan.window_minutes * 60
    world.clock.at_job(name, plan.window_minutes * 60 - admitted_s)
    code = sn.Night(root=tmp_path, job=name, plan=plan, identity=FakeIdentity(world),
                    generator=FakeGenerator(world), agents=agents, now=world.clock.now,
                    sleep=world.clock.sleep, batch=sim_batch(world)).run()
    late = [r for r in model.log if r[0] >= end]
    print(f"W1 width={width} tokenize={tokenize} admitted={admitted_s}s before the end: "
          f"requests={len(model.log)} started after the end={len(late)} "
          f"last end={max((r[1] for r in model.log), default=end) - end:+.1f}s")
    assert late == [] and model.log                         # something ran, nothing after the end
    assert (code, last(tmp_path)["state"], last(tmp_path)["reason"]) == (0, "ran", "window_closed")
    calls = sn.read_lines(tmp_path / "nights" / name / "calls.jsonl")[0]
    assert sum(r["failed"] for r in calls if r.get("kind") == "settle") == 0   # a cut is no failure
    units_before = len(sn.read_lines(tmp_path / "nights" / name / "units.jsonl")[0]) if (
        tmp_path / "nights" / name / "units.jsonl").exists() else 0
    assert units_before < plan.rows                         # the cut rows were not written
    assert run(tmp_path, world, job(3), plan) == 0 and last(tmp_path)["reason"] == "complete"
    _one_terminal_per_night_and_no_duplicate_unit(tmp_path)


def _questions_on_file(root: Path, world: World, plan: sn.Plan) -> int:
    """A rehearsed claim whose open comparison has every question on file and nothing asked
    (each night's agent does not start); returns the next night's day."""
    rehearsed(root, world)
    world.agent_dead = True
    day = 1
    while True:
        run(root, world, job(day), dataclasses.replace(plan, max_calls=sn.MAX_CALLS))
        day += 1
        if last(root)["reason"] == "agent_not_started":
            break
        assert day < 12, last(root)
    world.agent_dead = False
    return day


def _seen_and_charged(root: Path, name: str, plan: sn.Plan, world: World,
                      agents: RequestAgents) -> tuple[list[tuple[float, float, str]], int]:
    """One night asking through agents: the requests the endpoint saw, the calls charged."""
    gen_before = world.gen_calls
    world.clock.at_job(name)
    sn.Night(root=root, job=name, plan=plan, identity=FakeIdentity(world),
             generator=FakeGenerator(world), agents=agents, now=world.clock.now,
             sleep=world.clock.sleep, batch=sim_batch(world)).run()
    assert world.gen_calls == gen_before                    # it only asked
    calls = sn.read_lines(root / "nights" / name / "calls.jsonl")[0]
    return agents.model.log, sum(r["calls"] for r in calls if r.get("kind") == "charge")


@pytest.mark.parametrize("tokenize", [True, False], ids=["tokenize", "no tokenize"])
@pytest.mark.parametrize("width", [1, 2, 4])
@pytest.mark.parametrize("ceiling", [102, 157])
def test_the_requests_the_endpoint_sees_never_exceed_the_ceiling_when_prompts_fit(
        tmp_path: Path, width: int, tokenize: bool, ceiling: int) -> None:
    """Counted from the endpoint's side at a binding ceiling, every answer at its upper bound
    for a prompt that fits (one prompt count, selection, the answer, its recovery) and each
    agent process making its start-up count: the requests seen never exceed the ceiling, with
    or without /tokenize served (the night cannot know which, so both are charged), and none
    starts after the window."""
    plan = sn.plan_from_env({"SITE_EVAL_MAX_CALLS": str(ceiling), "SITE_EVAL_ROWS": "48",
                             "SITE_EVAL_CONCURRENCY": str(width), "SITE_EVAL_PAUSE_S": "1"},
                            _counting("auto"))
    world = World()
    day = _questions_on_file(tmp_path, world, plan)
    agents = RequestAgents(world, RequestModel(), tokenize, call_s=5.0, rounds=1, recovery=True)
    name = job(day)
    seen, charged = _seen_and_charged(tmp_path, name, plan, world, agents)
    end = sn.scheduled_minute(name) * 60 + plan.window_minutes * 60
    print(f"W2 width={width} tokenize={tokenize} ceiling={ceiling}: requests seen={len(seen)} "
          f"charged={charged} starts={sum(1 for r in seen if r[0] == r[1] - 0.1)}")
    assert last(tmp_path)["reason"] == "call_ceiling"       # the ceiling binds
    assert len(seen) <= charged <= ceiling
    assert all(r[0] < end for r in seen)


def test_a_prompt_that_must_be_trimmed_exceeds_the_ceiling_by_exactly_its_trim_rounds(
        tmp_path: Path) -> None:
    """The documented exception: each trim round adds one uncounted prompt count, so the
    requests seen exceed the calls charged (at most the ceiling) by exactly the trim rounds."""
    plan = sn.plan_from_env({"SITE_EVAL_MAX_CALLS": "102", "SITE_EVAL_ROWS": "48"},
                            _counting("auto"))
    world = World()
    day = _questions_on_file(tmp_path, world, plan)
    rounds = 3                                              # two trims, then it fits
    agents = RequestAgents(world, RequestModel(), False, call_s=5.0, rounds=rounds, recovery=True)
    seen, charged = _seen_and_charged(tmp_path, job(day), plan, world, agents)
    answers = sum(1 for r in seen if r[2] == "answer")
    print(f"W2 trims: requests seen={len(seen)} charged={charged} answers={answers}")
    assert last(tmp_path)["reason"] == "call_ceiling" and answers > 0
    assert charged <= plan.max_calls < len(seen)
    assert len(seen) - charged == (rounds - 1) * answers


@pytest.mark.parametrize("width", [1, 2, 4])
def test_a_kill_at_every_write_keeps_the_ceiling_when_each_agent_start_makes_a_call(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, width: int) -> None:
    """The kill-at-every-write harness at a binding ceiling while asking, each agent process
    making its start-up count and each answer its prompt count: over both pods of the night
    the calls made never exceed the ceiling."""
    derived = sn.plan_from_env({}, _counting("auto"))
    seed = tmp_path / "seed"
    world, base = _binding_scenario(seed, "asking")
    plan = dataclasses.replace(base, concurrency=width, **{
        k: v for k, v in vars(derived).items() if k in ("unit_calls", "start_calls")})
    world.ask_calls, world.start_calls = 4, 1               # what the agent can send
    state = {k: v for k, v in world.__dict__.items() if k != "log"}
    name = job(2)
    clean = tmp_path / "clean"
    shutil.copytree(seed, clean)
    counter = _arm_kill_charged(monkeypatch, 10**9)
    w = World(**{**state, "clock": Clock(), "log": []})
    run(clean, w, name, plan)
    monkeypatch.undo()
    writes = counter[0]
    assert writes > 10 and last(clean)["reason"] in ("call_ceiling", "endpoint_pressure")
    most = 0
    for at in range(1, writes + 1):
        root = tmp_path / f"k{at}"
        shutil.copytree(seed, root)
        w = World(**{**state, "clock": Clock(), "log": []})
        _arm_kill_charged(monkeypatch, at)
        with pytest.raises(Kill):
            run(root, w, name, plan)
        monkeypatch.undo()
        night(root, w, name, plan).run()            # the replacement pod: same Job, same window
        made = w.real_calls - state["real_calls"]
        most = max(most, made)
        assert made <= plan.max_calls, (at, made)
        assert last(root)["calls"] <= plan.max_calls, at
        _one_terminal_per_night_and_no_duplicate_unit(root)
        shutil.rmtree(root)
    print(f"W2 kills width={width}: writes={writes} most calls made={most} ceiling={plan.max_calls}")


# ---- one gate: the window, the stop, the ceiling and the width at every key value ---------------

@pytest.mark.parametrize("call_s", [2.0, 30.0, 45.0, 60.0])
def test_no_model_call_of_any_step_starts_after_the_window_at_any_call_length(
        tmp_path: Path, call_s: float) -> None:
    """The arrival-recording endpoint, the real generator, every call of every step (the
    rehearsal, question generation, answers) taking call_s: over every night to a complete
    comparison, zero arrivals at or after the night's window end; the last call admitted
    before it ends within its own length; a part the window cut keeps the passages finished
    before it and the next night asks on from the first one it did not."""
    world = World(ask_s=call_s)
    model = ArrivalModel(world, lambda _n: False, seconds=call_s)
    plan = sn.Plan(rows=400 if call_s < 10 else 48, window_minutes=30, max_calls=20000, pause_s=2.0)
    ran = _real_generator_nights(tmp_path, world, model, range(60), plan, until="complete")
    reasons = [n["record"]["reason"] for n in ran]
    assert reasons[0] == "rehearsed" and reasons[-1] == "complete", reasons
    assert "window_closed" in reasons
    for n in ran:
        end = sn.scheduled_minute(n["name"]) * 60 + plan.window_minutes * 60
        assert n["log"] and all(start < end for start, _, _, _ in n["log"]), n["name"]
        assert max(stop for _, stop, _, _ in n["log"]) <= end + call_s
    positions: list[int] = []
    for path in (tmp_path / "gold").glob("c1-p*.jsonl.manifest.json"):
        positions += json.loads(path.read_text())["positions"]
    assert sorted(positions) == list(range(len(positions)))       # no gap, no repeat


GRID_PATTERNS: dict[str, Any] = {
    "none": lambda n: False,
    "a third": lambda n: n % 3 == 0,
    "two thirds": lambda n: n % 3 != 0,
    "all": lambda n: True,
    "bursts at batch edges": lambda n: n % 8 in (0, 1, 6, 7),
}


# Each value of each key once, not every pairing, with the width below, at and above the stop.
_LOAD_LIMIT_KEYS = [
    pytest.param(1, 1, id="1-1"),  # the smallest width and stop: one call at a time, stop after one
    pytest.param(2, 3, id="2-3"),  # a width below the stop
    pytest.param(4, 10, id="4-10"),  # the largest width and stop
    pytest.param(4, 3, id="4-3"),  # a width above the stop: the stop caps the calls in flight
]


@pytest.mark.parametrize("pattern", list(GRID_PATTERNS))
@pytest.mark.parametrize("width, stop", _LOAD_LIMIT_KEYS)
def test_every_load_limit_holds_at_every_value_of_its_key(
        tmp_path: Path, width: int, stop: int, pattern: str) -> None:
    """The arrival-recording endpoint and the real generator: three nights with the pattern on
    question generation and answers, then four with it on answers only. Every night: calls in
    flight at most SITE_EVAL_CONCURRENCY, failed calls in a row at most
    SITE_EVAL_STOP_AFTER_FAILURES in the worst order calls that started together could have
    run in, calls the endpoint saw and the night's own count at most SITE_EVAL_MAX_CALLS."""
    plan = sn.Plan(rows=48, max_calls=150, pause_s=2.0, concurrency=width, stop_after_failures=stop)
    world = World()
    fails = GRID_PATTERNS[pattern]
    state = {"gold": False}
    model = ArrivalModel(world, lambda n: state["gold"] and fails(n))
    [rehearsal] = _real_generator_nights(tmp_path, world, model, range(1), plan)
    assert rehearsal["record"]["reason"] == "rehearsed"
    state["gold"], world.ask_fails = True, fails
    ran = _real_generator_nights(tmp_path, world, model, range(1, 4), plan)
    state["gold"] = False
    ran += _real_generator_nights(tmp_path, world, model, range(4, 8), plan)
    most = {"flight": 0, "in_row": 0, "calls": 0}
    for n in ran:
        flight, in_row = measured(n["log"])
        assert flight <= width and in_row <= stop, (n["name"], flight, in_row)
        assert n["real"] <= plan.max_calls and n["record"]["calls"] <= plan.max_calls
        most = {"flight": max(most["flight"], flight), "in_row": max(most["in_row"], in_row),
                "calls": max(most["calls"], n["real"])}
    if pattern == "all":
        assert most["in_row"] == stop                              # the stop is reached, exactly
    if pattern == "none":
        assert most["flight"] == min(width, stop)                  # the key's width is used
    print(f"GRID width={width} stop={stop} pattern={pattern}: {most}")


def test_a_pod_that_starts_after_its_window_reads_and_calls_nothing(tmp_path: Path) -> None:
    world = World()
    rehearsed(tmp_path, world)
    reads = [0]

    class Counting(FakeIdentity):
        def read(self) -> sn.Identity:
            reads[0] += 1
            return super().read()

    world.clock.at_job(job(1), PLAN.window_minutes * 60)
    calls = world.real_calls
    code = sn.Night(root=tmp_path, job=job(1), plan=PLAN, identity=Counting(world),
                    generator=FakeGenerator(world), agents=FakeAgents(world),
                    now=world.clock.now, sleep=world.clock.sleep).run()
    assert (code, last(tmp_path)["state"], last(tmp_path)["reason"]) == (0, "ran", "window_closed")
    assert reads == [0] and world.real_calls == calls


def test_the_probe_is_bounded_in_calls_over_every_night_and_pod_of_it(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A probe under a model that fails two of every three generator calls (never three in a
    row) answers no passage: killed once mid-way and replaced, it makes at most its stated
    calls in all, closes spent (a failed call is no evidence about the corpus) and the wait
    starts over; it never spends the night's ceiling."""
    world = World()
    rehearsed(tmp_path, world)
    world.kept_rate = 0.05
    _days(tmp_path, world, range(1, 3 + sn.IDLE_NIGHTS_BEFORE_PROBE))
    assert last(tmp_path)["reason"] == "idle_gold_too_small"
    world.gen_fails = lambda n: n % 3 != 0
    day = 3 + sn.IDLE_NIGHTS_BEFORE_PROBE
    calls = world.real_calls
    _arm_kill(monkeypatch, at=15)
    with pytest.raises(Kill):
        run(tmp_path, world, job(day))
    monkeypatch.undo()
    assert night(tmp_path, world, job(day)).run() == 0
    assert (last(tmp_path)["state"], last(tmp_path)["reason"]) == ("ran", "call_ceiling")
    probe = comparisons(tmp_path)[-1]
    assert (probe["state"], probe["reason"], probe["probe"], probe["answered"]) == (
        "void", "call_ceiling", True, 0)
    assert world.real_calls - calls <= PLAN.probe_calls
    charged = sum(r["calls"] for p in (tmp_path / "nights").glob("*/calls.jsonl")
                  for r in sn.read_lines(p)[0]
                  if r.get("kind") == "charge" and r.get("comparison") == probe["comparison"])
    assert charged <= PLAN.probe_calls
    waits = _days(tmp_path, world, range(day + 1, day + 1 + sn.IDLE_NIGHTS_BEFORE_PROBE))
    assert waits == [(0, "idle", "idle_gold_too_small")] * sn.IDLE_NIGHTS_BEFORE_PROBE
    world.gen_fails, world.kept_rate = None, 0.6
    _until_complete(tmp_path, world, day + 1 + sn.IDLE_NIGHTS_BEFORE_PROBE)


# ---- failed calls are no evidence about the corpus --------------------------------------------

def test_failed_passages_are_asked_again_once_the_sample_order_is_spent(tmp_path: Path) -> None:
    """A corpus of 200 passages, 40% usable, a third of generator calls failing: the failed
    passages do not use up the order; when it is spent they are asked again, and the comparison
    completes instead of closing too small."""
    world = World(corpus=200, kept_rate=0.4)
    rehearsed(tmp_path, world)
    world.gen_fails = lambda n: n % 3 == 0
    _until_complete(tmp_path, world, 1, limit=8)
    assert [c["reason"] for c in comparisons(tmp_path)] == ["complete"]
    asked: Counter[int] = Counter()
    for path in (tmp_path / "gold").glob("c1-p*.jsonl.manifest.json"):
        asked.update(json.loads(path.read_text())["positions"])
    assert max(asked.values()) > 1 and max(asked) < 200


def test_a_passage_that_always_fails_is_set_aside_after_its_attempts(tmp_path: Path) -> None:
    """Passages whose calls always fail are asked PASSAGE_ATTEMPTS times each, then set aside:
    the comparison closes too small on the rest, not open for ever."""
    world = World(corpus=60, poison={5, 17, 40})
    rehearsed(tmp_path, world)
    for day in range(1, 12):
        run(tmp_path, world, job(day))
        if comparisons(tmp_path):
            break
    [closed] = comparisons(tmp_path)
    assert (closed["reason"], closed["answered"]) == ("gold_too_small", 57)
    asked: Counter[int] = Counter()
    for path in (tmp_path / "gold").glob("c1-p*.jsonl.manifest.json"):
        asked.update(json.loads(path.read_text())["positions"])
    assert {p: asked[p] for p in world.poison} == dict.fromkeys(world.poison, sn.PASSAGE_ATTEMPTS)


# ---- the rehearsal ---------------------------------------------------------------------------

def test_a_rehearsal_that_keeps_nothing_is_followed_by_one_over_other_passages(tmp_path: Path) -> None:
    world = World(bad_seeds={sn.rehearsal_seed(job(0))})
    assert run(tmp_path, world, job(0)) == 3
    assert (last(tmp_path)["state"], last(tmp_path)["reason"], last(tmp_path)["kept"]) == (
        "failed", "gold_too_small", 0)
    assert run(tmp_path, world, job(1)) == 0
    assert last(tmp_path)["reason"] == "rehearsed"
    seeds = {sn.rehearsal_seed(job(d)) for d in range(200)}
    assert len(seeds) == 200 and min(seeds) >= sn.REHEARSAL_SEED_BASE


def test_two_rehearsals_that_keep_nothing_wait_like_too_small_comparisons(tmp_path: Path) -> None:
    """The same idle-then-try-again state as two comparisons too small: six idle nights that
    make no call, then a rehearsal over other passages; the wait is the rehearsal's own count,
    and a Job started by hand still rehearses (an operator is there)."""
    idle = sn.IDLE_NIGHTS_BEFORE_PROBE
    world = World(kept_rate=0.0)
    days = _days(tmp_path, world, range(2 + idle + 2))
    assert days[:2] == [(3, "failed", "gold_too_small")] * 2
    assert days[2:2 + idle] == [(0, "idle", "idle_gold_too_small")] * idle
    assert days[2 + idle:] == [(3, "failed", "gold_too_small"), (0, "idle", "idle_gold_too_small")]
    waiting = [n for n in nights(tmp_path) if n["reason"] == "idle_gold_too_small"]
    assert all(n["phase"] == "rehearsal" and n["calls"] == 0 for n in waiting)
    assert [n["waited"] for n in waiting[:idle]] == list(range(1, idle + 1))
    world.clock.t += 3600
    assert night(tmp_path, world, "rag-site-eval-rehearse-20261209100000").run() == 3
    assert last(tmp_path)["reason"] == "gold_too_small"
    world.kept_rate = 0.6
    first = 2 + idle + 2
    for day in range(first, first + idle + 1):
        run(tmp_path, world, job(day))
        if last(tmp_path)["reason"] == "rehearsed":
            break
    assert last(tmp_path)["reason"] == "rehearsed"
    _until_complete(tmp_path, world, day + 1)
    assert [c["comparison"] for c in comparisons(tmp_path)] == [1]


def test_the_rehearsals_outcome_never_chooses_a_comparisons_rows(tmp_path: Path) -> None:
    """Comparison 1 asks the same rows and closes with the same numbers whether its rehearsal
    passed at once or after two failed nights: its sample order is seeded by its number, which
    counts comparisons only, and comparison 0's rows are read by no comparison."""
    closings = {}
    for label, bad in (("at once", set()), ("later", {sn.rehearsal_seed(job(0)), sn.rehearsal_seed(job(1))})):
        root = tmp_path / label.replace(" ", "-")
        world = World(bad_seeds=bad)
        for day in range(2 + sn.IDLE_NIGHTS_BEFORE_PROBE + 4):   # two failed, the wait, again
            run(root, world, job(day))
            if last(root)["reason"] == "complete":
                break
        rows = sorted(r["id"] for p in (root / "gold").glob("c1-p*.jsonl") for r in sn.read_lines(p)[0])
        closings[label] = (rows, _closing(root))
    assert closings["at once"][0] and closings["at once"] == closings["later"]


@pytest.mark.parametrize(("stop", "asked"), [(1, 1), (3, 4)])
def test_the_rehearsal_asks_through_the_stop_key_and_passes_only_when_every_answer_came(
        tmp_path: Path, stop: int, asked: int) -> None:
    plan = sn.Plan(**{**PLAN.__dict__, "stop_after_failures": stop})
    world = World(error_asks={1})
    assert run(tmp_path, world, job(0), plan) == 3
    record = last(tmp_path)
    assert (record["state"], record["reason"], record["errors"]) == (
        "failed", "endpoint_pressure", {"upstream_error": 1})
    assert world.asks == asked
    world.error_asks = set()
    assert run(tmp_path, world, job(1), plan) == 0
    assert last(tmp_path)["reason"] == "rehearsed"


def test_a_rehearsal_whose_generator_calls_failed_is_no_evidence_about_the_corpus(tmp_path: Path) -> None:
    """The first call of every passage fails (never twice in a row): nothing is answered, so
    the rehearsal is the model's fault (endpoint_pressure), not too small, and starts no wait."""
    world = World(gen_fails=lambda n: n % 2 == 1)
    assert _days(tmp_path, world, range(3)) == [(3, "failed", "endpoint_pressure")] * 3
    world.gen_fails = None
    assert run(tmp_path, world, job(3)) == 0 and last(tmp_path)["reason"] == "rehearsed"


class PassageModel:
    """A model at temperature 0: its question and its verdict are fixed per passage. A passage
    is usable when its hash under the corpus's salt falls below the rate."""

    def __init__(self, salt: str, rate: float) -> None:
        self.salt = salt
        self.rate = rate

    def usable(self, text: str) -> bool:
        from mainframe_rag.eval import gold_candidates as gc

        return _u("usable", self.salt, gc._passage_block(text)) < self.rate

    def complete(self, system: str, user: str) -> str:
        from mainframe_rag.eval import gold_candidates as gc
        from tests.test_gold_candidates import QUESTION_MARK

        block = user.split("</passage>")[0] + "</passage>"
        if system == gc.ANSWERABILITY_PROMPT:
            return "YES" if _u("usable", self.salt, block) < self.rate else "NO"
        number = int(hashlib.sha256(block.encode()).hexdigest()[:6], 16)
        return f"How often is {QUESTION_MARK} lever {number} turned first?"


SIM_CORPORA = 120


# One rate: 0.10 is where the replaced rule leaves the most corpora stuck; higher rates repeat
# the same property with fewer misses.
@pytest.mark.parametrize("rate", [0.10])
def test_no_corpus_that_can_yield_a_comparison_is_stuck_at_its_rehearsal(tmp_path: Path, rate: float) -> None:
    """120 generated corpora (64 passages, 32 texts) per usable-question rate, the real
    sampler, prompts and filters, a model whose verdict is fixed per passage: every corpus with
    a usable passage opens its first comparison. Under the rule this replaces (the same 20
    passages every night) a corpus whose first 20 held none never would."""
    from mainframe_rag.eval import gold_candidates as gc
    from tests.test_gold_candidates import ReaderDouble, _grid

    opened: list[int] = []
    none_usable = stuck_before = 0
    for corpus in range(SIM_CORPORA):
        points = _grid(docs=tuple(f"D{corpus}x{d}" for d in range(4)), per=8)
        model = PassageModel(f"{rate}-{corpus}", rate)
        if not any(model.usable(p.payload["text"]) for p in points):
            none_usable += 1
            continue
        ids = gc.scan_identities(ReaderDouble(points), "c")  # type: ignore[arg-type]
        classes = [c for c in gc.TARGET_CLASSES if any(gc.eligible_classes(p, [c]) for p in ids)]
        text = {p.id: p.payload["text"] for p in points}
        first = gc.stratified_sample(ids, count=sn.REHEARSAL_PASSAGES, classes=classes, seed=0)
        stuck_before += not any(model.usable(text[s.point.chunk_id]) for s in first)
        root = tmp_path / f"c{corpus}"
        world = World()
        client = ReaderDouble(points)
        night_opened = None
        for day in range(120):
            name = job(day)
            world.clock.at_job(name)
            sn.Night(root=root, job=name, plan=PLAN, identity=FakeIdentity(world),
                     generator=sn.SiteGenerator(_gen_settings(), per_call=1, client=client, model=model),
                     agents=FakeAgents(world), now=world.clock.now, sleep=world.clock.sleep,
                     batch=sim_batch(world)).run()
            if any(r.get("kind") == "comparison" for r in sn.read_lines(root / sn.LEDGER)[0]):
                night_opened = day
                break
        assert night_opened is not None, corpus
        opened.append(night_opened)
        shutil.rmtree(root)
    assert len(opened) + none_usable == SIM_CORPORA and len(opened) >= 100
    ordered = sorted(opened)
    print(f"SIM rate={rate}: corpora={len(opened)} without a usable passage={none_usable} "
          f"first comparison on night median={ordered[len(ordered) // 2]} "
          f"p90={ordered[int(len(ordered) * 0.9)]} max={ordered[-1]} "
          f"after night 1={sum(1 for n in opened if n > 1)} stuck under the old rule={stuck_before}")


# ---- the real seams' own code, with doubles behind them ---------------------------------------

def test_the_site_generator_asks_one_slice_of_one_sample_list_per_part() -> None:
    from types import SimpleNamespace

    from tests.test_gold_candidates import ModelDouble, ReaderDouble, _grid

    settings = SimpleNamespace(
        qdrant_collection="c", llm_model_reasoning="m1", llm_reasoning_effort_simple="low",
        llm_base_url="", model_request_args=lambda: SimpleNamespace(effort_transport="body", extra_body={}))
    model = ModelDouble()
    generator = sn.SiteGenerator(settings, per_call=1, client=ReaderDouble(_grid(per=6)), model=model)
    seen: set[str] = set()
    gate = sn.CallGate(0.0, lambda _s: None)
    first = generator.part(seed=1, positions=range(4), want=None, seen=seen, gate=gate)
    assert gate.spent == 8
    second = generator.part(seed=1, positions=range(4, 8), want=None, seen=seen, gate=gate)
    assert (first.asked, second.asked) == ([0, 1, 2, 3], [4, 5, 6, 7]) and gate.spent == 16
    assert not {r["id"] for r in first.rows} & {r["id"] for r in second.rows}
    again = sn.SiteGenerator(settings, per_call=1, client=ReaderDouble(_grid(per=6)), model=ModelDouble())
    assert [r["id"] for r in again.part(seed=1, positions=range(4), want=None, seen=set(),
                                        gate=gate).rows] == [r["id"] for r in first.rows]
    rehearsal = sn.SiteGenerator(settings, per_call=2, client=ReaderDouble(_grid(per=6)), model=ModelDouble())
    small_gate = sn.CallGate(0.0, lambda _s: None)
    small = rehearsal.part(seed=0, positions=range(20), want=2, seen=set(), gate=small_gate)
    assert len(small.rows) == 2 and small.asked == [0, 1] and small_gate.spent == 8
    assert small.manifest["counts"]["sampled"] == 2 and not small.exhausted
    # Past the end of the order: asked what exists, and the order is marked spent.
    tail = generator.part(seed=1, positions=range(34, 44), want=None, seen=set(), gate=gate)
    assert tail.asked == [34, 35] and tail.exhausted and tail.stopped is None
    # A refused call cuts the part and keeps the passages finished before it.
    cut_gate = sn.CallGate(0.0, lambda _s: None, limit=5)
    cut = generator.part(seed=1, positions=range(10, 20), want=None, seen=set(), gate=cut_gate)
    assert (cut.asked, cut.stopped, cut.exhausted, cut_gate.spent) == ([10, 11], "call_ceiling", False, 5)


def test_the_site_generator_maps_a_store_failure_and_a_refusal_and_lets_a_bug_through() -> None:
    from types import SimpleNamespace

    from tests.test_gold_candidates import ModelDouble, ReaderDouble

    settings = SimpleNamespace(
        qdrant_collection="c", llm_model_reasoning="m1", llm_reasoning_effort_simple="low",
        llm_base_url="", model_request_args=lambda: SimpleNamespace(effort_transport="body", extra_body={}))

    class Down(ReaderDouble):
        def scroll(self, *args: Any, **kwargs: Any) -> Any:
            raise ConnectionError

    class Buggy(ReaderDouble):
        def scroll(self, *args: Any, **kwargs: Any) -> Any:
            raise AttributeError

    kwargs: dict[str, Any] = {"seed": 1, "positions": [0, 1], "want": None, "seen": set(),
                              "gate": sn.CallGate(0.0, lambda _s: None)}
    with pytest.raises(sn.Unreachable):
        sn.SiteGenerator(settings, 1, client=Down([]), model=ModelDouble()).part(**kwargs)
    with pytest.raises(sn.CorpusRefused):   # an empty collection: the generator's own refusal
        sn.SiteGenerator(settings, 1, client=ReaderDouble([]), model=ModelDouble()).part(**kwargs)
    with pytest.raises(AttributeError):
        sn.SiteGenerator(settings, 1, client=Buggy([]), model=ModelDouble()).part(**kwargs)


def test_the_command_runs_a_night_prints_its_page_and_writes_its_receipt(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    world = World()
    world.clock.at_job(job(0))
    monkeypatch.setattr(sn, "SiteIdentity", lambda *a, **k: FakeIdentity(world))
    monkeypatch.setattr(sn, "SiteGenerator", lambda *a, **k: FakeGenerator(world))
    monkeypatch.setattr(sn, "SiteAgents", lambda *a, **k: FakeAgents(world))
    monkeypatch.setattr(sn, "Night", functools.partial(sn.Night, now=world.clock.now, sleep=world.clock.sleep))
    monkeypatch.setenv("SITE_EVAL_JOB", job(0))
    monkeypatch.setenv("SITE_EVAL_PAUSE_S", "0")
    root, receipt = tmp_path / "lab", tmp_path / "termination-log"
    assert sn.main(["--root", str(root), "--termination-log", str(receipt)]) == 0
    out = capsys.readouterr()
    assert out.out.startswith(sn.PAGE_HEAD) and CANARY not in out.out + out.err
    written = json.loads(receipt.read_text())
    assert (written["night"], written["state"], written["reason"]) == (job(0), "ran", "rehearsed")
    monkeypatch.setenv("SITE_EVAL_ROWS", "7")   # outside its range: refused, never a default
    with pytest.raises(sn.PlanError):
        sn.plan_from_env(dict(os.environ), SimpleSettings())


class SimpleSettings:
    llm_stream = False
    answer_select_enabled = True


# ---- arms: one candidate configuration per comparison ------------------------------------

def _with(settings: tuple[str, ...], keys: tuple[tuple[str, str], ...]) -> tuple[str, ...]:
    """A start-up list with the arm's keys set: the serving list less those names, plus them."""
    names = {k for k, _ in keys}
    return tuple(sorted([e for e in settings if e.split("=", 1)[0] not in names]
                        + [f"{k}={v}" for k, v in keys]))


def make_arm(*pairs: tuple[str, str], kinds: tuple[tuple[str, int], ...] = (),
         expected: Any = "derive") -> sn.ArmPlan:
    keys = tuple(sorted(pairs))
    return sn.ArmPlan(keys=keys, kinds=kinds,
                      expected=_with(World().settings, keys) if expected == "derive" else expected)


# The row counts every run of the fakes reports; an arm's effect replaces some of them.
BASE_COUNTS = {"packed": 16, "docs": 4, "neighbours": 0, "reranked": 0, "research": 0, "offered": 0,
               "window": 0, "whole": 0, "select_timeouts": 0}


class ArmAgent(FakeAgent):
    def __init__(self, world: World, run: str, settings: tuple[str, ...], effect: dict[str, Any]) -> None:
        super().__init__(world, run)
        self.settings, self.effect = settings, effect

    def ask(self, row: dict[str, Any]) -> dict[str, Any]:
        answer = super().ask(row)
        if self.effect.get("fail"):              # the candidate's own process answers nothing
            return {"error": "invalid_request", "seconds": 1.0}
        if answer.get("error") is not None:
            return answer
        answer.update(BASE_COUNTS, **self.effect.get("counts", {}))
        if self.effect.get("lift"):              # the candidate cites the gold passage on every row
            answer.update(verdict="pass", gold_cited=True, gold_packed=True, refused=False, state="accepted")
        return answer


class ArmAgents(FakeAgents):
    """Every run answers as FakeAgent does, with row counts; the candidate process (started
    with the arm's keys) reports the arm's start-up list, one entry short for an arm in
    wrong, and answers with the arm's effect."""

    def __init__(self, world: World, plan: sn.Plan, effects: dict[str, dict[str, Any]] | None = None,
                 wrong: tuple[str, ...] = ()) -> None:
        super().__init__(world)
        self.arms = {a.keys: a for a in plan.arms}
        self.effects, self.wrong = effects or {}, wrong
        self.with_arm: list[tuple[str, tuple[tuple[str, str], ...], str]] = []

    def start(self, run: str, arm: tuple[tuple[str, str], ...] = (), route: str = "answer") -> Any:
        self.with_arm.append((run, arm, route))
        if super().start(run) is None:
            return None
        if not arm:
            return ArmAgent(self.w, run, self.w.settings, {})
        plan_arm = self.arms[arm]
        expected = tuple(plan_arm.expected or ())
        return ArmAgent(self.w, run, expected[:-1] if plan_arm.label in self.wrong else expected,
                        self.effects.get(plan_arm.label, {}))


def arm_run(root: Path, world: World, name: str, plan: sn.Plan, agents: ArmAgents) -> int:
    world.clock.at_job(name)
    return sn.Night(root=root, job=name, plan=plan, identity=FakeIdentity(world),
                    generator=FakeGenerator(world), agents=agents, now=world.clock.now,
                    sleep=world.clock.sleep, batch=sim_batch(world)).run()


def _verdict_rows(n: int, gained: tuple[int, int], lost: tuple[int, int], refused_more: int = 0
                  ) -> tuple[list[dict[str, Any]], dict[tuple[str, str], dict[str, Any]], sn.ArmPlan]:
    """n answered rows: against base-1 and base-2 the candidate gains the gold citation on
    gained[b] rows and loses it on lost[b], and refuses on refused_more rows no baseline did."""
    arm = make_arm(("ANSWER_HIT_LIMIT", "32"), kinds=((sn.site_arms.PACKED, 1),))
    rows = [{"id": f"GEN-{i:012x}", "lexical_overlap": 0.5, "query_class": "diagnostic"} for i in range(n)]
    first_lost = max(gained)
    have: dict[tuple[str, str], dict[str, Any]] = {}

    def unit(cited: bool, refused: bool = False, packed: int = 16) -> dict[str, Any]:
        return {"error": None, "gold_cited": cited, "gold_packed": cited, "verdict": "pass",
                "refused": refused, "finish": "stop", "packed": packed, "prompt_tokens": 9000,
                "completion_tokens": 600, "seconds": 10.0}

    for i, r in enumerate(rows):
        lose = first_lost <= i < first_lost + max(lost)
        for b, base in enumerate(sn.RUNS):
            gain = i < gained[b]
            have[(r["id"], base)] = unit(cited=not gain and (not lose or i < first_lost + lost[b]))
        have[(r["id"], sn.CANDIDATE)] = unit(cited=not lose, refused=i >= n - refused_more, packed=32)
    return rows, have, arm


@pytest.mark.parametrize(("n", "gained", "lost", "refused_more", "decided"), [
    (200, (4, 4), (0, 0), 0, "none"),           # all one way, the sign test cannot clear
    (200, (9, 9), (0, 0), 0, "none"),           # the interval and the sign clear, 9 rows differ
    (200, (10, 10), (0, 0), 0, "candidate"),    # 10 rows differ
    (200, (19, 19), (4, 4), 0, "candidate"),    # better against both baseline runs
    (96, (19, 19), (4, 4), 0, "candidate"),
    (200, (19, 2), (4, 2), 0, "none"),          # better against one baseline run only
    (200, (19, 19), (4, 4), 30, "none"),        # a guard (not refused) is worse
], ids=["4-0", "9-0", "10-0", "19-4", "19-4 at 96", "one run", "guard worse"])
def test_the_verdict_needs_a_difference_against_both_baseline_runs_and_no_worse_guard(
        n: int, gained: tuple[int, int], lost: tuple[int, int], refused_more: int, decided: str) -> None:
    rows, have, arm = _verdict_rows(n, gained, lost, refused_more)
    got = sn.arm_numbers(rows, have, arm)
    assert got["recommendation"] == decided
    assert (got["primary"]["base-1"]["gained"], got["primary"]["base-1"]["lost"]) == (gained[0], lost[0])
    assert ("not_refused" in got["guards_worse"]) == bool(refused_more)



def test_twenty_arms_with_no_effect_recommend_nothing() -> None:
    """The false-positive side: every run, the candidate's included, flips the same tenth of
    rows independently (the noise between two baseline runs); none of twenty arms is
    recommended, each needing a difference against both baseline runs."""
    arm = make_arm(("ANSWER_HIT_LIMIT", "32"), kinds=((sn.site_arms.PACKED, 1),))
    rows = [{"id": f"GEN-{i:012x}", "lexical_overlap": 0.5, "query_class": "diagnostic"} for i in range(96)]
    for trial in range(20):
        have = {}
        for r in rows:
            base = _u("cite", r["id"]) < 0.6
            for run in sn.ARM_RUNS:
                cited = (not base) if _u("flip", trial, run, r["id"]) < 0.1 else base
                have[(r["id"], run)] = {"error": None, "gold_cited": cited, "verdict": "pass" if cited else "fail",
                                        "refused": False, "finish": "stop", "packed": 32 if run == sn.CANDIDATE else 16}
        assert sn.arm_numbers(rows, have, arm)["recommendation"] == "none", trial


def test_the_sign_test_is_exact_and_one_sided() -> None:
    assert sn.sign_p(4, 0) == 1 / 16 and sn.sign_p(0, 0) == 1.0
    assert sn.sign_p(19, 4) == (8855 + 1771 + 253 + 23 + 1) / 2 ** 23    # P(X >= 19), X ~ B(23, 1/2)


ARM_PLAN = dataclasses.replace(PLAN, arms=(
    make_arm(("ANSWER_HIT_LIMIT", "32"), kinds=((sn.site_arms.PACKED, 1),)),
    make_arm(("RETRIEVE_MAX_CHUNKS_PER_DOC", "3"), kinds=((sn.site_arms.SPREAD, 1),)),
))


def _verdicts(root: Path) -> list[dict[str, Any]]:
    return [r for r in sn.read_lines(root / sn.LEDGER)[0] if "recommendation" in r or "primary" in r]


def test_each_arm_runs_three_runs_and_only_its_closed_comparison_carries_a_verdict(tmp_path: Path) -> None:
    """Arm by arm, in order: base-1, the candidate (started with the arm's keys alone), base-2
    on the same rows. A night stopped inside the candidate run leaves no verdict anywhere; the
    closing night's comparison carries it, and the page shows the decided arm's recommendation
    and the undecided arm's size statement. The list exhausted, nights idle and call nothing."""
    world = World()
    agents = ArmAgents(world, ARM_PLAN, {"ANSWER_HIT_LIMIT:32": {"lift": True, "counts": {"packed": 32}},
                                         "RETRIEVE_MAX_CHUNKS_PER_DOC:3": {"counts": {"docs": 9}}})
    assert arm_run(tmp_path, world, job(0), ARM_PLAN, agents) == 0
    assert last(tmp_path)["reason"] == "rehearsed"
    before = world.asks
    world.ask_fails = lambda n: n > before + 48 + 10             # inside the candidate run
    arm_run(tmp_path, world, job(1), ARM_PLAN, agents)
    assert last(tmp_path)["reason"] == "endpoint_pressure"
    assert _verdicts(tmp_path) == [] and "RECOMMENDATION" not in sn.page(tmp_path)
    world.ask_fails = None
    day = 2
    while len(comparisons(tmp_path)) < 2:
        assert arm_run(tmp_path, world, job(day), ARM_PLAN, agents) == 0, last(tmp_path)
        day += 1
        assert day < 8
    first, second = comparisons(tmp_path)
    assert (first["reason"], first["arm"], first["recommendation"]) == ("complete", "ANSWER_HIT_LIMIT:32", "candidate")
    assert (second["reason"], second["arm"], second["recommendation"]) == (
        "complete", "RETRIEVE_MAX_CHUNKS_PER_DOC:3", "none")
    assert {(run, bool(keys)) for run, keys, _ in agents.with_arm} == {
        ("base-1", False), ("base-2", False), (sn.CANDIDATE, True)}
    units = [u for p in (tmp_path / "nights").glob("*/units.jsonl") for u in sn.read_lines(p)[0]]
    assert Counter((u["comparison"], u["run"]) for u in units if u["comparison"] == 1) == {
        (1, run): 48 for run in sn.ARM_RUNS}                    # stopped and resumed: no row twice
    text = sn.page(tmp_path)
    assert "RECOMMENDATION (candidate): put ANSWER_HIT_LIMIT=32 in the operator file" in text
    assert "no difference shown at this size" in text
    assert "pass rate" not in text.lower() and "confirmed" not in text.lower()
    assert json.loads(sn.receipt(tmp_path))["recommendations"] == 1
    for path in text_files(tmp_path):
        assert CANARY not in path.read_text(), path
    calls = world.real_calls
    assert arm_run(tmp_path, world, job(day), ARM_PLAN, agents) == 0
    assert (last(tmp_path)["state"], last(tmp_path)["reason"]) == ("idle", "idle_no_arm")
    assert world.real_calls == calls


def test_an_arm_the_rows_do_not_show_closes_void_whatever_its_numbers(tmp_path: Path) -> None:
    """The candidate cites better on every row, but it packs what the baselines pack: the arm
    did not reach the answers, so the comparison is void and recommends nothing."""
    plan = dataclasses.replace(PLAN, arms=ARM_PLAN.arms[:1])
    world = World()
    agents = ArmAgents(world, plan, {"ANSWER_HIT_LIMIT:32": {"lift": True}})
    assert arm_run(tmp_path, world, job(0), plan, agents) == 0
    assert arm_run(tmp_path, world, job(1), plan, agents) == 0
    [closed] = comparisons(tmp_path)
    assert (closed["state"], closed["reason"], closed["recommendation"]) == ("void", "arm_not_shown", "none")
    assert "VOID: the rows do not show the arm" in sn.page(tmp_path)
    assert arm_run(tmp_path, world, job(2), plan, agents) == 0 and last(tmp_path)["reason"] == "idle_no_arm"


def test_an_arm_the_site_cannot_run_is_skipped_and_a_wrong_read_back_voids_only_its_comparison(
        tmp_path: Path) -> None:
    """An arm equal to the serving value, and one the configuration refuses, close as not
    applicable without a question or a process; a candidate whose start-up list is not the
    baseline's plus exactly the arm closes void (config_mismatch) and fails its night; the next
    night runs the next arm."""
    plan = dataclasses.replace(PLAN, arms=(
        make_arm(("ANSWER_HIT_LIMIT", "16")),                          # the serving value
        make_arm(("ANSWER_SELECT_ENABLED", "false"), expected=None),  # does not load
        make_arm(("ANSWER_HIT_LIMIT", "32"), kinds=((sn.site_arms.PACKED, 1),)),
        make_arm(("RETRIEVE_MAX_CHUNKS_PER_DOC", "3"), kinds=((sn.site_arms.SPREAD, 1),)),
    ))
    world = World()
    agents = ArmAgents(world, plan, {"RETRIEVE_MAX_CHUNKS_PER_DOC:3": {"counts": {"docs": 9}}},
                       wrong=("ANSWER_HIT_LIMIT:32",))
    assert arm_run(tmp_path, world, job(0), plan, agents) == 0
    assert arm_run(tmp_path, world, job(1), plan, agents) == 3
    assert (last(tmp_path)["state"], last(tmp_path)["reason"]) == ("failed", "config_mismatch")
    assert [(c["reason"], c["arm"]) for c in comparisons(tmp_path)] == [
        ("arm_not_applicable", "ANSWER_HIT_LIMIT:16"), ("arm_not_applicable", "ANSWER_SELECT_ENABLED:false"),
        ("config_mismatch", "ANSWER_HIT_LIMIT:32")]
    assert not (tmp_path / "gold" / "c1-p1.jsonl").exists() and not (tmp_path / "gold" / "c2-p1.jsonl").exists()
    assert arm_run(tmp_path, world, job(2), plan, agents) == 0
    assert (comparisons(tmp_path)[-1]["reason"], comparisons(tmp_path)[-1]["arm"]) == (
        "complete", "RETRIEVE_MAX_CHUNKS_PER_DOC:3")


def test_a_build_change_in_the_third_run_voids_the_arms_comparison_and_the_arm_runs_again(
        tmp_path: Path) -> None:
    plan = dataclasses.replace(PLAN, arms=ARM_PLAN.arms[:1])
    world = World()
    agents = ArmAgents(world, plan, {"ANSWER_HIT_LIMIT:32": {"lift": True, "counts": {"packed": 32}}})
    assert arm_run(tmp_path, world, job(0), plan, agents) == 0
    world.build_changes_at = world.asks + 2 * 48 + 1            # the first answer of base-2
    for day in (1, 2):
        assert arm_run(tmp_path, world, job(day), plan, agents) == 0
    void, again = comparisons(tmp_path)
    assert (void["state"], void["reason"], void["arm"]) == ("void", "corpus_changed", "ANSWER_HIT_LIMIT:32")
    assert "recommendation" not in void
    assert (again["reason"], again["arm"], again["recommendation"]) == ("complete", "ANSWER_HIT_LIMIT:32", "candidate")



class ArmRequestAgents(RequestAgents):
    """The requests the agent process sends for one answer, from the configuration it was
    started with (serving, or serving plus the arm): an answer: selection when on (two
    requests with LLM_STREAM), a prompt count, the answer and its recovery; a research turn:
    per planning round a prompt count and the planning call (two with LLM_STREAM), then the
    answer's prompt count, the answer and its recovery (selection first, as on an answer, when
    RESEARCH_SELECT_ENABLED keeps it); at start, one prompt count."""

    def __init__(self, world: World, model: RequestModel, env: dict[str, str]) -> None:
        super().__init__(world, model, tokenize=False, call_s=0.5, rounds=1, recovery=True)
        self.env = env
        self.per_answer: dict[str, int] = {}

    def start(self, run: str, arm: tuple[tuple[str, str], ...] = (), route: str = "answer") -> Any:
        from mainframe_rag.config import Settings

        with sn._environ(sn.arm_env(sn.child_env(self.env), arm)):
            s = Settings()
        self.request("count", 0.1)
        launcher, stream = self, 2 if s.llm_stream else 1
        research = route == "research" and s.research_mode_enabled
        selects = s.answer_select_enabled and (not research or s.research_select_enabled)
        kinds = ["select"] * stream if selects else []
        kinds += (["count"] + ["plan"] * stream) * s.research_max_rounds if research else []
        kinds += ["count", "answer", "recovery"]
        self.per_answer[run] = len(kinds)

        class Agent:
            settings = tuple(s.away_from_default())

            def ask(self, row: dict[str, Any]) -> dict[str, Any]:
                for kind in kinds:
                    launcher.request(kind, launcher.call_s)
                return {"verdict": "pass", "gold_packed": True, "gold_cited": True, "refused": False,
                        "finish": "stop", "state": "accepted", "prompt_tokens": 9000, "packed": 16,
                        "completion_tokens": 600, "reasoning_tokens": 0, "seconds": 1.0}

            def stop(self) -> None:
                pass

        return Agent()


@pytest.mark.parametrize(("site", "arm", "per_answer"), [
    ({}, (("ANSWER_HIT_LIMIT", "32"),), (5, 5)),                      # packing: as served
    ({}, (("ANSWER_SELECT_ENABLED", "false"),), (5, 3)),               # no selection requests
    ({}, (("RESEARCH_MODE_ENABLED", "true"),), (5, 9)),                # 2 rounds x (count + plan x 2)
    ({"RESEARCH_MODE_ENABLED": "true"}, (("RESEARCH_MAX_ROUNDS", "1"),), (9, 6)),
    ({"RESEARCH_MODE_ENABLED": "true", "RESEARCH_SELECT_ENABLED": "true"},
     (("RESEARCH_MAX_ROUNDS", "1"),), (11, 8)),                        # selection x 2 kept
], ids=["packed", "selection off", "research on", "fewer rounds", "research keeps selection"])
def test_each_runs_answers_are_charged_what_its_process_can_send(
        tmp_path: Path, site: dict[str, str], arm: tuple[tuple[str, str], ...],
        per_answer: tuple[int, int]) -> None:
    """Counted from the endpoint's side (LLM_STREAM, selection and completion prompt counts on):
    every answer of every run is charged exactly the requests its process sent for it, the
    baseline runs at the serving configuration's count and the candidate at the arm's, and
    each process start its one count."""
    from mainframe_rag.config import Settings

    env = {"PATH": os.environ.get("PATH", ""), "LLM_BASE_URL": "http://gateway.invalid/v1",
           "LLM_MODEL_REASONING": "m", "LLM_STREAM": "true", "REQUEST_DEADLINE_S": "270",
           "SITE_EVAL_ARMS": sn.site_arms.label(arm), "SITE_EVAL_ROWS": "48", "SITE_EVAL_PAUSE_S": "1",
           "SITE_EVAL_MAX_CALLS": "20000", **site}
    with sn._environ(sn.child_env(env)):
        serving = Settings()
    plan = dataclasses.replace(sn.plan_from_env(env, serving), arms=sn.arm_plans(env, serving))
    world = World(settings=tuple(serving.away_from_default()))
    agents = ArmRequestAgents(world, RequestModel(), env)
    assert arm_run(tmp_path, world, job(0), plan, agents) == 0       # the rehearsal: no arm
    agents.model.log.clear()
    agents.per_answer.clear()
    assert arm_run(tmp_path, world, job(1), plan, agents) == 0
    assert last(tmp_path)["reason"] == "complete"
    assert (agents.per_answer["base-1"], agents.per_answer[sn.CANDIDATE]) == per_answer
    assert agents.per_answer["base-2"] == per_answer[0]
    units = sn.read_lines(tmp_path / "nights" / job(1) / "units.jsonl")[0]
    assert {u["run"]: u["calls"] for u in units} == {
        "base-1": per_answer[0], sn.CANDIDATE: per_answer[1], "base-2": per_answer[0]}
    calls = sn.read_lines(tmp_path / "nights" / job(1) / "calls.jsonl")[0]
    charged = sum(r["calls"] for r in calls if r.get("kind") == "charge" and r.get("step") != "gold")
    assert len(agents.model.log) == charged                 # exact: every answer at its bound



def test_an_arm_reaches_only_its_candidate_process_and_replaces_the_site_value() -> None:
    """The arm's keys override the pod's own value of the same key in the candidate's
    environment only; no allow-listed key is one the night removes or switches for its
    processes (it would never reach them), and each is an operator key with a bounded range."""
    from scripts.airgap import operator_keys

    pod = {"PATH": "/bin", "ANSWER_HIT_LIMIT": "20", "QDRANT_API_KEY": "k"}
    child = sn.arm_env(sn.child_env(pod), (("ANSWER_HIT_LIMIT", "32"),))
    assert child["ANSWER_HIT_LIMIT"] == "32" and pod["ANSWER_HIT_LIMIT"] == "20"
    assert sn.arm_env(sn.child_env(pod), ()) == sn.child_env(pod)
    for key in sn.site_arms.ARM_KEYS:
        assert key not in sn.CHILD_SWITCHES and not key.startswith(tuple(sn.CHILD_FAMILIES)), key
        entry = operator_keys.OPERATOR_KEYS_BY_NAME[key]
        assert entry.key_type in ("bool", "enum") or (
            entry.key_type == "int" and None not in (entry.min_value, entry.max_value)), key


def test_a_kill_at_every_write_of_an_arms_night_closes_it_with_the_same_numbers(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The kill harness over a night that runs an arm's three runs: after any kill, the
    replacement pod of the same night closes the comparison with the numbers of the night
    that was never killed, verdict included."""
    plan = dataclasses.replace(SMALL, arms=ARM_PLAN.arms[:1])
    effects = {"ANSWER_HIT_LIMIT:32": {"lift": True, "counts": {"packed": 32}}}
    seed_root = tmp_path / "seed"
    world = World()
    assert arm_run(seed_root, world, job(0), plan, ArmAgents(world, plan, effects)) == 0
    clean = tmp_path / "clean"
    shutil.copytree(seed_root, clean)
    counter = _arm_kill(monkeypatch, at=10**9)
    world = World()
    assert arm_run(clean, world, job(1), plan, ArmAgents(world, plan, effects)) == 0
    writes, expected = counter[0], _closing(clean)
    assert writes > 40 and expected[-1]["arm"] == "ANSWER_HIT_LIMIT:32" and "primary" in expected[-1]
    monkeypatch.undo()
    for at in range(1, writes + 1):
        root = tmp_path / f"k{at}"
        shutil.copytree(seed_root, root)
        world = World()
        _arm_kill(monkeypatch, at)
        with pytest.raises(Kill):
            arm_run(root, world, job(1), plan, ArmAgents(world, plan, effects))
        monkeypatch.undo()
        world.asks = 0
        assert arm_run(root, world, job(1), plan, ArmAgents(world, plan, effects)) == 0, at
        assert _closing(root) == expected, at
        shutil.rmtree(root)



def test_the_page_renders_a_recommendation_without_token_counts_and_a_worse_guard_alone(
        tmp_path: Path) -> None:
    """Rows asked over /v1/chat carry no token counts: the recommendation still renders, with
    the cost it has. A comparison better on the primary signal with a worse guard says so,
    and not that no difference was shown."""
    for refused_more, expected in ((0, "RECOMMENDATION (candidate): put ANSWER_HIT_LIMIT=32"),
                                   (30, "no recommendation: a guard is worse (not_refused)")):
        rows, have, arm = _verdict_rows(200, (19, 19), (4, 4), refused_more)
        for unit in have.values():
            unit.update(prompt_tokens=None, completion_tokens=None)
        root = tmp_path / str(refused_more)
        root.mkdir()
        sn.append_line(root / sn.LEDGER, {"kind": "comparison", "comparison": 1, "state": "closed",
                                          "reason": "complete", "rows": 200, **sn.arm_numbers(rows, have, arm)})
        text = sn.page(root)
        assert expected in text and ("no difference shown" in text) is False, text
    assert "it packs more" in sn.page(tmp_path / "0")



_SETTINGS_AGENT = """
import http.server, json, sys
from mainframe_rag.config import Settings
port = int(sys.argv[sys.argv.index("--port") + 1])
print(json.dumps({"action": "settings_away_from_default", "settings": Settings().away_from_default()}),
      flush=True)
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200 if self.path == "/livez" else 404)
        self.end_headers()
    def log_message(self, *args):
        pass
http.server.HTTPServer(("127.0.0.1", port), H).serve_forever()
"""


def test_the_real_launcher_starts_the_candidate_with_exactly_the_arm_and_the_baseline_without(
        tmp_path: Path) -> None:
    """A real Settings in a child of the module's own launcher: the candidate's start-up list
    is the one the night planned for the arm (the site's own value of the key replaced), it
    differs from the baseline's in exactly the arm's key, and the baseline's is the serving
    list."""
    import sys

    from mainframe_rag.config import Settings

    src = str(Path(sn.__file__).resolve().parents[2])
    env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": src, "ORT_DISABLE_TELEMETRY": "1",
           "LLM_BASE_URL": "http://gateway.invalid/v1", "LLM_MODEL_REASONING": "m", "ANSWER_HIT_LIMIT": "20",
           "FEEDBACK_ENABLED": "true"}
    with sn._environ(sn.child_env(env)):
        serving = tuple(Settings().away_from_default())
    with sn._environ(sn.child_env(env)):
        arm = sn.arm_plan(env, Settings(), (("ANSWER_HIT_LIMIT", "32"),))
    agents = sn.SiteAgents(env, tmp_path, start_s=60, argv=[sys.executable, "-c", _SETTINGS_AGENT])
    candidate = agents.start(sn.CANDIDATE, arm.keys, arm.route)
    baseline = agents.start("base-1")
    try:
        assert candidate is not None and baseline is not None
        assert candidate.settings == arm.expected and "ANSWER_HIT_LIMIT=32" in candidate.settings
        assert baseline.settings == serving and "ANSWER_HIT_LIMIT=20" in serving
        assert arm.applicable(serving)
    finally:
        for agent in (candidate, baseline):
            if agent is not None:
                agent.stop()



@pytest.mark.parametrize(("searches", "shown"), [(1, False), (2, True)], ids=["first search only", "a follow-up"])
def test_a_research_arm_is_shown_only_by_a_follow_up_search(searches: int, shown: bool) -> None:
    """Every research turn reports its first, ordinary search: a candidate whose turns never
    searched again did not plan anything, and closes void however much better it cites."""
    rows, have, _ = _verdict_rows(200, (19, 19), (4, 4))
    arm = make_arm(("RESEARCH_MODE_ENABLED", "true"), kinds=((sn.site_arms.RESEARCH, 1),))
    for (_, run), unit in have.items():
        unit["research"] = searches if run == sn.CANDIDATE else 0
    got = sn.arm_numbers(rows, have, arm)
    assert (got["shown"], got["recommendation"]) == (shown, "candidate" if shown else "none")


def test_a_lower_research_search_limit_is_shown_by_fewer_searches_than_both_baselines() -> None:
    rows, have, _ = _verdict_rows(200, (19, 19), (4, 4))
    arm = make_arm(("RESEARCH_MAX_SEARCHES", "2"), kinds=((sn.site_arms.RESEARCH_LIMIT, -1),))
    for (_, run), unit in have.items():
        unit["research"] = 2 if run == sn.CANDIDATE else 3
    assert sn.arm_numbers(rows, have, arm)["shown"] is True


def test_unset_and_none_run_no_arm_and_default_runs_the_release_list() -> None:
    """An upgrade alone adds no arm to a site that already runs the night."""
    from mainframe_rag.config import Settings

    env = {"PATH": os.environ.get("PATH", ""), "LLM_BASE_URL": "http://gateway.invalid/v1",
           "LLM_MODEL_REASONING": "m"}
    with sn._environ(sn.child_env(env)):
        serving = Settings()
    assert sn.arm_plans(env, serving) == sn.arm_plans({**env, "SITE_EVAL_ARMS": "none"}, serving) == ()
    listed = sn.arm_plans({**env, "SITE_EVAL_ARMS": "default"}, serving)
    assert [a.keys for a in listed] == list(sn.site_arms.parse_arms(sn.site_arms.DEFAULT_ARMS))
    with pytest.raises(sn.PlanError):            # padded: validate refuses it too
        sn.arm_plans({**env, "SITE_EVAL_ARMS": " ANSWER_HIT_LIMIT:32"}, serving)


def _plans(arms: str) -> tuple[Any, ...]:
    from mainframe_rag.config import Settings

    env = {"PATH": os.environ.get("PATH", ""), "LLM_BASE_URL": "http://gateway.invalid/v1",
           "LLM_MODEL_REASONING": "m"}
    with sn._environ(sn.child_env(env)):
        serving = Settings()
    return sn.arm_plans({**env, "SITE_EVAL_ARMS": arms}, serving)


def test_an_arm_typed_with_a_padded_integer_and_pairs_out_of_order_is_its_canonical_arm() -> None:
    """The value reaches the pod as the operator typed it: the same arm, under the same ledger
    name, as its canonical spelling; a repeat in another spelling is still refused."""
    typed = _plans("ANSWER_HIT_LIMIT:032+ANSWER_EXPAND_ENABLED:false")
    assert typed == _plans("ANSWER_EXPAND_ENABLED:false+ANSWER_HIT_LIMIT:32")
    assert [sn.site_arms.label(plan.keys) for plan in typed] == ["ANSWER_EXPAND_ENABLED:false+ANSWER_HIT_LIMIT:32"]
    with pytest.raises(sn.PlanError):
        _plans("ANSWER_HIT_LIMIT:32,ANSWER_HIT_LIMIT:032")


def test_a_word_where_the_key_takes_a_number_is_an_arm_the_site_cannot_run() -> None:
    """The grammar admits the word; the key's own form refuses it, so the arm closes as not
    applicable instead of stopping the night."""
    [plan] = _plans("ANSWER_HIT_LIMIT:low")
    assert (plan.expected, plan.kinds) == (None, ())


def test_an_arm_whose_candidate_answers_nothing_on_three_nights_is_not_runnable_and_the_list_moves_on(
        tmp_path: Path) -> None:
    world = World()
    agents = ArmAgents(world, ARM_PLAN, {"ANSWER_HIT_LIMIT:32": {"fail": True},
                                         "RETRIEVE_MAX_CHUNKS_PER_DOC:3": {"counts": {"docs": 9}}})
    assert arm_run(tmp_path, world, job(0), ARM_PLAN, agents) == 0
    for day in range(1, 1 + sn.ARM_STALL_NIGHTS):
        arm_run(tmp_path, world, job(day), ARM_PLAN, agents)
        assert last(tmp_path)["reason"] == "endpoint_pressure" and comparisons(tmp_path) == []
    assert arm_run(tmp_path, world, job(1 + sn.ARM_STALL_NIGHTS), ARM_PLAN, agents) == 0
    stalled, moved_on = comparisons(tmp_path)
    assert (stalled["state"], stalled["reason"], stalled["arm"]) == ("void", "arm_not_runnable", "ANSWER_HIT_LIMIT:32")
    assert (moved_on["reason"], moved_on["arm"]) == ("complete", "RETRIEVE_MAX_CHUNKS_PER_DOC:3")
    assert json.loads(sn.receipt(tmp_path))["arms_not_runnable"] == 1


# ---- the arms for selection's candidates, the reading window, whole reading, research selection ----

def _site_plans(arms: str, **site: str) -> tuple[Any, ...]:
    """The arms as a pod with these serving keys plans them."""
    from mainframe_rag.config import Settings

    env = {"PATH": os.environ.get("PATH", ""), "LLM_BASE_URL": "http://gateway.invalid/v1",
           "LLM_MODEL_REASONING": "m", "REQUEST_DEADLINE_S": "270", **site}
    with sn._environ(sn.child_env(env)):
        serving = Settings()
    return sn.arm_plans({**env, "SITE_EVAL_ARMS": arms}, serving)


_RESEARCH_ON = {"RESEARCH_MODE_ENABLED": "true"}


@pytest.mark.parametrize(("arms", "site", "kinds", "route", "positions"), [
    ("ANSWER_SELECT_CANDIDATES:64", {}, (("offered", 1),), "answer", False),
    ("ANSWER_SELECT_CANDIDATES:24", {}, (("offered", -1),), "answer", False),
    ("ANSWER_WINDOW_ENABLED:true", {}, (("window", 1),), "answer", True),
    ("ANSWER_WINDOW_PER_SIDE:16", {"ANSWER_WINDOW_ENABLED": "true"}, (("window_size", 1),), "answer", True),
    ("ANSWER_WINDOW_BUDGET:64+ANSWER_WINDOW_HITS:16", {"ANSWER_WINDOW_ENABLED": "true"},
     (("window_size", 0),), "answer", True),
    ("ANSWER_WINDOW_BUDGET:512+ANSWER_WINDOW_ENABLED:true+ANSWER_WINDOW_HITS:16+ANSWER_WINDOW_PER_SIDE:16", {},
     (("window", 1),), "answer", True),
    ("READ_WHOLE_ENABLED:true", {}, (("whole", 1),), "answer", False),
    ("RESEARCH_SELECT_ENABLED:true", _RESEARCH_ON, (("research_select", 1),), "chat", False),
    ("RESEARCH_MODE_ENABLED:true+RESEARCH_SELECT_ENABLED:true", {}, (("research_select", 1),), "chat", False),
    ("ANSWER_SELECT_CANDIDATES:64+RESEARCH_MAX_ROUNDS:1", {**_RESEARCH_ON, "RESEARCH_SELECT_ENABLED": "true"},
     (("offered", 1), ("research_limit", -1)), "chat", False),
    ("ANSWER_SELECT_TIMEOUT_S:5", {}, (("select_timeout", 1),), "answer", False),
    ("ANSWER_SELECT_TIMEOUT_S:60", {"ANSWER_SELECT_TIMEOUT_S": "30"}, (("select_timeout", -1),), "answer", False),
], ids=["more candidates", "fewer candidates", "window on", "window wider", "window opposite ways",
        "window on with its sizes", "whole reading", "research keeps selection",
        "research on keeping selection", "candidates on research turns that keep selection",
        "a selection bound where none was", "a looser selection bound"])
def test_each_new_arm_key_is_shown_by_its_own_kind(
        arms: str, site: dict[str, str], kinds: tuple[tuple[str, int], ...], route: str, positions: bool) -> None:
    """The kind that shows each key, in the arm's direction; a window size beside the window
    switch, and the research switch beside research selection, leave the showing to the other
    key's kind (an arm on both is shown only by what the second key adds)."""
    [plan] = _site_plans(arms, **site)
    assert plan.expected is not None
    assert (plan.kinds, plan.route, plan.positions) == (kinds, route, positions)


@pytest.mark.parametrize(("arms", "site"), [
    ("ANSWER_SELECT_CANDIDATES:64", {"ANSWER_SELECT_ENABLED": "false"}),
    ("ANSWER_SELECT_CANDIDATES:12", {}),                                  # at or below the hit limit
    ("ANSWER_WINDOW_ENABLED:true", {"ANSWER_EXPAND_ENABLED": "false"}),
    ("ANSWER_WINDOW_PER_SIDE:16", {}),                                    # the window stays off
    ("RESEARCH_SELECT_ENABLED:true", {}),                                 # research mode stays off
    ("RESEARCH_SELECT_ENABLED:true", {**_RESEARCH_ON, "ANSWER_SELECT_ENABLED": "false"}),
    ("RESEARCH_MODE_ENABLED:false+RESEARCH_SELECT_ENABLED:true", _RESEARCH_ON),
    ("ANSWER_SELECT_CANDIDATES:64+RESEARCH_MAX_ROUNDS:1", _RESEARCH_ON),   # research turns bypass selection
    ("ANSWER_SELECT_CANDIDATES:64+RESEARCH_MODE_ENABLED:true", {}),
    ("ANSWER_SELECT_TIMEOUT_S:5", {"ANSWER_SELECT_ENABLED": "false"}),
    ("ANSWER_SELECT_TIMEOUT_S:5", {"ANSWER_SELECT_CANDIDATES": "12"}),   # at or below the hit limit
    ("ANSWER_SELECT_TIMEOUT_S:5+RESEARCH_MAX_ROUNDS:1", _RESEARCH_ON),    # research turns bypass selection
], ids=["selection off", "candidates within the hit limit", "expansion off", "window off",
        "research off", "selection off on research", "research turned off",
        "candidates on research turns", "candidates with research turned on",
        "bound with selection off", "bound with candidates within the hit limit", "bound on research turns"])
def test_an_arm_whose_setting_cannot_act_at_this_site_is_not_applicable(arms: str, site: dict[str, str]) -> None:
    [plan] = _site_plans(arms, **site)
    assert plan.expected is None and not plan.applicable(())


def _shown(arms: str, site: dict[str, str], base: dict[str, int], cand: dict[str, int]) -> bool | None:
    [plan] = _site_plans(arms, **site)
    rows, have, _ = _verdict_rows(200, (19, 19), (4, 4))
    for (_, run), unit in have.items():
        unit.update(cand if run == sn.CANDIDATE else base)
    return sn.arm_numbers(rows, have, plan)["shown"]


@pytest.mark.parametrize(("arms", "site", "base", "moved"), [
    ("ANSWER_SELECT_CANDIDATES:64", {}, {"offered": 40}, {"offered": 64}),
    ("ANSWER_WINDOW_ENABLED:true", {}, {"window": 0}, {"window": 12}),
    ("ANSWER_WINDOW_HITS:16", {"ANSWER_WINDOW_ENABLED": "true"}, {"window": 40}, {"window": 70}),
    ("READ_WHOLE_ENABLED:true", {}, {"whole": 0}, {"whole": 1}),
    ("RESEARCH_SELECT_ENABLED:true", _RESEARCH_ON, {"research": 2, "offered": 0}, {"research": 2, "offered": 40}),
    ("RESEARCH_MODE_ENABLED:true+RESEARCH_SELECT_ENABLED:true", {},
     {"research": 0, "offered": 40}, {"research": 2, "offered": 40}),
    ("ANSWER_SELECT_TIMEOUT_S:5", {}, {"select_timeouts": 0}, {"select_timeouts": 1}),
], ids=["candidates", "window", "window hits", "whole", "research selection", "research on with selection",
        "selection bound"])
def test_a_new_arm_is_shown_when_its_count_moves_and_void_when_it_does_not(
        arms: str, site: dict[str, str], base: dict[str, int], moved: dict[str, int]) -> None:
    assert _shown(arms, site, base, moved) is True
    assert _shown(arms, site, base, base) is False


def test_research_on_with_selection_is_not_shown_by_follow_up_searches_alone() -> None:
    """The baseline of this arm is an ordinary chat turn, where selection runs: the candidate's
    research turns searched again, but selection never ran on them."""
    assert _shown("RESEARCH_MODE_ENABLED:true+RESEARCH_SELECT_ENABLED:true", {},
                  {"research": 0, "offered": 40}, {"research": 3, "offered": 0}) is False


@pytest.mark.parametrize(("effect", "reason"), [
    ({"counts": {"select_timeouts": 1}}, "complete"),
    ({}, "arm_not_shown"),
], ids=["calls cut", "no call reached the bound"])
def test_a_selection_bound_arm_is_void_when_no_call_reached_the_bound(
        tmp_path: Path, effect: dict[str, Any], reason: str) -> None:
    """The kept units carry the turns whose selection call the bound cut: a night where none
    was cut closes the arm void, as a window arm that added nothing does."""
    arm = make_arm(("ANSWER_SELECT_TIMEOUT_S", "5"), kinds=(("select_timeout", 1),))
    plan = dataclasses.replace(PLAN, arms=(arm,))
    world = World()
    agents = ArmAgents(world, plan, {"ANSWER_SELECT_TIMEOUT_S:5": effect})
    assert arm_run(tmp_path, world, job(0), plan, agents) == 0
    assert arm_run(tmp_path, world, job(1), plan, agents) == 0
    assert (comparisons(tmp_path)[0]["reason"], comparisons(tmp_path)[0]["arm"]) == (
        reason, "ANSWER_SELECT_TIMEOUT_S:5")


def test_a_window_arm_on_a_generation_without_reading_positions_is_not_applicable(tmp_path: Path) -> None:
    """Asked of the serving generation before any question: none of its points stores a reading
    position, so the window arm closes as not applicable and the next arm runs; a site whose
    generation cannot be read for it runs the arm (its rows decide)."""
    window = dataclasses.replace(make_arm(("ANSWER_WINDOW_ENABLED", "true"), kinds=(("window", 1),)),
                                 positions=True)
    plan = dataclasses.replace(PLAN, arms=(window, ARM_PLAN.arms[0]))
    world = World()
    world.positions = False
    agents = ArmAgents(world, plan, {"ANSWER_HIT_LIMIT:32": {"counts": {"packed": 32}}})
    assert arm_run(tmp_path, world, job(0), plan, agents) == 0
    assert arm_run(tmp_path, world, job(1), plan, agents) == 0
    assert [(c["reason"], c["arm"]) for c in comparisons(tmp_path)] == [
        ("arm_not_applicable", "ANSWER_WINDOW_ENABLED:true"), ("complete", "ANSWER_HIT_LIMIT:32")]
    assert all(arm != window.keys for _, arm, _ in agents.with_arm)
    unknown = World()
    unknown.positions = None
    other = tmp_path / "unknown"
    agents = ArmAgents(unknown, plan, {"ANSWER_WINDOW_ENABLED:true": {"counts": {"window": 9}}})
    assert arm_run(other, unknown, job(0), plan, agents) == 0
    assert arm_run(other, unknown, job(1), plan, agents) == 0
    assert (comparisons(other)[0]["reason"], comparisons(other)[0]["arm"]) == ("complete", "ANSWER_WINDOW_ENABLED:true")


@pytest.mark.parametrize(("doc_id", "cite", "refusal"), [
    pytest.param("nightrun", "nightrun Night Run Notes, Batch window > Holds, p. 3",
                 "The excerpts do not cover the hold.", id="single-token-stem-beside-a-refusal"),
    pytest.param("SA22-0000-00", "SA22-0000-00 Synthetic Reference, Chapter 2 > IEA500I, p. 1-6",
                 "I cannot provide the private key.", id="one-sentence-security-refusal"),
])
def test_the_refused_field_reads_an_exact_supplied_line_as_the_agent_does(
        doc_id: str, cite: str, refusal: str) -> None:
    """An exact supplied citation line beside a refusal is part of the answer, as the agent
    reads it, so the answer is not refused; the refusal alone is."""
    row = {"verdict": "fail", "answer": f"{cite}\n{refusal}", "finish_reason": "stop",
           "verification_state": "unverified_draft", "elapsed_ms": 10, "final_hits": [],
           "supplied_evidence_meta": [{"index": 1, "doc_id": doc_id, "cited": False}]}
    final = {"hits": [], "supplied_evidence": [{"index": 1, "doc_id": doc_id, "citation": cite}]}
    assert sn.answer_fields(row, {}, final)["refused"] is False
    assert sn.answer_fields({**row, "answer": refusal}, {}, final)["refused"] is True
