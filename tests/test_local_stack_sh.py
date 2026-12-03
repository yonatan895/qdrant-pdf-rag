"""Plan + fail-closed tests for scripts/run_local_stack.sh (local-dev only).

Hermetic: dry-run cases validate plans; actual-launcher cases use command and
service fakes without contacting Docker, models or network services.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "run_local_stack.sh"
_PLAN_STEP = re.compile(r"^\[plan\] (?P<number>\d+)\. (?P<stage>[a-z]+):")


def _plan_step(stdout: str, stage: str) -> str:
    """The documented `[plan] N. <stage>:` line, matched exactly; a path or argument that only
    contains the stage word is never selected."""
    matches = [
        line for line in stdout.splitlines()
        if (m := _PLAN_STEP.match(line)) and m.group("stage") == stage
    ]
    assert len(matches) == 1, f"expected one plan step {stage!r}, found {matches!r}"
    return matches[0]


@pytest.fixture(autouse=True)
def _o2_credentials(tmp_path_factory, monkeypatch):
    """Every stack run reads the 0600 OpenObserve env file; tests never touch the real one."""
    path = tmp_path_factory.mktemp("o2") / "o2.env"
    path.write_text("ZO_ROOT_USER_EMAIL=r@x.invalid\nZO_ROOT_USER_PASSWORD=fixture-o2-password\nO2_BASIC_AUTH=Zm9v\n")
    path.chmod(0o600)
    monkeypatch.setenv("O2_ENV_FILE", str(path))


def _run(extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    env = {**os.environ, "LOCAL_STACK_DRYRUN": "1", **(extra_env or {})}
    return subprocess.run(["sh", str(SCRIPT)], capture_output=True, text=True, env=env, check=False)


def test_dryrun_plan_orders_stages():
    r = _run()
    assert r.returncode == 0, r.stderr
    stages = ["backends", "qdrant", "openobserve", "gateway", "probe", "ingest", "agent"]
    steps = [_plan_step(r.stdout, stage) for stage in stages]
    assert [int(_PLAN_STEP.match(line)["number"]) for line in steps] == list(range(1, 8))
    assert "run_local_openobserve.sh" in steps[2]
    assert "run_local_gateway.sh" in steps[3]
    assert "probe_gateway.py" in steps[4]
    assert "uvicorn" in steps[6]
    assert "UI_ENABLED=true" in steps[6]


def test_plan_step_matcher_ignores_stage_words_in_paths_and_arguments():
    stdout = (
        "[plan] 1. backends: check http://127.0.0.1:8000/v1/models "
        "(uvicorn probe; checkout /checkout/989-uvicorn-json-logs)\n"
        "[plan] 5. probe:   PY=/checkout/989-agent-uvicorn-json-logs/python "
        "scripts/probe_gateway.py --stream\n"
        "[plan] 6. ingest:  PY=/checkout/989-agent-uvicorn-json-logs/python -m "
        "mainframe_rag.ingest.run_ingest --src /checkout/989-agent-uvicorn-json-logs/corpus\n"
        "[plan] 7. agent:   PY=/checkout/989-ingest-probe-json-logs/python -m uvicorn "
        "mainframe_rag.agent.app:app"
    )
    lines = stdout.splitlines()
    assert _plan_step(stdout, "backends") == lines[0]
    assert _plan_step(stdout, "probe") == lines[1]
    assert _plan_step(stdout, "ingest") == lines[2]
    # Earlier lines carry "uvicorn"/"agent"/"probe"/"ingest" in paths; none of
    # them is the agent step.
    assert _plan_step(stdout, "agent") == lines[3]


def test_dryrun_plan_reflects_operator_overrides(tmp_path):
    r = _run({
        "GATEWAY_PROBE_MAX_TOKENS": "512", "UI_ENABLED": "false", "OTEL_TRACE_TIMEOUT": "7",
        "LOCAL_AGENT_PORT": "9099", "CORPUS_DIR": str(tmp_path), "RERANK_ENABLED": "false",
    })
    assert r.returncode == 0, r.stderr
    lines = r.stdout.splitlines()
    probe = _plan_step(r.stdout, "probe")
    agent = _plan_step(r.stdout, "agent")
    assert "--max-tokens 512" in probe
    assert "UI_ENABLED=false" in agent
    ingest = _plan_step(r.stdout, "ingest")
    assert str(tmp_path) in ingest and "skipped" not in ingest
    # A shared service name would merge agent and ingest in one OpenObserve.
    assert "OTEL_SERVICE_NAME=mainframe-rag-ingest" in ingest
    assert "timeout 7s" in r.stdout and "--port 9099" in r.stdout
    assert "8002" not in lines[0]


@pytest.mark.parametrize("bad", ["0", "4097", "bad"])
def test_bad_probe_budget_fails_before_stack_work(bad):
    r = _run({"GATEWAY_PROBE_MAX_TOKENS": bad})
    assert r.returncode != 0
    assert "GATEWAY_PROBE_MAX_TOKENS must be" in r.stderr
    assert "[plan]" not in r.stdout


def test_persistent_progress_reaches_ingest_after_stack_cleanup_and_restart(tmp_path):
    scripts = tmp_path / "checkout" / "scripts"
    scripts.mkdir(parents=True)
    shutil.copyfile(SCRIPT, scripts / SCRIPT.name)
    shutil.copyfile(SCRIPT.parent / "local_lane_budget.sh", scripts / "local_lane_budget.sh")
    gateway = scripts / "run_local_gateway.sh"
    gateway.write_text('#!/bin/sh\nprintf "export EMBED_MODEL=fixture\\n" > "$GATEWAY_ENV_FILE"\nexec sleep 30\n')
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "curl").write_text('#!/bin/sh\ncase "$*" in */healthz*) printf 503;; *) printf 200;; esac\n')
    (bindir / "docker").write_text('#!/bin/sh\nexit 99\n')
    consumer = bindir / "consumer-python"
    consumer.write_text(f"#!{sys.executable}\n" + '''import json, os, sys
from pathlib import Path
if sys.argv[1:3] == ["-m", "mainframe_rag.ingest.run_ingest"]:
    assert not any(name.casefold() in {"qdrant_api_key", "qdrant_ingest_api_key"} for name in os.environ)
    progress = sys.argv[sys.argv.index("--progress") + 1]
    with Path(progress).open("a") as target:
        target.write("retained checkpoint\\n")
    with open(os.environ["INGEST_CALLS"], "a") as target:
        target.write(json.dumps(sys.argv[1:]) + "\\n")
if sys.argv[1:3] == ["-m", "uvicorn"]:
    assert not any(name.casefold() in {"qdrant_api_key", "qdrant_ingest_api_key"} for name in os.environ)
    sys.exit(23)
''')
    for path in bindir.iterdir():
        path.chmod(0o755)
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    persistent = tmp_path / "persistent ' state ; Ω"
    persistent.mkdir()
    progress = persistent / "inventory.jsonl"
    calls = tmp_path / "calls.jsonl"
    keyless_env = {name: value for name, value in os.environ.items()
                   if name.casefold() not in {"qdrant_api_key", "qdrant_ingest_api_key"}}
    for attempt in range(2):
        logs = tmp_path / f"logs-{attempt}"
        logs.mkdir()
        handoff = tmp_path / f"gateway-{attempt}.env"
        result = subprocess.run(["sh", str(scripts / SCRIPT.name)], text=True,
            capture_output=True, check=False, timeout=15, env={**keyless_env,
            "PATH": f"{bindir}:{os.environ['PATH']}", "PY": str(consumer),
            "LOCAL_STACK_DRYRUN": "0", "LOCAL_STACK_LOG_DIR": str(logs),
            "LOCAL_INGEST_PROGRESS": str(progress), "INGEST_CALLS": str(calls),
            "CORPUS_DIR": str(corpus), "GATEWAY_ENV_FILE": str(handoff),
            "INGEST_WORKERS": "1", "FORCE_START": "1"})
        # Stop before any application runs; successful fake ingest precedes cleanup.
        assert result.returncode == 1 and "agent exited early" in result.stderr, result.stderr
        assert progress.read_text() == "retained checkpoint\n" * (attempt + 1)
        assert not handoff.exists()
        assert not (logs / "local-stack-ingest-progress.jsonl").exists()
    invocations = [json.loads(line) for line in calls.read_text().splitlines()]
    assert len(invocations) == 2
    assert [argv[argv.index("--progress") + 1] for argv in invocations] == [str(progress)] * 2


@pytest.mark.parametrize(
    ("reader", "writer", "exported_scratch", "unrelated_note"),
    [
        (" \tfixture-readonly-706|=literal\t ", " \tfixture-writer-706;$literal|=end\t ", True, None),
        (
            "fixture-readonly-706|=literal",
            "fixture-writer-706;$literal|=end",
            False,
            "text\nQDRANT_INGEST_API_KEY=not-an-env-entry",
        ),
    ],
    ids=["whitespace-and-inherited-scratch", "unrelated-multiline-value"],
)
def test_authenticated_stack_hands_writer_only_to_ingest_and_readonly_to_agent(
    tmp_path, monkeypatch, reader, writer, exported_scratch, unrelated_note
):
    if unrelated_note is not None:
        monkeypatch.setenv("NOTE", unrelated_note)
    scripts = tmp_path / "checkout" / "scripts"
    scripts.mkdir(parents=True)
    shutil.copyfile(SCRIPT, scripts / SCRIPT.name)
    shutil.copyfile(SCRIPT.parent / "local_lane_budget.sh", scripts / "local_lane_budget.sh")
    (scripts / "run_local_gateway.sh").write_text('''#!/bin/sh
"$PY" --fixture-gateway
printf 'export EMBED_MODEL=fixture\\n' > "$GATEWAY_ENV_FILE"
exec sleep 30
''')
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "curl").write_text('#!/bin/sh\ncase "$*" in */healthz*) printf 503;; *) printf 200;; esac\n')
    (bindir / "docker").write_text('#!/bin/sh\nexit 99\n')
    consumer = bindir / "consumer-python"
    # Parameters are independent original fixture values, never credentials.
    consumer.write_text(f"#!{sys.executable}\n" + f'''import json, os, sys
sys.path.insert(0, {str(REPO / "src")!r})
if sys.argv[1:3] == ["-m", "mainframe_rag.ingest.run_ingest"]:
    role = "ingest"
elif sys.argv[1:3] == ["-m", "uvicorn"]:
    role = "agent"
elif sys.argv[1:] == ["--fixture-gateway"]:
    role = "gateway"
else:
    role = "probe"
keys = {{name: value for name, value in os.environ.items()
        if name.casefold() in {{"qdrant_api_key", "qdrant_ingest_api_key"}}}}
resolved = None
if role in {{"ingest", "agent"}}:
    from mainframe_rag.config import Settings
    resolved = Settings(_env_file=None).qdrant_api_key
with open(os.environ["ROLE_CALLS"], "a") as target:
    target.write(json.dumps({{"role": role, "keys": keys, "resolved": resolved,
        "writer_present": any({writer!r} in value for value in os.environ.values())}}) + "\\n")
if role == "agent":
    sys.exit(23)
''')
    for path in bindir.iterdir():
        path.chmod(0o755)
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    logs = tmp_path / "logs"
    logs.mkdir()
    calls = tmp_path / "role-calls.jsonl"
    handoff = tmp_path / "gateway.env"
    clean = {name: value for name, value in os.environ.items()
             if name.casefold() not in {"qdrant_api_key", "qdrant_ingest_api_key"}
             and name not in _INGEST_VARS}
    # An inherited variable keeps its export attribute when reassigned unless
    # the supervisor explicitly unsets it, including the raw-env scratch copy.
    scratch = {name: writer for name in (
        "_STACK_QDRANT_WRITE_KEY", "_qdrant_value", "_qdrant_names"
    )} if exported_scratch else {}
    result = subprocess.run(["sh", str(scripts / SCRIPT.name)], text=True,
        capture_output=True, check=False, timeout=15, env={**clean, **scratch, **_host(tmp_path),
        "PATH": f"{bindir}:{os.environ['PATH']}", "PY": str(consumer),
        "LOCAL_STACK_DRYRUN": "0", "LOCAL_STACK_LOG_DIR": str(logs),
        "ROLE_CALLS": str(calls), "CORPUS_DIR": str(corpus),
        "GATEWAY_ENV_FILE": str(handoff), "INGEST_WORKERS": "1",
        "RERANK_ENABLED": "false",
        # Settings accepts one unambiguous mixed-case spelling per role.
        "qDrAnT_aPi_KeY": reader, "qDrAnT_iNgEsT_aPi_KeY": writer})
    assert result.returncode == 1 and "agent exited early" in result.stderr, result.stderr
    observed = [json.loads(line) for line in calls.read_text().splitlines()]
    assert [row["role"] for row in observed] == ["gateway", "probe", "ingest", "agent"]
    children = {row["role"]: row for row in observed}
    assert children["ingest"]["resolved"] == writer
    assert children["ingest"]["keys"] == {"QDRANT_API_KEY": writer}
    assert children["agent"]["resolved"] == reader
    assert children["agent"]["keys"] == {"QDRANT_API_KEY": reader}
    for role in ("gateway", "probe", "agent"):
        assert not children[role]["writer_present"], role
        assert not any(name.casefold() == "qdrant_ingest_api_key" for name in children[role]["keys"]), role
    assert not handoff.exists()
    for path in (logs / "local-stack-gateway.log", logs / "local-stack-agent.log"):
        text = path.read_text()
        assert reader not in text and writer not in text
    assert reader not in result.stdout + result.stderr and writer not in result.stdout + result.stderr


def test_qdrant_credential_enumerator_failure_refuses_before_service_children(tmp_path):
    scripts = tmp_path / "checkout" / "scripts"
    scripts.mkdir(parents=True)
    shutil.copyfile(SCRIPT, scripts / SCRIPT.name)
    shutil.copyfile(SCRIPT.parent / "local_lane_budget.sh", scripts / "local_lane_budget.sh")
    (scripts / "run_local_gateway.sh").write_text('#!/bin/sh\nprintf "gateway\\n" >> "$SERVICE_CALLS"\nexit 23\n')
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "env").write_text('''#!/bin/sh
printf '%s\\n' "$qDrAnT_iNgEsT_aPi_KeY" >&2
exit 9
''')
    for name in ("curl", "docker", "consumer-python"):
        (bindir / name).write_text(f'#!/bin/sh\nprintf "{name}\\n" >> "$SERVICE_CALLS"\nexit 23\n')
    for path in bindir.iterdir():
        path.chmod(0o755)
    calls = tmp_path / "service-calls"
    reader = "fixture-enumerator-readonly-706"
    writer = "fixture-enumerator-writer-706"
    clean = {name: value for name, value in os.environ.items()
             if name.casefold() not in {"qdrant_api_key", "qdrant_ingest_api_key"}
             and name not in _INGEST_VARS}
    result = subprocess.run(["sh", str(scripts / SCRIPT.name)], text=True,
        capture_output=True, check=False, timeout=10, env={**clean, **_host(tmp_path),
        "PATH": f"{bindir}:{os.environ['PATH']}", "PY": str(bindir / "consumer-python"),
        "LOCAL_STACK_DRYRUN": "0", "LOCAL_STACK_LOG_DIR": str(tmp_path),
        "GATEWAY_ENV_FILE": str(tmp_path / "gateway.env"),
        "CORPUS_DIR": str(tmp_path), "INGEST_WORKERS": "1", "RERANK_ENABLED": "false",
        "SERVICE_CALLS": str(calls), "qDrAnT_aPi_KeY": reader, "qDrAnT_iNgEsT_aPi_KeY": writer})
    assert not calls.exists(), "credential prerequisite failure reached a service/probe child"
    assert result.returncode != 0
    assert "Qdrant credential environment is unavailable" in result.stderr
    assert reader not in result.stdout + result.stderr and writer not in result.stdout + result.stderr


@pytest.mark.parametrize(
    ("credentials", "diagnostic"),
    [
        ({"QDRANT_API_KEY": "fixture-readonly-706"},
         "authenticated Qdrant ingest requires a distinct writer credential"),
        ({"QDRANT_API_KEY": "fixture-shared-706", "QDRANT_INGEST_API_KEY": "fixture-shared-706"},
         "Qdrant requires distinct read-only and ingest credentials"),
        ({"QDRANT_API_KEY": "fixture-readonly-706", "qdrant_api_key": "fixture-other-reader-706",
          "QDRANT_INGEST_API_KEY": "fixture-writer-706"}, "Qdrant credential aliases conflict"),
    ],
    ids=["missing-writer", "equal-roles", "reader-alias-conflict"],
)
def test_unsafe_qdrant_role_inputs_refuse_before_service_children(tmp_path, credentials, diagnostic):
    scripts = tmp_path / "checkout" / "scripts"
    scripts.mkdir(parents=True)
    shutil.copyfile(SCRIPT, scripts / SCRIPT.name)
    shutil.copyfile(SCRIPT.parent / "local_lane_budget.sh", scripts / "local_lane_budget.sh")
    (scripts / "run_local_gateway.sh").write_text('#!/bin/sh\nprintf "gateway\\n" >> "$SERVICE_CALLS"\nexit 23\n')
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name in ("curl", "docker", "consumer-python"):
        path = bindir / name
        path.write_text(f'#!/bin/sh\nprintf "{name}\\n" >> "$SERVICE_CALLS"\nexit 23\n')
        path.chmod(0o755)
    calls = tmp_path / "service-calls"
    clean = {name: value for name, value in os.environ.items()
             if name.casefold() not in {"qdrant_api_key", "qdrant_ingest_api_key"}
             and name not in _INGEST_VARS}
    result = subprocess.run(["sh", str(scripts / SCRIPT.name)], text=True,
        capture_output=True, check=False, timeout=10, env={**clean, **_host(tmp_path), **credentials,
        "PATH": f"{bindir}:{os.environ['PATH']}", "PY": str(bindir / "consumer-python"),
        "LOCAL_STACK_DRYRUN": "0", "LOCAL_STACK_LOG_DIR": str(tmp_path),
        "GATEWAY_ENV_FILE": str(tmp_path / "gateway.env"), "CORPUS_DIR": str(tmp_path),
        "INGEST_WORKERS": "1", "RERANK_ENABLED": "false", "SERVICE_CALLS": str(calls)})
    assert not calls.exists(), "unsafe credentials reached a service/probe child"
    assert result.returncode != 0 and diagnostic in result.stderr
    assert all(value not in result.stdout + result.stderr for value in credentials.values())


# Each fail-closed input dies before any stack work.
@pytest.mark.parametrize(("extra", "message"), [
    ({"GATEWAY_PORT": "not-a-number"}, "GATEWAY_PORT must be"),
    ({"DENSE_DIM": "0"}, "DENSE_DIM must be"),
    ({"OTEL_TRACE_TIMEOUT": "0"}, "OTEL_TRACE_TIMEOUT must be"),
    ({"QDRANT_URL": "gpu-box:8000"}, "QDRANT_URL must begin with http:// or https://"),
    ({"GATEWAY_RERANK_URL": "gpu-box:8000"}, "GATEWAY_RERANK_URL must begin with http:// or https://"),
    ({"GATEWAY_ENV_FILE": str(REPO / "dist" / "keys.env")}, "must not live inside the repo"),
    ({"CORPUS_DIR": "/nonexistent/corpus"}, "CORPUS_DIR is not a directory"),
    ({"RERANK_ENABLED": "flase"}, "RERANK_ENABLED"),
])
def test_invalid_configuration_fails_closed_before_stack_work(extra, message):
    r = _run(extra)
    assert r.returncode != 0
    assert message in r.stderr


def test_two_backend_live_path_preserves_flag_after_gateway_handoff(tmp_path):
    # Stop deliberately at the probe after recording its actual environment.
    # This traverses real backend validation and the gateway handoff, without I/O.
    result, calls = _live(
        tmp_path, _host(tmp_path), {"RERANK_ENABLED": "false"},
        curl="#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$CALLS\"\nprintf '200'\n",
        python="#!/bin/sh\nprintf 'probe-rerank=%s\\n' \"$RERANK_ENABLED\" >> \"$CALLS\"\nexit 23\n")
    assert result.returncode == 23, result.stderr
    recorded = "\n".join(calls)
    assert '8000/v1/models' in recorded and '8001/v1/models' in recorded
    assert '8002' not in recorded
    assert 'probe-rerank=false' in recorded


def test_site_shape_probe_failure_stops_before_ingest_with_the_quality_guard(tmp_path):
    """The likely site-shape probe failure is an unsupported reasoning_effort."""
    result, calls = _live(
        tmp_path, _host(tmp_path), {"GATEWAY_SHAPE": "site"},
        python="#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$CALLS\"\n"
               "case \"$*\" in *probe_gateway.py*) exit 23;; esac\n")
    assert result.returncode == 1, result.stderr
    assert "reasoning_effort" in result.stderr
    assert "candidate venue for plumbing only" in result.stderr
    assert "not validated for quality" in result.stderr and "#1193" in result.stderr
    assert calls and all("probe_gateway.py" in call for call in calls)
    assert not any("run_ingest" in call or "uvicorn" in call for call in calls)


def test_local_shape_probe_failure_keeps_its_existing_exit_without_the_site_guard(tmp_path):
    result, calls = _live(
        tmp_path, _host(tmp_path), {"GATEWAY_SHAPE": "local"},
        python="#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$CALLS\"\n"
               "case \"$*\" in *probe_gateway.py*) exit 23;; esac\n")
    assert result.returncode == 23, result.stderr
    assert "not validated for quality" not in result.stderr
    assert calls and all("probe_gateway.py" in call for call in calls)


_BUDGET_KEYS = ("LLM_MAX_MODEL_LEN", "LLM_RESERVED_OUTPUT_TOKENS", "LLM_THINKING_RESERVE_TOKENS_SIMPLE",
                "LLM_THINKING_RESERVE_TOKENS_COMPLEX", "LLM_REASONING_EFFORT_SIMPLE",
                "LLM_REASONING_EFFORT_COMPLEX", "LLM_REASONING_EFFORTS", "LLM_MAX_CHUNK_TOKENS_NARRATIVE",
                "PROMPT_MAX_CONTEXT_CHARS", "PROMPT_MAX_CONTEXT_CHARS_COMPLEX", "PROMPT_MAX_CHUNK_CHARS",
                "PROMPT_MAX_CHUNK_CHARS_COMPLEX")
_LOCAL_8GB_BUDGET = {"LLM_MAX_MODEL_LEN": "4096", "LLM_RESERVED_OUTPUT_TOKENS": "1536",
                     "LLM_THINKING_RESERVE_TOKENS_SIMPLE": "0", "LLM_THINKING_RESERVE_TOKENS_COMPLEX": "1000",
                     "LLM_REASONING_EFFORT_SIMPLE": "low", "LLM_REASONING_EFFORT_COMPLEX": "high",
                     "LLM_REASONING_EFFORTS": "low,medium,high", "LLM_MAX_CHUNK_TOKENS_NARRATIVE": "350",
                     "PROMPT_MAX_CONTEXT_CHARS": "8000", "PROMPT_MAX_CONTEXT_CHARS_COMPLEX": "4500",
                     "PROMPT_MAX_CHUNK_CHARS": "3000", "PROMPT_MAX_CHUNK_CHARS_COMPLEX": "1100"}


@pytest.mark.parametrize(("caller", "expected"), [
    # No declared window: the stack fronts the local 4096-token vLLM lane.
    ({}, _LOCAL_8GB_BUDGET),
    # A caller-set key survives; the rest of the lane budget is still pinned.
    ({"LLM_REASONING_EFFORT_COMPLEX": "medium"},
     {**_LOCAL_8GB_BUDGET, "LLM_REASONING_EFFORT_COMPLEX": "medium"}),
    # A declared window (the Colab lane) leaves every other key to Settings.
    ({"LLM_MAX_MODEL_LEN": "32768"},
     {key: ("32768" if key == "LLM_MAX_MODEL_LEN" else "") for key in _BUDGET_KEYS}),
])
def test_local_lane_budget_is_pinned_unless_the_window_is_declared(tmp_path, caller, expected):
    """Defaults are sized for a 32k window; the local stack must not price them against the 4k
    local vLLM lane unless the caller declares the served window."""
    result, calls = _live(
        tmp_path, _host(tmp_path), {"RERANK_ENABLED": "false", **caller}, drop=_BUDGET_KEYS,
        gateway="#!/bin/sh\nprintf 'export RERANK_ENABLED=false\\n' > \"$GATEWAY_ENV_FILE\"\n",
        python='#!/bin/sh\n' + ''.join(
            f'printf "{key}=%s\\n" "${{{key}:-}}" >> "$CALLS"\n' for key in _BUDGET_KEYS) + 'exit 23\n')
    assert result.returncode == 23, result.stderr
    assert dict(line.split('=', 1) for line in calls) == expected


# --- Local ingest host-RAM budget -------------------------------------------

_INGEST_VARS = (
    "INGEST_WORKERS",
    "LOCAL_INGEST_WORKER_MB",
    "HOST_MEM_HEADROOM_MB",
    "HOST_PSI_MAX",
    "HOST_MEMINFO",
    "HOST_PSI_DIR",
    "HOST_CPUS",
    "FORCE_START",
)


def _host(tmp_path: Path, avail_mb: int = 64000, psi: float = 0.0) -> dict[str, str]:
    """Stub host state (meminfo + PSI) and CPU count; tests never read the real host."""
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(f"MemTotal: 99999999 kB\nMemAvailable: {avail_mb * 1024} kB\n")
    psi_dir = tmp_path / "pressure"
    psi_dir.mkdir(exist_ok=True)
    line = f"some avg10={psi:.2f} avg60=0.00 avg300=0.00 total=0\n"
    for resource in ("memory", "io"):
        (psi_dir / resource).write_text(line + line.replace("some", "full"))
    o2_env = tmp_path / "o2.env"
    o2_env.write_text("ZO_ROOT_USER_EMAIL=r@x.invalid\nZO_ROOT_USER_PASSWORD=fixture-o2-password\nO2_BASIC_AUTH=Zm9v\n")
    o2_env.chmod(0o600)
    return {"HOST_MEMINFO": str(meminfo), "HOST_PSI_DIR": str(psi_dir), "HOST_CPUS": "8",
            "LOCAL_OPENOBSERVE_DATA_DIR": str(tmp_path / "o2-stub-data"), "O2_ENV_FILE": str(o2_env)}


def _plan_workers(tmp_path: Path, host: dict[str, str]) -> tuple[subprocess.CompletedProcess, str]:
    corpus = tmp_path / "corpus"
    corpus.mkdir(exist_ok=True)
    clean = {k: v for k, v in os.environ.items() if k not in _INGEST_VARS}
    r = subprocess.run(
        ["sh", str(SCRIPT)],
        capture_output=True,
        text=True,
        check=False,
        env={**clean, "LOCAL_STACK_DRYRUN": "1", "CORPUS_DIR": str(corpus), **host},
    )
    ingest = _plan_step(r.stdout, "ingest") if "[plan]" in r.stdout else ""
    return r, ingest


@pytest.mark.parametrize(
    ("avail_mb", "workers", "extra"),
    [
        (64000, 7, {}),   # plenty of RAM: the CPU-1 cap (8 CPUs) applies
        (4608, 2, {}),    # a few GB free sizes down
        (3072, 1, {}),    # exactly one worker + headroom
        (64000, 2, {"INGEST_WORKERS": "2"}),  # an explicit choice overrides sizing
    ],
    ids=["plenty", "few-gb-free", "exactly-one", "explicit-override"],
)
def test_ingest_workers_follow_available_ram(tmp_path, avail_mb, workers, extra):
    r, ingest = _plan_workers(tmp_path, {**_host(tmp_path, avail_mb=avail_mb), **extra})
    assert r.returncode == 0, r.stderr
    assert f"--workers {workers} " in ingest
    assert "REFUSED" not in ingest and "REFUSED" not in r.stderr


@pytest.mark.parametrize("bad", ["0", "lots"])
def test_invalid_ingest_workers_fails_closed(tmp_path, bad):
    r, _ = _plan_workers(tmp_path, {**_host(tmp_path), "INGEST_WORKERS": bad})
    assert r.returncode != 0
    assert "INGEST_WORKERS must be a positive integer" in r.stderr


def _live(tmp_path: Path, host: dict[str, str], extra: dict[str, str] | None = None, *,
          gateway: str | None = None, python: str | None = None, curl: str | None = None,
          openobserve: str | None = None, drop: tuple[str, ...] = ()):
    """Run the live path from an isolated checkout with stub gateway/curl/docker/python up to the
    first stub failure; returns (result, calls). By default the run ends right after the ingest;
    the trace-backend owner script exists only when `openobserve` stubs it."""
    scripts = tmp_path / "checkout" / "scripts"
    scripts.mkdir(parents=True)
    for name in (SCRIPT.name, "local_lane_budget.sh"):
        (scripts / name).write_text((SCRIPT.parent / name).read_text())
    (scripts / "run_local_gateway.sh").write_text(
        gateway or "#!/bin/sh\nprintf 'export RERANK_ENABLED=true\\n' > \"$GATEWAY_ENV_FILE\"\n")
    if openobserve is not None:
        (scripts / "run_local_openobserve.sh").write_text(openobserve)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    calls = tmp_path / "calls"
    (bindir / "curl").write_text(curl or "#!/bin/sh\nprintf '200'\n")
    (bindir / "docker").write_text("#!/bin/sh\nexit 99\n")
    py = bindir / "python"
    py.write_text(python or "#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$CALLS\"\n")
    for file in bindir.iterdir():
        file.chmod(0o755)
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    clean = {k: v for k, v in os.environ.items() if k not in _INGEST_VARS and k not in drop}
    result = subprocess.run(
        ["sh", str(scripts / SCRIPT.name)],
        capture_output=True,
        text=True,
        check=False,
        env={
            **clean,
            "PATH": f"{bindir}:{os.environ['PATH']}",
            "CALLS": str(calls),
            "PY": str(py),
            "CORPUS_DIR": str(corpus),
            "GATEWAY_ENV_FILE": str(tmp_path / "gateway.env"),
            "LOCAL_STACK_LOG_DIR": str(tmp_path),
            **host,
            **(extra or {}),
        },
    )
    return result, (calls.read_text().splitlines() if calls.exists() else [])


def _ingest_calls(calls: list[str]) -> list[str]:
    return [c for c in calls if "mainframe_rag.ingest.run_ingest" in c]


# Records every call. The agent port is free until the agent starts (its first /healthz finds no
# listener), the console is not mounted (every /ui path 404) and /v1/chat answers CHAT_CODE.
_SMOKE_CURL = """#!/bin/sh
printf 'curl %s\\n' "$*" >> "$CALLS"
case "$*" in
    *127.0.0.1:8080/healthz*)
        if [ -f "$CALLS.agent-up" ]; then printf '200'; else : > "$CALLS.agent-up"; printf '000'; fi ;;
    */ui*) printf '404' ;;
    */v1/chat*) printf '%s' "${CHAT_CODE:?}" ;;
    *) printf '200' ;;
esac
"""


@pytest.mark.parametrize("ui_enabled", ["true", "false"])
@pytest.mark.parametrize("chat_code", ["200", "502"])
def test_smoke_proves_a_chat_turn_and_never_asks_the_console(tmp_path, ui_enabled, chat_code):
    r, calls = _live(tmp_path, _host(tmp_path), {"UI_ENABLED": ui_enabled, "CHAT_CODE": chat_code},
                     curl=_SMOKE_CURL)
    agent = [c for c in calls if c.startswith("curl ") and "127.0.0.1:8080/" in c]
    assert not [c for c in agent if "/ui" in c], agent
    chat = [c for c in agent if "127.0.0.1:8080/v1/chat" in c]
    assert len(chat) == 1 and "-X POST" in chat[0], (agent, r.stderr[-2000:])
    if chat_code == "200":
        assert r.returncode == 0, r.stderr
        assert "FULL LOCAL PRODUCTION SIMULATION UP" in r.stdout
    else:
        assert r.returncode != 0
        assert "smoke chat returned HTTP 502" in r.stderr
        assert "FULL LOCAL PRODUCTION SIMULATION UP" not in r.stdout


def test_dryrun_plan_smoke_is_the_chat_api_with_the_console_on_or_off():
    for ui_enabled in ("true", "false"):
        smoke = _plan_step(_run({"UI_ENABLED": ui_enabled}).stdout, "smoke")
        assert "/v1/search" in smoke and "POST http://127.0.0.1:8080/v1/chat" in smoke, smoke
        assert "/ui" not in smoke, smoke


@pytest.mark.parametrize("value", [None, "1"])
def test_ingest_is_forced_only_when_reingest_is_selected(tmp_path, value):
    extra = {} if value is None else {"LOCAL_INGEST_REINGEST": value}
    r, calls = _live(tmp_path, _host(tmp_path), extra)
    ingest = _ingest_calls(calls)
    assert len(ingest) == 1, (r.stderr, calls)
    assert ("--reingest" in ingest[0]) == (value == "1")


@pytest.mark.parametrize("bad", ["true", " 1"])
def test_invalid_reingest_choice_fails_before_stack_work(tmp_path, bad):
    r = _run({"CORPUS_DIR": str(tmp_path), "LOCAL_INGEST_REINGEST": bad})
    assert r.returncode != 0
    assert "LOCAL_INGEST_REINGEST must be 0 or 1" in r.stderr
    assert "[plan]" not in r.stdout


def test_reingest_without_corpus_fails_before_stack_work():
    r = _run({"CORPUS_DIR": "", "LOCAL_INGEST_REINGEST": "1"})
    assert r.returncode != 0
    assert "LOCAL_INGEST_REINGEST=1 requires CORPUS_DIR" in r.stderr
    assert "[plan]" not in r.stdout


def test_live_low_ram_refuses_before_any_model_or_ingest_call(tmp_path):
    r, calls = _live(tmp_path, _host(tmp_path, avail_mb=3071))
    assert r.returncode == 75
    assert calls == [], "nothing may run (probe, ingest) on refusal"
    assert "REFUSED: host RAM too low" in r.stderr and "FORCE_START=1" in r.stderr


@pytest.mark.parametrize("resource", ["memory", "io"])
def test_live_pressure_refuses(tmp_path, resource):
    host = _host(tmp_path)
    (Path(host["HOST_PSI_DIR"]) / resource).write_text(
        "some avg10=10.00 avg60=0.00 avg300=0.00 total=0\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=0\n"
    )
    r, calls = _live(tmp_path, host)
    assert r.returncode == 75 and calls == []
    assert f"REFUSED: host {resource} pressure is high" in r.stderr


def test_live_pressure_just_below_threshold_is_admitted(tmp_path):
    r, calls = _live(tmp_path, _host(tmp_path, psi=9.99))
    assert _ingest_calls(calls), r.stderr


def test_live_explicit_workers_are_still_admission_checked(tmp_path):
    # 7 workers x 1024 + 2048 = 9216 MiB needed.
    low = tmp_path / "low"
    low.mkdir()
    r, calls = _live(low, _host(low, avail_mb=9215), {"INGEST_WORKERS": "7"})
    assert r.returncode == 75 and calls == []
    ok = tmp_path / "ok"
    ok.mkdir()
    r, calls = _live(ok, _host(ok, avail_mb=9216), {"INGEST_WORKERS": "7"})
    ingest = _ingest_calls(calls)
    assert ingest and "--workers 7 " in ingest[0]


def test_live_force_start_skips_refusal_but_still_sizes_workers(tmp_path):
    host = _host(tmp_path, avail_mb=100, psi=80.0)
    r, calls = _live(tmp_path, host, {"FORCE_START": "1"})
    ingest = _ingest_calls(calls)
    assert ingest and "--workers 1 " in ingest[0], r.stderr
    assert "FORCE_START=1" in r.stderr


def test_missing_host_files_skip_checks_with_notice(tmp_path):
    host = {"HOST_MEMINFO": str(tmp_path / "none"), "HOST_PSI_DIR": str(tmp_path / "nodir"), "HOST_CPUS": "4"}
    r, ingest = _plan_workers(tmp_path, host)
    assert r.returncode == 0, r.stderr
    assert "--workers 3 " in ingest  # falls back to the CPU-1 default
    assert "skipping the RAM admission check" in r.stderr
    assert "skipping the memory pressure check" in r.stderr


# Stand-in for run_local_openobserve.sh: with no argument it records its PID (O2_PID) in
# backend.pid and an up-marker removed on exit, then loops; "stop" stops the recorded backend.
_O2_STUB = """#!/bin/sh
D=${LOCAL_OPENOBSERVE_DATA_DIR:?}
mkdir -p "$D"
if [ "$1" = stop ]; then
    p=$(cat "$D/backend.pid" 2>/dev/null) || exit 0
    [ -n "$p" ] || exit 0
    kill -TERM "$p" 2>/dev/null || exit 0
    i=0
    while kill -0 "$p" 2>/dev/null && [ "$i" -lt 100 ]; do
        i=$((i + 1))
        sleep 0.1
    done
    kill -KILL "$p" 2>/dev/null || true
    exit 0
fi
printf '%s\\n' "$$" > "$D/backend.pid"
printf '%s\\n' "$$" > "$D/backend.up"
trap 'rm -f "$D/backend.up"' EXIT
trap 'exit 0' TERM INT
i=0
while [ "$i" -lt 1200 ]; do
    i=$((i + 1))
    sleep 1 &
    t=$!
    wait "$t" || exit 0
    [ -f "$D/backend.up" ] || exit 0
done
"""

# Health probe that answers only while a backend up-marker exists, so a failed
# earlier run cannot leave a backend that the next run would silently reuse.
_MARKER_CURL = """#!/bin/sh
for a in "$@"; do
    case $a in
        */healthz) [ -f "${LOCAL_OPENOBSERVE_DATA_DIR:?}/backend.up" ] || exit 7; exit 0 ;;
    esac
done
printf '200'
"""


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _file_pid(path: Path) -> int | None:
    text = path.read_text().strip() if path.exists() else ""
    return int(text) if text.isdigit() else None


def test_owned_trace_backend_stopped_when_later_check_fails(tmp_path):
    host = _host(tmp_path)
    data = Path(host["LOCAL_OPENOBSERVE_DATA_DIR"])
    r, _ = _live(tmp_path, host, {"O2_ENV_FILE": str(tmp_path / "absent-o2.env")},
                 curl=_MARKER_CURL, openobserve=_O2_STUB)
    assert r.returncode != 0
    assert "Starting local OpenObserve" in r.stdout
    assert "OpenObserve credentials file" in r.stderr
    pid = _file_pid(data / "backend.pid")
    assert pid, "the run never started a backend it owns"
    assert not _pid_alive(pid), f"backend {pid} started by this run is still running"
    assert not (data / "backend.up").exists(), "the backend it started left its up-marker behind"


def test_reused_trace_backend_survives_a_later_check_failure(tmp_path):
    host = _host(tmp_path)
    data = Path(host["LOCAL_OPENOBSERVE_DATA_DIR"])
    data.mkdir(parents=True)
    owner = subprocess.Popen(
        ["sh", "-c", _O2_STUB],
        env={**os.environ, "LOCAL_OPENOBSERVE_DATA_DIR": str(data)},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 10
        while not (data / "backend.up").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert (data / "backend.up").exists(), "the pre-existing backend never came up"

        r, _ = _live(tmp_path, host, {"O2_ENV_FILE": str(tmp_path / "absent-o2.env")})
        assert r.returncode != 0
        assert "(reusing)" in r.stdout
        assert "OpenObserve credentials file" in r.stderr
        assert owner.poll() is None, "the run stopped a backend it did not start"
        assert (data / "backend.up").exists(), "the run stopped a backend it did not start"
        assert _file_pid(data / "backend.pid") == owner.pid
    finally:
        owner.terminate()
        owner.wait(timeout=30)


def test_pre_existing_gateway_env_file_survives_an_early_failure(tmp_path):
    host = _host(tmp_path)
    data = Path(host["LOCAL_OPENOBSERVE_DATA_DIR"])
    data.mkdir(parents=True)
    handoff = tmp_path / "gateway.env"
    foreign_bytes = b"LOCAL_LITELLM_MASTER_KEY=other-stacks-key\n"
    handoff.write_bytes(foreign_bytes)
    owner = subprocess.Popen(
        ["sh", "-c", _O2_STUB],
        env={**os.environ, "LOCAL_OPENOBSERVE_DATA_DIR": str(data)},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 10
        while not (data / "backend.up").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert (data / "backend.up").exists(), "the pre-existing backend never came up"

        r, _ = _live(tmp_path, host, {"O2_ENV_FILE": str(tmp_path / "absent-o2.env")})
        assert r.returncode != 0
        assert "(reusing)" in r.stdout
        assert "OpenObserve credentials file" in r.stderr
        assert owner.poll() is None, "the run stopped a backend it did not start"
        assert handoff.read_bytes() == foreign_bytes, (
            "a run that never reached the gateway step deleted another stack's "
            "gateway env file"
        )
    finally:
        owner.terminate()
        owner.wait(timeout=30)
