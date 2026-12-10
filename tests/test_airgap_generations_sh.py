"""scripts/airgap/generations.sh: the site launcher for the retained-generation
listing and disposals.

Hermetic: real Helm renders the chart; kubectl is a recording fake. The shared
one_shot_job.sh machinery is pinned by its own suite."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

from tests.helpers_airgap import (
    STUB_TOOL,
    connected_checkout,
    hold_preload,
    install_rendering_helm,
    make_bin_tree,
    rendered_container,
    rendered_env,
    session_processes,
    system_path,
    write_git_identity_stub,
    write_signed_manifest,
    write_stub,
)
from tests.helpers_posix_shells import fork_window_proof

IMAGE_SHA = "d" * 40
BUILD = "aaaaaaaa-0000-4000-8000-000000000001"

RECORDER = """#!/bin/sh
printf '%s\\n' "$*" >> "$KC_LOG"
exit 0
"""

# A fake cluster: every call is recorded; behaviour comes from the environment.
FAKE_KC = """#!/usr/bin/env python3
import os, signal, sys, time
from pathlib import Path
a = sys.argv[1:]
line = ' '.join(a)
with open('operations', 'a') as f:
    f.write(line + '\\n')
env = os.environ.get
def pid(name):
    Path(name + '.tmp').write_text(str(os.getpid()))
    os.replace(name + '.tmp', name)
if 'pvc' in a:
    if env('NO_PVC') != 'true':
        print('persistentvolumeclaim/ingest-work')
elif a[:3] == ['-n', 'test-ns', 'get'] and 'job' in a and '--ignore-not-found' in a:
    name = a[a.index('job') + 1]
    if env('JOB_READ_FAILS') == name:
        sys.exit(1)
    value = '' if Path('deleted-' + name).exists() else env('JOB_' + name.upper(), '')
    if value and any('.metadata.uid' in x for x in a):
        # The uid read: uid|deletionTimestamp|conditions of the Job of that name.
        value = 'eeeeeeee-0000-4000-8000-00000000000' + str(len(name) % 10) + '||' + value.split('|', 1)[1]
    print(value, end='')
elif 'delete' in a and '--raw' in a:
    Path('deleted-' + a[a.index('--raw') + 1].rsplit('/', 1)[1]).touch()
elif 'pods' in a and any(x.startswith('job-name=') for x in a):
    name = [x for x in a if x.startswith('job-name=')][0].split('=', 1)[1]
    print(env('PODS_' + name.upper(), ''), end='')
elif 'job' in a and any('metadata.uid' in x for x in a):
    print(env('JOB_UID', ''), end='')
elif 'events' in a and '--field-selector' in a:
    sel = a[a.index('--field-selector') + 1]
    if env('JOB_UID') and sel == 'involvedObject.uid=' + env('JOB_UID') + ',reason=FailedCreate':
        print(env('EVENT_MESSAGE', ''))
elif 'job' in a and any('status.active' in x for x in a):
    print('   {}', end='')
elif 'pods' in a and any('controller-uid' in x for x in a):
    pass
elif 'apply' in a:
    Path('applied').touch()
elif 'create' in a:
    Path('applied').touch()
    print(env('JOB_UID', ''), end='')
elif 'wait' in a and '--for=condition=complete' in a:
    pid('wait-pid')
    deadline = time.monotonic() + float(env('COMPLETE_AFTER') or '60')  # empty: never completes
    while time.monotonic() < deadline:
        time.sleep(.02)
    sys.exit(0 if env('COMPLETE_AFTER') else 1)
elif 'wait' in a and '--for=condition=failed' in a:
    if env('PROBE_EXIT_DELAY'):
        # A probe that takes a while to end after TERM, as a real client can.
        signal.signal(signal.SIGTERM, lambda *_: (time.sleep(float(env('PROBE_EXIT_DELAY'))), os._exit(143)))
    pid('failed-pid')
    if env('FAIL_AFTER'):
        time.sleep(float(env('FAIL_AFTER')))
        sys.exit(0)
    time.sleep(60)
    sys.exit(1)
elif 'logs' in a:
    print(env('JOB_LOG', ''), end='')
    if env('LOGS_FAIL') == 'true':
        sys.exit(1)
"""


@pytest.fixture
def gen_tree(tmp_path):
    make_bin_tree(tmp_path, ["common.sh", "generations.sh", "ingest.sh", "map_values.py"])
    for name in ("kubectl", "oc"):
        write_stub(tmp_path / "bin" / name, RECORDER)
    write_stub(tmp_path / "bin" / "helm", STUB_TOOL)
    install_rendering_helm(tmp_path)
    return tmp_path


def _run(tree, *args, extra=(), runner=None):
    env = _env(tree, extra)
    script = tree / "scripts" / "airgap" / "generations.sh"
    return (runner or _run_with_args)(script, env, tree, args)


def _env(tree, extra):
    env = {
        "PATH": system_path(tree / "bin"),
        "KC_LOG": str(tree / "kc-args.log"),
        "IMAGE_SHA": IMAGE_SHA,
        "INTERNAL_REGISTRY": "reg.internal:5000",
        "NAMESPACE": "test-ns",
        "STORAGE_CLASS": "gp3-csi",
        "EMBED_MODEL": "test-embed",
        "DENSE_DIM": "768",
        "EMBED_MODEL_REVISION": "rev-1",
        "EMBED_BASE_URL": "http://vllm:8000/v1",
        "OPENWEBUI_ENABLED": "false",
        "AIRGAP_DRYRUN": "1",
        "QDRANT_SHARD_NUMBER": "6",
        "QDRANT_REPLICATION_FACTOR": "3",
        "QDRANT_WRITE_CONSISTENCY_FACTOR": "2",
        "QDRANT_PEER_URLS": "http://qdrant-0.qdrant-headless:6333,http://qdrant-1.qdrant-headless:6333",
        "USER": "site-op",
    }
    env.update(dict(extra))
    connected_checkout(env, {k for k, _ in extra})
    return env


def _run_with_args(script, env, cwd, args):
    return subprocess.run(["sh", str(script), *args], env=env, cwd=cwd, capture_output=True, text=True,
                          timeout=120, check=False)


def _rendered(tree):
    return (tree / "dist" / "generations-rendered.yaml").read_text()


def _cluster_calls(tree):
    log = tree / "kc-args.log"
    return log.read_text() if log.exists() else ""


def test_dryrun_renders_the_generations_job_from_the_ingest_template(gen_tree):
    result = _run(gen_tree, "list", "--format", "json", extra=(("CORPUS_PVC", "my-manuals-pvc"),))
    assert result.returncode == 0, result.stderr
    rendered = _rendered(gen_tree)
    assert "\n  name: generations\n" in rendered and "backoffLimit: 0" in rendered
    container = rendered_container(rendered, "ingest")
    assert container["command"] == ["python3", "-m", "mainframe_rag.ingest.generations"]
    assert container["args"] == ["list", "--progress", "/work/inventory.jsonl", "--format", "json"]
    assert [m["name"] for m in container["volumeMounts"]] == ["tmp", "work"]
    assert "claimName: ingest-work" in rendered and "my-manuals-pvc" not in rendered
    assert container["securityContext"] == {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                                             "capabilities": {"drop": ["ALL"]}}
    assert "runAsNonRoot: true" in rendered and "type: RuntimeDefault" in rendered
    assert "automountServiceAccountToken: false" in rendered
    env = rendered_env(rendered, "ingest")
    assert env["QDRANT_PEER_URLS"].startswith("http://qdrant-0.qdrant-headless:6333,")
    assert (env["QDRANT_SHARD_NUMBER"], env["QDRANT_REPLICATION_FACTOR"]) == ("6", "3")
    assert "reg.internal:5000/qdrant-pdf-rag-ingest" in rendered
    block = rendered.split("- name: QDRANT_API_KEY", 1)[1][:200]
    assert "key: api-key" in block and "read-only" not in block
    assert "create -f" not in _cluster_calls(gen_tree) and "delete" not in _cluster_calls(gen_tree)


def test_ingest_and_generations_run_with_an_arms_value_preflight_would_refuse(gen_tree):
    """The arms reach only the CronJob, which neither render holds: a value the arms check and
    the chart schema both refuse stops neither step, and neither values file carries it."""
    site = (("CORPUS_PVC", "my-manuals-pvc"), ("SITE_EVAL_ARMS", "ANSWER_HIT_LIMIT=32;RERANK_ENABLED=true"))
    listed = _run(gen_tree, "list", extra=site)
    ingest = _run_with_args(gen_tree / "scripts" / "airgap" / "ingest.sh", _env(gen_tree, site), gen_tree, ())
    for result in (listed, ingest):
        assert result.returncode == 0, result.stderr
    for name in ("generations", "ingest"):
        assert "arms" not in (gen_tree / "dist" / f"mainframe-rag-{name}-values.yaml").read_text()


def test_the_generations_render_opts_out_of_zos_reads(gen_tree):
    """An enabled z/OS deployment still runs it: no z/OS input or CA file is read, no bridge rendered."""
    result = _run(gen_tree, "list", "--format", "json", extra=(
        ("CORPUS_PVC", "my-manuals-pvc"), ("ZOS_READ_ENABLED", "true"), ("ZOS_READ_SECRET", "zos-read"),
        ("ZOS_FTP_TRANSPORT_MODE", "ftps"), ("ZOS_FTP_CA_FILE", "/nonexistent/zq-site-ca.pem")))
    assert result.returncode == 0, result.stderr
    assert "zosRead" not in (gen_tree / "dist" / "mainframe-rag-generations-values.yaml").read_text()
    assert "rag-mcp-ftp" not in _rendered(gen_tree)

def test_the_generations_render_opts_out_of_tool_research(gen_tree):
    """Likewise for tool research listing dataset_read: the Job render switches the mode off."""
    result = _run(gen_tree, "list", "--format", "json", extra=(
        ("CORPUS_PVC", "my-manuals-pvc"), ("ZOS_READ_ENABLED", "true"), ("TOOL_RESEARCH_ENABLED", "true"),
        ("TOOL_RESEARCH_TOOLS", "dataset_read,manuals_search"), ("TOOL_RESEARCH_PIPE_SECRET", "tool-research-pipe")))
    assert result.returncode == 0, result.stderr
    assert "toolResearch" not in (gen_tree / "dist" / "mainframe-rag-generations-values.yaml").read_text()


def _job(rendered):
    import yaml

    return next(d for d in yaml.safe_load_all(rendered) if d and d.get("kind") == "Job")


def test_the_generations_job_differs_from_the_ingest_job_only_where_intended(gen_tree):
    site = (("CORPUS_PVC", "my-manuals-pvc"), ("INGEST_MEMORY_LIMIT", "48Gi"), ("INGEST_CPU_REQUEST", "3"),
            ("GATEWAY_CA_CONFIGMAP", "site-ca"), ("PULL_SECRET", "site-pull"))
    assert _run(gen_tree, "list", extra=site).returncode == 0
    ingest = _run_with_args(gen_tree / "scripts" / "airgap" / "ingest.sh",
                            _env(gen_tree, site), gen_tree, ())
    assert ingest.returncode == 0, ingest.stderr
    gen_job = _job(_rendered(gen_tree))
    ing_job = _job((gen_tree / "dist" / "ingest-rendered.yaml").read_text())
    gen_c, ing_c = gen_job["spec"]["template"]["spec"]["containers"][0], ing_job["spec"]["template"]["spec"]["containers"][0]
    assert gen_c["resources"]["limits"]["memory"] == "48Gi" and gen_c["resources"] == ing_c["resources"]
    for job in (gen_job, ing_job):
        spec = job["spec"]["template"]["spec"]
        spec["containers"][0].pop("command", None)
        spec["containers"][0].pop("args")
        spec["containers"][0]["volumeMounts"] = [m for m in spec["containers"][0]["volumeMounts"]
                                                 if m["name"] != "corpus"]
        spec["volumes"] = [v for v in spec["volumes"] if v["name"] != "corpus"]
        for meta in (job["metadata"], job["spec"]["template"]["metadata"]):
            meta["labels"].pop("app")
        job["metadata"].pop("name")
        job["spec"].pop("backoffLimit")
    # Ingest-only env (publication flags, contextual model) may differ; the
    # rest of the pod, including the key reference and hardening, may not.
    gen_env = {e["name"]: e for e in gen_job["spec"]["template"]["spec"]["containers"][0].pop("env")}
    ing_env = {e["name"]: e for e in ing_job["spec"]["template"]["spec"]["containers"][0].pop("env")}
    assert set(gen_env) <= set(ing_env)
    assert {k: ing_env[k] for k in gen_env} == gen_env
    assert gen_job == ing_job


@pytest.mark.parametrize("timeout", ["", "45"])
def test_the_generations_job_takes_the_qdrant_ingest_timeout_only(gen_tree, timeout):
    """QDRANT_INGEST_TIMEOUT_S reaches the Job exactly (unset: absent); the embed keys never do."""
    embed_keys = (("EMBED_TIMEOUT_S", "45.5"), ("EMBED_REQUEST_MAX_CHARS", "32000"),
                  ("EMBED_REQUEST_MAX_INPUTS", "8"))
    extra = (("CORPUS_PVC", "my-manuals-pvc"), *embed_keys,
             *((("QDRANT_INGEST_TIMEOUT_S", timeout),) if timeout else ()))
    result = _run(gen_tree, "list", extra=extra)
    assert result.returncode == 0, result.stderr
    env = rendered_env(_rendered(gen_tree), "ingest")
    assert env.get("QDRANT_INGEST_TIMEOUT_S") == (timeout or None)
    assert not {name for name, _ in embed_keys} & set(env)


def test_dryrun_dispose_passes_execute_reference_and_operator(gen_tree):
    result = _run(gen_tree, "dispose-snapshots", "--build-id", BUILD, "--keep", "2", "--allow-below-keep",
                  "--execute", "--recovery-ref", "CHG-1373")
    assert result.returncode == 0, result.stderr
    assert rendered_container(_rendered(gen_tree), "ingest")["args"] == [
        "dispose-snapshots", "--progress", "/work/inventory.jsonl", "--build-id", BUILD, "--keep", "2",
        "--allow-below-keep", "--execute", "--recovery-ref", "CHG-1373", "--operator", "site-op"]


def test_an_unusable_login_name_is_left_to_the_uid_fallback_with_a_warning(gen_tree):
    result = _run(gen_tree, "dispose-snapshots", "--build-id", BUILD, "--execute", extra=(("USER", "DOMAIN\\op"),))
    assert result.returncode == 0, result.stderr
    assert "--operator" not in rendered_container(_rendered(gen_tree), "ingest")["args"]
    assert "audit record names the pod's uid" in result.stderr


def test_dispose_without_execute_is_the_module_dry_run(gen_tree):
    result = _run(gen_tree, "dispose-snapshots", "--build-id", BUILD)
    assert result.returncode == 0, result.stderr
    args = rendered_container(_rendered(gen_tree), "ingest")["args"]
    assert "--execute" not in args and "--operator" not in args


@pytest.mark.parametrize(("args", "needle"), [
    ((), "usage"),
    (("purge",), "usage"),
    (("dispose-data",), "usage"),
    (("--execute", "dispose"), "usage"),
    (("dispose-snapshots",), "at least one --build-id"),
    (("dispose-snapshots", "--build-id", BUILD.upper()), "full lowercase build UUID"),
    (("dispose-snapshots", "--build-id", "mainframe_manuals__genabc"), "full lowercase build UUID"),
    (("list", "--keep", "0"), "keeping 0 is not supported"),
    (("list", "--execute"), "unknown or misplaced argument"),
    (("dispose-snapshots", "--build-id", BUILD, "--format", "json"), "unknown or misplaced argument"),
    (("dispose-snapshots", "--build-id", BUILD, "--progress", "/elsewhere"), "unknown or misplaced argument"),
    (("dispose-snapshots", "--build-id", BUILD, "--recovery-ref", "bad ref;rm"), "--recovery-ref takes"),
    (("list", "--keep"), "--keep needs a value"),
])
def test_bad_arguments_refuse_before_any_render_or_cluster_call(gen_tree, args, needle):
    result = _run(gen_tree, *args, extra=(("AIRGAP_DRYRUN", "0"),))
    assert result.returncode == 1
    assert needle in result.stderr
    assert not (gen_tree / "dist" / "generations-rendered.yaml").exists()
    assert _cluster_calls(gen_tree) == ""


# A value is one argument: a newline inside a value never adds flags.
_DISPOSE = ("dispose-snapshots", "--build-id", BUILD)


@pytest.mark.parametrize("dryrun", ["1", "0"])
@pytest.mark.parametrize(("args", "env", "needle"), [
    pytest.param((*_DISPOSE, "--recovery-ref", "CHG-1\n--execute"), {}, "--recovery-ref takes", id="recovery-ref"),
    pytest.param(("dispose-snapshots", "--build-id", BUILD + "\n--execute"), {}, "full lowercase build UUID",
                 id="build-id"),
    pytest.param((*_DISPOSE, "--keep", "2\n--execute\n--allow-below-keep"), {}, "--keep takes", id="keep"),
    pytest.param(("list", "--keep", "2\n--format\njson"), {}, "--keep takes", id="keep-on-list"),
    pytest.param((*_DISPOSE, "--execute"), {"USER": "site-op\n--allow-below-keep"}, "login name",
                 id="operator-user"),
    pytest.param((*_DISPOSE, "--execute"), {"USER": "", "LOGNAME": "site-op\n--allow-below-keep"}, "login name",
                 id="operator-logname"),
    pytest.param((*_DISPOSE, "--keep", "2\n"), {}, "--keep takes", id="keep-trailing-newline"),
    pytest.param((*_DISPOSE, "--keep", "\n2"), {}, "--keep takes", id="keep-leading-newline"),
    pytest.param((*_DISPOSE, "--recovery-ref", "CHG-1\n"), {}, "--recovery-ref takes",
                 id="recovery-ref-trailing-newline"),
    pytest.param(("dispose-snapshots", "--build-id", "--execute\n" + BUILD), {}, "full lowercase build UUID",
                 id="build-id-leading-line"),
    pytest.param((*_DISPOSE, "--execute"), {"USER": "site-op\r"}, "login name", id="operator-carriage-return"),
    pytest.param(("list", "--format", "json\n--keep\n2"), {}, "--format takes", id="format-control"),
])
def test_a_value_with_a_newline_is_refused_and_never_adds_a_flag(gen_tree, dryrun, args, env, needle):
    result = _run(gen_tree, *args, extra=(("AIRGAP_DRYRUN", dryrun), *env.items()))
    rendered = gen_tree / "dist" / "generations-rendered.yaml"
    assert result.returncode != 0, rendered_container(rendered.read_text(), "ingest")["args"]
    assert needle in result.stderr
    assert not rendered.exists()
    assert not (gen_tree / "dist" / "mainframe-rag-generations-values.yaml").exists()
    assert _cluster_calls(gen_tree) == ""


@pytest.mark.parametrize(("args", "needle"), [
    pytest.param((*_DISPOSE, "--recovery-ref", "C" * 129), "--recovery-ref takes", id="ref-129-characters"),
    pytest.param((*_DISPOSE, "--recovery-ref", "-CHG"), "--recovery-ref takes", id="ref-leading-dash"),
    pytest.param((*_DISPOSE, "--recovery-ref", ""), "--recovery-ref takes", id="ref-empty"),
    pytest.param((*_DISPOSE, "--recovery-ref", "CHG-\xe9"), "--recovery-ref takes", id="ref-non-ascii-letter"),
    pytest.param((*_DISPOSE, "--recovery-ref", "CHG\t1"), "--recovery-ref takes", id="ref-tab"),
    pytest.param((*_DISPOSE, "--keep", "10000"), "--keep takes", id="keep-five-digits"),
    pytest.param((*_DISPOSE, "--keep", "01"), "--keep takes", id="keep-leading-zero"),
    pytest.param((*_DISPOSE, "--keep", "-1"), "--keep takes", id="keep-negative"),
    pytest.param(("dispose-snapshots", "--build-id", "aaaaaaaa0-000-4000-8000-000000000001"),
                 "full lowercase build UUID", id="uuid-dash-misplaced"),
    pytest.param(("dispose-snapshots", "--build-id", "aaaaaaaa-0000-4000-8000-00000000000g"),
                 "full lowercase build UUID", id="uuid-non-hex"),
    pytest.param(("dispose-snapshots", "--build-id", BUILD + "1"), "full lowercase build UUID", id="uuid-37"),
    pytest.param(("dispose-snapshots", "--build-id", "-" * 36), "full lowercase build UUID", id="uuid-only-dashes"),
    pytest.param((*_DISPOSE, "--recovery-ref"), "--recovery-ref needs a value", id="ref-missing"),
    pytest.param(("dispose-snapshots", "--build-id"), "--build-id needs a value", id="build-id-missing"),
])
def test_values_outside_their_allow_list_refuse_before_any_render(gen_tree, args, needle):
    result = _run(gen_tree, *args, extra=(("AIRGAP_DRYRUN", "0"),))
    assert result.returncode == 1
    assert needle in result.stderr
    assert not (gen_tree / "dist" / "generations-rendered.yaml").exists()
    assert _cluster_calls(gen_tree) == ""


def test_legitimate_values_at_the_limits_reach_the_job_as_single_arguments(gen_tree):
    ref = "C0._:/#-" * 16  # 128 characters, every allowed punctuation character
    other = "bbbbbbbb-1111-4222-8333-0123456789ab"
    operator = ("op.name_x@site-1" * 4)[:64]
    result = _run(gen_tree, "dispose-snapshots", "--build-id", BUILD, "--build-id", other, "--keep", "9999",
                  "--recovery-ref", ref, "--execute", extra=(("USER", operator),))
    assert result.returncode == 0, result.stderr
    assert rendered_container(_rendered(gen_tree), "ingest")["args"] == [
        "dispose-snapshots", "--progress", "/work/inventory.jsonl", "--build-id", BUILD, "--build-id", other,
        "--keep", "9999", "--recovery-ref", ref, "--execute", "--operator", operator]
    listing = _run(gen_tree, "list", "--keep", "1", "--format", "text")
    assert listing.returncode == 0, listing.stderr
    assert rendered_container(_rendered(gen_tree), "ingest")["args"] == [
        "list", "--progress", "/work/inventory.jsonl", "--keep", "1", "--format", "text"]


@pytest.mark.parametrize("name", ["o" * 65, "-op", "op name", "op;id", ""])
def test_a_single_line_unusable_login_name_never_reaches_the_job(gen_tree, name):
    result = _run(gen_tree, *_DISPOSE, "--execute", extra=(("USER", name), ("LOGNAME", name)))
    assert result.returncode == 0, result.stderr
    args = rendered_container(_rendered(gen_tree), "ingest")["args"]
    assert args == ["dispose-snapshots", "--progress", "/work/inventory.jsonl", "--build-id", BUILD, "--execute"]
    assert "audit record names the pod's uid" in result.stderr


def _live(gen_tree, *args, **env):
    write_stub(gen_tree / "bin" / "kubectl", FAKE_KC)
    base = {"AIRGAP_DRYRUN": "0", "JOB_INGEST": "ingest|Complete=True,", "PODS_INGEST": "Succeeded|\n",
            "COMPLETE_AFTER": "0.3", "JOB_LOG": "GENERATIONS alias mainframe_manuals; live x\n"}
    base.update(env)
    return _run(gen_tree, *(args or ("list",)), extra=tuple(base.items()))


def _operations(tree):
    path = tree / "operations"
    return path.read_text() if path.exists() else ""


def test_after_a_finished_ingest_the_job_runs_and_its_listing_is_printed(gen_tree):
    result = _live(gen_tree, JOB_GENERATIONS="generations|Complete=True,")
    assert result.returncode == 0, result.stderr
    assert "GENERATIONS alias mainframe_manuals" in result.stdout
    ops = _operations(gen_tree).splitlines()
    # The finished earlier Job is removed under the uid the check judged, and
    # the removal is bounded (request and wait).
    delete = [line for line in ops if line.startswith("delete --raw /apis/batch/v1/namespaces/test-ns/jobs/generations")]
    assert delete and "--request-timeout=30s" in delete[0]
    options = json.loads((gen_tree / "dist" / "generations-delete-options.json").read_text())
    assert options["preconditions"] == {"uid": "eeeeeeee-0000-4000-8000-000000000001"}
    gone = [line for line in ops if "wait --for=delete job/generations" in line]
    assert gone and "--timeout=300s" in gone[0]
    apply = next(i for i, line in enumerate(ops) if line.startswith("create -f"))
    assert ops.index(delete[0]) < ops.index(gone[0]) < apply
    assert "logs job/generations" in "\n".join(ops[apply:])
    assert not any("logs -f" in line for line in ops)  # collect mode: no follower


@pytest.mark.parametrize(("env", "needle"), [
    pytest.param({"JOB_INGEST": "ingest|"}, "job/ingest exists", id="ingest-job-running"),
    pytest.param({"JOB_INGEST": "ingest|Complete=True,", "PODS_INGEST": "Running|\n"}, "job/ingest exists",
                 id="ingest-pod-still-running"),
    pytest.param({"JOB_INGEST": "", "PODS_INGEST": "Succeeded|2026-11-26T00:00:00Z\n"}, "job/ingest exists",
                 id="ingest-pod-terminating"),
    pytest.param({"JOB_READ_FAILS": "ingest"}, "cannot read job/ingest", id="ingest-unreadable"),
    pytest.param({"JOB_GENERATIONS": "generations|"}, "earlier job/generations", id="generations-running"),
    pytest.param({"NO_PVC": "true"}, "ingest-work PVC does not exist", id="no-work-volume"),
])
def test_cluster_preconditions_refuse_before_any_apply(gen_tree, env, needle):
    result = _live(gen_tree, **env)
    assert result.returncode == 1
    assert needle in result.stderr
    ops = _operations(gen_tree)
    assert "create -f" not in ops and "delete" not in ops and "create" not in ops


def test_a_refusal_ends_the_wait_promptly_and_prints_the_module_output(gen_tree):
    started = time.monotonic()
    result = _live(gen_tree, "dispose-snapshots", "--build-id", BUILD, "--execute",
                   COMPLETE_AFTER="", FAIL_AFTER="0.5",
                   JOB_LOG="FAIL: E_NOT_DISPOSABLE: aaaaaaaa (KEEP_N); nothing deleted\n")
    assert time.monotonic() - started < 30
    assert result.returncode == 1
    assert "E_NOT_DISPOSABLE" in result.stdout
    assert "generations Job did not complete successfully" in result.stderr
    for name in ("wait-pid", "failed-pid"):
        child = int((gen_tree / name).read_text())
        assert not Path(f"/proc/{child}").exists(), f"{name} child survived"
    assert not (gen_tree / "dist" / "generations-failed").exists()


def test_quota_refusal_uses_the_shared_fail_fast_and_bounded_removal(gen_tree):
    message = ('Error creating: pods "generations-x" is forbidden: exceeded quota: sentinel-q, '
               'requested: limits.memory=9991Gi, used: limits.memory=1Gi, limited: limits.memory=2Gi')
    uid = "0b5e3c1a-0000-4000-8000-000000000002"
    result = _live(gen_tree, JOB_UID=uid, EVENT_MESSAGE=message, COMPLETE_AFTER="")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "ResourceQuota refused the generations Job's pod" in result.stderr
    assert "lower INGEST_MEMORY_LIMIT in airgap.env" in result.stderr
    assert "the refused generations Job was removed; rerun sh scripts/airgap/generations.sh " in result.stderr
    assert "sentinel-q" not in result.stdout + result.stderr and "9991" not in result.stderr
    ops = _operations(gen_tree)
    assert "delete job generations" not in ops  # no earlier Job; never by name
    deletes = [line for line in ops.splitlines() if line.startswith("delete --raw ")]
    assert len(deletes) == 1 and "--request-timeout=30s" in deletes[0]
    options = json.loads((gen_tree / "dist" / "generations-delete-options.json").read_text())
    assert options["preconditions"] == {"uid": uid}


@pytest.mark.parametrize(("cancel_signal", "code"), [("SIGINT", 130), ("SIGTERM", 143)])
def test_cancellation_reaps_the_local_observers(gen_tree, cancel_signal, code):
    write_stub(gen_tree / "bin" / "kubectl", FAKE_KC)

    def start(script, env, cwd, args):
        return subprocess.Popen(["sh", str(script), *args], env=env, cwd=cwd, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, start_new_session=True)

    proc = _run(gen_tree, "list", runner=start, extra=(
        ("AIRGAP_DRYRUN", "0"), ("JOB_INGEST", ""), ("PODS_INGEST", ""), ("COMPLETE_AFTER", "")))
    try:
        deadline = time.monotonic() + 20
        while not all((gen_tree / n).exists() for n in ("wait-pid", "failed-pid")):
            if proc.poll() is not None:
                pytest.fail(f"launcher exited early: {proc.communicate()}")
            assert time.monotonic() < deadline, "observers did not start"
            time.sleep(.02)
        children = [int((gen_tree / n).read_text()) for n in ("wait-pid", "failed-pid")]
        proc.send_signal(getattr(signal, cancel_signal))
        _, stderr = proc.communicate(timeout=10)
        assert proc.returncode == code
        assert "job/generations in namespace test-ns may still be running" in stderr
        for name, child in zip(("wait-pid", "failed-pid"), children, strict=True):
            stat = Path(f"/proc/{child}/stat")
            state = stat.read_text().rsplit(")", 1)[-1].split()[0] if stat.exists() else "gone"
            assert state == "gone", f"{name} observer {child} survived (state {state})"
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate(timeout=5)


@pytest.mark.parametrize("shell", [("sh",), ("bash", "--posix")], ids=["sh", "bash-posix"])
@pytest.mark.parametrize(("cancel_signal", "code"), [("SIGINT", 130), ("SIGTERM", 143)])
def test_no_probe_outlives_a_cancelled_launcher_whose_output_is_read_slowly(gen_tree, shell, cancel_signal, code):
    """With stderr blocked, the exit handler's second observer stop comes late, while the
    Failed-condition observer is still reaping a slow probe; it must not give the probe up."""
    write_stub(gen_tree / "bin" / "kubectl", FAKE_KC)
    read_end, write_end = os.pipe()

    def start(script, env, cwd, args):
        return subprocess.Popen([*shell, str(script), *args], env=env, cwd=cwd, stdout=subprocess.DEVNULL,
                                stderr=write_end, start_new_session=True)

    proc = _run(gen_tree, "list", runner=start, extra=(
        ("AIRGAP_DRYRUN", "0"), ("JOB_INGEST", ""), ("PODS_INGEST", ""), ("COMPLETE_AFTER", ""),
        ("PROBE_EXIT_DELAY", "0.6")))
    try:
        deadline = time.monotonic() + 20
        while not all((gen_tree / n).exists() for n in ("wait-pid", "failed-pid")):
            assert proc.poll() is None, "launcher exited early"
            assert time.monotonic() < deadline, "observers did not start"
            time.sleep(.02)
        children = {n: int((gen_tree / n).read_text()) for n in ("wait-pid", "failed-pid")}
        os.set_blocking(write_end, False)
        with contextlib.suppress(BlockingIOError):
            while True:
                os.write(write_end, b"\0" * 4096)
        os.set_blocking(write_end, True)
        os.close(write_end)
        write_end = -1
        proc.send_signal(getattr(signal, cancel_signal))
        time.sleep(.3)  # the slow reader: the launcher's warning line stays blocked this long
        with os.fdopen(read_end, "rb") as reader:
            read_end = -1
            stderr = reader.read().replace(b"\0", b"").decode()
        assert proc.wait(timeout=10) == code
        assert "job/generations in namespace test-ns may still be running" in stderr
        for name, child in children.items():
            stat = Path(f"/proc/{child}/stat")
            state = stat.read_text().rsplit(")", 1)[-1].split()[0] if stat.exists() else "gone"
            assert state == "gone", f"{name} observer {child} survived (state {state})"
    finally:
        for fd in (read_end, write_end):
            if fd >= 0:
                os.close(fd)
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5)


# ----------------------------------------------- data disposal

DIGEST = "ab" * 32
AGENT_REF = f"reg.internal:5000/qdrant-pdf-rag-agent:{IMAGE_SHA}"
INGEST_REF = f"reg.internal:5000/qdrant-pdf-rag-ingest:{IMAGE_SHA}"
AGENT_CONFIG = "sha256:" + "a" * 64
INGEST_CONFIG = "sha256:" + "c" * 64
PRIOR = "mainframe-rag/disposal-prior-replicas"
RECORDED = "mainframe-rag/disposal-agent-image"
_EXECUTE = ("dispose", "--build-id", BUILD, "--execute", "--plan-digest", DIGEST, "--recovery-ref", "CHG-1373")

SKOPEO_REGISTRY = r"""#!/bin/sh
for a in "$@"; do case "$a" in docker://*) ref="${a#docker://}" ;; esac; done
f="$SKOPEO_REGISTRY/$(printf '%s' "$ref" | tr '/:@' '___').raw"
[ -f "$f" ] || { echo "manifest unknown" >&2; exit 1; }
cat "$f"
"""

# A stateful fake cluster (cluster.json in the run directory): the agent
# Deployment, its pods, the Jobs and their pods. Every call is recorded.
FAKE_CLUSTER = r"""#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path
a = sys.argv[1:]
line = ' '.join(a)
with open('operations', 'a') as f:
    f.write(line + '\n')
env = os.environ.get
if env('PARTITION_AFTER_CREATE') == 'true' and Path('applied').exists():
    sys.exit(1)  # the bastion lost the API right after the create
state_file = Path('cluster.json')
s = json.loads(state_file.read_text())
def save():
    tmp = Path('cluster.json.%d' % os.getpid())
    tmp.write_text(json.dumps(s))
    os.replace(tmp, state_file)
def pid(name):
    Path(name + '.tmp').write_text(str(os.getpid()))
    os.replace(name + '.tmp', name)
def flag(i):
    return a[a.index(i) + 1]
def pause():
    Path('at-pause').touch()
    while not Path('go').exists():
        time.sleep(.02)
dep = s['deployment']
uids = s.setdefault('job_uids', {})
OTHER = 'reg.internal:5000/qdrant-pdf-rag-agent@sha256:' + '9' * 64
def uid_of(name):
    return uids.get(name, 'eeeeeeee-0000-4000-8000-00000000000' + str(len(name) % 10))
def once(name):
    # An environment write that happens at most once per run directory.
    if Path(name).exists():
        return False
    Path(name).touch()
    return True
def foreign_job():
    # Another run's unfinished job/generations (its own uid).
    s['jobs']['generations'] = 'generations|'
    s['job_pods']['generations'] = 'Running|\n'
    uids['generations'] = 'ffffffff-0000-4000-8000-000000000001'
if 'pvc' in a:
    print('persistentvolumeclaim/ingest-work')
elif 'cronjob' in a or 'app=rag-site-eval' in a:
    # The scheduled site evaluation: its CronJob, Jobs (name|conditions) and pods (phase).
    if env('SITE_EVAL_READ_FAILS') == ('cronjob' if 'cronjob' in a else a[3]):
        sys.exit(1)
    ev = s.get('site_eval', {})
    if 'cronjob' in a:
        print('cronjob.batch/rag-site-eval' if ev.get('cronjob') else '', end='')
    elif 'jobs' in a:
        print(''.join(f'{n}|{c}\n' for n, c in ev.get('jobs', {}).items()), end='')
    else:
        print(''.join(f'{p}\n' for p in ev.get('pods', [])), end='')
elif a[:3] == ['-n', 'test-ns', 'get'] and 'deployment' in a and 'rag-agent' in a:
    if env('AGENT_READ_FAILS') == 'true':
        sys.exit(1)
    if dep is None:
        sys.exit(0 if '--ignore-not-found' in a else 1)
    ann = dep['annotations']
    print('|'.join([str(dep['rv']), str(dep['replicas']), 'true' if dep['paused'] else '',
                    ann.get('mainframe-rag/disposal-prior-replicas', ''),
                    ann.get('mainframe-rag/disposal-agent-image', ''), dep['image']]), end='')
elif 'patch' in a and 'deployment' in a:
    body = json.loads(flag('-p'))
    restore = body['spec']['replicas'] != 0
    if env('PATCH_FAILS') == ('restore' if restore else 'stop'):
        sys.exit(1)
    # A write by someone else between the launcher's read and this patch.
    race = env('RESTORE_RACE' if restore else 'STOP_RACE')
    if race and once('raced-' + ('restore' if restore else 'stop')):
        if race == 'scale':
            dep['replicas'] = 1
            dep['pods'] = 0 if restore else 1
        elif race == 'template':
            dep['image'] = OTHER
        dep['rv'] += 1  # 'status': a status write bumps the version only
        save()
    rv = body.get('metadata', {}).get('resourceVersion')
    if rv is not None and rv != str(dep['rv']):
        print('Error from server (Conflict)', file=sys.stderr)
        sys.exit(1)
    for k, v in body.get('metadata', {}).get('annotations', {}).items():
        if v is None:
            dep['annotations'].pop(k, None)
        else:
            dep['annotations'][k] = v
    dep['replicas'] = body['spec']['replicas']
    dep['rv'] += 1
    save()
    if not restore and env('PAUSE_AT') == 'stop':
        pause()
elif 'patch' in a and 'job' in a:
    # The start: spec.suspend false, refused unless metadata.uid matches.
    body = json.loads(flag('-p'))
    if env('UNSUSPEND_RACE') == 'foreign' and once('raced-unsuspend'):
        foreign_job()
        save()
    if env('PATCH_JOB_FAILS') == 'true':
        print('Error from server (InternalError)', file=sys.stderr)
        sys.exit(1)
    if 'generations' not in s['jobs'] or body['metadata']['uid'] != uid_of('generations'):
        print('Error from server: metadata.uid: field is immutable', file=sys.stderr)
        sys.exit(1)
    s['jobs']['generations'] = 'generations|'
    s['job_pods']['generations'] = 'Running|\n'
    s['started_uid'] = body['metadata']['uid']
    s['agent_at_start'] = [dep['replicas'], dep['pods']]
    save()
    if '-o' in a:
        print('false', end='')
elif 'get' in a and 'pods' in a and 'app=rag-agent' in a:
    if s.get('pod_appears') is not None:
        # An agent pod shows up on the listing after the next one.
        if s['pod_appears'] == 0:
            dep['pods'] = 1
            s['pod_appears'] = None
        else:
            s['pod_appears'] -= 1
        save()
    print(''.join(f'pod/rag-agent-{i}\n' for i in range(dep['pods'])), end='')
elif 'wait' in a and '--for=delete' in a and 'pod' in a:
    if env('STOP_STUCK') != 'true' and dep['replicas'] == 0:
        dep['pods'] = 0
        if env('AFTER_STOP') == 'scaled':
            dep['replicas'] = 2  # something scales the agent back; no pod yet
            dep['rv'] += 1
        elif env('AFTER_STOP') == 'pod':
            s['pod_appears'] = 1
        elif env('AFTER_STOP') == 'template':  # the template is edited during the drain
            dep['image'] = OTHER
            dep['rv'] += 1
        elif env('AFTER_STOP') == 'site-eval':  # a deploy turns the site evaluation on during the drain
            s['site_eval'] = {'cronjob': True}
        save()
    sys.exit(0 if dep['pods'] == 0 else 1)
elif 'rollout' in a and 'status' in a:
    dep['pods'] = dep['replicas']
    save()
elif a[:3] == ['-n', 'test-ns', 'get'] and 'deployments,statefulsets,replicasets,pods' in a:
    image = dep['image']
    repo = image.split('@', 1)[0]
    items = [{'kind': 'Deployment', 'metadata': {'name': 'rag-agent', 'namespace': 'test-ns', 'uid': 'd1',
                                                  'annotations': {'deployment.kubernetes.io/revision': '1'}},
              'spec': {'replicas': dep['replicas'], 'selector': {'matchLabels': {'app': 'rag-agent'}},
                       'template': {'spec': {'containers': [{'name': 'agent', 'image': image}]}}}},
             {'kind': 'ReplicaSet', 'metadata': {'name': 'rag-agent-1', 'namespace': 'test-ns', 'uid': 'r1',
                                                  'annotations': {'deployment.kubernetes.io/revision': '1'},
                                                  'ownerReferences': [{'controller': True, 'kind': 'Deployment',
                                                                       'uid': 'd1'}]}}]
    for i in range(dep['pods']):
        items.append({'kind': 'Pod', 'metadata': {'name': f'rag-agent-{i}', 'namespace': 'test-ns',
                                                   'labels': {'app': 'rag-agent'},
                                                   'ownerReferences': [{'controller': True, 'kind': 'ReplicaSet',
                                                                        'uid': 'r1'}]},
                      'spec': {'containers': [{'name': 'agent', 'image': image}]},
                      'status': {'phase': 'Running', 'containerStatuses': [
                          {'name': 'agent', 'imageID': repo + '@' + s['running_digest']}]}})
    print(json.dumps({'items': items}))
elif a[:3] == ['-n', 'test-ns', 'get'] and 'job' in a and any('.metadata.uid' in x and 'conditions' in x for x in a):
    # One read: uid, deletion mark and conditions of the Job of that name.
    if env('DELETE_JOB') == 'unreadable' and Path('delete-refused').exists():
        sys.exit(1)
    name = a[a.index('job') + 1]
    if name in s['jobs']:
        deleting = '2026-12-03T00:00:00Z' if s.get('job_deleting') and name == 'generations' else ''
        print(uid_of(name) + '|' + deleting + '|' + s['jobs'][name].split('|', 1)[1], end='')
elif 'wait' in a and '--for=delete' in a and any(x.startswith('job/') for x in a):
    name = [x for x in a if x.startswith('job/')][0].split('/', 1)[1]
    if s.get('job_deleting') and name == 'generations':
        if env('DELETE_JOB') == 'gone-late':  # gone, but only after the bounded wait gave up
            s['jobs'].pop(name, None)
            s['job_pods'].pop(name, None)
            s['job_deleting'] = False
            save()
        sys.exit(1)
    sys.exit(0)
elif 'delete' in a and '--raw' in a:
    name = flag('--raw').rsplit('/', 1)[1]
    want = json.loads(Path(flag('-f')).read_text())['preconditions']['uid']
    if env('PREDELETE_RACE') == 'foreign' and not Path('applied').exists() and once('raced-predelete'):
        foreign_job()
        save()
    mode = env('DELETE_JOB') if Path('applied').exists() else None
    if mode in ('fails', 'unreadable'):  # the delete request itself is refused: the Job is untouched
        Path('delete-refused').touch()
        print('Error from server (InternalError)', file=sys.stderr)
        sys.exit(1)
    if name not in s['jobs']:
        print('Error from server (NotFound)', file=sys.stderr)
        sys.exit(1)
    if uid_of(name) != want:
        print('Error from server (Conflict): Precondition failed: UID in precondition', file=sys.stderr)
        sys.exit(1)
    if mode in ('accepted', 'gone-late'):  # marked for deletion; its pod outlives the bounded wait
        s['job_deleting'] = True
    else:
        s['jobs'].pop(name, None)
        s['job_pods'].pop(name, None)
        uids.pop(name, None)
    save()
elif a[:3] == ['-n', 'test-ns', 'get'] and 'job' in a and any('.metadata.deletionTimestamp' in x for x in a):
    if env('DELETE_JOB') == 'unreadable':
        sys.exit(1)
    name = a[a.index('job') + 1]
    if name in s['jobs']:
        print(name + '|' + ('2026-12-03T00:00:00Z' if s.get('job_deleting') else ''), end='')
elif a[:3] == ['-n', 'test-ns', 'get'] and 'job' in a and '--ignore-not-found' in a:
    name = a[a.index('job') + 1]
    print(s['jobs'].get(name, ''), end='')
elif 'pods' in a and any(x.startswith('job-name=') for x in a):
    name = [x for x in a if x.startswith('job-name=')][0].split('=', 1)[1]
    pods = s['job_pods'].get(name, '')
    if '-o' in a and flag('-o') == 'name':
        print('pod/generations-x\n' if pods else '', end='')
    else:
        print(pods, end='')
elif 'job' in a and any('metadata.uid' in x for x in a):
    pass
elif 'apply' in a or 'create' in a:
    race = env('CREATE_RACE')
    if race and once('raced-create'):
        if race == 'scale':  # the agent is scaled by hand after the held-at-0 recheck
            dep['replicas'] = 2
            dep['rv'] += 1
        elif race == 'foreign-job':  # another run created its Job after this run's preflight
            foreign_job()
        save()
    if 'generations' in s['jobs']:
        # create: AlreadyExists; apply: the Job template is immutable.
        print('Error from server (AlreadyExists): jobs.batch "generations" already exists', file=sys.stderr)
        sys.exit(1)
    Path('applied').touch()
    suspended = 'create' in a and 'suspend: true' in Path(flag('-f')).read_text()
    s['created_suspended'] = suspended
    # A suspended Job gets no pod until it is started.
    s['jobs']['generations'] = 'generations|Suspended=True,' if suspended else 'generations|'
    s['job_pods']['generations'] = '' if suspended else 'Running|\n'
    s['job_seq'] = s.get('job_seq', 0) + 1
    uids['generations'] = '00000000-0000-4000-8000-%012d' % s['job_seq']
    s['agent_at_apply'] = [dep['replicas'], dep['pods']]
    save()
    if env('PAUSE_AT') == 'create':  # the Job exists; the client has not answered yet
        pause()
    if 'create' in a and '-o' in a:
        print(uids['generations'], end='')
elif 'delete' in a and 'job' in a:
    name = a[a.index('job') + 1]
    if env('PREDELETE_RACE') == 'foreign' and not Path('applied').exists() and once('raced-predelete'):
        foreign_job()
        save()
    mode = env('DELETE_JOB') if Path('applied').exists() else None
    if mode in ('fails', 'unreadable'):  # the delete request itself is refused: the Job is untouched
        print('Error from server (InternalError)', file=sys.stderr)
        sys.exit(1)
    if mode == 'gone-late':  # the Job is gone, but only after the bounded wait gave up
        s['jobs'].pop(name, None)
        s['job_pods'].pop(name, None)
        save()
        sys.exit(1)
    if mode == 'accepted':  # marked for deletion; its pod outlives the bounded wait
        s['job_deleting'] = True
        save()
        sys.exit(1)
    s['jobs'].pop(name, None)
    s['job_pods'].pop(name, None)
    save()
elif 'wait' in a and '--for=condition=complete' in a:
    pid('wait-pid')
    if env('READ_ONLY_DIST'):
        os.chmod('dist', 0o555)
    outcome = env('JOB_OUTCOME', 'complete')
    time.sleep(0.3)
    if outcome == 'complete':
        s['jobs']['generations'] = 'generations|Complete=True,'
        s['job_pods']['generations'] = 'Succeeded|\n'
        save()
        sys.exit(0)
    time.sleep(float(env('WAIT_LIMIT', '60')))
    sys.exit(1)
elif 'wait' in a and '--for=condition=failed' in a:
    pid('failed-pid')
    if env('JOB_OUTCOME') == 'fail':
        time.sleep(0.3)
        s['jobs']['generations'] = 'generations|Failed=True,'
        s['job_pods']['generations'] = 'Failed|\n'
        save()
        sys.exit(0)
    time.sleep(60)
    sys.exit(1)
elif 'logs' in a:
    print(env('JOB_LOG', ''), end='')
"""


def _cluster(tree, replicas=2, image=None, annotations=None, pods=None, running=None, paused=False,
             jobs=None):
    state = {"deployment": {"rv": 7, "replicas": replicas, "paused": paused, "annotations": annotations or {},
                            "image": image, "pods": replicas if pods is None else pods},
             "running_digest": running, "jobs": jobs or {"ingest": "ingest|Complete=True,"},
             "job_pods": {"ingest": "Succeeded|\n"}}
    (tree / "cluster.json").write_text(json.dumps(state))


def _state(tree):
    return json.loads((tree / "cluster.json").read_text())


def _set_state(tree, state):
    (tree / "cluster.json").write_text(json.dumps(state))


def _release(tree):
    """Signed MANIFEST, resolvable checkout and a registry serving this
    release's ingest and agent images. Returns the agent by registry digest."""
    write_stub(tree / "bin" / "skopeo", SKOPEO_REGISTRY)
    write_signed_manifest(tree / "dist", f"sha: {IMAGE_SHA}\ningest_config_digest: {INGEST_CONFIG}\n"
                                         f"agent_config_digest: {AGENT_CONFIG}\n")
    write_git_identity_stub(tree, IMAGE_SHA)
    reg = tree / "registry"
    reg.mkdir(exist_ok=True)
    digests = {}
    for ref, config in ((INGEST_REF, INGEST_CONFIG), (AGENT_REF, AGENT_CONFIG)):
        raw = json.dumps({"config": {"digest": config}, "layers": [{"digest": "sha256:" + "e" * 64}]}).encode()
        raw += b"\n"
        (reg / (ref.replace("/", "_").replace(":", "_") + ".raw")).write_bytes(raw)
        digests[ref] = "sha256:" + hashlib.sha256(raw).hexdigest()
    return AGENT_REF.rsplit(":", 1)[0] + "@" + digests[AGENT_REF], digests[AGENT_REF]


@pytest.fixture
def site(gen_tree):
    """A release tree against a fake cluster where this release's agent runs 2 replicas."""
    write_stub(gen_tree / "bin" / "kubectl", FAKE_CLUSTER)
    agent, digest = _release(gen_tree)
    _cluster(gen_tree, replicas=2, image=agent, running=digest)
    return gen_tree, agent, digest


def _dispose(tree, *args, runner=None, **env):
    base = {"AIRGAP_DRYRUN": "0", "SKOPEO_REGISTRY": str(tree / "registry")}
    base.update(env)
    return _run(tree, *(args or _EXECUTE), extra=tuple(base.items()), runner=runner)


def _module_args(tree):
    return rendered_container(_rendered(tree), "ingest")["args"]


def _patches(tree):
    return [json.loads(line.split(" -p ", 1)[1]) for line in _operations(tree).splitlines()
            if " patch deployment " in f" {line} "]


def _index(ops, needle, last=False):
    found = [i for i, op in enumerate(ops) if needle in op]
    assert found, needle
    return found[-1] if last else found[0]


def _start(shell=("sh",)):
    def start(script, env, cwd, args):
        return subprocess.Popen([*shell, str(script), *args], env=env, cwd=cwd, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, start_new_session=True)
    return start


def _await_watch(tree, proc):
    deadline = time.monotonic() + 30
    while not all((tree / n).exists() for n in ("wait-pid", "failed-pid")):
        if proc.poll() is not None:
            pytest.fail(f"launcher exited early: {proc.communicate()}")
        assert time.monotonic() < deadline, "the Job watch did not start"
        time.sleep(.02)
    return [int((tree / n).read_text()) for n in ("wait-pid", "failed-pid")]


def test_dryrun_data_disposal_renders_the_module_dry_run(gen_tree):
    result = _run(gen_tree, "dispose", "--build-id", BUILD, "--keep", "2", "--allow-below-keep")
    assert result.returncode == 0, result.stderr
    assert _module_args(gen_tree) == ["dispose", "--progress", "/work/inventory.jsonl", "--build-id", BUILD,
                                      "--keep", "2", "--allow-below-keep"]
    assert "scale it to 0" not in result.stdout


def test_dryrun_execute_previews_the_reader_stop_and_renders_the_attestation(gen_tree):
    result = _run(gen_tree, *_EXECUTE)
    assert result.returncode == 0, result.stderr
    args = _module_args(gen_tree)
    assert args[:-2] == ["dispose", "--progress", "/work/inventory.jsonl", "--build-id", BUILD, "--execute",
                         "--plan-digest", DIGEST, "--recovery-ref", "CHG-1373", "--operator", "site-op"]
    assert args[-2] == "--readers-stopped"
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", args[-1])
    for needle in ("this release's verified agent image", "scale it to 0", "always afterwards"):
        assert needle in result.stdout
    assert _cluster_calls(gen_tree) == ""


@pytest.mark.parametrize(("args", "needle"), [
    pytest.param(("dispose",), "exactly one --build-id", id="no-build"),
    pytest.param(("dispose", "--build-id", BUILD, "--build-id", "bbbbbbbb-1111-4222-8333-0123456789ab"),
                 "exactly one --build-id", id="two-builds"),
    pytest.param(("dispose", "--build-id", BUILD, "--execute", "--recovery-ref", "CHG-1"), "needs --plan-digest",
                 id="execute-without-digest"),
    pytest.param(("dispose", "--build-id", BUILD, "--execute", "--plan-digest", DIGEST), "needs --recovery-ref",
                 id="execute-without-ref"),
    pytest.param((*_EXECUTE, "--plan-digest", DIGEST), "needs --plan-digest once", id="digest-twice"),
    pytest.param((*_EXECUTE, "--recovery-ref", "CHG-2"), "needs --recovery-ref once", id="ref-twice"),
    pytest.param(("dispose", "--build-id", BUILD, "--plan-digest", DIGEST), "go with dispose --execute",
                 id="digest-on-dry-run"),
    pytest.param(("dispose", "--build-id", BUILD, "--recovery-ref", "CHG-1"), "go with dispose --execute",
                 id="ref-on-dry-run"),
    pytest.param((*_EXECUTE[:5], DIGEST.upper(), *_EXECUTE[6:]), "--plan-digest takes", id="digest-uppercase"),
    pytest.param((*_EXECUTE[:5], DIGEST[:-1], *_EXECUTE[6:]), "--plan-digest takes", id="digest-63"),
    pytest.param((*_EXECUTE[:5], DIGEST + "0", *_EXECUTE[6:]), "--plan-digest takes", id="digest-65"),
    pytest.param((*_EXECUTE[:5], DIGEST[:-1] + "\n", *_EXECUTE[6:]), "--plan-digest takes", id="digest-newline"),
    pytest.param((*_EXECUTE[:5], "--execute", *_EXECUTE[6:]), "--plan-digest takes", id="digest-is-a-flag"),
    # The attestation and the inventory path are the launcher's, never the operator's.
    pytest.param((*_EXECUTE, "--readers-stopped", "2026-12-01T00:00:00Z"), "unknown or misplaced argument",
                 id="operator-attestation"),
    pytest.param((*_EXECUTE, "--progress", "/elsewhere/inventory.jsonl"), "unknown or misplaced argument",
                 id="operator-progress"),
    pytest.param(("dispose", "--build-id", BUILD, "--progress", "/work/inventory.jsonl"),
                 "unknown or misplaced argument", id="operator-progress-dry-run"),
    pytest.param((*_EXECUTE, "--operator", "someone"), "unknown or misplaced argument", id="operator-flag"),
    pytest.param((*_EXECUTE, "--format", "json"), "unknown or misplaced argument", id="format"),
    pytest.param((*_EXECUTE[:7], "CHG-1\n--allow-below-keep"), "--recovery-ref takes", id="ref-newline"),
])
def test_data_disposal_arguments_refuse_before_any_render_or_cluster_call(gen_tree, args, needle):
    result = _run(gen_tree, *args, extra=(("AIRGAP_DRYRUN", "0"),))
    assert result.returncode == 1, result.stdout
    assert needle in result.stderr
    assert not (gen_tree / "dist" / "generations-rendered.yaml").exists()
    assert _cluster_calls(gen_tree) == ""


def test_execute_without_a_packed_manifest_refuses_before_any_change(gen_tree):
    write_stub(gen_tree / "bin" / "kubectl", FAKE_CLUSTER)
    _cluster(gen_tree, image="x")
    result = _run(gen_tree, *_EXECUTE, extra=(("AIRGAP_DRYRUN", "0"),))
    assert result.returncode == 1
    assert "needs this release's packed MANIFEST" in result.stderr
    assert "patch" not in _operations(gen_tree) and "create -f" not in _operations(gen_tree)
    assert _state(gen_tree)["deployment"]["replicas"] == 2


def test_execute_stops_readers_runs_the_job_and_restores_the_recorded_count(site):
    tree, agent, digest = site
    _cluster(tree, replicas=2, image=agent, running=digest,
             jobs={"ingest": "ingest|Complete=True,", "generations": "generations|Complete=True,"})
    before = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    result = _dispose(tree, JOB_LOG="DONE build aaaaaaaa is retired\n")
    after = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    assert result.returncode == 0, result.stderr
    assert "DONE build aaaaaaaa is retired" in result.stdout
    args = _module_args(tree)
    assert args[:-2] == ["dispose", "--progress", "/work/inventory.jsonl", "--build-id", BUILD, "--execute",
                         "--plan-digest", DIGEST, "--recovery-ref", "CHG-1373", "--operator", "site-op"]
    assert args[-2] == "--readers-stopped" and before <= args[-1] <= after
    stop, restore = _patches(tree)
    assert stop == {"metadata": {"resourceVersion": "7", "annotations": {PRIOR: "2", RECORDED: agent}},
                    "spec": {"replicas": 0}}
    assert restore == {"metadata": {"resourceVersion": "8", "annotations": {PRIOR: None, RECORDED: None}},
                       "spec": {"replicas": 2}}
    state = _state(tree)
    # The Job is created suspended and started, by a patch naming its uid,
    # only after the final held-at-0 check: it starts with no reader left.
    assert state["created_suspended"] is True
    assert state["agent_at_start"] == [0, 0]
    assert state["started_uid"] == "00000000-0000-4000-8000-000000000001"
    rendered = (tree / "dist" / "generations-suspended.yaml").read_text()
    assert rendered == _rendered(tree).replace("\nspec:\n", "\nspec:\n  suspend: true\n", 1)
    dep = state["deployment"]
    assert (dep["replicas"], dep["pods"], dep["annotations"]) == (2, 2, {})
    ops = _operations(tree).splitlines()
    order = [_index(ops, needle) for needle in (
        "deployments,statefulsets,replicasets,pods", "patch deployment", "--for=delete pod",
        "create -f dist/generations-suspended.yaml", "get deployment rag-agent", "patch job generations",
        "--for=condition=complete")]
    order[4] = next(i for i in range(order[3], len(ops)) if "get deployment rag-agent" in ops[i])
    assert order == sorted(order)
    # The finished earlier Job is replaced before the reader stop, so nothing
    # but the held-at-0 recheck sits between the stop and the apply.
    assert _index(ops, "delete --raw") < _index(ops, "patch deployment")
    assert _index(ops, "patch deployment", last=True) > order[-1]
    assert "agent restored" in result.stdout and "agent ready" in result.stdout


@pytest.mark.parametrize("env", [
    pytest.param({"JOB_OUTCOME": "fail", "JOB_LOG": "FAIL: E_PLAN_CHANGED: nothing changed\n"}, id="module-refusal"),
    pytest.param({"JOB_OUTCOME": "hang", "WAIT_LIMIT": "0.5"}, id="job-timeout"),
])
def test_the_agent_is_restored_whatever_the_job_outcome(site, env):
    tree, _, _ = site
    result = _dispose(tree, **env)
    assert result.returncode == 1, result.stdout + result.stderr
    state = _state(tree)
    assert (state["deployment"]["replicas"], state["deployment"]["annotations"]) == (2, {})
    ops = _operations(tree).splitlines()
    if env["JOB_OUTCOME"] == "hang":
        # The unfinished Job is deleted before any reader comes back.
        assert _index(ops, "delete --raw", last=True) > _index(ops, "create -f")
        assert _index(ops, "delete --raw", last=True) < _index(ops, "patch deployment", last=True)
        assert "generations" not in state["jobs"]
    else:
        assert "E_PLAN_CHANGED" in result.stdout


@pytest.mark.parametrize("shell", [("sh",), ("bash", "--posix")], ids=["sh", "bash-posix"])
@pytest.mark.parametrize(("cancel_signal", "code", "read_only_dist"), [
    ("SIGINT", 130, False), ("SIGTERM", 143, False), ("SIGHUP", 129, False),
    # dist/ turns read-only under the run (a remount, a permission change): the stop still
    # deletes the Job, restores the agent and ends the launcher and its watcher.
    pytest.param("SIGTERM", 143, True, id="SIGTERM-143-dist-read-only"),
])
def test_a_stopped_launcher_deletes_its_job_and_restores_the_agent(site, shell, cancel_signal, code, read_only_dist):
    tree, _, _ = site
    proc = _dispose(tree, runner=_start(shell), JOB_OUTCOME="hang", READ_ONLY_DIST="1" if read_only_dist else "")
    try:
        children = _await_watch(tree, proc)
        proc.send_signal(getattr(signal, cancel_signal))
        proc.wait(timeout=30)
        assert session_processes(proc.pid) == [], (
            f"a watcher process outlived the launcher (exit {proc.returncode}, "
            f"jobs {sorted(_state(tree)['jobs'])}, agent replicas {_state(tree)['deployment']['replicas']})")
        stdout, stderr = proc.communicate(timeout=5)
        assert proc.returncode == code, stdout + stderr
        state = _state(tree)
        assert "generations" not in state["jobs"]
        assert (state["deployment"]["replicas"], state["deployment"]["annotations"]) == (2, {})
        ops = _operations(tree).splitlines()
        assert _index(ops, "delete --raw", last=True) < _index(ops, "patch deployment", last=True)
        for child in children:
            stat = Path(f"/proc/{child}/stat")
            state_char = stat.read_text().rsplit(")", 1)[-1].split()[0] if stat.exists() else "gone"
            assert state_char == "gone", f"observer {child} survived (state {state_char})"
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate(timeout=5)
        if read_only_dist:
            (tree / "dist").chmod(0o755)


@fork_window_proof
@pytest.mark.parametrize("held", ["watcher", "launcher"])
def test_a_stop_while_the_watcher_starts_still_ends_the_launcher(site, held):
    """The launcher is stopped while its Job watcher still has the launcher's handler, or
    (launcher) before the launcher has stored the watcher's pid (see
    helpers_airgap.HOLD_NEW_CHILD_C): the launcher still stops and waits for the watcher,
    deletes its Job, restores the agent and exits 143 within seconds, leaving no process;
    the next disposal runs as usual."""
    tree, _, _ = site
    preload = hold_preload(tree)
    arm, started, proof = tree / "hold-arm", tree / "hold-started", tree / "hold-proof"
    # The launcher's first fork after the start patch is the watcher: arm the hold there.
    (tree / "bin" / "kubectl").rename(tree / "bin" / "kubectl-fake")
    write_stub(tree / "bin" / "kubectl", f"""#!/bin/sh
case "$*" in
  *"patch job generations"*) "{tree / 'bin' / 'kubectl-fake'}" "$@" || exit; : > "{arm}" ;;
  *) exec "{tree / 'bin' / 'kubectl-fake'}" "$@" ;;
esac
""")

    def start(script, env, cwd, args):
        env = {**env, "LD_PRELOAD": str(preload), "HOLD_ARM": str(arm), "HOLD_STARTED": str(started),
               "HOLD_PROOF": str(proof), **({"HOLD_PARENT": "1"} if held == "launcher" else {})}
        return subprocess.Popen(["sh", str(script), *args], env=env, cwd=cwd, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, start_new_session=True)

    proc = _dispose(tree, runner=start, JOB_OUTCOME="hang")
    try:
        deadline = time.monotonic() + 30
        while not started.exists():
            if proc.poll() is not None:
                pytest.fail(f"launcher exited before its watcher started: {proc.communicate()}")
            assert time.monotonic() < deadline, f"the {held} was not held"
            time.sleep(.02)
        time.sleep(.3)  # the launcher is in its wait for the watcher, or held itself
        proc.send_signal(signal.SIGTERM)
        try:
            stdout, stderr = proc.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            pytest.fail(f"launcher still running 15 s after its stop: {session_processes(proc.pid)}")
        assert proc.returncode == 143, stdout + stderr
        assert session_processes(proc.pid) == [], "a child outlived the launcher"
        state = _state(tree)
        assert "generations" not in state["jobs"]
        assert (state["deployment"]["replicas"], state["deployment"]["annotations"]) == (2, {})
        assert proof.exists(), f"no stop reached the held {held}: the window was not placed"
        assert not list((tree / "dist").glob("*-stopping.*")), "the stop record outlived the launcher"
        (tree / "bin" / "kubectl-fake").replace(tree / "bin" / "kubectl")
        again = _dispose(tree)
        assert again.returncode == 0, again.stdout + again.stderr
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate(timeout=5)


def test_a_killed_launcher_leaves_the_record_and_a_rerun_restores_it(site):
    """SIGKILL runs no trap. A rerun refuses while the Job is unfinished, then restores the
    recorded count, never re-recording the 0 it finds."""
    tree, agent, _ = site
    proc = _dispose(tree, runner=_start(), JOB_OUTCOME="hang")
    try:
        _await_watch(tree, proc)
    finally:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate(timeout=5)
    dep = _state(tree)["deployment"]
    assert (dep["replicas"], dep["annotations"]) == (0, {PRIOR: "2", RECORDED: agent})
    (tree / "operations").unlink()

    held = _dispose(tree)
    assert held.returncode == 1
    assert "earlier job/generations" in held.stderr and "has not finished" in held.stderr
    assert "agent stays as it is" in held.stderr
    assert _state(tree)["deployment"]["replicas"] == 0
    assert "patch" not in _operations(tree) and "create -f" not in _operations(tree)

    state = _state(tree)
    state["jobs"]["generations"] = "generations|Failed=True,"
    state["job_pods"]["generations"] = "Failed|\n"
    _set_state(tree, state)
    (tree / "operations").unlink()
    rerun = _dispose(tree)
    assert rerun.returncode == 0, rerun.stderr
    assert "keeping that record" in rerun.stdout
    assert "is held at 0 with that record (2 replica(s) to restore)" in rerun.stdout
    assert "agent: recorded 2 replica(s)" not in rerun.stdout
    stop, restore = _patches(tree)
    assert stop["metadata"]["annotations"] == {PRIOR: "2", RECORDED: agent}
    assert restore["spec"] == {"replicas": 2}
    dep = _state(tree)["deployment"]
    assert (dep["replicas"], dep["pods"], dep["annotations"]) == (2, 2, {})


def test_a_rerun_that_refuses_after_a_kill_still_restores_the_agent(site):
    tree, agent, digest = site
    _cluster(tree, replicas=0, image=agent, annotations={PRIOR: "3", RECORDED: agent}, running=digest,
             jobs={"ingest": "ingest|"})
    result = _dispose(tree)
    assert result.returncode == 1
    assert "job/ingest exists" in result.stderr
    dep = _state(tree)["deployment"]
    assert (dep["replicas"], dep["annotations"]) == (3, {})
    assert "create -f" not in _operations(tree)


def test_a_record_whose_image_no_longer_matches_is_not_restored(site):
    tree, agent, digest = site
    other = agent.rsplit("@", 1)[0] + "@sha256:" + "9" * 64
    _cluster(tree, replicas=0, image=other, annotations={PRIOR: "3", RECORDED: agent}, running=digest,
             jobs={"ingest": "ingest|"})
    result = _dispose(tree)
    assert result.returncode == 1
    assert "agent image changed after the agent was stopped" in result.stderr
    assert _state(tree)["deployment"]["replicas"] == 0


@pytest.mark.parametrize(("setup", "needle"), [
    pytest.param({"image": "reg.internal:5000/qdrant-pdf-rag-agent@sha256:" + "9" * 64},
                 "not this release's agent", id="another-agent-in-the-template"),
    pytest.param({"image": f"reg.internal:5000/qdrant-pdf-rag-agent:{IMAGE_SHA}"}, "not this release's agent",
                 id="tag-not-digest"),
    pytest.param({"image": ""}, "no agent container", id="no-agent-container"),
    pytest.param({"running": "sha256:" + "9" * 64}, "running pods do not use the verified registry images",
                 id="a-replica-runs-another-digest"),
    pytest.param({"pods": 1}, "running pods do not use the verified registry images", id="rollout-incomplete"),
    pytest.param({"paused": True}, "is paused", id="paused"),
    pytest.param({"missing": True}, "deployment/rag-agent does not exist", id="no-deployment"),
    pytest.param({"unreadable": True}, "cannot read deployment/rag-agent", id="deployment-unreadable"),
])
def test_an_agent_not_proven_reader_aware_refuses_before_the_stop(site, setup, needle):
    tree, agent, digest = site
    _cluster(tree, replicas=2, image=setup.get("image", agent), running=setup.get("running", digest),
             pods=setup.get("pods"), paused=setup.get("paused", False))
    if setup.get("missing"):
        state = _state(tree)
        state["deployment"] = None
        _set_state(tree, state)
    result = _dispose(tree, **({"AGENT_READ_FAILS": "true"} if setup.get("unreadable") else {}))
    assert result.returncode == 1
    assert needle in result.stderr
    # Same-release rule: never advise deploying this release over another,
    # which may be newer.
    assert "deploy this release" not in result.stderr
    ops = _operations(tree)
    assert "patch" not in ops and "create -f" not in ops


def test_a_dropped_session_still_restores_the_agent(site):
    """HUP with the terminal gone: output errors must not cut the restore short."""
    tree, _, _ = site
    proc = _dispose(tree, runner=_start(), JOB_OUTCOME="hang")
    try:
        _await_watch(tree, proc)
        proc.stdout.close()
        proc.stderr.close()
        proc.send_signal(signal.SIGHUP)
        # Non-zero either way: 129, or 1 when the post-restore image check
        # could not print its verdict to the closed terminal.
        assert proc.wait(timeout=30) in (129, 1)
        state = _state(tree)
        assert "generations" not in state["jobs"]
        assert (state["deployment"]["replicas"], state["deployment"]["annotations"]) == (2, {})
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5)


def test_a_first_run_that_refuses_before_any_change_reports_no_restore(site):
    tree, _, _ = site
    state = _state(tree)
    state["deployment"] = None
    _set_state(tree, state)
    result = _dispose(tree)
    assert result.returncode == 1
    assert "does not exist" in result.stderr and "restore" not in result.stderr


def test_agent_pods_that_do_not_stop_refuse_the_job_and_restore(site):
    tree, _, _ = site
    result = _dispose(tree, STOP_STUCK="true")
    assert result.returncode == 1
    assert "agent pods are still present" in result.stderr
    assert "create -f" not in _operations(tree)
    dep = _state(tree)["deployment"]
    assert (dep["replicas"], dep["annotations"]) == (2, {})


def test_a_failed_restore_exits_non_zero_with_the_exact_command_and_keeps_the_record(site):
    tree, agent, _ = site
    result = _dispose(tree, PATCH_FAILS="restore")
    assert result.returncode == 1
    assert "the agent was not restored" in result.stderr
    assert '"spec":{"replicas":2}' in result.stderr
    dep = _state(tree)["deployment"]
    assert (dep["replicas"], dep["annotations"]) == (0, {PRIOR: "2", RECORDED: agent})


def test_a_dry_run_reports_an_agent_held_by_an_interrupted_disposal(site):
    tree, agent, digest = site
    _cluster(tree, replicas=0, image=agent, annotations={PRIOR: "2", RECORDED: agent}, running=digest)
    result = _dispose(tree, "dispose", "--build-id", BUILD)
    assert result.returncode == 0, result.stderr
    assert "held at 0 by an interrupted data disposal" in result.stderr
    assert "patch" not in _operations(tree)
    assert _module_args(tree) == ["dispose", "--progress", "/work/inventory.jsonl", "--build-id", BUILD]


def _posix_shell(name):
    if name == "dash":
        if shutil.which("dash") is None:
            pytest.skip("dash is not installed on this host")
        return ("dash",)
    return ("bash", "--posix")


@pytest.mark.parametrize("shell", ["dash", "bash-posix"])
def test_a_vanished_stdout_reader_after_the_stop_still_restores_the_agent(site, shell):
    """No signal: the stdout reader goes away right after the stop patch, and the SIGPIPE
    on the next message must take the exit trap's restore."""
    tree, _, _ = site
    proc = _dispose(tree, runner=_start(_posix_shell(shell)), PAUSE_AT="stop")
    try:
        deadline = time.monotonic() + 30
        while not (tree / "at-pause").exists():
            if proc.poll() is not None:
                pytest.fail(f"launcher exited before the stop: {proc.communicate()}")
            assert time.monotonic() < deadline, "the stop patch was not reached"
            time.sleep(.02)
        proc.stdout.close()
        (tree / "go").touch()
        assert proc.wait(timeout=60) != 0
        state = _state(tree)
        assert (state["deployment"]["replicas"], state["deployment"]["annotations"]) == (2, {})
        assert "create -f" not in _operations(tree)
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5)


@pytest.mark.parametrize(("after_stop", "needle"), [
    pytest.param("scaled", "is no longer held at 0", id="scaled-back"),
    pytest.param("pod", "an agent pod appeared after the stop", id="pod-appeared"),
])
def test_an_agent_back_between_the_stop_and_the_apply_refuses_the_job(site, after_stop, needle):
    """Each half of the held-at-0 recheck is pinned. An agent scaled back by something
    else keeps its live count, and this run's record stays beside it, stale and never
    applied; with a pod appeared the exit trap restores the count and removes the record."""
    tree, agent, _ = site
    result = _dispose(tree, AFTER_STOP=after_stop)
    assert result.returncode == 1, result.stdout + result.stderr
    assert needle in result.stderr
    state = _state(tree)
    assert "create -f" not in _operations(tree) and "generations" not in state["jobs"]
    record = {PRIOR: "2", RECORDED: agent} if after_stop == "scaled" else {}
    assert (state["deployment"]["replicas"], state["deployment"]["annotations"]) == (2, record)


def test_a_stale_record_beside_a_live_count_is_not_applied_by_a_refused_run(site):
    tree, agent, digest = site
    _cluster(tree, replicas=3, image=agent, annotations={PRIOR: "1", RECORDED: agent}, running=digest,
             jobs={"ingest": "ingest|"})
    result = _dispose(tree)
    assert result.returncode == 1
    assert "job/ingest exists" in result.stderr
    assert _state(tree)["deployment"]["replicas"] == 3
    assert "patch" not in _operations(tree)
    assert "agent restored" not in result.stdout


def test_a_stale_record_is_replaced_by_the_live_count_on_a_disposal(site):
    tree, agent, digest = site
    _cluster(tree, replicas=3, image=agent, annotations={PRIOR: "1", RECORDED: agent}, running=digest)
    result = _dispose(tree)
    assert result.returncode == 0, result.stderr
    assert "keeping that record" not in result.stdout and "held at 0 with that record" not in result.stdout
    assert "agent: recorded 3 replica(s) on deployment/rag-agent and scaled it to 0" in result.stdout
    stop, restore = _patches(tree)
    assert stop["metadata"]["annotations"] == {PRIOR: "3", RECORDED: agent}
    assert restore["spec"] == {"replicas": 3}
    dep = _state(tree)["deployment"]
    assert (dep["replicas"], dep["pods"], dep["annotations"]) == (3, 3, {})


def test_a_dry_run_does_not_report_a_stale_record_as_a_held_agent(site):
    tree, agent, digest = site
    _cluster(tree, replicas=2, image=agent, annotations={PRIOR: "1", RECORDED: agent}, running=digest)
    result = _dispose(tree, "dispose", "--build-id", BUILD)
    assert result.returncode == 0, result.stderr
    assert "held at 0" not in result.stderr
    assert "patch" not in _operations(tree)


@pytest.mark.parametrize("delete", ["accepted", "gone-late"])
def test_an_accepted_but_unconfirmed_job_delete_restores_the_agent(site, delete):
    """Accepted: marked for deletion with its pod outliving the bounded wait, or gone only
    after the wait gave up. The agent comes back with a warning."""
    tree, _, _ = site
    result = _dispose(tree, JOB_OUTCOME="hang", WAIT_LIMIT="0.5", DELETE_JOB=delete)
    assert result.returncode == 1
    warned = "could not confirm that the disposal Job's pod has stopped" in result.stderr
    assert warned == (delete == "accepted")
    assert "could not be deleted" not in result.stderr
    dep = _state(tree)["deployment"]
    assert (dep["replicas"], dep["annotations"]) == (2, {})


@pytest.mark.parametrize("delete", ["fails", "unreadable"])
def test_a_failed_job_delete_keeps_the_agent_at_0_until_the_job_has_ended(site, delete):
    """The delete request failed (or the Job is unreadable after it), so the Job may still
    delete: the agent stays at 0 with its record; a rerun refuses while the Job runs."""
    tree, agent, _ = site
    result = _dispose(tree, JOB_OUTCOME="hang", WAIT_LIMIT="0.5", DELETE_JOB=delete)
    assert result.returncode == 1
    assert "could not be deleted" in result.stderr
    assert "agent restored" not in result.stdout
    state = _state(tree)
    assert "generations" in state["jobs"]
    assert (state["deployment"]["replicas"], state["deployment"]["annotations"]) == (0, {PRIOR: "2", RECORDED: agent})
    assert len(_patches(tree)) == 1  # the stop only

    (tree / "operations").unlink()
    held = _dispose(tree)
    assert held.returncode == 1
    assert "has not finished" in held.stderr
    assert _state(tree)["deployment"]["replicas"] == 0
    assert "patch" not in _operations(tree)

    state = _state(tree)
    state["jobs"]["generations"] = "generations|Failed=True,"
    state["job_pods"]["generations"] = "Failed|\n"
    _set_state(tree, state)
    rerun = _dispose(tree)
    assert rerun.returncode == 0, rerun.stderr
    dep = _state(tree)["deployment"]
    assert (dep["replicas"], dep["pods"], dep["annotations"]) == (2, 2, {})


# --------------------- version-conditional agent writes and owned-Job deletes
# Every stop or restore patch carries the resourceVersion of the read it was
# decided on; a conflict re-reads and decides again, within a bound. A
# launcher deletes only the Job it created (by its uid); a refused creation
# deletes nothing.

FOREIGN_UID = "ffffffff-0000-4000-8000-000000000001"  # another run's Job


def _next_ordinary_disposal_restores(tree, count):
    """The next ordinary disposal (no injected fault) finishes and leaves the
    agent at the site's count with no record. A hand scale's pods come up
    first, as the Deployment controller would bring them."""
    state = _state(tree)
    state["deployment"]["pods"] = state["deployment"]["replicas"]
    _set_state(tree, state)
    for name in ("applied", "operations", "at-pause", "go"):
        (tree / name).unlink(missing_ok=True)
    result = _dispose(tree)
    assert result.returncode == 0, result.stdout + result.stderr
    dep = _state(tree)["deployment"]
    assert (dep["replicas"], dep["pods"], dep["annotations"]) == (count, count, {})


def _job_uid(tree, name="generations"):
    state = _state(tree)
    return state.get("job_uids", {}).get(name, "eeeeeeee-0000-4000-8000-00000000000" + str(len(name) % 10)) if name in state["jobs"] else None


@pytest.mark.parametrize("race", ["status", "scale"])
def test_a_write_between_the_proof_read_and_the_stop_patch_repeats_the_proof(site, race):
    """A status write (it bumps the version only) or a hand scale lands
    between the proof's read and the stop patch: the conditional patch is
    refused, the proof runs again on a fresh read and the stop records the
    count that read shows."""
    tree, agent, _ = site
    result = _dispose(tree, STOP_RACE=race)
    assert result.returncode == 0, result.stdout + result.stderr
    want = 1 if race == "scale" else 2
    patches = _patches(tree)
    assert [p["spec"]["replicas"] for p in patches] == [0, 0, want]
    assert patches[0]["metadata"]["resourceVersion"] == "7"
    assert patches[1]["metadata"]["resourceVersion"] == "8"
    assert patches[1]["metadata"]["annotations"] == {PRIOR: str(want), RECORDED: agent}
    assert _state(tree)["agent_at_apply"] == [0, 0]
    dep = _state(tree)["deployment"]
    assert (dep["replicas"], dep["pods"], dep["annotations"]) == (want, want, {})


def test_a_status_write_before_the_restore_patch_retries_on_the_new_version(site):
    tree, _, _ = site
    result = _dispose(tree, RESTORE_RACE="status")
    assert result.returncode == 0, result.stdout + result.stderr
    _, refused, restore = _patches(tree)
    assert int(restore["metadata"]["resourceVersion"]) == int(refused["metadata"]["resourceVersion"]) + 1
    dep = _state(tree)["deployment"]
    assert (dep["replicas"], dep["pods"], dep["annotations"]) == (2, 2, {})
    assert "agent restored" in result.stdout


def test_a_hand_scale_before_the_restore_patch_is_never_overwritten(site):
    """The agent is scaled to 1 by hand between the restore's read and its
    patch: the conditional patch is refused, and the re-read finds a live
    count beside the record, which is stale and never applied."""
    tree, agent, _ = site
    result = _dispose(tree, RESTORE_RACE="scale")
    assert result.returncode == 0, result.stdout + result.stderr
    assert all("resourceVersion" in p["metadata"] for p in _patches(tree))
    dep = _state(tree)["deployment"]
    assert (dep["replicas"], dep["annotations"]) == (1, {PRIOR: "2", RECORDED: agent})
    assert "the record is stale and was not applied" in result.stderr
    assert "agent restored" not in result.stdout


def test_a_template_edit_before_the_restore_patch_beside_an_accepted_delete_keeps_the_hold(site):
    """The worst case: the run's unfinished Job was deleted (accepted, its pod
    still there) and the agent template is edited to another release between
    the restore's read and its patch. The re-read repeats the recorded-image
    check: the agent stays at 0 with its record; a rerun after the documented
    redeploy of this release's agent restores it."""
    tree, agent, _ = site
    result = _dispose(tree, RESTORE_RACE="template", JOB_OUTCOME="hang", WAIT_LIMIT="0.5", DELETE_JOB="accepted")
    assert result.returncode == 1
    assert "agent image changed after the agent was stopped" in result.stderr
    assert "agent restored" not in result.stdout
    dep = _state(tree)["deployment"]
    assert (dep["replicas"], dep["annotations"]) == (0, {PRIOR: "2", RECORDED: agent})

    state = _state(tree)
    state["deployment"]["image"] = agent
    state["jobs"].pop("generations")
    state["job_pods"].pop("generations")
    state["job_deleting"] = False
    _set_state(tree, state)
    (tree / "applied").unlink()
    rerun = _dispose(tree)
    assert rerun.returncode == 0, rerun.stderr
    dep = _state(tree)["deployment"]
    assert (dep["replicas"], dep["pods"], dep["annotations"]) == (2, 2, {})


def test_a_restore_refused_on_every_attempt_stops_at_the_bound_and_keeps_the_record(site):
    tree, agent, _ = site
    result = _dispose(tree, PATCH_FAILS="restore")
    assert result.returncode == 1
    assert "the agent was not restored" in result.stderr
    ops = _operations(tree).splitlines()
    assert sum(" patch deployment " in f" {op} " for op in ops) == 1 + 3  # the stop, then three restore attempts
    dep = _state(tree)["deployment"]
    assert (dep["replicas"], dep["annotations"]) == (0, {PRIOR: "2", RECORDED: agent})


def test_an_agent_scaled_between_the_recheck_and_the_job_creation_deletes_that_job_before_it_starts(site):
    """Nothing binds the creation of the Job to the held-at-0 recheck's read:
    the final check after the creation finds the agent scaled back, so the
    run deletes the Job it created (by its uid) while it is still suspended:
    it never had a pod. The live count stands, and the next ordinary
    disposal records it and finishes."""
    tree, agent, _ = site
    result = _dispose(tree, CREATE_RACE="scale")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "changed after the held-at-0 recheck" in result.stderr and "never started" in result.stderr
    ops = _operations(tree)
    assert "--for=condition=complete" not in ops and "patch job" not in ops
    assert "started_uid" not in _state(tree)
    assert "delete --raw /apis/batch/v1/namespaces/test-ns/jobs/generations" in ops
    state = _state(tree)
    assert "generations" not in state["jobs"]
    assert (state["deployment"]["replicas"], state["deployment"]["annotations"]) == (2, {PRIOR: "2", RECORDED: agent})
    _next_ordinary_disposal_restores(tree, 2)


def test_a_second_run_refuses_while_another_runs_job_exists_and_deletes_nothing(site):
    """Another run creates its Job after this run's preflight: the create-only
    call is refused, nothing is deleted, and the agent stays held at 0 with
    its record while that Job may delete. Once it has ended, the next run
    finishes and restores."""
    tree, agent, _ = site
    result = _dispose(tree, CREATE_RACE="foreign-job")
    assert result.returncode == 1
    assert "could not create job/generations" in result.stderr
    assert "has not finished" in result.stderr and "agent stays as it is" in result.stderr
    state = _state(tree)
    assert state["jobs"]["generations"] == "generations|" and _job_uid(tree) == FOREIGN_UID
    assert not state.get("job_deleting")
    assert "delete --raw" not in _operations(tree)
    assert (state["deployment"]["replicas"], state["deployment"]["annotations"]) == (0, {PRIOR: "2", RECORDED: agent})

    state["jobs"]["generations"] = "generations|Complete=True,"
    state["job_pods"]["generations"] = "Succeeded|\n"
    _set_state(tree, state)
    (tree / "operations").unlink()
    rerun = _dispose(tree)
    assert rerun.returncode == 0, rerun.stderr
    dep = _state(tree)["deployment"]
    assert (dep["replicas"], dep["pods"], dep["annotations"]) == (2, 2, {})


@pytest.mark.parametrize("shell", [("sh",), ("bash", "--posix")], ids=["sh", "bash-posix"])
def test_a_stopped_launcher_deletes_only_the_job_it_created(site, shell):
    """While this run watches, its Job is replaced by another run's Job of the
    same name. A stop deletes nothing: the Job it created is gone, and the
    agent stays held while the other run's Job may delete."""
    tree, agent, _ = site
    proc = _dispose(tree, runner=_start(shell), JOB_OUTCOME="hang")
    try:
        _await_watch(tree, proc)
        state = _state(tree)
        state["jobs"]["generations"] = "generations|"
        state["job_pods"]["generations"] = "Running|\n"
        state["job_uids"]["generations"] = FOREIGN_UID
        _set_state(tree, state)
        proc.send_signal(signal.SIGINT)
        stdout, stderr = proc.communicate(timeout=30)
        assert proc.returncode == 1, stdout + stderr
        assert "has not finished" in stderr and "agent stays as it is" in stderr
        state = _state(tree)
        assert _job_uid(tree) == FOREIGN_UID and not state.get("job_deleting")
        assert (state["deployment"]["replicas"], state["deployment"]["annotations"]) == (
            0, {PRIOR: "2", RECORDED: agent})
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate(timeout=5)


@pytest.mark.parametrize("execute", [True, False], ids=["dispose-execute", "dispose-dry-run"])
def test_the_earlier_finished_job_is_removed_only_by_the_uid_judged_finished(site, execute):
    """The preflight judges the earlier Job finished; before its delete,
    another run's Job takes the name. The delete is conditional on the uid
    that was judged, so the other run's Job stays and nothing changes."""
    tree, agent, digest = site
    _cluster(tree, replicas=2, image=agent, running=digest,
             jobs={"ingest": "ingest|Complete=True,", "generations": "generations|Complete=True,"})
    args = _EXECUTE if execute else ("dispose", "--build-id", BUILD)
    result = _dispose(tree, *args, PREDELETE_RACE="foreign")
    assert result.returncode == 1
    assert "another job/generations" in result.stderr
    state = _state(tree)
    assert state["jobs"]["generations"] == "generations|" and _job_uid(tree) == FOREIGN_UID
    assert "patch" not in _operations(tree)
    assert (state["deployment"]["replicas"], state["deployment"]["annotations"]) == (2, {})


@pytest.mark.parametrize("shell", ["sh", "dash", "bash-posix"])
def test_an_interrupt_while_the_create_is_in_flight_still_deletes_the_created_job(site, shell):
    """Ctrl-C reaches the whole process group while the create call is in
    flight and the Job already exists: the client still returns its uid,
    the trap runs after it is assigned, and the exit deletes that Job and
    restores the agent."""
    tree, _, _ = site
    proc = _dispose(tree, runner=_start(("sh",) if shell == "sh" else _posix_shell(shell)), PAUSE_AT="create")
    try:
        deadline = time.monotonic() + 30
        while not (tree / "at-pause").exists():
            if proc.poll() is not None:
                pytest.fail(f"launcher exited before the create: {proc.communicate()}")
            assert time.monotonic() < deadline, "the create was not reached"
            time.sleep(.02)
        assert "generations" in _state(tree)["jobs"]
        os.killpg(proc.pid, signal.SIGINT)
        time.sleep(.3)
        (tree / "go").touch()
        stdout, stderr = proc.communicate(timeout=60)
        assert proc.returncode == 130, stdout + stderr
        state = _state(tree)
        assert "generations" not in state["jobs"]
        assert "--for=condition=complete" not in _operations(tree)
        assert (state["deployment"]["replicas"], state["deployment"]["annotations"]) == (2, {})
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate(timeout=5)


def test_a_stop_patch_refused_on_every_attempt_stops_at_the_bound_and_changes_nothing(site):
    tree, _, _ = site
    result = _dispose(tree, PATCH_FAILS="stop")
    assert result.returncode == 1
    assert "could not record the replica count and scale deployment/rag-agent to 0" in result.stderr
    assert [p["spec"]["replicas"] for p in _patches(tree)] == [0, 0, 0]
    assert "create -f" not in _operations(tree)
    dep = _state(tree)["deployment"]
    assert (dep["replicas"], dep["annotations"]) == (2, {})


def test_a_start_patch_for_another_uid_is_refused_and_deletes_nothing(site):
    """Between the create and the start, this run's Job is replaced by
    another run's Job of the same name: the start patch names this run's
    uid and is refused. Nothing is deleted and the agent stays held with its
    record; once the other Job has ended, the next disposal finishes."""
    tree, agent, _ = site
    result = _dispose(tree, UNSUSPEND_RACE="foreign")
    assert result.returncode == 1
    assert "could not start job/generations" in result.stderr
    assert "nothing was deleted" in result.stderr and "agent restored" not in result.stdout
    assert "delete --raw" not in _operations(tree)
    state = _state(tree)
    assert _job_uid(tree) == FOREIGN_UID and not state.get("job_deleting") and "started_uid" not in state
    assert (state["deployment"]["replicas"], state["deployment"]["annotations"]) == (0, {PRIOR: "2", RECORDED: agent})

    state["jobs"]["generations"] = "generations|Complete=True,"
    state["job_pods"]["generations"] = "Succeeded|\n"
    _set_state(tree, state)
    _next_ordinary_disposal_restores(tree, 2)


def test_a_failed_start_patch_keeps_the_hold_and_the_next_run_names_the_suspended_job(site):
    """The start patch fails (the outcome is unknown, so the Job may run):
    nothing is deleted and the agent stays held. The next run refuses and
    names the suspended Job; after the operator deletes it, the next
    disposal finishes."""
    tree, agent, _ = site
    result = _dispose(tree, PATCH_JOB_FAILS="true")
    assert result.returncode == 1
    assert "could not start job/generations" in result.stderr
    assert "delete --raw" not in _operations(tree)
    state = _state(tree)
    assert state["jobs"]["generations"] == "generations|Suspended=True,"
    assert (state["deployment"]["replicas"], state["deployment"]["annotations"]) == (0, {PRIOR: "2", RECORDED: agent})

    (tree / "operations").unlink()
    held = _dispose(tree)
    assert held.returncode == 1
    assert "is suspended" in held.stderr and "never ran" in held.stderr
    assert "patch" not in _operations(tree)
    assert _state(tree)["deployment"]["replicas"] == 0

    state = _state(tree)
    del state["jobs"]["generations"]
    del state["job_pods"]["generations"]
    _set_state(tree, state)
    _next_ordinary_disposal_restores(tree, 2)


def test_an_api_lost_after_a_hand_scale_and_the_create_never_claims_the_agent_is_held(site):
    """A hand scale between the recheck and the create, then the bastion
    loses the API: the final check cannot read the Deployment, and the
    suspended Job cannot be deleted. It never started, so nothing runs; the
    messages say what is known and never that the agent stays at 0. After
    the API is back, the next run names the suspended Job; once it is
    deleted, the next disposal records the live count and finishes."""
    tree, _, _ = site
    result = _dispose(tree, CREATE_RACE="scale", PARTITION_AFTER_CREATE="true")
    assert result.returncode == 1
    assert "stays at 0" not in result.stderr
    assert "never started" in result.stderr
    assert "cannot read job/generations, so the agent is left as it is" in result.stderr
    state = _state(tree)
    assert "started_uid" not in state and state["jobs"]["generations"] == "generations|Suspended=True,"
    assert state["deployment"]["replicas"] == 2

    (tree / "applied").unlink()
    (tree / "operations").unlink()
    held = _dispose(tree)
    assert held.returncode == 1 and "is suspended" in held.stderr

    state = _state(tree)
    del state["jobs"]["generations"]
    del state["job_pods"]["generations"]
    _set_state(tree, state)
    _next_ordinary_disposal_restores(tree, 2)


def test_a_template_edit_during_the_drain_refuses_before_the_create(site):
    """The held-at-0 recheck compares the image too: a template edited to
    another release during the drain refuses before any Job exists, and the
    hold and record stay (that image is not restored). After the documented
    redeploy of this release's agent, the next disposal finishes."""
    tree, agent, _ = site
    result = _dispose(tree, AFTER_STOP="template")
    assert result.returncode == 1
    assert "no longer held at 0 on the proven image" in result.stderr
    assert "create -f" not in _operations(tree)
    state = _state(tree)
    assert (state["deployment"]["replicas"], state["deployment"]["annotations"]) == (0, {PRIOR: "2", RECORDED: agent})

    state["deployment"]["image"] = agent
    _set_state(tree, state)
    _next_ordinary_disposal_restores(tree, 2)


# --- the scheduled site evaluation: a reader the agent stop does not reach ----

SITE_EVAL_REFUSAL = ("FAIL: the scheduled site evaluation is on or still running in namespace test-ns "
                     "(cronjob/rag-site-eval exists, or a Job or pod labelled app=rag-site-eval has not ended)")
NIGHT = "rag-site-eval-29946330"


def _site_eval(tree, **evaluation):
    state = _state(tree)
    state["site_eval"] = evaluation
    _set_state(tree, state)


def _untouched(tree):
    ops = _operations(tree)
    assert "patch" not in ops and "create" not in ops and "delete" not in ops
    dep = _state(tree)["deployment"]
    assert (dep["replicas"], dep["pods"], dep["annotations"]) == (2, 2, {})


@pytest.mark.parametrize("evaluation", [
    pytest.param({"cronjob": True}, id="cronjob"),
    pytest.param({"pods": ["Running"]}, id="pod-running"),
    pytest.param({"pods": ["Pending"]}, id="pod-pending"),
    pytest.param({"pods": ["Succeeded", "Unknown"]}, id="pod-unknown"),
    pytest.param({"jobs": {NIGHT: ""}}, id="job-without-a-pod"),
])
def test_disposal_refuses_while_the_site_evaluation_may_read_and_the_next_one_completes_after_it(site, evaluation):
    tree, _, _ = site
    _site_eval(tree, **evaluation)
    result = _dispose(tree)
    assert result.returncode == 1, result.stdout
    assert SITE_EVAL_REFUSAL in result.stderr
    assert "wait until kubectl -n test-ns get cronjobs,jobs,pods -l app=rag-site-eval shows nothing running" \
        in result.stderr
    _untouched(tree)
    # Turned off and ended (finished Jobs and ended pods are kept by the cluster):
    # the next ordinary disposal stops the agent, runs and restores it.
    _site_eval(tree, jobs={NIGHT: "Complete=True,", "rag-site-eval-rehearse-20261208101500": "FailureTarget=True,Failed=True,"},
               pods=["Succeeded", "Failed"])
    (tree / "operations").unlink()
    result = _dispose(tree, JOB_LOG="DONE build aaaaaaaa is retired\n")
    assert result.returncode == 0, result.stderr
    assert "DONE build aaaaaaaa is retired" in result.stdout
    dep = _state(tree)["deployment"]
    assert (dep["replicas"], dep["annotations"]) == (2, {})
    ops = _operations(tree).splitlines()
    # Read before the first change and again at the held-at-0 recheck, before the create.
    reads = [i for i, op in enumerate(ops) if "get cronjob rag-site-eval" in op]
    assert len(reads) == 2
    assert reads[0] < _index(ops, "patch deployment")
    assert _index(ops, "--for=delete pod") < reads[1] < _index(ops, "create -f")


def test_disposal_proceeds_with_no_site_evaluation_present(site):
    tree, _, _ = site
    result = _dispose(tree, JOB_LOG="DONE build aaaaaaaa is retired\n")
    assert result.returncode == 0, result.stderr
    ops = _operations(tree)
    assert "get cronjob rag-site-eval --ignore-not-found" in ops
    assert "get jobs -l app=rag-site-eval" in ops and "get pods -l app=rag-site-eval" in ops


def test_a_site_evaluation_turned_on_during_the_drain_refuses_before_the_create_and_restores_the_agent(site):
    tree, _, _ = site
    result = _dispose(tree, AFTER_STOP="site-eval")
    assert result.returncode == 1, result.stdout
    assert SITE_EVAL_REFUSAL in result.stderr
    ops = _operations(tree)
    assert "create -f" not in ops
    dep = _state(tree)["deployment"]
    assert (dep["replicas"], dep["annotations"]) == (2, {})


@pytest.mark.parametrize("unreadable", ["cronjob", "jobs", "pods"])
def test_an_unreadable_site_evaluation_refuses_the_disposal(site, unreadable):
    tree, _, _ = site
    result = _dispose(tree, SITE_EVAL_READ_FAILS=unreadable)
    assert result.returncode == 1, result.stdout
    assert "FAIL: cannot read the scheduled site evaluation" in result.stderr
    _untouched(tree)


def test_the_dry_run_names_the_site_evaluation_refusal_and_calls_no_client(gen_tree):
    result = _run(gen_tree, *_EXECUTE)
    assert result.returncode == 0, result.stderr
    assert "refuse while cronjob/rag-site-eval exists or a Job or pod labelled app=rag-site-eval has not ended" \
        in result.stdout
    assert _cluster_calls(gen_tree) == ""


def test_the_listing_does_not_read_the_site_evaluation(gen_tree):
    result = _live(gen_tree)
    assert result.returncode == 0, result.stderr
    assert "rag-site-eval" not in _operations(gen_tree)
