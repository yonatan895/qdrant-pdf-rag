"""Trace conformance of the real supervise, mfr-test and reaping against the supervise model
(tests/specs/agent_supervise.py; recorder: tests/specs/agents_conformance.py).

Recording. The real `mfr-agent-workers supervise` runs as the session leader of a pty
(`pty.fork`, as hc runs it), so its death hangs up the terminal's foreground group as on
the VM; a plain Popen would overstate what survives it. A prelude runs the script
unchanged (or with one mutant line, by its source text) after wrapping `os.kill` and
`subprocess.Popen`: each spawn and each signal it sends is announced on a FIFO and waits
for the test's answer, before (so that the test records every other actor's step first)
and after (once a SIGKILL has taken effect, or the worker has noted the signal), and the
script's exit is announced before it happens. `os.statvfs` answers 1 GiB free while the
test's `disk-low` file exists, else 1000 GiB. The worker is a small script the test drives:
it double-forks a server, runs the real `mfr-test --limit 1` (its runner a fake `pytest`
module that starts a server in its own session on the test's word and then hangs), reaps
it, ends, and on SIGTERM, SIGHUP or SIGINT notes the signal and then ignores it or ends when
the test says. The pytest process stands in for the container's `--init` PID 1: it is a child
subreaper for the test's duration and reaps each zombie it adopts, by pid.

Projection, from /proc and the test's files only: the supervisor running, killed, or
exited 124, 125 or another code; the worker running (and its parent) or ended; whether the
worker noted a signal; mfr-test, its pytest and the server each not started, running or a
zombie with its parent (S, W, T, P or R), or reaped; the disk-low file. A process is a zombie
once its whole thread group has exited (only then are its children re-parented), not when its
leader alone shows Z. A kill of the supervisor is a real SIGKILL while it waits for the test's
answer; a kill of mfr-test a real SIGKILL. Ghost time (the model's `clock` steps) is not projected.

Every process the test starts is SIGKILLed and reaped at teardown, whatever the outcome.
"""

from __future__ import annotations

import contextlib
import ctypes
import os
import pty
import select
import signal
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest

from tests.specs import agent_supervise as model
from tests.specs.agents_conformance import Conformance, Disagreement

REPO = Path(__file__).resolve().parents[1]
WORKERS = REPO / "images/devkit/bin/mfr-agent-workers"
MFR_TEST = REPO / "images/devkit/bin/mfr-test"
PR_SET_CHILD_SUBREAPER = 36
# pytest may hold a helper thread; the forked child only execs the supervisor.
pytestmark = pytest.mark.filterwarnings("ignore:This process .* is multi-threaded, use of forkpty:DeprecationWarning")

PRELUDE = r'''
import os, signal, subprocess, sys, time
D = os.environ["CONF_DIR"]
events = os.open(os.path.join(D, "events"), os.O_WRONLY)
acks = os.open(os.path.join(D, "acks"), os.O_RDONLY)

def say(line):
    os.write(events, (line + "\n").encode())
    if os.read(acks, 1) != b"+":
        os._exit(99)

def state(pid):
    try:
        with open("/proc/%d/stat" % pid) as f:
            return f.read().rsplit(")", 1)[1].split()[0]
    except OSError:
        return "gone"

real_kill = os.kill

def kill(pid, sig):
    say("before kill %d %d" % (pid, sig))
    real_kill(pid, sig)
    marker = os.path.join(D, "got-%d-%d" % (pid, sig))
    for _ in range(1000):
        if (state(pid) in ("Z", "gone") if sig == signal.SIGKILL
                else os.path.exists(marker) or not os.path.exists(os.path.join(D, "w.ready"))):
            break
        time.sleep(0.002)
    say("kill %d %d" % (pid, sig))

os.kill = kill
real_init = subprocess.Popen.__init__

def init(self, *args, **kwargs):
    real_init(self, *args, **kwargs)
    say("spawn %d" % self.pid)

subprocess.Popen.__init__ = init

def statvfs(path):
    gib = 1 if os.path.exists(os.path.join(D, "disk-low")) else 1000
    return os.statvfs_result((4096, 4096, (2000 << 30) // 4096, (gib << 30) // 4096, (gib << 30) // 4096,
                              0, 0, 0, 0, 255))

os.statvfs = statvfs
path = sys.argv[1]
with open(path) as f:
    source = f.read()
old, new = os.environ.get("CONF_MUTANT_OLD", ""), os.environ.get("CONF_MUTANT_NEW", "")
if old:
    if source.count(old) != 1:
        os._exit(98)
    source = source.replace(old, new)
sys.argv = sys.argv[1:]
try:
    exec(compile(source, path, "exec"), {"__name__": "__main__", "__file__": path})
except SystemExit as stop:
    say("exit %s" % (stop.code,))
    raise
'''

WORKER = r'''
import os, signal, subprocess, sys, time
D = os.environ["CONF_DIR"]

def put(name, text):
    with open(os.path.join(D, name + ".tmp"), "w") as f:
        f.write(text)
    os.replace(os.path.join(D, name + ".tmp"), os.path.join(D, name))

def on(sig, _frame):
    put("got-%d-%d" % (os.getpid(), sig), "")
    if os.environ.get("CONF_W_SIGNALS") == "obey":
        while not os.path.exists(os.path.join(D, "w-go")):
            time.sleep(0.002)
        os._exit(128 + sig)

for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
    signal.signal(sig, on)
signal.alarm(60)  # never outlives a lost test
cmd = os.open(os.path.join(D, "w-cmd"), os.O_RDONLY)
put("w.ready", "")
test = None
buf, n = b"", 0
while True:
    chunk = os.read(cmd, 64)
    if not chunk:  # the test is gone
        os._exit(0)
    buf += chunk
    while b"\n" in buf:
        line, buf = buf.split(b"\n", 1)
        word = line.decode().split()
        n += 1
        if word[0] == "orphan":
            middle = os.fork()
            if middle == 0:
                os.setsid()
                server = os.fork()
                if server == 0:
                    null = os.open(os.devnull, os.O_RDWR)
                    for fd in (0, 1, 2):
                        os.dup2(null, fd)
                    os.execvp("sleep", ["sleep", "30"])
                put("o.pid", str(server))
                os._exit(0)
            os.waitpid(middle, 0)
        elif word[0] == "test":
            env = dict(os.environ, MFR_TEST_PYTHON=sys.executable, PYTHONPATH=os.path.join(D, "fake"),
                       MFR_TEST_RUNS_DIR=os.path.join(D, "runs"))
            env.pop("MFR_WORKER", None)
            test = subprocess.Popen([sys.executable, os.environ["CONF_MFR_TEST"], "--limit", word[1]], env=env,
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            put("t.pid", str(test.pid))
        elif word[0] == "reap-test":
            test.wait()
        elif word[0] == "exit":
            os._exit(int(word[1]))
        put("w-done-%d" % n, "")
'''

FAKE_PYTEST = r'''
import os, signal, time
D = os.environ["CONF_DIR"]
signal.alarm(60)  # never outlives a lost test
with open(os.path.join(D, "p.pid.tmp"), "w") as f:
    f.write(str(os.getpid()))
os.replace(os.path.join(D, "p.pid.tmp"), os.path.join(D, "p.pid"))
while not os.path.exists(os.path.join(D, "p-go")):
    time.sleep(0.002)
server = os.fork()
if server == 0:
    os.setsid()
    null = os.open(os.devnull, os.O_RDWR)
    for fd in (0, 1, 2):
        os.dup2(null, fd)
    os.execvp("sleep", ["sleep", "30"])
with open(os.path.join(D, "o.pid.tmp"), "w") as f:
    f.write(str(server))
os.replace(os.path.join(D, "o.pid.tmp"), os.path.join(D, "o.pid"))
while True:  # a test that never returns
    time.sleep(1)
'''

# Mutants of the real script, by source text: each must fail on a named event.
NO_KILL_BELOW = ("    kill_below(os.getpid())  # whatever the worker left behind, reparented here\n", "")
NO_SUBREAPER = ("    subreaper()\n    try:\n        child = subprocess.Popen(command)",
                "    try:\n        child = subprocess.Popen(command)")


def _prctl(value: int) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    assert libc.prctl(PR_SET_CHILD_SUBREAPER, value, 0, 0, 0) == 0


def _stat(pid: int) -> tuple[str, int, int] | None:
    """(state, parent pid, session id) of a process, None once it is reaped. The state is Z only
    once the whole thread group has exited: a killed leader shows Z in its own stat while another
    thread (mfr-test's output copier) is still exiting, and the kernel re-parents the process's
    children only when that last thread is gone; until then the process reads as running."""
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        if fields[0] == "Z" and len(os.listdir(f"/proc/{pid}/task")) > 1:
            fields[0] = "R"
    except (FileNotFoundError, ProcessLookupError):
        return None
    return fields[0], int(fields[1]), int(fields[3])


def _until(what: str, holds, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not holds():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        time.sleep(0.003)


def _project(s: model.State) -> tuple:
    sup = "run" if s.s in model.ALIVE else "killed" if s.s == "dead" else f"exit:{s.why}"

    def one(name: str) -> tuple[str, str]:
        st, par = s.st[model.IX[name]], s.par[model.IX[name]]
        return (st, par) if st in ("run", "Z") else (st, "-")

    worker = ("run", s.par[0]) if s.st[0] == "run" else ("end", "-")
    return (sup, worker, s.wsig, one("T"), one("P"), one("O"), s.disk)


class Run:
    """One real supervise on a pty, its worker, and the recorder."""

    def __init__(self, tmp: Path, cfg: model.Config, *, limit: int = 30, grace: int = 1, signals: str = "ignore",
                 mutant: tuple[str, str] | None = None):
        self.d = tmp
        (tmp / "fake").mkdir(parents=True)
        (tmp / "fake/pytest.py").write_text(FAKE_PYTEST)
        (tmp / "worker.py").write_text(WORKER)
        for fifo in ("events", "acks", "w-cmd"):
            os.mkfifo(tmp / fifo)
        self.events = os.open(tmp / "events", os.O_RDONLY | os.O_NONBLOCK)
        self.acks = os.open(tmp / "acks", os.O_RDWR)
        self.cmd = os.open(tmp / "w-cmd", os.O_RDWR)
        self.buf = b""
        self.master = -1
        self.pids: dict[str, int] = {}
        self.status: int | None = None
        self.sent = 0
        self.kill_after: int | None = None
        self.s_events = 0
        env = {k: v for k, v in os.environ.items() if not k.startswith(("MFR_", "CONF_"))}
        env.update(CONF_DIR=str(tmp), CONF_W_SIGNALS=signals, CONF_MFR_TEST=str(MFR_TEST))
        if mutant:
            env.update(CONF_MUTANT_OLD=mutant[0], CONF_MUTANT_NEW=mutant[1])
        argv = [sys.executable, "-c", PRELUDE, str(WORKERS), "supervise", "--limit", str(limit), "--grace", str(grace),
                "--check-every", "0.1"]
        argv += ["--", sys.executable, str(tmp / "worker.py")]
        pid, self.master = pty.fork()
        if pid == 0:  # the child: exec at once
            try:
                os.chdir(tmp)
                os.execve(sys.executable, argv, env)
            finally:
                os._exit(127)
        self.pids["S"] = pid
        try:
            self._start(cfg)
        except BaseException:
            self.close()
            raise

    def _start(self, cfg: model.Config) -> None:
        tmp = self.d
        invariants, transitions, _ = model.make_properties(cfg)
        pinned = {name for name, _ in cfg.expected}
        self.c = Conformance(
            successors=lambda s: model.successors(cfg, s), project=_project, read=self.read,
            initial=(model.initial(cfg),), invariants={k: v for k, v in invariants.items() if k not in pinned},
            transitions=transitions)
        line = self._line()
        assert line.startswith(("before", "spawn")), line
        while not line.startswith("spawn"):
            self._ack()
            line = self._line()
        self.pids["W"] = int(line.split()[1])
        _until("the worker", lambda: (tmp / "w.ready").exists())
        self.c.start()
        self._ack()

    # --- observation --------------------------------------------------------------

    def _proc(self, name: str) -> tuple[str, str]:
        pid = self.pids.get(name)
        if pid is None:
            return ("-", "-")
        found = _stat(pid)
        if found is None:
            return ("x", "-")
        names = {p: n for n, p in self.pids.items()}
        parent = names.get(found[1], "R" if found[1] == os.getpid() else f"?{found[1]}")
        return ("Z" if found[0] == "Z" else "run", parent)

    def read(self) -> tuple:
        if self.status is None:
            sup = "run"
        elif os.WIFSIGNALED(self.status):
            sup = "killed"
        else:
            sup = {124: "exit:limit", 125: "exit:disk"}.get(os.WEXITSTATUS(self.status), "exit:worker")
        w = self._proc("W")
        worker = w if w[0] == "run" else ("end", "-")
        wsig = any(self.d.glob(f"got-{self.pids['W']}-*"))
        return (sup, worker, wsig, self._proc("T"), self._proc("P"), self._proc("O"), (self.d / "disk-low").exists())

    def running(self, name: str) -> bool:
        return self._proc(name)[0] == "run"

    # --- the supervisor -----------------------------------------------------------

    def _line(self, timeout: float = 15.0) -> str:
        deadline = time.monotonic() + timeout
        while b"\n" not in self.buf:
            left = deadline - time.monotonic()
            if left <= 0:
                raise AssertionError("the supervisor said nothing")
            ready, _, _ = select.select([self.events], [], [], left)
            if ready:
                chunk = os.read(self.events, 4096)
                if not chunk:
                    raise AssertionError("the supervisor closed its events")
                self.buf += chunk
        line, self.buf = self.buf.split(b"\n", 1)
        return line.decode()

    def _ack(self) -> None:
        os.write(self.acks, b"+")

    def supervisor(self, env: str | None = None) -> str:
        """Let the supervisor take its next step that changes a process; record it."""
        while True:
            line = self._line()
            word = line.split()
            if word[0] == "before":
                self._ack()
                continue
            if word[0] == "exit":
                self._ack()
                _, self.status = os.waitpid(self.pids["S"], 0)
                self.c.event("S", "exit")
                return line
            names = {p: n for n, p in self.pids.items()}
            what = f"kill {names.get(int(word[1]), word[1])} {word[2]}"
            if env:
                self.c.environment(env)
            else:
                self.c.event("S", what)
            self.s_events += 1
            if self.s_events == self.kill_after:
                self.kill_supervisor()
                return "killed"
            self._ack()
            return line

    def until_exit(self) -> None:
        while self.status is None:
            self.supervisor()

    def kill_supervisor(self) -> None:
        """SIGKILL, as the OOM killer or kill -9 would; as session leader its death hangs up the terminal."""
        worker_ran = self.running("W")
        os.kill(self.pids["S"], signal.SIGKILL)
        _, self.status = os.waitpid(self.pids["S"], 0)
        if worker_ran:
            _until("the hangup", lambda: any(self.d.glob(f"got-{self.pids['W']}-{int(signal.SIGHUP)}")))
        self.c.crash("S")

    # --- the worker, its test and the environment -------------------------------

    def _w(self, command: str) -> None:
        self.sent += 1
        os.write(self.cmd, (command + "\n").encode())
        n = self.sent
        if not command.startswith("exit"):
            _until(command, lambda: (self.d / f"w-done-{n}").exists())

    def _pid(self, name: str, file: str) -> None:
        _until(file, lambda: (self.d / file).exists())
        self.pids[name] = int((self.d / file).read_text())

    def orphan(self) -> None:
        self._w("orphan")
        self._pid("O", "o.pid")
        self.c.event("W", "double fork")

    def mfr_test(self, limit: int = 2) -> None:
        self._w(f"test {limit}")
        self._pid("T", "t.pid")
        self._pid("P", "p.pid")
        self.c.event("W", "runs mfr-test")

    def test_server(self) -> None:
        (self.d / "p-go").touch()
        self._pid("O", "o.pid")
        _until("the server's own session", lambda: (s := _stat(self.pids["O"])) is not None
               and s[2] == self.pids["O"])
        self.c.event("P", "starts a server")

    def test_limit(self) -> None:
        _until("mfr-test's limit", lambda: self._proc("T")[0] == "Z", timeout=15)
        self.c.event("T", "test limit")

    def reap_test(self) -> None:
        self._w("reap-test")
        self.c.event("W", "reaps mfr-test")

    def kill_test(self) -> None:
        os.kill(self.pids["T"], signal.SIGKILL)
        _until("mfr-test's death", lambda: self._proc("T")[0] == "Z")
        self.c.crash("T")

    def worker_ends(self, code: int) -> None:
        self._w(f"exit {code}")
        _until("the worker's end", lambda: not self.running("W"))
        self.c.event("W", "ends on its own")

    def worker_obeys(self) -> None:
        (self.d / "w-go").touch()
        _until("the worker's end", lambda: not self.running("W"))
        self.c.event("W", "ends on the signal")

    def disk_low(self) -> None:
        (self.d / "disk-low").touch()
        self.c.environment("the worktree's filesystem falls under 2 GiB free")

    def hc_kill(self) -> None:
        # forward is installed right after the worker's Popen returns; hc kill comes later.
        _until("the forward handler", lambda: int(next(
            line.split()[1] for line in Path(f"/proc/{self.pids['S']}/status").read_text().splitlines()
            if line.startswith("SigCgt:")), 16) >> (signal.SIGTERM - 1) & 1 == 1)
        os.kill(self.pids["S"], signal.SIGTERM)
        self.supervisor(env="hc kill: a signal to the supervisor, forwarded to the worker")

    def server_exits(self) -> None:
        os.kill(self.pids["O"], signal.SIGKILL)
        _until("the server's end", lambda: not self.running("O"))
        self.c.environment("the server exits")

    def reap(self) -> None:
        """R (--init): reap every zombie the test's processes left to it."""
        for name in ("W", "T", "P", "O"):
            if self._proc(name) == ("Z", "R"):
                os.waitpid(self.pids[name], 0)
                self.c.event("R", f"reaps {name}")

    def reaped_everything(self) -> bool:
        return all(model.RECOVERABLE[name](s) for s in self.c.candidates for name in model.RECOVERABLE)

    def close(self) -> None:
        for name, pid in self.pids.items():
            if name == "S" and self.status is not None:
                continue
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        for name, pid in self.pids.items():
            if name == "S" and self.status is not None:
                continue
            with contextlib.suppress(ChildProcessError, AssertionError):
                _until(f"{name}'s death", lambda p=pid: (s := _stat(p)) is None or s[0] == "Z", timeout=5)
                os.waitpid(pid, 0)
        for fd in (self.events, self.acks, self.cmd, self.master):
            with contextlib.suppress(OSError):
                os.close(fd)


@pytest.fixture
def runs(tmp_path):
    """Runs started by a test; the pytest process is PID 1's stand-in while they live."""
    _prctl(1)
    started: list[Run] = []

    def start(cfg: model.Config, **kwargs) -> Run:
        run = Run(tmp_path / f"run{len(started)}", cfg, **kwargs)
        started.append(run)
        return run

    try:
        yield start
    finally:
        try:
            for run in started:
                run.close()
        finally:
            _prctl(0)
        for entry in Path("/proc").iterdir():  # a zombie the runs left to this process
            if entry.name.isdecimal() and (s := _stat(int(entry.name))) and s[1] == os.getpid() and s[0] == "Z":
                with contextlib.suppress(ChildProcessError):
                    os.waitpid(int(entry.name), os.WNOHANG)


STOP = replace(model.CONFIGS["stop"], name="conformance-stop", env_budget=3, witnesses=())
NORMAL_END = replace(model.CONFIGS["normal-end"], name="conformance-normal-end", witnesses=())
SIGNALS = replace(model.CONFIGS["signals"], name="conformance-signals", witnesses=())
KILLED = replace(model.CONFIGS["supervisor-killed"], name="conformance-supervisor-killed", witnesses=())


def test_the_limit_stops_the_worker_and_the_server_its_test_left(runs):
    """mfr-test ends its hung run at its own limit; the server a test started in its own
    session is adopted by the supervisor, killed by kill_below at the worker's limit and
    reaped by PID 1."""
    r = runs(STOP, limit=4, signals="obey")
    r.mfr_test(limit=2)
    r.test_server()
    r.test_limit()
    assert r.read()[5] == ("run", "S")  # the server, adopted
    r.reap_test()
    r.supervisor()  # the limit: SIGTERM
    r.worker_obeys()
    r.until_exit()
    r.reap()
    assert r.read()[0] == "exit:limit" and r.reaped_everything(), "\n".join(r.c.trace)


def test_the_disk_floor_stops_a_worker_that_ignores_sigterm_and_what_a_killed_test_left(runs):
    """mfr-test killed: its pytest group (adopted) runs on until the disk stop, whose
    grace ends with SIGKILL of the worker and kill_below of the rest."""
    r = runs(STOP, grace=0, signals="ignore")
    r.mfr_test(limit=30)
    r.test_server()
    r.kill_test()
    assert r.read()[4] == ("run", "S")  # the pytest group, adopted
    r.disk_low()
    r.until_exit()
    r.reap()
    assert r.read()[0] == "exit:disk" and r.reaped_everything(), "\n".join(r.c.trace)


def test_a_server_that_exits_stays_a_zombie_until_the_supervisor_ends(runs):
    r = runs(KILLED, limit=1, signals="obey")
    r.orphan()
    r.server_exits()
    assert r.read()[5] == ("Z", "S")  # the supervisor reaps only the worker
    r.supervisor()
    r.worker_obeys()
    r.until_exit()
    r.reap()
    assert r.reaped_everything(), "\n".join(r.c.trace)


@pytest.mark.parametrize("after", [1, 2, 3])
def test_a_supervisor_killed_after_its_nth_step_conforms(runs, after):
    """Killed after its SIGTERM at the limit, after its SIGKILL of the worker, after
    kill_below's SIGKILL of the server."""
    r = runs(KILLED, limit=1, grace=0, signals="ignore")
    r.kill_after = after
    r.orphan()
    while r.status is None:
        r.supervisor()
    r.reap()
    assert "S killed ~ S: killed" in "\n".join(r.c.trace), "\n".join(r.c.trace)


def test_a_worker_that_ends_on_its_own_conforms(runs):
    """The model's normal-end path (pinned there: the detached server outlives the worker)."""
    r = runs(NORMAL_END)
    r.orphan()
    r.worker_ends(0)
    r.until_exit()
    assert r.read()[0] == "exit:worker", "\n".join(r.c.trace)


def test_a_forwarded_signal_then_the_limit_conform(runs):
    """The model's signals path (pinned there: a forwarded signal is never escalated)."""
    r = runs(SIGNALS, limit=1, grace=0, signals="ignore")
    r.hc_kill()
    r.until_exit()
    r.reap()
    assert r.read()[0] == "exit:limit", "\n".join(r.c.trace)


@pytest.mark.parametrize("hangup", ["ignored", "obeyed"])
def test_a_supervisor_killed_at_once_conforms(runs, hangup):
    """The model's supervisor-killed path (pinned there): the kernel's hangup reaches the
    worker, which ignores it or ends; the server in its own session gets none."""
    r = runs(KILLED, limit=30, signals="ignore" if hangup == "ignored" else "obey")
    r.orphan()
    r.kill_supervisor()
    if hangup == "obeyed":
        r.worker_obeys()
        r.reap()
    assert r.read()[1][0] == ("run" if hangup == "ignored" else "end"), "\n".join(r.c.trace)


# --- teeth: the real code with one step changed must fail on a named event -----------


def test_a_supervisor_without_kill_below_does_not_conform(runs):
    r = runs(KILLED, limit=1, signals="obey", mutant=NO_KILL_BELOW)
    r.orphan()
    r.supervisor()
    r.worker_obeys()
    with pytest.raises(Disagreement, match="^exit: "):
        r.until_exit()


def test_a_supervisor_that_is_no_subreaper_does_not_conform(runs):
    r = runs(KILLED, limit=30, mutant=NO_SUBREAPER)
    with pytest.raises(Disagreement, match="^double fork: "):
        r.orphan()
