"""Fake GitLab, broker process and client runner for tests/devkit_broker_load_contracts.py.

The fake (adapted from tests/helpers_devkit_gitlab_broker.py) serves smart HTTP through
git-http-backend over TLS (a private CA made here with openssl, Basic auth with a canary token)
and the API GET routes the broker reads. A post-receive hook records every ref update and opens
or updates a draft merge request the way GitLab's push options do. Faults are injected per scope
(api, git-read, git-write): latency, 429 with Retry-After, 5xx, hang, slow drip and connection
reset. Error bodies carry the token, so any leak of upstream text shows. The broker runs as its
own process from this checkout; a launcher may override its module constants (budgets, timeouts)
for a measurement, never its code. Standard library only.
"""
from __future__ import annotations

import base64
import fcntl
import http.server
import json
import os
import re
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
BROKER = REPO / "images/devkit/bin/mfr-gitlab-broker"
CLIENT = REPO / "images/devkit/bin/mfr-gitlab"
PROJECT = "/api/v4/projects/group%2Fproject"
GIT_ENV = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "w",
           "GIT_AUTHOR_EMAIL": "w@example.invalid", "GIT_COMMITTER_NAME": "w",
           "GIT_COMMITTER_EMAIL": "w@example.invalid", "GIT_TERMINAL_PROMPT": "0"}

# Every ref update GitLab accepted is one line in updates.log; merge requests live in mrs.json,
# opened only when the push options ask and the branch has none open (GitLab's behaviour).
HOOK = r'''#!@PYTHON@
import fcntl, json, os, sys, time
root = "@ROOT@"
opts = [os.environ.get(f"GIT_PUSH_OPTION_{i}", "") for i in range(int(os.environ.get("GIT_PUSH_OPTION_COUNT") or 0))]
kv = {o.split("=", 1)[0]: (o.split("=", 1)[1] if "=" in o else True) for o in opts}
with open(root + "/mrs.lock", "w") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    try:
        mrs = json.load(open(root + "/mrs.json"))
    except (OSError, ValueError):
        mrs = []
    with open(root + "/updates.log", "a") as log:
        for line in sys.stdin:
            old, new, ref = line.split()
            log.write(f"{old} {new} {ref} {int('merge_request.create' in kv)}\n")
            branch = ref[len("refs/heads/"):]
            mine = [m for m in mrs if m["source_branch"] == branch and m["state"] == "opened"]
            for m in mine:
                m["sha"] = new
            if "merge_request.create" in kv and not mine:
                mrs.append({"iid": len(mrs) + 1, "state": "opened", "draft": True,
                            "title": kv.get("merge_request.title", ""), "source_branch": branch,
                            "target_branch": kv.get("merge_request.target", "main"), "sha": new,
                            "source_project_id": 1, "target_project_id": 1,
                            "head_pipeline": {"id": 7, "status": "running"}, "updated_at": time.time()})
    json.dump(mrs, open(root + "/mrs.json.tmp", "w"))
    os.replace(root + "/mrs.json.tmp", root + "/mrs.json")
'''


def git(*args: str, cwd: str | Path | None = None, check: bool = True) -> str:
    done = subprocess.run(["git", *args], cwd=cwd, env={**os.environ, **GIT_ENV}, capture_output=True, text=True,
                          check=False, stdin=subprocess.DEVNULL)
    if check and done.returncode != 0:
        raise AssertionError(f"git {args[0]} failed: {done.stderr[-400:]}")
    return done.stdout.strip()


def make_tls(directory: Path) -> tuple[Path, Path, Path]:
    """(CA certificate, server certificate, server key) for localhost, made with openssl."""
    directory.mkdir(parents=True, exist_ok=True)
    ca_key, ca, key, csr, cert = (directory / n for n in ("ca.key", "ca.pem", "server.key", "server.csr", "server.pem"))
    ext = directory / "server.ext"
    ext.write_text("basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\n"
                   "extendedKeyUsage=serverAuth\nsubjectAltName=DNS:localhost\n"
                   "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid\n")

    def run(*args: str) -> None:
        subprocess.run(["openssl", *args], check=True, capture_output=True, stdin=subprocess.DEVNULL)

    run("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-keyout", str(ca_key),
        "-out", str(ca), "-days", "2", "-subj", "/CN=broker-load test CA",
        "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign,cRLSign")
    run("req", "-new", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-keyout", str(key),
        "-out", str(csr), "-subj", "/CN=localhost")
    run("x509", "-req", "-in", str(csr), "-CA", str(ca), "-CAkey", str(ca_key), "-CAcreateserial",
        "-out", str(cert), "-days", "2", "-extfile", str(ext))
    return ca, cert, key


@dataclass
class Fault:
    """One injected fault. kind: delay, status (with code and retry_after), hang, drip or reset;
    scope: api, git-read, git-write or all; count: how many matching requests it hits (None: all)."""

    kind: str
    scope: str = "all"
    seconds: float = 0.0
    code: int = 503
    retry_after: int | None = None
    count: int | None = None
    hit: int = 0


@dataclass
class Seen:
    t: float
    scope: str
    path: str
    status: int | str


class FakeGitLab:
    def __init__(self, root: Path, token: str, tls: tuple[Path, Path, Path]) -> None:
        self.root, self.token = root, token
        self.repo = root / "group/project.git"
        self.fault: Fault | None = None
        self.release = threading.Event()
        self.seen: list[Seen] = []
        self.lock = threading.Lock()
        self.active = 0
        self.max_active = 0
        git("init", "--quiet", "--bare", "--initial-branch", "main", str(self.repo))
        for key, value in (("receive.advertisePushOptions", "true"), ("http.receivepack", "true")):
            git("--git-dir", str(self.repo), "config", key, value)
        hook = self.repo / "hooks/post-receive"
        hook.write_text(HOOK.replace("@PYTHON@", sys.executable).replace("@ROOT@", str(root)))
        hook.chmod(0o755)
        seed = root / "seed"
        git("init", "--quiet", "--initial-branch", "main", str(seed))
        (seed / "README").write_text("seed\n")
        git("add", "README", cwd=seed)
        git("commit", "--quiet", "-m", "seed", cwd=seed)
        git("push", "--quiet", str(self.repo), "main", cwd=seed)
        (root / "updates.log").write_text("")
        (root / "mrs.json").write_text("[]")
        self.basic = "Basic " + base64.b64encode(f"bot:{token}".encode()).decode()
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(tls[1]), str(tls[2]))
        fake = self

        class Server(http.server.ThreadingHTTPServer):
            daemon_threads = True
            request_queue_size = 128

            def get_request(self):
                sock, address = self.socket.accept()
                return context.wrap_socket(sock, server_side=True, do_handshake_on_connect=False), address

            def handle_error(self, request, client_address):
                pass

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: object) -> None:
                pass

            def do_GET(self) -> None:
                fake.route(self)

            def do_POST(self) -> None:
                fake.route(self)

        self.server = Server(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.release.set()
        self.server.shutdown()
        self.server.server_close()

    # --- what GitLab recorded ---------------------------------------------------------

    def updates(self) -> list[tuple[str, str, str, bool]]:
        return [(o, n, r, c == "1") for o, n, r, c in
                (line.split() for line in (self.root / "updates.log").read_text().splitlines())]

    def merge_requests(self) -> list[dict]:
        return json.loads((self.root / "mrs.json").read_text())

    def count(self, scope: str, since: float = 0.0) -> int:
        with self.lock:
            return sum(1 for s in self.seen if s.scope == scope and s.t >= since)

    def set_fault(self, fault: Fault | None) -> None:
        self.release.clear() if fault and fault.kind == "hang" else None
        self.fault = fault

    # --- serving --------------------------------------------------------------------

    @staticmethod
    def scope_of(handler) -> str:
        if handler.path.startswith("/api/v4/"):
            return "api"
        return "git-write" if "git-receive-pack" in handler.path else "git-read"

    def route(self, handler) -> None:
        scope = self.scope_of(handler)
        with self.lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        status: int | str = "?"
        try:
            status = self.serve(handler, scope)
        finally:
            with self.lock:
                self.active -= 1
                self.seen.append(Seen(time.monotonic(), scope, handler.path.split("?")[0], status))

    def take_fault(self, scope: str) -> Fault | None:
        with self.lock:
            fault = self.fault
            if fault is None or fault.scope not in ("all", scope) or (fault.count is not None and fault.hit >= fault.count):
                return None
            fault.hit += 1
            return fault

    def leak_body(self) -> bytes:
        # An upstream error body that echoes the token: it must never reach a client or a log.
        return json.dumps({"message": f"upstream error, token {self.token}", "PRIVATE-TOKEN": self.token}).encode()

    def serve(self, handler, scope: str) -> int | str:
        body = self.read_body(handler) if handler.command == "POST" else b""
        fault = self.take_fault(scope)
        if fault is not None:
            if fault.kind == "delay":
                time.sleep(fault.seconds)
            elif fault.kind == "status":
                headers = {"Retry-After": str(fault.retry_after)} if fault.retry_after is not None else {}
                self.reply(handler, fault.code, self.leak_body(), headers)
                return fault.code
            elif fault.kind == "hang":
                self.release.wait(fault.seconds)
                self.reset(handler)
                return "hang"
            elif fault.kind == "reset":
                self.reset(handler)
                return "reset"
            elif fault.kind == "drip":
                payload = self.leak_body()
                handler.send_response(200)
                handler.send_header("Content-Length", str(len(payload)))
                handler.end_headers()
                try:
                    for byte in payload:
                        handler.wfile.write(bytes([byte]))
                        handler.wfile.flush()
                        if self.release.wait(fault.seconds):
                            break
                except OSError:
                    pass
                handler.close_connection = True
                return "drip"
        if scope == "api":
            return self.api(handler)
        return self.smart_http(handler, body)

    @staticmethod
    def read_body(handler) -> bytes:
        if handler.headers.get("Transfer-Encoding", "").lower() == "chunked":
            out = b""
            while True:
                size = int(handler.rfile.readline().strip().split(b";")[0], 16)
                if size == 0:
                    handler.rfile.readline()
                    return out
                out += handler.rfile.read(size)
                handler.rfile.readline()
        length = int(handler.headers.get("Content-Length") or 0)
        return handler.rfile.read(length) if length else b""

    @staticmethod
    def reset(handler) -> None:
        with_linger = struct.pack("ii", 1, 0)
        try:
            handler.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, with_linger)
            os.close(handler.connection.detach())
        except OSError:
            pass
        handler.close_connection = True

    @staticmethod
    def reply(handler, status: int, body: bytes, headers: dict[str, str] | None = None) -> None:
        try:
            handler.send_response(status)
            for key, value in (headers or {}).items():
                handler.send_header(key, value)
            handler.send_header("Content-Length", str(len(body)))
            handler.end_headers()
            handler.wfile.write(body)
        except OSError:
            handler.close_connection = True

    def api(self, handler) -> int:
        if handler.headers.get("PRIVATE-TOKEN") != self.token:
            self.reply(handler, 401, b'{"message": "401 Unauthorized"}')
            return 401
        path, _, query = handler.path.partition("?")
        params = dict(p.split("=", 1) for p in query.split("&") if "=" in p)
        with open(self.root / "mrs.lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            mrs = self.merge_requests()
        body: object
        if path == PROJECT + "/merge_requests":
            body = [m for m in mrs if params.get("state") in ("all", m["state"])]
        elif found := re.fullmatch(re.escape(PROJECT) + r"/merge_requests/(\d+)(/notes)?", path):
            one = [m for m in mrs if m["iid"] == int(found.group(1))]
            if not one:
                self.reply(handler, 404, b'{"message": "404 Not Found"}')
                return 404
            body = ([{"author": {"username": "rev"}, "created_at": "2026-12-04T00:00:00Z", "body": "looks fine",
                      "system": False}] if found.group(2) else one[0])
        elif path == PROJECT + "/pipelines":
            body = [{"id": 7, "status": "running", "sha": "0" * 40, "ref": params.get("ref", "x"), "source": "push"}]
        elif path == PROJECT + "/pipelines/7/jobs":
            body = [{"id": 70, "name": "unit", "stage": "test", "status": "running", "duration": 1.5}]
        elif path == PROJECT + "/pipelines/7/bridges":
            body = []
        elif path == PROJECT + "/jobs/70/trace":
            self.reply(handler, 200, b"".join(b"line %d\n" % i for i in range(300)))
            return 200
        elif re.fullmatch(re.escape(PROJECT) + r"/issues/\d+", path):
            body = {"iid": 1, "state": "opened", "title": "t", "description": "d"}
        else:
            self.reply(handler, 404, b'{"message": "404 Not Found"}')
            return 404
        self.reply(handler, 200, json.dumps(body).encode())
        return 200

    def smart_http(self, handler, body: bytes) -> int:
        if handler.headers.get("Authorization") != self.basic:
            self.reply(handler, 401, b"", {"WWW-Authenticate": 'Basic realm="gitlab"'})
            return 401
        path, _, query = handler.path.partition("?")
        env = {"PATH": "/usr/bin:/bin", "GIT_PROJECT_ROOT": str(self.root), "GIT_HTTP_EXPORT_ALL": "1",
               "PATH_INFO": path, "QUERY_STRING": query, "REQUEST_METHOD": handler.command,
               "CONTENT_TYPE": handler.headers.get("Content-Type", ""), "CONTENT_LENGTH": str(len(body)),
               "REMOTE_USER": "bot", "REMOTE_ADDR": "127.0.0.1", "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_CONFIG_GLOBAL": os.devnull, "HOME": str(self.root)}
        if handler.headers.get("Content-Encoding"):
            env["HTTP_CONTENT_ENCODING"] = handler.headers["Content-Encoding"]
        if handler.headers.get("Git-Protocol"):
            env["GIT_PROTOCOL"] = handler.headers["Git-Protocol"]
        done = subprocess.run(["git", "http-backend"], input=body, env=env, capture_output=True, check=False)
        head, _, payload = done.stdout.partition(b"\r\n\r\n")
        status, headers = 200, {}
        for line in head.decode("latin-1").split("\r\n"):
            key, _, value = line.partition(":")
            if key.lower() == "status":
                status = int(value.strip().split()[0])
            elif key and key.lower() != "content-length":
                headers[key] = value.strip()
        self.reply(handler, status, payload, headers)
        return status


# --- the broker as a process -------------------------------------------------------------

LAUNCHER = r"""
import importlib.machinery, importlib.util, json, sys
loader = importlib.machinery.SourceFileLoader("mfr_gitlab_broker", sys.argv[1])
spec = importlib.util.spec_from_loader(loader.name, loader)
module = importlib.util.module_from_spec(spec)
sys.modules[loader.name] = module
loader.exec_module(module)
for key, value in json.loads(sys.argv[2]).items():
    assert hasattr(module, key), key
    setattr(module, key, value)
sys.exit(module.main([]))
"""


@dataclass
class BrokerProcess:
    process: subprocess.Popen
    socket: Path
    state: Path
    log: Path

    @property
    def pid(self) -> int:
        return self.process.pid

    def stop(self) -> None:
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(10)

    def fds(self) -> int:
        return len(os.listdir(f"/proc/{self.pid}/fd"))

    def status(self, key: str) -> int:
        for line in Path(f"/proc/{self.pid}/status").read_text().splitlines():
            if line.startswith(key + ":"):
                return int(line.split()[1])
        raise KeyError(key)

    def audit(self) -> list[dict]:
        files = sorted(self.state.glob("audit.jsonl*"), reverse=True)
        return [json.loads(line) for f in files for line in f.read_text().splitlines()]


def start_broker(base: Path, short: Path, fake: FakeGitLab, ca: Path, token: str,
                 overrides: dict | None = None) -> BrokerProcess:
    credentials = base / "credentials"
    credentials.write_text(f"https://bot:{token}@localhost:{fake.port}\n")
    credentials.chmod(0o600)
    state = base / "state"
    sock = short / "gitlab.sock"
    log = base / "broker.log"
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(base), "LC_ALL": "C",
           "MFR_GL_HOST": "localhost", "MFR_GL_REPO_URL": f"https://localhost:{fake.port}/group/project.git",
           "MFR_GL_API": f"https://localhost:{fake.port}/api/v4", "MFR_GL_PROJECT": "group/project",
           "MFR_GL_TARGET": "main", "MFR_GL_SOCKET": str(sock), "MFR_GL_STATE": str(state),
           "MFR_GL_CREDENTIALS": str(credentials), "MFR_GL_CA_FILE": str(ca)}
    handle = open(log, "ab")  # noqa: SIM115 - the child's stderr for the run's lifetime
    process = subprocess.Popen([sys.executable, "-I", "-c", LAUNCHER, str(BROKER), json.dumps(overrides or {})],
                               env=env, stdin=subprocess.DEVNULL, stdout=handle, stderr=handle)
    handle.close()
    deadline = time.monotonic() + 20
    while b"listening" not in log.read_bytes():
        if process.poll() is not None or time.monotonic() > deadline:
            raise AssertionError(f"the broker did not start: {log.read_text()[-500:]}")
        time.sleep(0.05)
    return BrokerProcess(process, sock, state, log)


# --- clients -----------------------------------------------------------------------------


@dataclass
class Answer:
    op: str
    worker: str
    rc: int
    stdout: str
    stderr: str
    started: float
    seconds: float
    code: str | None = None
    data: object = None
    problems: list[str] = field(default_factory=list)


ANSWER = re.compile(r"mfr-gitlab: (GL0[0-9]{2}) (.*)\n")
# The one approved addition to a fixed message: a push-budget refusal may name when the next push is free.
NEXT_PUSH = re.compile(r"; next push slot in [0-9]+ s")


def check_answer(answer: Answer, messages: dict[str, str]) -> Answer:
    """One well-formed answer: exit 0 with one JSON document, or the fixed line of a known code
    with its exit code; a local git step (exit 1) is reported as such."""
    if answer.rc == 0:
        try:
            answer.data = json.loads(answer.stdout)
        except ValueError:
            answer.problems.append("exit 0 without one JSON document")
        if answer.stderr:
            answer.problems.append("exit 0 with stderr")
        return answer
    found = ANSWER.fullmatch(answer.stderr)
    if answer.rc == 1 and not found:
        answer.code = "local"
        answer.problems.append(f"local step failed: {answer.stderr.strip()[:200]}")
        return answer
    if not found:
        answer.problems.append(f"unexpected answer rc={answer.rc}: {answer.stderr[:200]!r}")
        return answer
    answer.code = found.group(1)
    expected_rc = {"GL00": 2, "GL01": 3, "GL02": 4}[answer.code[:4]]
    text, fixed = found.group(2), messages.get(answer.code)
    if answer.code == "GL021" and fixed is not None and text.startswith(fixed) and NEXT_PUSH.fullmatch(text[len(fixed):]):
        text = fixed
    if text != fixed or answer.rc != expected_rc or answer.stdout:
        answer.problems.append(f"not the fixed answer of {answer.code}: rc={answer.rc} {answer.stderr[:200]!r}")
    return answer


def client(sock: Path, worker: str, cwd: Path, *args: str, timeout: float = 600) -> Answer:
    started = time.monotonic()
    env = {**os.environ, **GIT_ENV, "MFR_GL_SOCKET": str(sock), "MFR_GL_WORKER": worker, "MFR_NOTES_BIN": "/bin/true"}
    done = subprocess.run([sys.executable, "-I", str(CLIENT), *args], cwd=cwd, env=env, capture_output=True,
                          text=True, check=False, stdin=subprocess.DEVNULL, timeout=timeout)
    return Answer(args[0], worker, done.returncode, done.stdout, done.stderr, started, time.monotonic() - started)


def spawn(sock: Path, worker: str, cwd: Path, *args: str) -> subprocess.Popen:
    env = {**os.environ, **GIT_ENV, "MFR_GL_SOCKET": str(sock), "MFR_GL_WORKER": worker, "MFR_NOTES_BIN": "/bin/true"}
    return subprocess.Popen([sys.executable, "-I", str(CLIENT), *args], cwd=cwd, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, stdin=subprocess.DEVNULL)


def worker_clone(fake: FakeGitLab, directory: Path, branch: str) -> Path:
    """A worker repository on branch, cloned straight from the fake's bare repository (not through
    the broker: the run measures the broker's traffic, not set-up), with origin's refs as the
    client expects them."""
    git("clone", "--quiet", str(fake.repo), str(directory))
    git("checkout", "--quiet", "-b", branch, cwd=directory)
    return directory


def commit(directory: Path, name: str) -> str:
    (directory / name).write_text(name + "\n")
    git("add", name, cwd=directory)
    git("commit", "--quiet", "-m", name, cwd=directory)
    return git("rev-parse", "HEAD", cwd=directory)


def percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, round(fraction * (len(ordered) - 1))))]
