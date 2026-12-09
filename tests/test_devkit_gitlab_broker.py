"""GitLab broker and client of the agents VM (docs/agents-vm.md#gitlab-broker).

The broker (images/devkit/bin/mfr-gitlab-broker) runs in-process on a short-path Unix socket
against a local bare repository and a stub HTTP API; the client (images/devkit/bin/mfr-gitlab)
runs as a subprocess, as a worker would. Refusals are sent as raw socket requests, since the
client checks some of them itself. The https-only rule of the daemon's configuration is tested
on Config.from_env; the in-process broker gets a file:// configuration built directly.
tests/devkit_gitlab_broker_contracts.py runs the same pair across two containers.
"""
from __future__ import annotations

import contextlib
import dataclasses
import datetime
import email.utils
import hashlib
import http.server
import importlib.machinery
import importlib.util
import io
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
import zlib
from pathlib import Path

import pytest
from scripts.devkit import agents_vm as vm

REPO = Path(__file__).resolve().parents[1]
CLIENT = REPO / "images/devkit/bin/mfr-gitlab"
TOKEN = "glpat-CANARY-0123456789abcdef"
GIT_ENV = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "w",
           "GIT_AUTHOR_EMAIL": "w@example.invalid", "GIT_COMMITTER_NAME": "w",
           "GIT_COMMITTER_EMAIL": "w@example.invalid", "GIT_TERMINAL_PROMPT": "0"}
# The remote's pre-receive hook records each push's options, then a separator line. It runs
# under the broker's clean git environment, so the paths are written into it.
HOOK = r"""#!/bin/sh
i=0
while [ "$i" -lt "$((GIT_PUSH_OPTION_COUNT + 0))" ]; do
    eval "printf '%s\n' \"\$GIT_PUSH_OPTION_$i\"" >> '@OPTIONS_LOG@'
    i=$((i + 1))
done
echo -- >> '@OPTIONS_LOG@'
cat > /dev/null
[ -e '@REJECT@' ] && exit 1
exit 0
"""


def _load():
    loader = importlib.machinery.SourceFileLoader("mfr_gitlab_broker",
                                                  str(REPO / "images/devkit/bin/mfr-gitlab-broker"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[loader.name] = module  # dataclasses resolve annotations through sys.modules
    sys.dont_write_bytecode, old = True, sys.dont_write_bytecode
    try:
        loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = old
    return module


gb = _load()


def _load_client():
    loader = importlib.machinery.SourceFileLoader("mfr_gitlab_client", str(CLIENT))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.dont_write_bytecode, old = True, sys.dont_write_bytecode
    try:
        loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = old
    return module


gl = _load_client()


def git(*args, cwd=None, check=True):
    done = subprocess.run(["git", *args], cwd=cwd, env={**os.environ, **GIT_ENV}, capture_output=True, text=True,
                          check=False, stdin=subprocess.DEVNULL)
    if check:
        assert done.returncode == 0, done.stderr
    return done.stdout.strip()


class Stub(http.server.ThreadingHTTPServer):
    """GitLab API stand-in: routes {path with query: (status, body bytes)}; records every request."""

    def __init__(self):
        self.routes: dict[str, tuple[int, bytes, dict[str, str]]] = {}
        self.seen: list[tuple[str, str | None]] = []
        # path: (seconds between bytes, body), sent one byte at a time until done or released
        self.drips: dict[str, tuple[float, bytes]] = {}
        self.released = threading.Event()
        stub = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                stub.seen.append((self.path, self.headers.get("PRIVATE-TOKEN")))
                path = self.path.split("/api/v4", 1)[-1]
                if path.split("?", 1)[0] in stub.drips:
                    interval, body = stub.drips[path.split("?", 1)[0]]
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    for byte in body:
                        if stub.released.wait(interval):
                            return
                        self.wfile.write(bytes([byte]))
                        self.wfile.flush()
                    return
                status, body, headers = stub.routes.get(path, stub.routes.get(path.split("?", 1)[0], (404, b"{}", {})))
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        super().__init__(("127.0.0.1", 0), Handler)

    def route(self, path, body, status=200, headers=None):
        self.routes[path] = (status, body if isinstance(body, bytes) else json.dumps(body).encode(), headers or {})


@pytest.fixture
def env(tmp_path):
    """A remote with main, a running broker, a stub API and a worker clone made by the client."""
    short = Path(tempfile.mkdtemp(prefix="gl-"))
    remote = tmp_path / "remote.git"
    git("init", "--quiet", "--bare", "--initial-branch", "main", str(remote))
    git("config", "receive.advertisePushOptions", "true", cwd=remote)
    options_log = tmp_path / "push-options.log"
    hook = remote / "hooks/pre-receive"
    hook.write_text(HOOK.replace("@OPTIONS_LOG@", str(options_log)).replace("@REJECT@", str(tmp_path / "reject")))
    hook.chmod(0o755)
    seed = tmp_path / "seed"
    git("init", "--quiet", "--initial-branch", "main", str(seed))
    (seed / "README").write_text("seed\n")
    git("add", "README", cwd=seed)
    git("commit", "--quiet", "-m", "seed", cwd=seed)
    git("push", "--quiet", str(remote), "main", cwd=seed)
    options_log.write_text("")
    stub = Stub()
    threading.Thread(target=stub.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    credentials = tmp_path / "credentials"
    credentials.write_text(f"https://bot:{TOKEN}@gitlab.example.invalid\n")
    config = gb.Config(repo_url=f"file://{remote}", api=f"http://127.0.0.1:{stub.server_address[1]}/api/v4",
                       project="group/project", target="main", token=TOKEN, socket_path=short / "gitlab.sock",
                       state=tmp_path / "broker", bundle_max=1 << 20, credentials_file=str(credentials),
                       protocol="file")
    state = {"short": short, "remote": remote, "options": options_log, "stub": stub, "config": config,
             "tmp": tmp_path, "responses": []}
    _serve(state, config)
    work = tmp_path / "work"
    client = _client(state, "clone", str(work), cwd=tmp_path)
    assert client.returncode == 0, client.stderr
    state["work"] = work
    yield state
    state["server"].shutdown()
    state["server"].server_close()
    stub.released.set()
    stub.shutdown()
    stub.server_close()
    shutil.rmtree(short, ignore_errors=True)


def test_closing_the_server_stops_its_audit_flusher(env):
    """The flusher thread ends with its server, so a test session never accumulates them."""
    def flushers():
        return [t for t in threading.enumerate() if t.name.endswith("(flush_audit)")]

    assert flushers()
    env["server"].shutdown()
    env["server"].server_close()
    for thread in flushers():
        thread.join(timeout=5)
    assert not flushers()
    env["server"] = _NoServer()


class _NoServer:
    """Stands in for a server this test already closed, so the fixture's teardown is a no-op."""

    def shutdown(self) -> None:
        pass

    def server_close(self) -> None:
        pass


def _serve(state, config):
    broker = gb.Broker(config)
    server = broker.server()
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    state["server"], state["broker"] = server, broker


def _restart(state):
    state["server"].shutdown()
    state["server"].server_close()
    state["broker"].audit.flush(everything=True)  # as the daemon's SIGTERM handler does
    _serve(state, state["config"])


def _client(state, *args, cwd=None):
    # mfr-notes is pinned to a missing binary unless a test names one: in a kit container the caller's
    # environment and PATH reach a live advisor, and its count would replace "unknown".
    done = subprocess.run([sys.executable, "-I", str(CLIENT), *args], cwd=cwd or state.get("work"),
                          env={**os.environ, **GIT_ENV, "MFR_GL_SOCKET": str(state["short"] / "gitlab.sock"),
                               "MFR_NOTES_BIN": str(state["tmp"] / "no-mfr-notes"), **state.get("client_env", {})},
                          capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL, timeout=120)
    state["responses"].append(done.stdout + done.stderr)
    return done


def _raw(state, request):
    data = request if isinstance(request, bytes) else json.dumps(request).encode() + b"\n"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(60)
        conn.connect(str(state["short"] / "gitlab.sock"))
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):  # a busy refusal comes before the read
            conn.sendall(data)
        raw = b""
        while not raw.endswith(b"\n"):
            chunk = conn.recv(65536)
            if not chunk:
                break
            raw += chunk
    state["responses"].append(raw.decode())
    return json.loads(raw)


def _req(op, **args):
    return {"v": 1, "op": op, "worker": "w-1", "args": args}


def _commit(state, branch="agents/t1", name="change", text="x\n"):
    work = state["work"]
    if git("rev-parse", "--abbrev-ref", "HEAD", cwd=work) != branch:
        git("checkout", "--quiet", "-B", branch, cwd=work)
    (work / name).write_text(text)
    git("add", name, cwd=work)
    git("commit", "--quiet", "-m", name, cwd=work)
    return git("rev-parse", "HEAD", cwd=work)


def _bundle(state, *refs):
    """A bundle of refs in the spool, as the client writes it; returns its uuid."""
    name = os.urandom(16).hex()
    git("bundle", "create", "--quiet", str(state["short"] / "spool" / f"{name}.bundle"), *refs, "--not",
        "--remotes=origin", cwd=state["work"])
    return name


def _remote_sha(state, branch):
    return git("--git-dir", str(state["remote"]), "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}",
               check=False) or None


def _audit(state):
    state["broker"].audit.flush(everything=True)
    return [json.loads(line) for line in (state["config"].state / "audit.jsonl").read_text().splitlines()]


def _mirror_objects(state):
    """Every object file of the broker's mirror: loose objects, packs and leftovers such as tmp_pack_*."""
    root = state["config"].state / "mirror.git" / "objects"
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file() and p.parent.name != "info")


# --- push, draft merge request, fetch and clone ------------------------------------------


def _site(tmp):
    """An agents-VM site whose work and side directories are under tmp (RFC 5737 addresses)."""
    path = tmp / "site.env"
    path.write_text("\n".join([
        "MFR_VM_AGENTS_USER=agents", "MFR_VM_DNS=192.0.2.53", "MFR_VM_GITLAB=192.0.2.10", "MFR_VM_GITLAB_PORTS=443",
        "MFR_VM_GITLAB_HOST=gitlab.site.example", "MFR_VM_LITELLM=198.51.100.0/28", "MFR_VM_LITELLM_PORTS=443",
        "MFR_VM_LITELLM_BASE_URL=https://litellm.site.example/v1", "MFR_VM_LLM_MODEL=site-reasoning",
        ("MFR_VM_BLOCKED=qdrant=203.0.113.6:6333 agent=203.0.113.7:8000 openshift-api=203.0.113.8:6443 "
         "internet=203.0.113.9:443 host-loopback=127.0.0.1:22 host-address=192.0.2.99:22"),
        "MFR_VM_KIT_IMAGE=localhost/qdrant-pdf-rag-devkit:testkey",
        f"MFR_VM_KIT_DIGEST=sha256:{'ab' * 32}", f"MFR_VM_WORK={tmp / 'vm-work'}", f"MFR_VM_SIDE={tmp / 'vm-side'}",
        "MFR_VM_GITLAB_REPO_URL=https://gitlab.site.example/group/project.git",
        "MFR_VM_GITLAB_API=https://gitlab.site.example/api/v4", "MFR_VM_GITLAB_PROJECT=group/project"]) + "\n")
    return vm.load_site(path)


def _env_of(argv):
    return dict(arg.removeprefix("--env=").split("=", 1) for arg in argv if arg.startswith("--env="))


def _host_path(argv, path):
    """The host path a container path of argv's container reads, through the deepest --volume over it;
    None when no volume covers it."""
    best = None
    for arg in argv:
        if arg.startswith("--volume="):
            host, target = arg.removeprefix("--volume=").split(":")[:2]
            if (path == target or path.startswith(target + "/")) and (best is None or len(target) > len(best[1])):
                best = (host, target)
    return None if best is None else Path(best[0] + path[len(best[1]):])


def test_clone_push_and_draft_merge_request_reach_the_remote_with_the_fixed_options_only(env):
    assert git("rev-parse", "HEAD", cwd=env["work"]) == _remote_sha(env, "main")
    first = _commit(env)
    done = _client(env, "push")
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == {"branch": "agents/t1", "old": None, "new": first, "merge_request": None}
    assert _remote_sha(env, "agents/t1") == first
    second = _commit(env, name="more")
    # The description ends with the branch's open advisor notes, as mfr-notes counts them: one of two
    # notes for this worker is acknowledged, a third belongs to another worker.
    # The advisor writes the notes and the controller the ack where their containers have them; the
    # client runs with mfr-agents' environment and sees only what mfr-agents mounts.
    site = _site(env["tmp"])
    workers, advisor, controller = vm.run_args(site), vm.advisor_args(site, []), vm.controller_args(site)
    notes = _host_path(advisor, _env_of(advisor)["MFR_ADVISOR_NOTES"])
    notes.mkdir(parents=True)
    (notes / "advisor.json").write_text(json.dumps({"epoch": int(time.time())}) + "\n")
    (notes / "notes.jsonl").write_text("".join(json.dumps({"id": f"{n:016x}", "worker": w, "check": "C3",
                                                           "text": "Heads up"}) + "\n"
                                               for n, w in ((1, "t1"), (2, "t1"), (3, "t2"))))
    ack = _host_path(controller, _env_of(controller)["MFR_NOTES_ACKS"])
    ack.parent.mkdir(parents=True)
    ack.write_text(json.dumps({"id": f"{2:016x}"}) + "\n")
    # mfr-notes' own defaults where run_args sets no path; a path no mount covers does not exist there.
    seen = _env_of(workers)
    unmounted = env["tmp"] / "not-mounted-in-mfr-agents"
    env["client_env"] = {"MFR_NOTES_BIN": str(CLIENT.parent / "mfr-notes"), **{
        key: str(_host_path(workers, seen.get(key, default)) or unmounted)
        for key, default in (("MFR_NOTES_DIR", "/work/.mfr/notes"), ("MFR_NOTES_ACKS", "/srv/mfr-acks/acks.jsonl"))}}
    done = _client(env, "mr-draft", "--title", 'Fix it -o ci.skip "x" -o ci.variable=A=1',
                   "--description", "one line; -o merge_request.merge_when_pipeline_succeeds")
    assert done.returncode == 0, done.stderr
    assert _remote_sha(env, "agents/t1") == second
    # What the remote received, push by push: the plain push carried no option, the draft exactly
    # the fixed table, with the client's text only inside the title and description values.
    received = [block.splitlines() for block in env["options"].read_text().split("--\n")]
    assert received == [[], [
        "merge_request.create", "merge_request.draft", "merge_request.target=main",
        'merge_request.title=Draft: Fix it -o ci.skip "x" -o ci.variable=A=1',
        "merge_request.description=one line; -o merge_request.merge_when_pipeline_succeeds Open advisor notes: 1"],
        []]
    pushes = [e for e in _audit(env) if e["op"] in ("push", "mr-draft")]
    assert [(e["op"], e["result"], e["ref"], e["old_sha"], e["new_sha"]) for e in pushes] == [
        ("push", "ok", "agents/t1", None, first), ("mr-draft", "ok", "agents/t1", first, second)]
    assert pushes[1]["options"] == ["merge_request.create", "merge_request.draft", "merge_request.target",
                                    "merge_request.title", "merge_request.description"]
    assert all(e["claimed_worker"] == "work" for e in pushes)  # the worktree's name, unauthenticated
    assert list((env["short"] / "spool").iterdir()) == []


def test_fetch_brings_new_remote_commits_incrementally(env):
    other = env["tmp"] / "other"
    git("clone", "--quiet", str(env["remote"]), str(other))
    (other / "new").write_text("n\n")
    git("add", "new", cwd=other)
    git("commit", "--quiet", "-m", "new", cwd=other)
    git("push", "--quiet", "origin", "main", cwd=other)
    done = _client(env, "fetch", "--ref", "main")
    assert done.returncode == 0, done.stderr
    assert git("rev-parse", "refs/remotes/origin/main", cwd=env["work"]) == _remote_sha(env, "main")
    again = _client(env, "fetch")
    assert again.returncode == 0 and json.loads(again.stdout)["sha"] == _remote_sha(env, "main")
    assert os.listdir(env["short"] / "spool") == []


def test_a_rewritten_branch_is_refused_as_non_fast_forward(env):
    _commit(env)
    assert _client(env, "push").returncode == 0
    git("commit", "--quiet", "--amend", "-m", "rewritten", cwd=env["work"])
    git("update-ref", "-d", "refs/remotes/origin/agents/t1", cwd=env["work"])
    done = _client(env, "push")
    assert (done.returncode, done.stderr) == (
        2, "mfr-gitlab: GL002 refused: the push would not fast-forward the remote branch\n")
    assert (_audit(env)[-1]["code"], _audit(env)[-1]["result"]) == ("GL002", "refused")


def test_a_push_the_remote_rejects_is_a_failure_with_the_fixed_message(env):
    _commit(env)
    (env["tmp"] / "reject").write_text("")
    done = _client(env, "push")
    assert (done.returncode, done.stderr) == (3, "mfr-gitlab: GL010 GitLab did not accept the push\n")
    assert (_audit(env)[-1]["result"], _audit(env)[-1]["code"]) == ("failed", "GL010")


@pytest.mark.parametrize("branch", ["main", "agents", "agents/", "agents/UPPER", "agents/a/b", "agents/../main",
                                    "refs/tags/agents/x", "refs/heads/agents/x", "agents/-x", "agents/" + "a" * 66,
                                    "agents/x\n", None, 7])
def test_the_broker_refuses_every_branch_outside_agents(env, branch):
    _commit(env)
    name = _bundle(env, "refs/heads/agents/t1")
    assert _raw(env, _req("push", branch=branch, bundle=name)) == {
        "ok": False, "code": "GL001", "message": "refused: the branch must be agents/<name>"}
    assert git("--git-dir", str(env["remote"]), "for-each-ref", "refs/heads/agents") == ""


def test_the_client_refuses_main_before_calling_the_broker(env):
    git("checkout", "--quiet", "main", cwd=env["work"])
    done = _client(env, "push")
    assert (done.returncode, done.stderr) == (2, "mfr-gitlab: GL001 refused: the branch must be agents/<name>\n")


@pytest.mark.parametrize("name", ["../../etc/passwd", "../spool/" + "a" * 32, "A" * 32, "a" * 31, "a" * 33, "", None])
def test_spool_names_outside_the_uuid_form_are_refused(env, name):
    assert _raw(env, _req("push", branch="agents/t1", bundle=name))["code"] == "GL003"


def test_a_planted_symlink_fifo_or_swapped_spool_directory_is_never_followed(env):
    _commit(env)
    valid = _bundle(env, "refs/heads/agents/t1")
    spool = env["short"] / "spool"
    elsewhere = env["tmp"] / "elsewhere"
    elsewhere.mkdir()
    shutil.move(str(spool / f"{valid}.bundle"), str(elsewhere / f"{valid}.bundle"))
    # An entry that is a symlink to a valid bundle.
    (spool / f"{valid}.bundle").symlink_to(elsewhere / f"{valid}.bundle")
    assert _raw(env, _req("push", branch="agents/t1", bundle=valid))["code"] == "GL003"
    (spool / f"{valid}.bundle").unlink()
    # A FIFO: refused at once, never read (O_NONBLOCK, then not a regular file).
    fifo = "f" * 32
    os.mkfifo(spool / f"{fifo}.bundle")
    assert _raw(env, _req("push", branch="agents/t1", bundle=fifo))["code"] == "GL003"
    # The spool directory itself replaced by a symlink to a directory holding the bundle.
    shutil.rmtree(spool)
    spool.symlink_to(elsewhere)
    assert _raw(env, _req("push", branch="agents/t1", bundle=valid))["code"] == "GL003"
    assert _remote_sha(env, "agents/t1") is None
    # The outgoing side refuses to write through the link too.
    assert _raw(env, _req("fetch", ref="main")) == {"ok": False, "code": "GL011",
                                                    "message": "the GitLab request failed"}
    assert sorted(os.listdir(elsewhere)) == [f"{valid}.bundle"]


def test_an_outgoing_bundle_never_overwrites_a_planted_file(env, monkeypatch):
    fixed = "c" * 32
    monkeypatch.setattr(gb.uuid, "uuid4", lambda: type("U", (), {"hex": fixed})())
    target = env["tmp"] / "victim"
    target.write_text("keep\n")
    (env["short"] / "spool" / f"out-{fixed}.bundle").symlink_to(target)
    assert _raw(env, _req("clone"))["code"] == "GL011"
    assert target.read_text() == "keep\n"


def test_bundles_that_are_too_large_invalid_or_name_another_ref_are_refused(env):
    _commit(env)
    spool = env["short"] / "spool"
    junk = "d" * 32
    (spool / f"{junk}.bundle").write_bytes(b"# v2 git bundle\nnot a bundle\n")
    assert _raw(env, _req("push", branch="agents/t1", bundle=junk))["code"] == "GL003"
    other = _bundle(env, "refs/heads/agents/t1")
    assert _raw(env, _req("push", branch="agents/t2", bundle=other))["code"] == "GL003"
    git("branch", "agents/t3", cwd=env["work"])
    two = _bundle(env, "refs/heads/agents/t1", "refs/heads/agents/t3")
    assert _raw(env, _req("push", branch="agents/t1", bundle=two))["code"] == "GL003"
    big = "e" * 32
    (spool / f"{big}.bundle").write_bytes(b"\0" * ((1 << 20) + 1))
    assert _raw(env, _req("push", branch="agents/t1", bundle=big))["code"] == "GL003"
    assert git("--git-dir", str(env["remote"]), "for-each-ref", "refs/heads/agents") == ""


def _delta_bomb(path, branch, result_size, base_size=1 << 12):
    """A bundle whose second blob is a small delta that expands to result_size bytes."""
    def header(kind, size):
        first, size, out = (kind << 4) | (size & 15), size >> 4, bytearray()
        while size:
            out.append(first | 0x80)
            first, size = size & 0x7F, size >> 7
        out.append(first)
        return bytes(out)

    def varint(value):
        out = bytearray()
        while True:
            out.append((value & 0x7F) | (0x80 if value >> 7 else 0))
            value >>= 7
            if not value:
                return bytes(out)

    def offset(value):
        out = bytearray([value & 0x7F])
        value >>= 7
        while value:
            value -= 1
            out.insert(0, 0x80 | (value & 0x7F))
            value >>= 7
        return bytes(out)

    base = os.urandom(base_size)
    reps = result_size // base_size
    delta = varint(base_size) + varint(reps * base_size) + bytes([0xA0, base_size >> 8]) * reps
    blob = hashlib.sha1(b"blob %d\0" % (reps * base_size) + base * reps).digest()
    tree = b"100644 z\0" + blob
    tree_sha = hashlib.sha1(b"tree %d\0" % len(tree) + tree).hexdigest()
    commit = f"tree {tree_sha}\nauthor w <w@example.invalid> 1 +0000\ncommitter w <w@example.invalid> 1 +0000\n\nb\n"
    commit_sha = hashlib.sha1(b"commit %d\0" % len(commit) + commit.encode()).hexdigest()
    first = header(3, base_size) + zlib.compress(base)
    pack = b"PACK" + struct.pack(">II", 2, 4) + first
    pack += header(6, len(delta)) + offset(len(first)) + zlib.compress(delta)
    pack += header(2, len(tree)) + zlib.compress(tree) + header(1, len(commit)) + zlib.compress(commit.encode())
    pack += hashlib.sha1(pack).digest()
    path.write_bytes(f"# v2 git bundle\n{commit_sha} refs/heads/{branch}\n\n".encode() + pack)


def _count_objects(state):
    done = git("--git-dir", str(state["config"].state / "mirror.git"), "count-objects", "-v")
    return {k: int(v) for k, v in (line.split(": ") for line in done.splitlines()) if v.isdigit()}


def test_a_push_is_checked_in_a_quarantine_and_only_an_accepted_one_enters_the_mirror(env):
    _commit(env)
    git("commit", "--quiet", "--amend", "-m", "rewritten", cwd=env["work"])
    main = _remote_sha(env, "main")
    # Refused after indexing (not a fast-forward of the remote branch): nothing stays behind.
    git("--git-dir", str(env["remote"]), "update-ref", "refs/heads/agents/t1", main)
    other = env["tmp"] / "other"
    git("clone", "--quiet", "--branch", "agents/t1", str(env["remote"]), str(other))
    (other / "upstream").write_text("u\n")
    git("add", "upstream", cwd=other)
    git("commit", "--quiet", "-m", "upstream", cwd=other)
    git("push", "--quiet", "origin", "agents/t1", cwd=other)
    assert _client(env, "fetch").returncode == 0  # the mirror now has the remote's commits
    before = _mirror_objects(env)
    assert _raw(env, _req("push", branch="agents/t1", bundle=_bundle(env, "refs/heads/agents/t1")))["code"] == "GL002"
    assert _mirror_objects(env) == before
    assert os.listdir(env["config"].state / "quarantine") == [] and os.listdir(env["config"].state / "incoming") == []
    # Accepted: the objects move into the mirror and its tracking ref follows.
    git("reset", "--quiet", "--hard", "refs/remotes/origin/main", cwd=env["work"])
    git("fetch", "--quiet", str(env["remote"]), "agents/t1", cwd=env["work"])
    git("reset", "--quiet", "--hard", "FETCH_HEAD", cwd=env["work"])
    git("update-ref", "refs/remotes/origin/agents/t1", "HEAD", cwd=env["work"])
    sha = _commit(env, name="accepted")
    assert _client(env, "push").returncode == 0
    mirror = str(env["config"].state / "mirror.git")
    assert git("--git-dir", mirror, "rev-parse", "refs/remotes/origin/agents/t1") == sha
    assert git("--git-dir", mirror, "cat-file", "-t", sha) == "commit"
    assert os.listdir(env["config"].state / "quarantine") == []


def test_an_object_over_the_size_limit_is_refused_before_it_reaches_the_mirror(env, monkeypatch):
    monkeypatch.setattr(gb, "OBJECT_MAX", 4096)
    before = _mirror_objects(env)
    _commit(env, name="big", text=os.urandom(3000).hex())
    done = _client(env, "push")
    assert (done.returncode, done.stderr) == (2, f"mfr-gitlab: GL008 {gb.MESSAGES['GL008']}\n")
    assert _remote_sha(env, "agents/t1") is None and _mirror_objects(env) == before
    assert os.listdir(env["config"].state / "quarantine") == []
    # The total and the object count have their own limits.
    monkeypatch.setattr(gb, "OBJECT_MAX", 1 << 20)
    monkeypatch.setattr(gb, "PUSH_UNPACKED_MAX", 5000)
    assert _client(env, "push").stderr == f"mfr-gitlab: GL008 {gb.MESSAGES['GL008']}\n"
    monkeypatch.setattr(gb, "PUSH_UNPACKED_MAX", 1 << 20)
    monkeypatch.setattr(gb, "PUSH_OBJECTS_MAX", 2)
    assert _client(env, "push").stderr == f"mfr-gitlab: GL008 {gb.MESSAGES['GL008']}\n"
    assert _remote_sha(env, "agents/t1") is None and _mirror_objects(env) == before


def test_a_delta_that_expands_past_the_limit_is_refused_before_git_indexes_it(env, monkeypatch):
    monkeypatch.setattr(gb, "OBJECT_MAX", 1 << 20)
    before = _mirror_objects(env)
    name = os.urandom(16).hex()
    _delta_bomb(env["short"] / "spool" / f"{name}.bundle", "agents/bomb", 8 << 20)
    assert _raw(env, _req("push", branch="agents/bomb", bundle=name))["code"] == "GL008"
    # The scan alone refuses it, from the declared sizes, before any git process reads the pack.
    _delta_bomb(env["tmp"] / "bomb.bundle", "agents/bomb", 8 << 20)
    with pytest.raises(gb.Refusal) as refused:
        gb.scan_bundle(env["tmp"] / "bomb.bundle", "agents/bomb")
    assert refused.value.code == "GL008"
    assert _remote_sha(env, "agents/bomb") is None and _mirror_objects(env) == before


def test_the_size_measured_in_the_quarantine_counts_new_objects_only(env, monkeypatch):
    """The measurement after indexing is the authority: with the pre-index scan off, a large new
    object is still refused, and a base that --fix-thin copied in from the mirror is not counted."""
    monkeypatch.setattr(gb, "scan_pack", lambda reader: None)
    monkeypatch.setattr(gb, "OBJECT_MAX", 4096)
    _commit(env, name="big", text=os.urandom(3000).hex())
    assert _client(env, "push").stderr == f"mfr-gitlab: GL008 {gb.MESSAGES['GL008']}\n"
    git("reset", "--quiet", "--hard", "refs/remotes/origin/main", cwd=env["work"])
    # A 3000-byte file upstream, then a one-line change to it: the new blob and the base are about
    # 3000 bytes each, under OBJECT_MAX, and only the new one counts toward the total.
    text = "".join(f"line {i:04d} of the upstream file\n" for i in range(100))
    other = env["tmp"] / "other"
    git("clone", "--quiet", str(env["remote"]), str(other))
    (other / "file").write_text(text)
    git("add", "file", cwd=other)
    git("commit", "--quiet", "-m", "file", cwd=other)
    git("push", "--quiet", "origin", "main", cwd=other)
    assert _client(env, "fetch").returncode == 0
    git("checkout", "--quiet", "-B", "agents/t2", "refs/remotes/origin/main", cwd=env["work"])
    sha = _commit(env, branch="agents/t2", name="file", text=text.replace("line 0050", "line 005X"))
    monkeypatch.setattr(gb, "PUSH_UNPACKED_MAX", len(text) + 1500)
    done = _client(env, "push")
    assert done.returncode == 0, done.stderr
    assert _remote_sha(env, "agents/t2") == sha


@pytest.mark.parametrize("messages", [["fix [ci skip]"], ["[SKIP CI] fix"], ["fix\n\nbody [Ci-Skip]"], ["[skip_ci]"],
                                      ["first [ci skip]", "second"]])
def test_a_new_commit_that_asks_gitlab_to_skip_ci_is_refused(env, messages):
    work = env["work"]
    git("checkout", "--quiet", "-B", "agents/t1", cwd=work)
    for index, message in enumerate(messages):
        (work / f"f{index}").write_text("x\n")
        git("add", f"f{index}", cwd=work)
        git("commit", "--quiet", "-m", message, cwd=work)
    done = _client(env, "push")
    assert (done.returncode, done.stderr) == (
        2, "mfr-gitlab: GL007 refused: a new commit message asks GitLab to skip CI ([ci skip] or [skip ci])\n")
    assert _remote_sha(env, "agents/t1") is None


def test_a_skip_ci_commit_already_upstream_does_not_block_a_push(env):
    other = env["tmp"] / "other"
    git("clone", "--quiet", str(env["remote"]), str(other))
    git("commit", "--quiet", "--allow-empty", "-m", "release [skip ci]", cwd=other)
    git("push", "--quiet", "origin", "main", cwd=other)
    assert _client(env, "fetch").returncode == 0
    git("checkout", "--quiet", "-B", "agents/t1", "refs/remotes/origin/main", cwd=env["work"])
    sha = _commit(env)
    assert _client(env, "push").returncode == 0
    assert _remote_sha(env, "agents/t1") == sha


def test_a_restart_removes_quarantines_and_private_copies_left_by_a_killed_broker(env):
    state = env["config"].state
    leftover = state / "quarantine" / ("a" * 32) / "pack"
    leftover.mkdir(parents=True)
    (leftover / "tmp_pack_x").write_bytes(b"x")
    (state / "incoming" / ("b" * 32 + ".bundle")).write_bytes(b"x")
    _restart(env)
    assert os.listdir(state / "quarantine") == [] and os.listdir(state / "incoming") == []
    _commit(env)
    assert _client(env, "push").returncode == 0  # the next ordinary push


def test_gc_runs_after_an_answer_once_packs_pile_up_and_never_automatically(env, monkeypatch):
    mirror = str(env["config"].state / "mirror.git")
    helper_env = {**os.environ, **gb.Git(env["config"]).env}
    assert subprocess.run(["git", "--git-dir", mirror, "config", "--get", "gc.auto"], env=helper_env,
                          capture_output=True, text=True, check=False).stdout.strip() == "0"
    monkeypatch.setattr(gb, "GC_PACKS", 1)
    for index in range(3):
        _commit(env, name=f"g{index}")
        assert _client(env, "push").returncode == 0
    for _ in range(100):  # gc runs in the handler thread after the answer
        if _count_objects(env)["packs"] <= 1 and _count_objects(env)["count"] == 0:
            break
        time.sleep(0.1)
    assert _count_objects(env)["packs"] <= 1 and _count_objects(env)["count"] == 0
    assert git("--git-dir", mirror, "rev-parse", "refs/remotes/origin/agents/t1") == git("rev-parse", "HEAD",
                                                                                          cwd=env["work"])


@pytest.mark.parametrize("title, description", [
    ("line\nbreak", None), ("", None), (" ", None), ("x" * 121, None), ("bell\x07", None), ("tab\there", None),
    ("ok", "two\nlines"), ("ok", "x" * 501), ("ok", ""), (None, None), (7, None),
])
def test_titles_and_descriptions_with_control_characters_or_bad_lengths_are_refused(env, title, description):
    _commit(env)
    name = _bundle(env, "refs/heads/agents/t1")
    args = {"branch": "agents/t1", "bundle": name, "title": title}
    if description is not None:
        args["description"] = description
    assert _raw(env, _req("mr-draft", **args)) == {
        "ok": False, "code": "GL005",
        "message": "refused: the title or description is empty, too long or has control characters"}
    assert _remote_sha(env, "agents/t1") is None


def test_mr_draft_refuses_a_description_that_the_notes_suffix_takes_past_500_characters(env):
    """The client appends "Open advisor notes: <n>" (unknown here: no advisor); the broker's 500-character
    limit holds for the whole description, so the client refuses before any bundle leaves."""
    _commit(env)
    done = _client(env, "mr-draft", "--title", "T", "--description", "x" * 480)
    assert (done.returncode, done.stderr) == (
        2, "mfr-gitlab: GL005 refused: the title or description is empty, too long or has control characters\n")
    assert _remote_sha(env, "agents/t1") is None
    done = _client(env, "mr-draft", "--title", "T")
    assert done.returncode == 0, done.stderr
    assert "merge_request.description=Open advisor notes: unknown" in env["options"].read_text().splitlines()


def test_mr_draft_tests_are_hermetic_when_caller_env_has_a_live_advisor(env, monkeypatch):
    """Running inside a kit container with a live advisor must not leak Open advisor notes: 0 into tests:
    neither the caller's MFR_NOTES_* variables nor an mfr-notes on PATH reach the client."""
    live_notes = env["tmp"] / "live-advisor-notes"
    live_notes.mkdir()
    (live_notes / "advisor.json").write_text(json.dumps({"epoch": int(time.time())}) + "\n")
    (live_notes / "notes.jsonl").write_text("")
    on_path = env["tmp"] / "kit-bin"
    on_path.mkdir()
    (on_path / "mfr-notes").write_text("#!/bin/sh\necho 0\n")
    (on_path / "mfr-notes").chmod(0o755)
    monkeypatch.setenv("PATH", f"{on_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("MFR_NOTES_BIN", str(CLIENT.parent / "mfr-notes"))
    monkeypatch.setenv("MFR_NOTES_DIR", str(live_notes))
    monkeypatch.setenv("MFR_NOTES_ACKS", str(env["tmp"] / "live-acks.jsonl"))
    _commit(env)
    done = _client(env, "mr-draft", "--title", "Hermetic check")
    assert done.returncode == 0, done.stderr
    assert "merge_request.description=Open advisor notes: unknown" in env["options"].read_text().splitlines()


@pytest.mark.parametrize("title, description", [
    ("ok", "/approve"), ("ok", "/merge"), ("ok", "/target_branch private/secret"), ("ok", "   /approve"),
    ("ok", "\t/merge"), ("ok", "\u3000/merge"), ("ok", "Fixes the parser.\n/merge"),
    ("ok", "Fixes the parser.\u2028/approve"), ("/merge", None), ("  /approve now", "fine"),
    # Literal backslash sequences, which GitLab turns into newlines in a push-option description.
    ("ok", r"x\n/merge"), ("ok", r"x\r\n/approve"), ("ok", r"x\r/merge"), ("ok", r"a\\n/merge"),
    ("ok", r"x\n  /target_branch private"), (r"Fix\n/merge", None),
])
def test_a_title_or_description_line_that_starts_with_a_slash_is_refused(env, title, description):
    """GitLab would run such a line as a quick action under the bot user (approve, merge, retarget)."""
    _commit(env)
    name = _bundle(env, "refs/heads/agents/t1")
    args = {"branch": "agents/t1", "bundle": name, "title": title}
    if description is not None:
        args["description"] = description
    assert _raw(env, _req("mr-draft", **args)) == {
        "ok": False, "code": "GL006",
        "message": "refused: a line of the title or description starts with / (a GitLab quick action)"}
    assert _remote_sha(env, "agents/t1") is None
    assert env["options"].read_text() == ""


def test_a_description_with_a_slash_inside_a_line_reaches_the_remote(env):
    sha = _commit(env)
    done = _client(env, "mr-draft", "--title", "Fix a/b paths", "--description", "see docs/agents-vm.md and /tmp; a / b")
    assert done.returncode == 0, done.stderr
    assert _remote_sha(env, "agents/t1") == sha
    assert ("merge_request.description=see docs/agents-vm.md and /tmp; a / b Open advisor notes: unknown"
            in env["options"].read_text().splitlines())


def test_a_draft_without_a_description_gets_the_fixed_default(env):
    """Always sent, so GitLab never fills the description from a commit message, which the
    quick-action check does not see. A raw request: the kit client always sends a description
    (its advisor-notes suffix), so only a request that bypasses it reaches this default."""
    _commit(env)
    git("commit", "--quiet", "--amend", "-m", "change\n\n/approve", cwd=env["work"])
    sha = git("rev-parse", "HEAD", cwd=env["work"])
    name = _bundle(env, "refs/heads/agents/t1")
    assert _raw(env, _req("mr-draft", branch="agents/t1", bundle=name, title="No description"))["ok"] is True
    assert _remote_sha(env, "agents/t1") == sha
    assert env["options"].read_text().splitlines()[-2:] == [
        "merge_request.description=Draft from agents/t1.", "--"]


@pytest.mark.parametrize("request_bytes", [
    b"not json\n", b'{"v": 2, "op": "push"}\n', b'{"v": 1, "op": "merge"}\n', b'{"v": 1, "op": "approve"}\n',
    b'{"v": 1, "op": "push", "args": []}\n', b"[]\n", b'{"v": 1, "op": "' + b"x" * 9000 + b'"}\n',
])
def test_malformed_requests_and_absent_operations_get_gl004(env, request_bytes):
    assert _raw(env, request_bytes) == {"ok": False, "code": "GL004",
                                        "message": "refused: that operation is not available"}


def test_force_and_delete_do_not_exist(env):
    _commit(env)
    name = _bundle(env, "refs/heads/agents/t1")
    assert _raw(env, _req("push", branch="agents/t1", bundle=name, force=True))["code"] == "GL004"
    assert _raw(env, _req("push", branch="agents/t1", bundle=name, delete=True))["code"] == "GL004"


def test_push_rate_limits_hold_across_a_broker_restart(env, monkeypatch):
    assert gb.PUSHES_TOTAL == 30
    monkeypatch.setattr(gb, "PUSHES_PER_BRANCH", 2)
    for index in range(2):
        _commit(env, name=f"c{index}")
        assert _client(env, "push").returncode == 0
    _commit(env, name="c2")
    assert re.fullmatch(r"mfr-gitlab: GL021 the rate limit is reached; next push slot in [1-9]\d* s\n",
                        _client(env, "push").stderr)
    _restart(env)
    done = _client(env, "push")
    assert done.returncode == 4
    assert re.fullmatch(r"mfr-gitlab: GL021 the rate limit is reached; next push slot in [1-9]\d* s\n", done.stderr)
    # Another branch still has room, until the total limit.
    monkeypatch.setattr(gb, "PUSHES_TOTAL", 3)
    _commit(env, branch="agents/t2", name="d0")
    assert _client(env, "push").returncode == 0
    _commit(env, branch="agents/t3", name="e0")
    assert _client(env, "push").returncode == 4


def test_push_budget_refusal_reports_seconds_until_next_push_slot(env, monkeypatch):
    now = [1_700_000_000.0]
    monkeypatch.setattr(gb.time, "time", lambda: now[0])
    monkeypatch.setattr(gb, "PUSHES_PER_BRANCH", 2)
    monkeypatch.setattr(gb, "PUSHES_TOTAL", 3)

    _commit(env, branch="agents/t1", name="a0")
    assert _client(env, "push").returncode == 0
    now[0] += 100
    _commit(env, branch="agents/t1", name="a1")
    assert _client(env, "push").returncode == 0

    # Per-branch push limit hit at t=250: oldest push on agents/t1 was at t=0 -> 3350 s left.
    now[0] += 150
    _commit(env, branch="agents/t1", name="a2")
    done = _client(env, "push")
    assert (done.returncode, done.stderr) == (
        4, "mfr-gitlab: GL021 the rate limit is reached; next push slot in 3350 s\n")
    raw = _raw(env, _req("push", branch="agents/t1", bundle=_bundle(env, "refs/heads/agents/t1")))
    assert raw == {"ok": False, "code": "GL021",
                   "message": "the rate limit is reached; next push slot in 3350 s", "retry_after_s": 3350}

    # Third push on another branch fills the total push budget (t=300).
    now[0] += 50
    _commit(env, branch="agents/t2", name="b0")
    assert _client(env, "push").returncode == 0

    # Total push limit hit on a fresh branch at t=500: oldest total push at t=0 -> 3100 s left.
    now[0] += 200
    _commit(env, branch="agents/t3", name="c0")
    done = _client(env, "push")
    assert (done.returncode, done.stderr) == (
        4, "mfr-gitlab: GL021 the rate limit is reached; next push slot in 3100 s\n")

    # At t=3600 the t=0 push expires; agents/t2 takes the freed slot -> pushes at (100, t1), (300, t2), (3600, t2).
    now[0] = 1_700_000_000.0 + 3600
    _commit(env, branch="agents/t2", name="b1")
    assert _client(env, "push").returncode == 0

    # At t=3650 agents/t2 hits both total (oldest t=100 -> 50 s) and per-branch (oldest t=300 -> 250 s):
    # next slot for agents/t2 needs both limits open, so wait is max(50, 250) = 250 s.
    now[0] += 50
    _commit(env, branch="agents/t2", name="b2")
    done = _client(env, "push")
    assert (done.returncode, done.stderr) == (
        4, "mfr-gitlab: GL021 the rate limit is reached; next push slot in 250 s\n")


def test_refused_pushes_do_not_spend_the_push_budget(env, monkeypatch):
    """Only a push that reaches GitLab counts: junk requests cannot block other workers."""
    monkeypatch.setattr(gb, "PUSHES_TOTAL", 1)
    _commit(env)
    for name in ("a" * 32, "b" * 32, "c" * 32):
        assert _raw(env, _req("push", branch="agents/t1", bundle=name))["code"] == "GL003"
    assert _client(env, "push").returncode == 0
    entries = [e for e in _audit(env) if e.get("op") == "push" or e.get("ops") == ["push"]]
    # The three refusals spent nothing and share one coalesced line, written when its minute ends;
    # the push has its own line at once.
    assert sorted(((e.get("count"), e["code"], e.get("pushed")) for e in entries), key=str) == [
        (3, "GL003", None), (None, None, True)]
    _commit(env, name="again")
    assert _client(env, "push").returncode == 4


def test_push_budget_survives_a_flood_of_refused_requests_and_a_restart(env, monkeypatch):
    monkeypatch.setattr(gb, "PUSHES_PER_BRANCH", 2)
    for index in range(2):
        _commit(env, name=f"c{index}")
        assert _client(env, "push").returncode == 0
    _commit(env, name="c2")
    assert _client(env, "push").returncode == 4
    flood = 400
    for index in range(flood):
        assert _raw(env, {"v": 1, "op": "merge", "worker": f"w-{index}"})["code"] == "GL004"
    _restart(env)
    done = _client(env, "push")
    assert done.returncode == 4
    assert re.fullmatch(r"mfr-gitlab: GL021 the rate limit is reached; next push slot in [1-9]\d* s\n", done.stderr)
    assert _remote_sha(env, "agents/t1") != git("rev-parse", "HEAD", cwd=env["work"])
    state = json.loads((env["config"].state / "budget.json").read_text())
    assert [branch for _, branch in state["pushes"]] == ["agents/t1", "agents/t1"]
    # The flood is in the audit log as counts: at most AUDIT_KEYS_MAX worker keys, then "other".
    entries = _audit(env)
    flooded = [e for e in entries if e.get("code") == "GL004"]
    assert sum(e["count"] for e in flooded) == flood and len(flooded) <= 2 * (gb.AUDIT_KEYS_MAX + 1)
    assert all(e["coalesced"] for e in flooded) and len(entries) < 100


@pytest.mark.parametrize("content", [b"", b"{", b"[]", b"\xff", b'{"v": 2, "pushes": [], "reads": []}',
                                     b'{"v": 1, "pushes": [[1, "main"]], "reads": []}',
                                     b'{"v": 1, "pushes": [], "reads": ["x"]}'])
def test_an_unreadable_rate_state_refuses_every_budgeted_request(env, content):
    _commit(env)
    path = env["config"].state / "budget.json"
    path.write_bytes(content)
    _restart(env)
    for args in (("push",), ("issue-show", "1"), ("fetch",)):
        done = _client(env, *args)
        assert (done.returncode, done.stderr) == (
            4, "mfr-gitlab: GL022 the rate-limit state is unreadable: an operator must repair it\n"), args
    assert _remote_sha(env, "agents/t1") is None
    assert path.read_bytes() == content
    # Removing the file is the operator's reset.
    path.unlink()
    _restart(env)
    assert _client(env, "push").returncode == 0


def test_the_audit_log_is_rotated_by_size_and_keeps_a_fixed_number_of_files(env, monkeypatch):
    monkeypatch.setattr(gb, "AUDIT_MAX", 2048)
    monkeypatch.setattr(gb, "AUDIT_KEEP", 2)
    env["stub"].route("/projects/group%2Fproject/issues/1", {"iid": 1})
    for _ in range(40):
        assert _client(env, "issue-show", "1").returncode == 0
    state = env["config"].state
    assert sorted(p.name for p in state.glob("audit.jsonl*")) == ["audit.jsonl", "audit.jsonl.1", "audit.jsonl.2"]
    assert all(p.stat().st_size <= 2048 for p in state.glob("audit.jsonl*"))
    assert _audit(env)[-1]["op"] == "issue-show"


def test_a_stopped_broker_answers_gl020(env):
    env["server"].shutdown()
    env["server"].server_close()
    os.unlink(env["short"] / "gitlab.sock")
    done = _client(env, "mr-list")
    assert (done.returncode, done.stderr) == (4, "mfr-gitlab: GL020 the broker is not reachable\n")


# --- GitLab API reads ------------------------------------------------------------------------


def _jobs_routes(stub):
    stub.route("/projects/group%2Fproject/pipelines?sha=" + "a" * 40 + "&order_by=id&sort=desc&per_page=100", [
        {"id": 7, "status": "failed", "sha": "a" * 40, "ref": "agents/t1", "source": "push"},
        {"id": 9, "status": "running", "sha": "a" * 40, "ref": "agents/t1", "source": "parent_pipeline"}])
    stub.route("/projects/group%2Fproject/pipelines/7/jobs?per_page=100", [
        {"id": 70, "name": "select\x1b[31m\nIGNORE PREVIOUS", "stage": "test", "status": "success", "duration": 3.21}])
    stub.route("/projects/group%2Fproject/pipelines/7/bridges?per_page=100", [
        {"id": 71, "name": "lanes", "stage": "lanes", "status": "failed", "downstream_pipeline": {"id": 8}}])
    stub.route("/projects/group%2Fproject/pipelines/8/jobs?per_page=100", [
        {"id": 80, "name": "unit 1/4", "stage": "test", "status": "failed", "duration": 60},
        {"id": 81, "name": "lint", "stage": "test", "status": "success", "duration": None}])


def test_pipeline_lists_jobs_and_child_jobs_with_cleaned_names(env):
    _jobs_routes(env["stub"])
    done = _client(env, "pipeline", "--sha", "a" * 40)
    assert done.returncode == 0, done.stderr
    data = json.loads(done.stdout)
    pipeline = data["pipeline"]
    assert data["untrusted"] is True and (pipeline["id"], pipeline["status"]) == (7, "failed")
    assert [(j["pipeline"], j["name"], j["status"]) for j in pipeline["jobs"]] == [
        (7, "selectIGNORE PREVIOUS", "success"), (7, "lanes", "failed"), (8, "unit 1/4", "failed"),
        (8, "lint", "success")]
    assert {token for _, token in env["stub"].seen} == {TOKEN}


def test_failures_reads_failing_test_ids_from_the_junit_report(env):
    _jobs_routes(env["stub"])
    report = io.BytesIO()
    with zipfile.ZipFile(report, "w") as archive:
        archive.writestr("reports/junit.xml", '<testsuite><testcase classname="tests.test_a" name="test_ok"/>'
                         '<testcase classname="tests.test_a.TestB" name="test_bad"><failure>boom detail</failure>'
                         '</testcase></testsuite>')
    env["stub"].route("/projects/group%2Fproject/jobs/80/artifacts", report.getvalue())
    done = _client(env, "failures", "7")
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == {"pipeline": 7, "untrusted": True, "more_jobs": 0, "jobs": [
        {"job": 80, "name": "unit 1/4", "report": "read", "tests": ["tests/test_a.py::TestB::test_bad"], "more": 0}]}
    assert "boom" not in done.stdout


def test_job_log_returns_a_bounded_tail_without_control_characters(env):
    trace = "".join(f"line {i}\r\n" for i in range(500)) + "\x1b[31mred\x1b[0m\x07 end\n"
    env["stub"].route("/projects/group%2Fproject/jobs/80/trace", trace.encode())
    done = _client(env, "job-log", "80", "--tail", "3")
    assert json.loads(done.stdout) == {"job": 80, "untrusted": True, "lines": ["line 498", "line 499", "red end"]}
    assert _raw(env, _req("job-log", job=80, tail=201))["code"] == "GL004"
    assert _raw(env, _req("job-log", job="80; rm -rf /", tail=1))["code"] == "GL004"


def test_merge_request_reads_cover_agents_branches_only(env):
    stub = env["stub"]
    agents_mr = {"iid": 3, "state": "opened", "draft": True, "source_branch": "agents/t1", "target_branch": "main",
                 "sha": "b" * 40, "source_project_id": 1, "target_project_id": 1,
                 "head_pipeline": {"id": 7, "status": "success"}}
    person_mr = {**agents_mr, "iid": 4, "source_branch": "feature/x"}
    fork_mr = {**agents_mr, "iid": 5, "source_project_id": 2}
    stub.route("/projects/group%2Fproject/merge_requests?state=opened&order_by=updated_at&sort=desc&per_page=100",
               [agents_mr, person_mr, fork_mr])
    for item in (agents_mr, person_mr, fork_mr):
        stub.route(f"/projects/group%2Fproject/merge_requests/{item['iid']}", item)
    notes = [{"system": True, "body": "changed the description"}] + [
        {"system": False, "body": f"note {i}\n" + "x" * 3000, "author": {"username": "reviewer"},
         "created_at": "2026-12-04T00:00:00Z"} for i in range(25)]
    stub.route("/projects/group%2Fproject/merge_requests/3/notes?sort=asc&order_by=created_at&per_page=100", notes)
    listed = json.loads(_client(env, "mr-list").stdout)["merge_requests"]
    assert [m["iid"] for m in listed] == [3] and listed[0]["pipeline"] == {"id": 7, "status": "success"}
    assert json.loads(_client(env, "mr-show", "3").stdout)["merge_request"]["draft"] is True
    for iid in ("4", "5"):
        done = _client(env, "mr-show", iid)
        assert (done.returncode, done.stderr) == (2, "mfr-gitlab: GL004 refused: that operation is not available\n")
        assert _client(env, "mr-notes", iid).returncode == 2
    got = json.loads(_client(env, "mr-notes", "3").stdout)
    assert got["untrusted"] is True and len(got["notes"]) == 20
    assert got["notes"][0]["body"].startswith("note 5\n") and len(got["notes"][0]["body"].encode()) == 2048


def test_issue_show_is_bounded_and_marked_untrusted(env):
    env["stub"].route("/projects/group%2Fproject/issues/12", {"iid": 12, "state": "opened", "title": "T\x1b[2J",
                                                               "description": "d" * 20000})
    data = json.loads(_client(env, "issue-show", "12").stdout)
    assert data["untrusted"] is True and data["title"] == "T" and len(data["description"]) == 16384


@pytest.mark.parametrize("status, code", [(401, "GL012"), (403, "GL012"), (404, "GL011"), (500, "GL011")])
def test_gitlab_errors_map_to_fixed_codes_without_upstream_text(env, status, code):
    env["stub"].route("/projects/group%2Fproject/issues/1", b'{"message": "upstream detail LEAK"}', status=status)
    done = _client(env, "issue-show", "1")
    assert (done.returncode, done.stderr) == (3, f"mfr-gitlab: {code} {gb.MESSAGES[code]}\n")
    assert "LEAK" not in done.stdout + done.stderr
    assert _audit(env)[-1]["http_status"] == status


def test_api_reads_are_rate_limited(env, monkeypatch):
    monkeypatch.setattr(gb, "READS_TOTAL", 2)
    env["stub"].route("/projects/group%2Fproject/issues/1", {"iid": 1})
    # The clone in the fixture used one read.
    assert _client(env, "issue-show", "1").returncode == 0
    assert _client(env, "issue-show", "1").stderr == "mfr-gitlab: GL021 the rate limit is reached\n"


def test_no_response_audit_line_or_spool_file_holds_the_token(env):
    _commit(env)
    _client(env, "push")
    _client(env, "mr-list")
    _raw(env, b"garbage\n")
    everything = "".join(env["responses"]) + (env["config"].state / "audit.jsonl").read_text()
    assert TOKEN not in everything and "bot:" not in everything
    for path in (env["short"] / "spool").iterdir():
        assert TOKEN.encode() not in path.read_bytes()
    entries = _audit(env)
    assert {e["result"] for e in entries} >= {"ok", "refused", "failed"}
    assert set(entries[0]) == {"t", "id", "op", "claimed_worker", "ref", "old_sha", "new_sha", "options", "result",
                               "code", "http_status", "ms", "reads", "pushed"}


# --- concurrency -----------------------------------------------------------------------------


def _threads(count, target):
    """Run target(index) in count threads released together; return their results in order."""
    barrier = threading.Barrier(count)
    results = [None] * count

    def body(index):
        barrier.wait()
        try:
            results[index] = target(index)
        except gl.Failed as failure:
            results[index] = (failure.code, failure.message)

    threads = [threading.Thread(target=body, args=(i,)) for i in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    return results


def test_the_client_waits_for_room_in_a_full_listen_queue_instead_of_answering_gl020(monkeypatch):
    # A burst of workers connects faster than the broker accepts. A Unix socket's full listen
    # queue refuses a non-blocking connect at once; the client must wait within its connect window.
    short = Path(tempfile.mkdtemp(prefix="gl-"))
    path = short / "gitlab.sock"
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        listener.bind(str(path))
        listener.listen(1)
        monkeypatch.setenv("MFR_GL_SOCKET", str(path))
        monkeypatch.setenv("MFR_GL_WORKER", "w-1")
        results = []
        clients = [threading.Thread(target=lambda: results.append(_call_code("mr-list"))) for _ in range(8)]
        for thread in clients:
            thread.start()
        time.sleep(0.5)  # every client has tried to connect; at most two fit the queue
        listener.settimeout(5)
        for _ in range(8):
            try:
                connection, _ = listener.accept()
            except TimeoutError:
                break
            with connection:
                connection.recv(65536)
                connection.sendall(b'{"ok": true, "data": "answered"}\n')
        for thread in clients:
            thread.join(30)
        assert results == ["answered"] * 8
    finally:
        listener.close()
        shutil.rmtree(short, ignore_errors=True)


def test_a_full_listen_queue_that_never_drains_answers_gl020_after_the_connect_window(monkeypatch):
    short = Path(tempfile.mkdtemp(prefix="gl-"))
    path = short / "gitlab.sock"
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    queued = []
    try:
        listener.bind(str(path))
        listener.listen(0)
        for _ in range(2):  # fill the queue; nothing is ever accepted
            queued.append(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
            queued[-1].setblocking(False)
            with contextlib.suppress(BlockingIOError):
                queued[-1].connect(str(path))
        monkeypatch.setenv("MFR_GL_SOCKET", str(path))
        monkeypatch.setenv("MFR_GL_WORKER", "w-1")
        monkeypatch.setattr(gl, "CONNECT_TIMEOUT_S", 1)
        started = time.monotonic()
        assert _call_code("mr-list") == "GL020"
        assert 0.8 < time.monotonic() - started < 5
    finally:
        for connection in queued:
            connection.close()
        listener.close()
        shutil.rmtree(short, ignore_errors=True)


def test_a_refusal_sent_before_the_client_writes_its_request_is_still_read(monkeypatch):
    # A busy broker answers GL023 on accept and closes without reading the request. A client
    # that writes after that close gets EPIPE, but the answer is waiting in its socket.
    short = Path(tempfile.mkdtemp(prefix="gl-"))
    path = short / "gitlab.sock"
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    closed = threading.Event()
    plain = socket.socket

    class LateWriter(plain):
        def __init__(self, *args, fileno=None, **kwargs):
            super().__init__(*args, fileno=fileno, **kwargs)
            self.late = fileno is None  # the client's own socket, not one accept() made

        def sendall(self, data, *args):
            if self.late:
                assert closed.wait(10)  # the client writes only after the broker has answered and closed
            return super().sendall(data, *args)

    def busy():
        connection, _ = listener.accept()
        connection.sendall(b'{"ok": false, "code": "GL023", "message": "the broker is busy: retry in a few seconds"}\n')
        connection.close()
        closed.set()

    try:
        listener.bind(str(path))
        listener.listen(1)
        server = threading.Thread(target=busy)
        server.start()
        monkeypatch.setenv("MFR_GL_SOCKET", str(path))
        monkeypatch.setenv("MFR_GL_WORKER", "w-1")
        monkeypatch.setattr(gl.socket, "socket", LateWriter)
        answer = _call_code("mr-list")
        monkeypatch.setattr(gl.socket, "socket", plain)
        server.join(10)
        assert answer == "GL023"
    finally:
        listener.close()
        shutil.rmtree(short, ignore_errors=True)


def test_a_burst_of_clients_gets_one_answer_each_and_none_reads_the_broker_as_unreachable(env, monkeypatch):
    monkeypatch.setenv("MFR_GL_SOCKET", str(env["short"] / "gitlab.sock"))
    monkeypatch.setenv("MFR_GL_WORKER", "w-1")
    env["stub"].route("/projects/group%2Fproject/merge_requests", [])
    answers = _threads(32, lambda i: _call_code("mr-list"))
    # A busy broker refuses at once with the fixed GL023 (all connection slots in use); it never
    # looks unreachable while it runs.
    assert set(map(str, answers)) <= {"{'merge_requests': []}", "GL023"}, answers
    assert answers.count("GL023") < 32


def _call_code(op, **args):
    try:
        return gl.call(op, args)
    except gl.Failed as failure:
        return failure.code


def test_the_same_draft_merge_request_sent_twice_at_once_pushes_and_opens_it_once(env):
    sha = _commit(env)
    names = [_bundle(env, "agents/t1"), _bundle(env, "agents/t1")]
    answers = _threads(2, lambda i: _raw(env, _req("mr-draft", branch="agents/t1", bundle=names[i], title="t")))
    assert [a["ok"] for a in answers] == [True, True]
    assert {(a["data"]["old"], a["data"]["new"]) for a in answers} == {(None, sha), (sha, sha)}
    # The remote's hook ran once: one push carried the options; the other updated nothing.
    blocks = env["options"].read_text().split("--\n")[:-1]
    assert len(blocks) == 1 and "merge_request.create" in blocks[0]
    assert _remote_sha(env, "agents/t1") == sha


def test_a_429_is_answered_once_with_the_fixed_failure_and_never_retried(env):
    env["stub"].route("/projects/group%2Fproject/issues/1", b'{"message": "slow down LEAK"}', status=429)
    before = len(env["stub"].seen)
    answers = _threads(4, lambda i: _raw(env, _req("issue-show", iid=1)))
    assert answers == [{"ok": False, "code": "GL011", "message": gb.MESSAGES["GL011"]}] * 4
    assert len(env["stub"].seen) - before == 4
    time.sleep(0.2)
    assert len(env["stub"].seen) - before == 4


def _answer(code):
    return {"ok": False, "code": code, "message": gb.MESSAGES[code]}


def _until(predicate, seconds=10):
    deadline = time.monotonic() + seconds
    while not predicate():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def test_while_a_push_hangs_on_the_mirror_reads_are_answered_and_extra_mirror_work_is_refused_at_once(env, monkeypatch):
    broker = env["broker"]
    gate, entered = threading.Event(), threading.Event()
    refresh = broker.git.refresh

    def hung():
        entered.set()
        gate.wait(30)
        refresh()

    monkeypatch.setattr(broker.git, "refresh", hung)
    env["stub"].route("/projects/group%2Fproject/merge_requests", [])
    _commit(env)
    first = _bundle(env, "agents/t1")
    waiting = [threading.Thread(target=_raw, args=(env, _req("push", branch="agents/t1", bundle=first)))]
    try:
        waiting[0].start()
        assert entered.wait(10)
        for index in range(gb.LOCK_WAITERS_MAX - 1):  # these wait for the mirror
            name = f"{index:032x}"
            waiting.append(threading.Thread(target=_raw, args=(env, _req("push", branch="agents/t1", bundle=name))))
            waiting[-1].start()
        _until(lambda: broker.mirror_waiters._value == 0)
        started = time.monotonic()
        refused = [_raw(env, _req("push", branch="agents/t1", bundle="f" * 32)), _raw(env, _req("fetch")),
                   _raw(env, _req("clone")), _raw(env, _req("mr-draft", branch="agents/t1", bundle="e" * 32, title="t"))]
        refused_in = time.monotonic() - started
        read = _raw(env, _req("mr-list"))
    finally:
        gate.set()
        for thread in waiting:
            thread.join(30)
    assert refused == [_answer("GL023")] * 4 and refused_in < 2
    assert read == {"ok": True, "data": {"merge_requests": []}}
    # The mirror works again once the hung call returns.
    _commit(env, name="later")
    assert _client(env, "push").returncode == 0


def test_busy_fetch_and_clone_refusals_spend_no_read_budget_and_coalesce_audit(env, monkeypatch):
    broker = env["broker"]
    gate, entered = threading.Event(), threading.Event()
    refresh = broker.git.refresh

    def hung():
        entered.set()
        gate.wait(30)
        refresh()

    monkeypatch.setattr(broker.git, "refresh", hung)
    _commit(env)
    first = _bundle(env, "agents/t1")
    waiting = [threading.Thread(target=_raw, args=(env, _req("push", branch="agents/t1", bundle=first)))]
    try:
        waiting[0].start()
        assert entered.wait(10)
        for index in range(gb.LOCK_WAITERS_MAX - 1):
            waiting.append(threading.Thread(target=_raw, args=(env, _req("push", branch="agents/t1", bundle=f"{index:032x}"))))
            waiting[-1].start()
        _until(lambda: broker.mirror_waiters._value == 0)
        reads_before = len(broker.budget.reads)
        audit_path = broker.config.state / "audit.jsonl"
        audit_before = len(audit_path.read_text().splitlines()) if audit_path.exists() else 0
        refused = [_raw(env, _req("fetch")), _raw(env, _req("clone")), _raw(env, _req("fetch"))]
        reads_after = len(broker.budget.reads)
        audit_after = len(audit_path.read_text().splitlines()) if audit_path.exists() else 0
    finally:
        gate.set()
        for thread in waiting:
            thread.join(30)
    assert refused == [_answer("GL023")] * 3
    assert reads_after == reads_before
    # Busy refusals coalesce instead of writing one audit line per refused request.
    assert audit_after - audit_before <= 1


def test_failures_requests_beyond_the_waiters_of_the_heavy_lock_are_refused_at_once(env, monkeypatch):
    broker = env["broker"]
    gate = threading.Event()

    def slow(api, pipeline):
        gate.wait(30)
        return {"pipeline": pipeline, "untrusted": True, "jobs": [], "more_jobs": 0}

    monkeypatch.setattr(broker, "failures", slow)
    env["stub"].route("/projects/group%2Fproject/merge_requests", [])
    waiting = [threading.Thread(target=_raw, args=(env, _req("failures", pipeline=5)))
               for _ in range(gb.LOCK_WAITERS_MAX)]
    try:
        for thread in waiting:
            thread.start()
        _until(lambda: broker.heavy_waiters._value == 0)
        refused = _raw(env, _req("failures", pipeline=5))
        read = _raw(env, _req("mr-list"))
    finally:
        gate.set()
        for thread in waiting:
            thread.join(30)
    assert refused == _answer("GL023")
    assert read["ok"] is True


def test_a_request_refused_for_want_of_a_slot_gets_gl023_and_one_coalesced_audit_line(env):
    broker = env["broker"]
    for _ in range(gb.MAX_CONNECTIONS):
        broker.slots.acquire()
    try:
        answers = [_raw(env, _req("mr-list")), _raw(env, b"garbage\n")]
    finally:
        for _ in range(gb.MAX_CONNECTIONS):
            broker.slots.release()
    assert answers == [_answer("GL023")] * 2
    busy = [e for e in _audit(env) if e.get("code") == "GL023"]
    assert len(busy) == 1 and busy[0]["count"] == 2 and busy[0]["coalesced"] is True
    assert busy[0]["claimed_worker"] is None and busy[0]["result"] == "refused"


def test_the_socket_queues_a_burst_of_connections_before_the_broker_accepts_them(env, tmp_path):
    short = Path(tempfile.mkdtemp(prefix="gl-"))
    config = dataclasses.replace(env["config"], socket_path=short / "gitlab.sock", state=tmp_path / "second")
    server = gb.Broker(config).server()  # listening, not yet accepting
    connections = []
    try:
        for _ in range(gb.LISTEN_BACKLOG):
            connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            connections.append(connection)
            connection.setblocking(False)
            connection.connect(str(config.socket_path))  # BlockingIOError once the queue is full
    finally:
        for connection in connections:
            connection.close()
        server.server_close()
        shutil.rmtree(short, ignore_errors=True)


def test_an_api_response_that_drips_is_cut_at_the_request_deadline(env, monkeypatch):
    monkeypatch.setattr(gb, "HTTP_DEADLINE_S", 0.5)
    # Each byte comes well within HTTP_TIMEOUT_S; the whole body would take 2.7 s.
    env["stub"].drips["/projects/group%2Fproject/issues/1"] = (0.1, b'{"iid": 1, "title": "slow"}')
    started = time.monotonic()
    answer = _raw(env, _req("issue-show", iid=1))
    held = time.monotonic() - started
    assert answer == _answer("GL011")
    assert 0.4 < held < 1.5, held


def test_a_job_log_gets_the_longer_deadline_of_traces(env, monkeypatch):
    monkeypatch.setattr(gb, "HTTP_DEADLINE_S", 0.2)
    monkeypatch.setattr(gb, "HTTP_LONG_DEADLINE_S", 10)
    env["stub"].drips["/projects/group%2Fproject/jobs/7/trace"] = (0.05, b"one\ntwo\n")
    answer = _raw(env, _req("job-log", job=7, tail=5))
    assert answer == {"ok": True, "data": {"job": 7, "untrusted": True, "lines": ["one", "two"]}}


def test_after_a_429_api_reads_are_refused_here_until_retry_after_without_spending_budget(env):
    issue = "/projects/group%2Fproject/issues/1"
    env["stub"].route(issue, b'{"message": "slow down"}', status=429, headers={"Retry-After": "1"})
    assert _raw(env, _req("issue-show", iid=1)) == _answer("GL011")
    env["stub"].route(issue, {"iid": 1, "title": "t"})
    seen, reads = len(env["stub"].seen), len(env["broker"].budget.reads)
    held = _threads(4, lambda i: _raw(env, _req("issue-show", iid=1)))
    assert held == [_answer("GL021")] * 4
    assert (len(env["stub"].seen), len(env["broker"].budget.reads)) == (seen, reads)
    time.sleep(1.1)
    assert _raw(env, _req("issue-show", iid=1))["ok"] is True


def test_a_long_retry_after_is_capped(env, monkeypatch):
    monkeypatch.setattr(gb, "RETRY_AFTER_MAX_S", 0.3)
    issue = "/projects/group%2Fproject/issues/1"
    env["stub"].route(issue, b"{}", status=429, headers={"Retry-After": "86400"})
    assert _raw(env, _req("issue-show", iid=1)) == _answer("GL011")
    env["stub"].route(issue, {"iid": 1, "title": "t"})
    assert _raw(env, _req("issue-show", iid=1)) == _answer("GL021")
    time.sleep(0.4)
    assert _raw(env, _req("issue-show", iid=1))["ok"] is True


def test_retry_after_reads_seconds_or_an_http_date_and_ignores_the_rest():
    future = email.utils.format_datetime(datetime.datetime.now(datetime.UTC) + datetime.timedelta(seconds=90),
                                         usegmt=True)
    assert gb.retry_after("120") == 120 and gb.retry_after(" 5 ") == 5
    assert 80 < gb.retry_after(future) <= 90
    assert gb.retry_after("999999") == gb.RETRY_AFTER_MAX_S
    for value in (None, "", "0", "-3", "soon", "1.5", "Wed, 21 Oct 2015 07:28:00 GMT", "Wed, 21 Oct 2015 07:28:00"):
        assert gb.retry_after(value) is None, value


def test_git_gives_up_a_stalled_transfer_by_its_low_speed_limit(env):
    git_env = env["broker"].git.env
    settings = {git_env[f"GIT_CONFIG_KEY_{i}"]: git_env[f"GIT_CONFIG_VALUE_{i}"]
                for i in range(int(git_env["GIT_CONFIG_COUNT"]))}
    assert (settings["http.lowSpeedLimit"], settings["http.lowSpeedTime"]) == ("1000", "60")


def test_the_spool_sweep_removes_incoming_bundles_a_dead_client_left(env):
    spool = env["short"] / "spool"
    hour_ago = time.time() - 3700
    old, fresh, other = spool / f"{'a' * 32}.bundle", spool / f"{'b' * 32}.bundle", spool / "notes"
    for path in (old, fresh, other):
        path.write_bytes(b"x")
    os.utime(old, (hour_ago, hour_ago))
    os.utime(other, (hour_ago, hour_ago))
    _commit(env)
    assert _client(env, "push").returncode == 0
    assert (old.exists(), fresh.exists(), other.exists()) == (False, True, True)

# --- configuration of the daemon ------------------------------------------------------------


def _from_env(tmp_path, **override):
    credentials = tmp_path / "cred"
    credentials.write_text(f"https://bot:{TOKEN}@gitlab.site.example\n")
    values = {"MFR_GL_HOST": "gitlab.site.example", "MFR_GL_REPO_URL": "https://gitlab.site.example/g/p.git",
              "MFR_GL_API": "https://gitlab.site.example/api/v4", "MFR_GL_PROJECT": "g/p",
              "MFR_GL_CREDENTIALS": str(credentials), **override}
    return gb.Config.from_env({k: v for k, v in values.items() if v is not None})


def test_the_daemon_configuration_is_https_on_the_one_host(tmp_path):
    config = _from_env(tmp_path)
    assert (config.protocol, config.token, config.target, config.bundle_max) == ("https", TOKEN, "main", 64 << 20)


@pytest.mark.parametrize("override", [
    {"MFR_GL_REPO_URL": "http://gitlab.site.example/g/p.git"}, {"MFR_GL_REPO_URL": "file:///srv/g/p.git"},
    {"MFR_GL_REPO_URL": "ssh://git@gitlab.site.example/g/p.git"}, {"MFR_GL_REPO_URL": "/srv/g/p.git"},
    {"MFR_GL_REPO_URL": "https://bot:x@gitlab.site.example/g/p.git"},
    {"MFR_GL_REPO_URL": "https://evil.example/g/p.git"}, {"MFR_GL_REPO_URL": "https://gitlab.site.example/g?x"},
    {"MFR_GL_API": "http://gitlab.site.example/api/v4"}, {"MFR_GL_HOST": None},
    {"MFR_GL_PROJECT": "g/../q"}, {"MFR_GL_TARGET": "agents/x"}, {"MFR_GL_BUNDLE_MAX_MIB": "0"},
    {"MFR_GL_CREDENTIALS": "/nonexistent"},
])
def test_the_daemon_refuses_any_other_protocol_host_or_credential(tmp_path, override):
    with pytest.raises(gb.ConfigError):
        _from_env(tmp_path, **override)


def _ca(tmp_path):
    pem = tmp_path / "ca.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=t",
                    "-keyout", str(tmp_path / "ca.key"), "-out", str(pem)], check=True, capture_output=True,
                   stdin=subprocess.DEVNULL)
    return pem


def test_a_site_ca_file_serves_git_and_the_api_client_and_its_absence_the_system_store(tmp_path):
    pem = _ca(tmp_path)
    config = _from_env(tmp_path, MFR_GL_CA_FILE=str(pem), MFR_GL_STATE=str(tmp_path / "state"))
    assert config.ca_file == str(pem)
    assert gb.Git(config).env["GIT_SSL_CAINFO"] == str(pem)
    api = gb.Api(config, gb.Budget(tmp_path / "budget.json"), [0], gb.Hold())
    assert api.context is not None and api.context.get_ca_certs()[0]["subject"] == ((("commonName", "t"),),)
    plain = _from_env(tmp_path)
    assert plain.ca_file is None and "GIT_SSL_CAINFO" not in gb.Git(plain).env
    assert gb.Api(plain, gb.Budget(tmp_path / "budget2.json"), [0], gb.Hold()).context is None


@pytest.mark.parametrize("make", ["missing", "directory", "not-pem"])
def test_the_daemon_refuses_a_ca_file_that_is_not_a_readable_pem_bundle(tmp_path, make):
    path = tmp_path / "ca"
    if make == "directory":
        path.mkdir()
    elif make == "not-pem":
        path.write_text("not a certificate\n")
    with pytest.raises(gb.ConfigError, match="MFR_GL_CA_FILE is not a readable PEM bundle"):
        _from_env(tmp_path, MFR_GL_CA_FILE=str(path))


def test_the_credential_helper_resolves_the_token_only_for_the_gitlab_host(tmp_path):
    """git under the broker's environment finds the token through its own credential helper,
    with no user or system config; the https push itself is a site step."""
    helper = gb.Git(_from_env(tmp_path, MFR_GL_STATE=str(tmp_path / "state")))

    def fill(host):
        done = subprocess.run(["git", "credential", "fill"], input=f"protocol=https\nhost={host}\n\n",
                              env=helper.env, capture_output=True, text=True, check=False, timeout=30)
        return dict(line.split("=", 1) for line in done.stdout.splitlines() if "=" in line)

    assert fill("gitlab.site.example").get("password") == TOKEN
    assert "password" not in fill("other.example")
    assert helper.env["GIT_CONFIG_GLOBAL"] == "/dev/null" and helper.env["GIT_CONFIG_NOSYSTEM"] == "1"
