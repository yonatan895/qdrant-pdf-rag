"""GitLab broker under concurrent load: correctness first, then latency (docs/agents-vm.md#gitlab-broker).

Host-run, not collected by CI (it starts up to 64 client processes at once and takes minutes):

    flock ~/.cache/agent-tmp/mainframe-rag-heavy.lock mfr-pytest -m 3000 <checkout> \
        tests/devkit_broker_load_contracts.py

The broker runs as its own process from this checkout against a TLS GitLab stand-in
(tests/helpers_broker_load.py) with injectable latency, 429 with Retry-After, 5xx, hangs, slow
drips and connection resets; workers are the real mfr-gitlab client, one process per request.
Each test gets a fresh stand-in and broker state. Budgets are the shipped ones where a test
checks the limits, and raised by the launcher (module constants only, never code) where a test
measures latency or faults, since a 64-worker mix spends the shipped hourly read budget in
seconds. Latency and throughput are host numbers (WSL, 8 CPUs): the gap's VM differs, so they
are recorded, not asserted. MFR_BROKER_LOAD_OUT names a JSON file for the numbers.
Needs git and openssl; standard library and pytest only.
"""
from __future__ import annotations

import contextlib
import importlib.machinery
import importlib.util
import json
import os
import random
import shutil
import signal
import sys
import tempfile
import threading
import time
from collections import Counter
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import helpers_broker_load as h

TOKEN = "glpat-CANARY-" + os.urandom(12).hex()
LEVELS = (8, 16, 32, 64)
RAISED = {"READS_TOTAL": 1_000_000, "PUSHES_TOTAL": 1_000_000, "PUSHES_PER_BRANCH": 1_000_000}
RESULTS: dict = {"token_hits": [], "levels": {}, "faults": {}}


def _broker_module():
    loader = importlib.machinery.SourceFileLoader("mfr_gitlab_broker_load", str(h.BROKER))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[loader.name] = module
    loader.exec_module(module)
    return module


BROKER = _broker_module()
MESSAGES = dict(BROKER.MESSAGES)


@pytest.fixture(scope="module", autouse=True)
def _record():
    if shutil.which("openssl") is None:
        pytest.skip("openssl is not available")
    yield
    out = os.environ.get("MFR_BROKER_LOAD_OUT")
    if out:
        Path(out).write_text(json.dumps(RESULTS, indent=1, sort_keys=True))


class Stack:
    """A fresh stand-in, broker and worker repositories; everything they answered is kept for
    the token scan at teardown."""

    def __init__(self, base: Path, overrides: dict | None) -> None:
        self.base = base
        self.short = Path(tempfile.mkdtemp(prefix="bl-"))
        self.ca, cert, key = h.make_tls(base / "tls")
        (base / "gitlab").mkdir()
        self.fake = h.FakeGitLab(base / "gitlab", TOKEN, (self.ca, cert, key))
        (base / "broker").mkdir()
        self.overrides = overrides
        self.broker = h.start_broker(base / "broker", self.short, self.fake, self.ca, TOKEN, overrides)
        self.answers: list[h.Answer] = []
        self.lock = threading.Lock()
        self.seen_children: list[str] = []

    def call(self, worker: str, cwd: Path, *args: str) -> h.Answer:
        answer = h.check_answer(h.client(self.broker.socket, worker, cwd, *args), MESSAGES)
        with self.lock:
            self.answers.append(answer)
        return answer

    def call_admitted(self, worker: str, cwd: Path, *args: str) -> h.Answer:
        """call, retried while the broker answers busy (GL023), as its message asks a worker to."""
        for _ in range(240):
            answer = self.call(worker, cwd, *args)
            if answer.code != "GL023":
                return answer
            time.sleep(0.25)
        return answer

    def clone(self, name: str, branch: str | None = None) -> Path:
        return h.worker_clone(self.fake, self.base / "work" / name, branch or f"agents/{name}")

    def restart(self, overrides: dict | None = None) -> None:
        self.broker.stop()
        self.broker = h.start_broker(self.base / "broker", self.short, self.fake, self.ca, TOKEN,
                                     self.overrides if overrides is None else overrides)

    def children(self) -> list[int]:
        found = []
        for entry in os.listdir("/proc"):
            if entry.isdigit():
                try:
                    stat = Path(f"/proc/{entry}/stat").read_text()
                except OSError:
                    continue
                if int(stat.rsplit(")", 1)[1].split()[1]) == self.broker.pid:
                    found.append(int(entry))
        return found

    def snapshot_children(self) -> None:
        """argv and environment of the broker's git processes, for the token scan."""
        for pid in self.children():
            for name in ("cmdline", "environ"):
                with contextlib.suppress(OSError):
                    self.seen_children.append(Path(f"/proc/{pid}/{name}").read_bytes().decode("latin-1"))

    def token_hits(self) -> list[str]:
        hits = []
        for answer in self.answers:
            if TOKEN in answer.stdout + answer.stderr:
                hits.append(f"answer {answer.op} {answer.worker}")
        if TOKEN in self.broker.log.read_text(errors="replace"):
            hits.append("broker log")
        for root in (self.broker.state, self.short):
            for path in root.rglob("*"):
                if path.is_file() and not path.is_symlink() and TOKEN.encode() in path.read_bytes():
                    hits.append(str(path.relative_to(root)))
        hits += ["git child argv or environment" for text in self.seen_children if TOKEN in text]
        return hits

    def close(self) -> None:
        self.broker.stop()
        self.fake.close()
        shutil.rmtree(self.short, ignore_errors=True)


@pytest.fixture
def stacks(tmp_path):
    made: list[Stack] = []

    def make(overrides: dict | None = None) -> Stack:
        stack = Stack(tmp_path / f"s{len(made)}", overrides)
        made.append(stack)
        return stack

    yield make
    for stack in made:
        hits = stack.token_hits()
        RESULTS["token_hits"] += hits
        stack.close()
        assert not hits, hits


def _bad(answers: list[h.Answer]) -> list[str]:
    return [f"{a.op}/{a.worker}: {p}" for a in answers for p in a.problems if not p.startswith("local step")]


def _run_threads(count: int, target) -> float:
    barrier = threading.Barrier(count)
    errors: list[BaseException] = []

    def body(index: int) -> None:
        try:
            barrier.wait()
            target(index)
        except BaseException as error:  # noqa: BLE001 - surfaced below
            errors.append(error)

    started = time.monotonic()
    threads = [threading.Thread(target=body, args=(i,)) for i in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    if errors:
        raise errors[0]
    return time.monotonic() - started


def _seed_mr(stack: Stack) -> None:
    seed = stack.clone("seed")
    h.commit(seed, "seed-change")
    assert stack.call("seed", seed, "mr-draft", "--title", "seed").rc == 0


def _twins(stack: Stack, name: str) -> tuple[Path, Path]:
    """Two worker repositories holding the identical commit on agents/<name>."""
    first = stack.clone(name + "-a", f"agents/{name}")
    h.commit(first, name)
    second = stack.clone(name + "-b", f"agents/{name}")
    h.git("fetch", "--quiet", str(first), f"agents/{name}", cwd=second)
    h.git("reset", "--quiet", "--hard", "FETCH_HEAD", cwd=second)
    return first, second


def _mix(stack: Stack, level: int, seed: int, tag: str = "") -> dict:
    """level workers start at once; each opens a draft, pushes once more and makes five reads, in
    a seeded order. Two more workers send the same draft merge request at the same moment."""
    rng = random.Random(seed)
    clones = [stack.clone(f"{tag}l{level}-w{i}") for i in range(level)]
    twin_a, twin_b = _twins(stack, f"{tag}twin-{level}")
    plans = []
    for i in range(level):
        reads = [("mr-list",), ("mr-show", "1"), ("mr-notes", "1"), ("pipeline", "--branch", f"agents/{tag}l{level}-w{i}"),
                 ("job-log", "70"), ("fetch",), ("issue-show", "1")]
        rng.shuffle(reads)
        plans.append([("mr-draft", "--title", f"w{i}"), *reads[:2], ("push",), *reads[2:5]])
    answers: list[h.Answer] = []

    def work(index: int) -> None:
        if index >= level:
            twin = (twin_a, twin_b)[index - level]
            answers.append(stack.call(f"twin-{index - level}", twin, "mr-draft", "--title", "twin"))
            return
        for step, op in enumerate(plans[index]):
            if op[0] in ("mr-draft", "push"):
                h.commit(clones[index], f"c{step}")
            answers.append(stack.call(f"{tag}l{level}-w{index}", clones[index], *op))

    wall = _run_threads(level + 2, work)
    return {"answers": answers, "wall": wall}


def _latency(answers: list[h.Answer], wall: float) -> dict:
    groups: dict[str, list[float]] = {}
    for a in answers:
        kind = "write" if a.op in ("push", "mr-draft") else "read"
        outcome = "ok" if a.rc == 0 else a.code or "?"
        groups.setdefault(f"{kind} {outcome}", []).append(a.seconds)
    table = {k: {"n": len(v), "p50": h.percentile(v, .5), "p95": h.percentile(v, .95), "p99": h.percentile(v, .99)}
             for k, v in sorted(groups.items())}
    ok = sum(1 for a in answers if a.rc == 0)
    return {"wall_s": wall, "requests": len(answers), "ok": ok, "ok_per_s": ok / wall,
            "codes": dict(Counter(a.code or "ok" for a in answers)), "latency_s": table}


def _no_duplicates(stack: Stack) -> None:
    updates = stack.fake.updates()
    pairs = [(ref, new) for _, new, ref, _ in updates]
    assert len(pairs) == len(set(pairs)), "a push reached GitLab twice"
    branches = Counter(m["source_branch"] for m in stack.fake.merge_requests() if m["state"] == "opened")
    assert all(n == 1 for n in branches.values()), branches


# --- correctness and latency per level, budgets raised ----------------------------------


@pytest.mark.parametrize("level", LEVELS)
def test_every_request_gets_one_fixed_answer_and_no_push_or_merge_request_is_duplicated(stacks, level):
    stack = stacks(RAISED)
    _seed_mr(stack)
    run = _mix(stack, level, seed=level)
    answers = run["answers"]
    assert len(answers) == level * 7 + 2
    assert not _bad(answers)
    _no_duplicates(stack)
    twin = [a for a in answers if a.worker.startswith("twin-")]
    twin_updates = [u for u in stack.fake.updates() if u[2] == f"refs/heads/agents/twin-{level}"]
    assert len(twin_updates) <= 1 and sum(a.rc == 0 for a in twin) >= len(twin_updates)
    # Every accepted push landed exactly once: one ref update per ok answer that moved the branch.
    moved = [a for a in answers if a.rc == 0 and a.op in ("push", "mr-draft") and a.data["old"] != a.data["new"]]
    assert len(moved) == len(stack.fake.updates()) - 1  # the seed's draft
    RESULTS["levels"][str(level)] = {**_latency(answers, run["wall"]), "twin": [a.code or "ok" for a in twin],
                                     "gitlab_max_concurrent": stack.fake.max_active}
    # A busy broker may refuse (GL023); it must never look unreachable while it runs.
    assert "GL020" not in RESULTS["levels"][str(level)]["codes"]


def test_the_same_draft_merge_request_sent_twice_at_once_opens_one_and_pushes_once(stacks):
    stack = stacks(RAISED)
    pairs = [_twins(stack, f"pair-{i}") for i in range(4)]
    answers: list[h.Answer] = []

    def send(index: int) -> None:
        pair, side = divmod(index, 2)
        answers.append(stack.call_admitted(f"pair-{pair}-{side}", pairs[pair][side], "mr-draft", "--title",
                                           f"pair {pair}"))

    _run_threads(8, send)
    assert not _bad(answers) and all(a.rc == 0 for a in answers), [a.stderr for a in answers]
    updates = stack.fake.updates()
    assert sorted(u[2] for u in updates) == [f"refs/heads/agents/pair-{i}" for i in range(4)]
    assert sorted(m["source_branch"] for m in stack.fake.merge_requests()) == [f"agents/pair-{i}" for i in range(4)]
    # The second of each pair was a no-op push: it still spends push budget (a documented limit).
    RESULTS["faults"]["twin_pushes_charged"] = sum(1 for e in stack.broker.audit() if e.get("pushed"))


# --- the shipped limits hold under concurrency --------------------------------------------


def test_the_shipped_push_budget_holds_exactly_under_concurrency(stacks):
    stack = stacks()
    clones = [stack.clone(f"b-{i}") for i in range(8)]
    answers: list[h.Answer] = []

    def work(index: int) -> None:  # eight workers at once, five pushes each: 40 asked, 30 allowed
        for step in range(5 if index else 8):
            h.commit(clones[index], f"c{step}")
            answers.append(stack.call_admitted(f"b-{index}", clones[index], "push"))

    _run_threads(8, work)
    assert not _bad(answers)
    updates = stack.fake.updates()
    per_branch = Counter(u[2] for u in updates)
    budget = json.loads((stack.broker.state / "budget.json").read_text())
    assert len(updates) == len(budget["pushes"]) == 30, (len(updates), Counter(a.code for a in answers))
    assert not any(a.code == "GL023" for a in answers)  # every busy refusal was retried to an answer
    assert max(per_branch.values()) <= 6 and per_branch["refs/heads/agents/b-0"] <= 6
    assert sum(a.rc == 0 for a in answers) == 30
    assert {a.code for a in answers if a.rc} == {"GL021"}
    RESULTS["faults"]["shipped_push_budget"] = {"asked": len(answers), "landed": len(updates),
                                                "codes": dict(Counter(a.code or "ok" for a in answers))}


def test_the_shipped_read_budget_holds_exactly_under_concurrency(stacks):
    stack = stacks()
    work = stack.clone("r")
    answers: list[h.Answer] = []

    def read(index: int) -> None:  # eight workers at once, 40 reads each: 320 asked, 300 allowed
        for _ in range(40):
            answers.append(stack.call(f"r{index}", work, "mr-list"))

    _run_threads(8, read)
    assert not _bad(answers)
    budget = json.loads((stack.broker.state / "budget.json").read_text())
    assert len(budget["reads"]) == 300 == stack.fake.count("api")
    assert sum(a.rc == 0 for a in answers) == 300 and {a.code for a in answers if a.rc} == {"GL021"}
    RESULTS["faults"]["shipped_read_budget"] = {"asked": len(answers), "api_requests": stack.fake.count("api"),
                                                "codes": dict(Counter(a.code or "ok" for a in answers))}


# --- faults --------------------------------------------------------------------------------


def _wait(predicate, seconds: float = 20.0) -> None:
    deadline = time.monotonic() + seconds
    while not predicate():
        assert time.monotonic() < deadline, "timed out waiting"
        time.sleep(0.05)


def test_gitlab_429_is_not_retried_and_retry_after_keeps_later_reads_off_gitlab(stacks):
    stack = stacks(RAISED)
    _seed_mr(stack)
    work = stack.clone("r")
    stack.fake.set_fault(h.Fault("status", scope="api", code=429, retry_after=3))
    since = time.monotonic()
    budget_before = len(json.loads((stack.broker.state / "budget.json").read_text())["reads"])
    answers: list[h.Answer] = []
    ops = [("mr-list",), ("mr-show", "1"), ("pipeline", "--branch", "agents/r"), ("job-log", "70")]
    _run_threads(32, lambda i: answers.append(stack.call(f"r{i}", work, *ops[i % 4])))
    assert not _bad(answers)
    upstream = stack.fake.count("api", since)
    # No retry: one upstream request per GL011; every other read was answered here, by the hold
    # (GL021) or for want of a slot (GL023), without reaching GitLab.
    assert upstream == sum(a.code == "GL011" for a in answers) >= 1
    assert {a.code for a in answers} <= {"GL011", "GL021", "GL023"}
    late = stack.call("late", work, "mr-list")
    assert late.code == "GL021" and stack.fake.count("api", since) == upstream
    spent = len(json.loads((stack.broker.state / "budget.json").read_text())["reads"]) - budget_before
    assert spent == upstream  # held reads spend no budget
    RESULTS["faults"]["429"] = {"clients": 32, "upstream": upstream, "answers": dict(Counter(a.code for a in answers)),
                                "reads_spent": spent}
    stack.fake.set_fault(None)
    time.sleep(3.2)
    assert stack.call("after", work, "mr-list").rc == 0


@pytest.mark.parametrize("fault", [h.Fault("status", code=502), h.Fault("status", code=500), h.Fault("reset")],
                         ids=["502", "500", "reset"])
def test_5xx_and_resets_answer_fixed_failures_and_the_broker_recovers(stacks, fault):
    stack = stacks(RAISED)
    _seed_mr(stack)
    clones = [stack.clone(f"f{i}") for i in range(16)]
    stack.fake.set_fault(fault)
    answers: list[h.Answer] = []

    def work(index: int) -> None:
        if index % 2:
            h.commit(clones[index], "c")
            answers.append(stack.call(f"f{index}", clones[index], "push"))
        else:
            answers.append(stack.call(f"f{index}", clones[index], "mr-list"))

    _run_threads(16, work)
    assert not _bad(answers)
    assert {a.code for a in answers} <= {"GL010", "GL011", "GL023"} and not any(a.rc == 0 for a in answers)
    assert stack.fake.updates() == stack.fake.updates()[:1]  # the seed only
    stack.fake.set_fault(None)
    # GitLab is back: the same pushes and reads now succeed, each push landing once.
    again: list[h.Answer] = []
    for index in range(16):
        again.append(stack.call(f"f{index}", clones[index], "push" if index % 2 else "mr-list"))
    assert all(a.rc == 0 for a in again), [a.stderr for a in again if a.rc]
    _no_duplicates(stack)
    RESULTS["faults"]["upstream-" + (str(fault.code) if fault.kind == "status" else fault.kind)] = dict(Counter(a.code for a in answers))


def _finished(stack: Stack, process, worker: str, op: str, started: float) -> h.Answer:
    out, err = process.communicate(timeout=300)
    answer = h.check_answer(h.Answer(op, worker, process.returncode, out.decode(), err.decode(), started,
                                     time.monotonic() - started), MESSAGES)
    stack.answers.append(answer)
    return answer


def test_a_hung_push_does_not_stall_reads_and_extra_mirror_work_is_refused_at_once(stacks):
    stack = stacks(RAISED)
    _seed_mr(stack)
    clones = [stack.clone(f"p{i}") for i in range(8)]
    for clone in clones:
        h.commit(clone, "c")
    stack.fake.set_fault(h.Fault("hang", scope="git-write", seconds=120, count=1))
    started = time.monotonic()
    first = h.spawn(stack.broker.socket, "p0", clones[0], "push")
    _wait(lambda: stack.fake.fault.hit == 1 and stack.fake.active >= 1)
    stack.snapshot_children()
    pushes = [h.spawn(stack.broker.socket, f"p{i}", clones[i], "push") for i in range(1, 8)]
    reads: list[h.Answer] = []
    try:
        # Up to LOCK_WAITERS_MAX - 1 pushes wait for the mirror; the others are answered busy at once.
        _wait(lambda: sum(p.poll() is not None for p in pushes) >= 7 - (BROKER.LOCK_WAITERS_MAX - 1))
        _run_threads(4, lambda i: reads.append(stack.call(f"r{i}", clones[0], "mr-list")))
    finally:
        stack.fake.release.set()
    others = [_finished(stack, p, f"p{i + 1}", "push", started) for i, p in enumerate(pushes)]
    _finished(stack, first, "p0", "push", started)
    RESULTS["faults"]["hung_push"] = {"reads": dict(Counter(a.code or "ok" for a in reads)),
                                      "other_pushes": dict(Counter(a.code or "ok" for a in others))}
    assert all(a.rc == 0 for a in reads), [a.stderr for a in reads]
    assert sum(a.code == "GL023" for a in others) == 7 - (BROKER.LOCK_WAITERS_MAX - 1)
    assert not _bad(stack.answers)
    _no_duplicates(stack)


def test_a_hung_git_transfer_is_cut_at_the_git_timeout_and_the_next_push_lands(stacks):
    stack = stacks({**RAISED, "GIT_TIMEOUT_S": 4})
    _seed_mr(stack)
    work = stack.clone("g")
    h.commit(work, "c")
    stack.fake.set_fault(h.Fault("hang", scope="git-read", seconds=120, count=1))
    answer = stack.call("g", work, "push")
    assert answer.code == "GL011" and 3.5 < answer.seconds < 30, (answer.code, answer.seconds)
    stack.fake.release.set()
    stack.fake.set_fault(None)
    again = stack.call("g", work, "push")
    assert again.rc == 0, again.stderr
    _no_duplicates(stack)
    RESULTS["faults"]["git_timeout_cut_s"] = answer.seconds


def test_a_dripping_api_response_is_cut_at_the_request_deadline(stacks):
    stack = stacks({**RAISED, "HTTP_DEADLINE_S": 2})
    work = stack.clone("d")
    stack.fake.set_fault(h.Fault("drip", scope="api", seconds=0.5, count=1))
    timer = threading.Timer(15, stack.fake.release.set)
    timer.start()
    try:
        answer = stack.call("d", work, "issue-show", "1")
    finally:
        timer.cancel()
    RESULTS["faults"]["drip_held_s"] = answer.seconds
    assert answer.code == "GL011"
    assert answer.seconds < 4, answer.seconds  # the deadline (2 s) plus the client's start


def test_a_stalled_git_transfer_is_cut_by_the_low_speed_limit_long_before_the_git_timeout(stacks):
    stack = stacks({**RAISED, "GIT_LOW_SPEED_TIME_S": 3})
    _seed_mr(stack)
    work = stack.clone("s")
    h.commit(work, "c")
    stack.fake.set_fault(h.Fault("hang", scope="git-read", seconds=120, count=1))
    answer = stack.call("s", work, "push")
    stack.fake.release.set()
    stack.fake.set_fault(None)
    RESULTS["faults"]["low_speed_cut_s"] = answer.seconds
    assert answer.code == "GL011" and answer.seconds < 30, (answer.code, answer.seconds)
    assert stack.call("s", work, "push").rc == 0
    _no_duplicates(stack)


def test_clients_killed_mid_request_do_not_wedge_the_broker(stacks):
    stack = stacks(RAISED)
    _seed_mr(stack)
    work = stack.clone("k")
    h.commit(work, "c")
    baseline_fds = stack.broker.fds()
    stack.fake.set_fault(h.Fault("hang", scope="api", seconds=120))
    readers = [h.spawn(stack.broker.socket, f"k{i}", work, "mr-list") for i in range(7)]
    _wait(lambda: stack.fake.active >= 7)
    pusher = h.spawn(stack.broker.socket, "kp", work, "push")
    time.sleep(1.0)
    for process in [*readers, pusher]:
        process.send_signal(signal.SIGKILL)
        process.wait(10)
    stack.fake.release.set()
    stack.fake.set_fault(None)
    _wait(lambda: stack.fake.active == 0)
    answers: list[h.Answer] = []
    _run_threads(8, lambda i: answers.append(stack.call(f"k{i}", work, "mr-list")))
    assert all(a.rc == 0 for a in answers), [a.stderr for a in answers]
    _wait(lambda: stack.broker.fds() <= baseline_fds + 1, 10)
    # The killed push either landed once or not at all; a re-push after a fetch converges.
    _no_duplicates(stack)
    assert stack.call("k", work, "fetch", "--ref", "agents/k").rc in (0, 3)
    RESULTS["faults"]["killed_clients"] = {"fds_before": baseline_fds, "fds_after": stack.broker.fds(),
                                           "spool_left": sorted(p.name for p in (stack.short / "spool").iterdir())}


def test_fds_threads_and_memory_are_stable_after_a_sustained_run(stacks):
    stack = stacks(RAISED)
    _seed_mr(stack)
    _mix(stack, 16, seed=1, tag="warm")  # warm-up: imports, TLS contexts, mirror
    time.sleep(1)
    before = {"fds": stack.broker.fds(), "threads": stack.broker.status("Threads"),
              "rss_kb": stack.broker.status("VmRSS")}
    rounds = []
    for index in range(3):
        rounds.append(_latency(**{k: v for k, v in _mix(stack, 32, seed=100 + index, tag=f"r{index}").items()}))
    time.sleep(1)
    after = {"fds": stack.broker.fds(), "threads": stack.broker.status("Threads"),
             "rss_kb": stack.broker.status("VmRSS"), "rss_peak_kb": stack.broker.status("VmHWM")}
    RESULTS["faults"]["sustained"] = {"before": before, "after": after, "rounds": [r["codes"] for r in rounds]}
    assert not _bad(stack.answers)
    assert after["fds"] <= before["fds"] + 1 and after["threads"] <= before["threads"] + 1
    assert after["rss_kb"] < before["rss_kb"] + 32 * 1024
    _no_duplicates(stack)
