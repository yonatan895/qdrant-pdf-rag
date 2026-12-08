"""The scheduled site evaluation's night (eval.site_night): state derived from append-only files,
the stop rules, the rehearsal, the allow-list. Fakes stand at the three seams only: the identity
reading, the question generator and the agent process; the files, the stop rules and the records
are the module's own."""

from __future__ import annotations

import functools
import hashlib
import json
import os
import shutil
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from mainframe_rag.eval import site_night as sn

CANARY = "CANARY-SITE-EVAL-TEXT-5d1e"
DAY = 1440
BASE_MINUTE = 29_000_000  # a scheduled minute in 2025; nights are days after it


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


class FakeGenerator:
    def __init__(self, world: World) -> None:
        self.w = world

    def _call(self, gate: sn.CallGate) -> bool:
        """One generator call through the night's gate, as the real generator's model makes it."""
        self.w.gen_calls += 1
        self.w.real_calls += 1
        self.w.clock.t += 6
        ok = not self.w.gold_all_errors and self.w.gen_calls not in self.w.gen_fail
        gate.after(ok)
        return ok

    def part(self, *, seed: int, start: int, size: int, want: int | None, seen: set[str],
             gate: sn.CallGate) -> sn.GoldPart:
        if self.w.model_down:
            raise sn.Unreachable
        rows: list[dict[str, Any]] = []
        asked = failed = calls = 0
        try:
            for i in range(start, min(start + size, self.w.corpus)):
                if want is not None and len(rows) >= want:
                    break
                asked += 1
                calls += 1
                if not self._call(gate):
                    failed += 1
                    continue
                calls += 1
                if not self._call(gate):
                    failed += 1
                    continue
                if _u("keep", seed, i) >= self.w.kept_rate:
                    continue
                rows.append({
                    "id": "GEN-" + hashlib.sha256(f"{seed}-{i}".encode()).hexdigest()[:12],
                    "query": f"question {i} {CANARY}", "query_class": "diagnostic",
                    "expected_behavior": "answer", "expected_doc_ids": ["DOC"],
                    "gold_chunk_ids": [f"chunk-{seed}-{i}"], "status": "candidate",
                    "source": "generated", "lexical_overlap": round(_u("ov", i), 3)})
        except sn.EndpointPressure:
            return sn.GoldPart(rows=[], manifest={}, calls=calls, sampled=0, model_errors=0,
                               failed_calls=failed, pressure=True)
        dropped = {"model_error": failed, "not_answerable": asked - failed - len(rows)}
        manifest = {"seed": seed, "rules_version": "v1", "counts": {
            "sampled": asked, "kept": len(rows), "dropped": dropped}}
        return sn.GoldPart(rows=rows, manifest=manifest, calls=calls, sampled=asked,
                           model_errors=failed, failed_calls=failed)


class FakeAgent:
    def __init__(self, world: World, run: str) -> None:
        self.w = world
        self.run = run
        self.settings = (("UNEXPECTED=1",) if world.wrong_settings else world.settings)
        self.stopped = False

    def ask(self, row: dict[str, Any]) -> dict[str, Any]:
        self.w.asks += 1
        self.w.clock.t += 12
        if self.w.build_changes_at == self.w.asks:
            self.w.build = "build-b"
        if self.w.asks in self.w.error_asks:
            self.w.real_calls += 1
            return {"error": "upstream_error", "seconds": 1.0, "answer": CANARY}
        self.w.real_calls += 3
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


def _closing(root: Path) -> list[dict[str, Any]]:
    return [{k: v for k, v in c.items() if k != "night"} for c in comparisons(root)]


@pytest.mark.parametrize("width", [1, 2])
def test_a_kill_at_every_write_then_the_same_night_closes_with_the_same_numbers(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, width: int) -> None:
    plan = sn.Plan(**{**PLAN.__dict__, "concurrency": width})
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
        assert _closing(root) == expected, at
        assert last(root)["reason"] == "complete", at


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


@pytest.mark.parametrize("width", [1, 2])
def test_model_calls_of_one_night_over_every_pod_stay_within_the_ceiling_plus_one_unit(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, width: int) -> None:
    """A killed pod loses the record of at most the batch it was asking: one unit per answer
    in flight."""
    plan = sn.Plan(rows=48, window_minutes=720, max_calls=400, pause_s=0, unit_calls=3,
                   passage_calls=2, concurrency=width)
    seed_root = tmp_path / "seed"
    world = World()
    rehearsed(seed_root, world)
    for at in (3, 7, 12, 20, 25, 33, 50, 70, 90):   # in generation, then between ask and record
        root = tmp_path / f"c{at}"
        shutil.copytree(seed_root, root)
        world = World()
        _arm_kill(monkeypatch, at)
        with pytest.raises(Kill):
            run(root, world, job(1), plan)
        monkeypatch.undo()
        run(root, world, job(1), plan)
        assert last(root)["reason"] == "call_ceiling"
        assert world.real_calls <= plan.max_calls + width * plan.unit_calls, at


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
        assert run(root, world, job(1)) == 3
        return world, job(2), PLAN               # the second void: the wait starts after it
    if kind == "corpus_changed":
        world.asks, world.build_changes_at = 0, 10
        return world, job(1), PLAN
    plan = sn.Plan(**{**PLAN.__dict__, "max_calls": 200})
    run(root, world, job(1), plan)              # the comparison stays open: ceiling
    world.release = "r2"                        # identity_changed, then the new release's rehearsal
    return world, job(2), PLAN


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
        _days(root, world, range(1, last_day + 1))
        return world, job(last_day + 1)
    if kind == "pressure_part":
        world.gen_fail = {world.gen_calls + n for n in (1, 2, 3)}
        return world, job(1)
    return world, job(1)                                  # refuse


def _act(kind: str, root: Path, world: World, name: str) -> int:
    if kind == "refuse":
        world.clock.at_job(name)
        return night(root, world, name, PLAN).refuse("failed", "config_mismatch")
    return run(root, world, name)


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
        assert _act(kind, root, w, name) == code, at
        _one_terminal_per_night_and_no_duplicate_unit(root)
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


def test_three_failed_calls_in_a_row_end_the_night_across_the_two_runs(tmp_path: Path) -> None:
    """The count of failed calls belongs to the night, not to one agent process: two failed
    answers at the end of base-1 and one at the start of base-2 end it."""
    world = World()
    rehearsed(tmp_path, world)
    world.asks, world.error_asks = 0, {PLAN.rows - 1, PLAN.rows, PLAN.rows + 1}
    assert run(tmp_path, world, job(1)) == 0
    assert (last(tmp_path)["reason"], last(tmp_path)["errors"]) == (
        "endpoint_pressure", {"upstream_error": 3})
    assert world.asks == PLAN.rows + 1
    assert not comparisons(tmp_path)    # the comparison stays open


@pytest.mark.parametrize("stop", [1, 3, 5])
def test_failed_answers_in_a_row_end_the_night_at_the_key_two_at_a_time(tmp_path: Path, stop: int) -> None:
    """Two answers at a time: failures are counted in row order, so the night ends at the
    key's count; at most the one other answer of the last batch was already made."""
    plan = sn.Plan(**{**PLAN.__dict__, "concurrency": 2, "stop_after_failures": stop})
    world = World()
    rehearsed(tmp_path, world)
    first = 11
    world.asks, world.error_asks = 0, set(range(first, first + 20))
    assert run(tmp_path, world, job(1), plan) == 0
    record = last(tmp_path)
    assert (record["reason"], record["errors"]) == ("endpoint_pressure", {"upstream_error": stop})
    assert first + stop - 1 <= world.asks <= first + stop       # the stop's own batch, no more
    units = sn.read_lines(tmp_path / "nights" / job(1) / "units.jsonl")[0]
    assert len(units) == first - 1 + stop                       # written in row order up to the stop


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
    run(tmp_path, world, job(1), plan, late_s=45 * 60)
    assert last(tmp_path)["reason"] == "window_closed"
    end = sn.scheduled_minute(job(1)) * 60 + 60 * 60
    # It stops at the first check after the end: within one part or one unit of it.
    assert world.clock.t <= end + PART_S + 12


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
    night(tmp_path, world, name, plan).run()
    assert last(tmp_path)["reason"] == "window_closed"
    assert world.clock.t <= sn.scheduled_minute(name) * 60 + 60 * 60 + PART_S + 12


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
    _arm_kill(monkeypatch, at=6)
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
    "console": {"UI_ENABLED": "true"},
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


def test_the_smallest_call_ceiling_lets_a_rehearsal_finish_at_its_upper_bound() -> None:
    """MIN_CALLS is the rehearsal's worst case (LLM_STREAM and selection on), so any ceiling
    validate accepts can pass a rehearsal and generate a part; one below it never could."""
    from types import SimpleNamespace

    unit, passage = sn.call_bounds(SimpleNamespace(llm_stream=True, answer_select_enabled=True))
    worst = sn.REHEARSAL_PASSAGES * passage + sn.REHEARSAL_ROWS * len(sn.RUNS) * unit
    assert worst <= sn.MIN_CALLS < worst + 10
    assert sn.PART_PASSAGES * passage <= sn.MIN_CALLS
    plain = SimpleNamespace(llm_stream=False, answer_select_enabled=True)
    assert sn.plan_from_env({"SITE_EVAL_MAX_CALLS": "100"}, plain).max_calls == 100
    assert sn.plan_from_env({}, plain) == sn.Plan()
    assert sn.plan_from_env({"SITE_EVAL_PAUSE_S": "1e-07"}, plain).pause_s == 1e-07
    for raw in ("99", "20001", "-1", "1e3", "600.0"):
        with pytest.raises(sn.PlanError):
            sn.plan_from_env({"SITE_EVAL_MAX_CALLS": raw}, plain)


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

    def __init__(self, world: World, fail: Any) -> None:
        from tests.test_gold_candidates import ModelDouble

        self.w = world
        self.fail = fail
        self.inner = ModelDouble()
        self.n = 0
        self.log: list[tuple[float, float, bool]] = []    # (arrival, seconds, failed)

    def complete(self, system: str, user: str) -> str:
        from mainframe_rag.eval import gold_candidates as gc

        self.n += 1
        failed = bool(self.fail(self.n))
        self.log.append((self.w.clock.t, self.GEN_CALL_S, failed))
        self.w.clock.t += self.GEN_CALL_S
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
                self.log.append((arrival, 12.0, answer.get("error") is not None))
                return answer

            agent.ask = timed  # type: ignore[method-assign]
        return agent


def _gen_settings() -> Any:
    from types import SimpleNamespace

    return SimpleNamespace(qdrant_collection="c", llm_model_reasoning="m1",
                           llm_reasoning_effort_simple="low", llm_base_url="",
                           model_request_args=lambda: SimpleNamespace(effort_transport="body",
                                                                      extra_body={}))


def _real_generator_nights(root: Path, world: World, model: ArrivalModel, days: range,
                           plan: sn.Plan) -> list[dict[str, Any]]:
    """Nights with the real SiteGenerator (sampler, prompts, filters) over a reader double;
    per night: its record, the calls in arrival order and the real model calls made."""
    from tests.test_gold_candidates import ReaderDouble, _grid

    client = ReaderDouble(_grid(per=400))
    out = []
    for day in days:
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
        out.append({"code": code, "record": last(root), "calls": calls,
                    "real": len(model.log) - start_gen + world.real_calls - start_real})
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
    in_row = 0
    for _, _, failed in calls:
        in_row = in_row + 1 if failed else 0
        # The stop is counted in row order; the rest of the batch it fell in was already made.
        assert in_row <= plan.stop_after_failures + plan.concurrency - 1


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
    generated = [c for n in degraded + healthy for c in n["calls"] if c[1] == ArrivalModel.GEN_CALL_S]
    assert max(_in_flight(generated, plan.pause_s)) == 0           # generation: one at a time
    busy = max(_in_flight([c for n in degraded + healthy for c in n["calls"]], plan.pause_s))
    assert busy == plan.concurrency - 1                             # the key's width is used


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
    settled = [r for r in sn.read_lines(tmp_path / sn.LEDGER)[0] if r.get("kind") == "settled"]
    assert settled and settled[-1]["calls"] >= stop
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
    first = generator.part(seed=1, start=0, size=4, want=None, seen=seen, gate=gate)
    second = generator.part(seed=1, start=4, size=4, want=None, seen=seen, gate=gate)
    assert (first.sampled, second.sampled) == (4, 4) and first.calls == 8
    assert not {r["id"] for r in first.rows} & {r["id"] for r in second.rows}
    again = sn.SiteGenerator(settings, per_call=1, client=ReaderDouble(_grid(per=6)), model=ModelDouble())
    assert [r["id"] for r in again.part(seed=1, start=0, size=4, want=None, seen=set(),
                                        gate=gate).rows] == [r["id"] for r in first.rows]
    rehearsal = sn.SiteGenerator(settings, per_call=2, client=ReaderDouble(_grid(per=6)), model=ModelDouble())
    small = rehearsal.part(seed=0, start=0, size=20, want=2, seen=set(), gate=gate)
    assert len(small.rows) == 2 and small.sampled == 2 and small.calls == 8
    assert small.manifest["counts"]["sampled"] == 2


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

    kwargs: dict[str, Any] = {"seed": 1, "start": 0, "size": 2, "want": None, "seen": set(),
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
