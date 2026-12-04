"""GitLab broker and client of the agents VM (docs/agents-vm.md#gitlab-broker).

The broker (images/devkit/bin/mfr-gitlab-broker) runs in-process on a short-path Unix socket
against a local bare repository and a stub HTTP API; the client (images/devkit/bin/mfr-gitlab)
runs as a subprocess, as a worker would. Refusals are sent as raw socket requests, since the
client checks some of them itself. The https-only rule of the daemon's configuration is tested
on Config.from_env; the in-process broker gets a file:// configuration built directly.
tests/devkit_gitlab_broker_contracts.py runs the same pair across two containers.
"""
from __future__ import annotations

import http.server
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path

import pytest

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


def git(*args, cwd=None, check=True):
    done = subprocess.run(["git", *args], cwd=cwd, env={**os.environ, **GIT_ENV}, capture_output=True, text=True,
                          check=False, stdin=subprocess.DEVNULL)
    if check:
        assert done.returncode == 0, done.stderr
    return done.stdout.strip()


class Stub(http.server.ThreadingHTTPServer):
    """GitLab API stand-in: routes {path with query: (status, body bytes)}; records every request."""

    def __init__(self):
        self.routes: dict[str, tuple[int, bytes]] = {}
        self.seen: list[tuple[str, str | None]] = []
        stub = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                stub.seen.append((self.path, self.headers.get("PRIVATE-TOKEN")))
                path = self.path.split("/api/v4", 1)[-1]
                status, body = stub.routes.get(path, stub.routes.get(path.split("?", 1)[0], (404, b"{}")))
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        super().__init__(("127.0.0.1", 0), Handler)

    def route(self, path, body, status=200):
        self.routes[path] = (status, body if isinstance(body, bytes) else json.dumps(body).encode())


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
    threading.Thread(target=stub.serve_forever, daemon=True).start()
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
    stub.shutdown()
    stub.server_close()
    shutil.rmtree(short, ignore_errors=True)


def _serve(state, config):
    server = gb.Broker(config).server()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state["server"] = server


def _restart(state):
    state["server"].shutdown()
    state["server"].server_close()
    _serve(state, state["config"])


def _client(state, *args, cwd=None):
    done = subprocess.run([sys.executable, "-I", str(CLIENT), *args], cwd=cwd or state.get("work"),
                          env={**os.environ, **GIT_ENV, "MFR_GL_SOCKET": str(state["short"] / "gitlab.sock"),
                               **state.get("client_env", {})},
                          capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL, timeout=120)
    state["responses"].append(done.stdout + done.stderr)
    return done


def _raw(state, request):
    data = request if isinstance(request, bytes) else json.dumps(request).encode() + b"\n"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(60)
        conn.connect(str(state["short"] / "gitlab.sock"))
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
    return [json.loads(line) for line in (state["config"].state / "audit.jsonl").read_text().splitlines()]


# --- push, draft merge request, fetch and clone ------------------------------------------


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
    notes = env["tmp"] / "notes"
    notes.mkdir()
    (notes / "advisor.json").write_text(json.dumps({"epoch": int(time.time())}) + "\n")
    (notes / "notes.jsonl").write_text("".join(json.dumps({"id": f"{n:016x}", "worker": w, "check": "C3",
                                                           "text": "Heads up"}) + "\n"
                                               for n, w in ((1, "t1"), (2, "t1"), (3, "t2"))))
    (env["tmp"] / "acks.jsonl").write_text(json.dumps({"id": f"{2:016x}"}) + "\n")
    env["client_env"] = {"MFR_NOTES_BIN": str(CLIENT.parent / "mfr-notes"), "MFR_NOTES_DIR": str(notes),
                         "MFR_NOTES_ACKS": str(env["tmp"] / "acks.jsonl")}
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
    monkeypatch.setattr(gb, "PUSHES_PER_BRANCH", 2)
    for index in range(2):
        _commit(env, name=f"c{index}")
        assert _client(env, "push").returncode == 0
    _commit(env, name="c2")
    assert _client(env, "push").stderr == "mfr-gitlab: GL021 the rate limit is reached\n"
    _restart(env)
    done = _client(env, "push")
    assert (done.returncode, done.stderr) == (4, "mfr-gitlab: GL021 the rate limit is reached\n")
    # Another branch still has room, until the total limit.
    monkeypatch.setattr(gb, "PUSHES_TOTAL", 3)
    _commit(env, branch="agents/t2", name="d0")
    assert _client(env, "push").returncode == 0
    _commit(env, branch="agents/t3", name="e0")
    assert _client(env, "push").returncode == 4


def test_refused_pushes_do_not_spend_the_push_budget(env, monkeypatch):
    """Only a push that reaches GitLab counts: junk requests cannot block other workers."""
    monkeypatch.setattr(gb, "PUSHES_TOTAL", 1)
    _commit(env)
    for name in ("a" * 32, "b" * 32, "c" * 32):
        assert _raw(env, _req("push", branch="agents/t1", bundle=name))["code"] == "GL003"
    assert _client(env, "push").returncode == 0
    entries = [e for e in _audit(env) if e["op"] == "push"]
    assert [e["pushed"] for e in entries] == [False, False, False, True]
    _commit(env, name="again")
    assert _client(env, "push").returncode == 4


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
    api = gb.Api(config, gb.Ledger(tmp_path / "audit.jsonl"), [0])
    assert api.context is not None and api.context.get_ca_certs()[0]["subject"] == ((("commonName", "t"),),)
    plain = _from_env(tmp_path)
    assert plain.ca_file is None and "GIT_SSL_CAINFO" not in gb.Git(plain).env
    assert gb.Api(plain, gb.Ledger(tmp_path / "audit2.jsonl"), [0]).context is None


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
