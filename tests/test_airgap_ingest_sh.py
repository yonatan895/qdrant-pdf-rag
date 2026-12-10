"""scripts/airgap/ingest.sh fail-close and operability tests.

Hermetic: dry-run rendering of the production ingest Job, NFS storage refusal,
sizing, PULL_SECRET wiring and patches, with real Helm and stubbed cluster calls.
"""

import contextlib
import json
import re
import shutil
import subprocess

import pytest

from tests.helpers_airgap import (
    REPO,
    STUB_TOOL,
    assert_no_placeholders,
    assert_pull_secret_wired,
    connected_checkout,
    copy_gap_tools,
    gap_release_anchor,
    gap_release_key,
    hold_preload,
    install_rendering_helm,
    installed_workspace,
    make_bin_tree,
    record_gap_promotion,
    release_anchor,
    release_identity,
    rendered_container,
    rendered_env,
    run_sh,
    session_processes,
    system_path,
    write_git_identity_stub,
    write_signed_manifest,
    write_stub,
)
from tests.helpers_posix_shells import fork_window_proof

IMAGE_SHA = "d" * 40

# A Job is never both Complete and Failed: the failed-Job probe waits (until the
# launcher stops it) while every other call, the complete wait included, succeeds.
STUB_BIN = """#!/bin/sh
printf '%s\\n' "$@" >> "$KC_LOG"
case "$*" in *--for=condition=failed*) exec sleep 60 ;; esac
exit 0
"""

@pytest.fixture
def ingest_tree(tmp_path):
    make_bin_tree(tmp_path, ["common.sh", "ingest.sh", "map_values.py"])
    for name in ("kubectl", "oc"):
        write_stub(
            tmp_path / "bin" / name,
            STUB_BIN,
        )
    # Real Helm renders the chart; cluster mutations remain stubbed.
    write_stub(tmp_path / "bin" / "helm", STUB_TOOL)
    install_rendering_helm(tmp_path)
    return tmp_path, tmp_path / "kc-args.log"


def _run_ingest(tree, *extra_env, policy: tuple[str, str, str] | None = ("1", "1", "1"), runner=run_sh):
    """`policy` defaults to the explicit 1/1/1 selection; None leaves the checked-in
    production preset."""
    tmp_path, kc_log = tree
    env = {
        "PATH": system_path(tmp_path / 'bin'),
        "KC_LOG": str(kc_log),
        "IMAGE_SHA": IMAGE_SHA,
        "INTERNAL_REGISTRY": "reg.internal:5000",
        "NAMESPACE": "test-ns",
        "STORAGE_CLASS": "gp3-csi",
        "CORPUS_PVC": "my-manuals-pvc",
        "EMBED_MODEL": "test-embed",
        "DENSE_DIM": "768",
        "EMBED_MODEL_REVISION": "rev-1",
        "EMBED_BASE_URL": "http://vllm:8000/v1",
        "OPENWEBUI_ENABLED": "false",  # default-on (ADR-0008): fixtures opt out explicitly
        "AIRGAP_DRYRUN": "1",
    }
    if policy is not None:
        (
            env["QDRANT_SHARD_NUMBER"],
            env["QDRANT_REPLICATION_FACTOR"],
            env["QDRANT_WRITE_CONSISTENCY_FACTOR"],
        ) = policy
    for k, v in extra_env:
        env[k] = v
    connected_checkout(env, {k for k, _ in extra_env})
    return runner(tmp_path / "scripts" / "airgap" / "ingest.sh", env, tmp_path)


def _copy_collection_preset(tree):
    tmp_path, _ = tree
    target = tmp_path / "scripts" / "airgap"
    target.mkdir(parents=True, exist_ok=True)
    shutil.copy(REPO / "scripts" / "airgap" / "collection-policy.env", target)


def test_ingest_dryrun_renders_clean_manifest(ingest_tree):
    r = _run_ingest(ingest_tree)
    assert r.returncode == 0, r.stderr
    rendered = (ingest_tree[0] / "dist" / "ingest-rendered.yaml").read_text()
    # Identical default runs share a render; every field oracle stays explicit.
    assert_no_placeholders(rendered)
    assert "reg.internal:5000/qdrant-pdf-rag-ingest:" in rendered
    assert "claimName: my-manuals-pvc" in rendered
    assert 'value: "4"' in rendered or "value: 4" in rendered
    assert 'value: "http://vllm:8000/v1"' in rendered
    assert re.search(r"(?m)^\s*- name: EMBED_MODEL_REVISION$", rendered)
    assert rendered_env(rendered, "ingest")["EMBED_MODEL_REVISION"] == "rev-1"
    assert rendered_env(rendered, "ingest")["IMAGE_SHA"] == IMAGE_SHA
    block = _ingest_qdrant_block((ingest_tree[0] / 'dist' / 'ingest-rendered.yaml').read_text())
    assert re.search(r"(?m)^\s*key: api-key$", block)
    assert rendered_container(rendered, "ingest")["args"] == [
        "--src", "/corpus", "--progress", "/work/inventory.jsonl",
    ]
    assert "INGEST_ALIAS_PUBLISH" not in rendered_env(rendered, "ingest")  # retired key
    assert '"--reingest"' not in rendered
    assert '"--retire-doc"' not in rendered
    assert re.search(r'(?m)^\s*value: "false"$', rendered)
    assert 'value: "http://openobserve:5080/api/default"' in rendered
    assert "value: mainframe-rag-ingest" in rendered
    assert "imagePullSecrets: []" in rendered
    assert "name: custom-registry-secret" not in rendered
    # Qdrant writer key plus the OpenObserve OTLP auth header (bundled backend).
    assert rendered.count("secretKeyRef") == 2
    assert "name: openobserve-credentials" in rendered
    assert "EMBED_API_KEY" not in rendered
    assert "CONTEXT_LLM_API_KEY" not in rendered
    assert "RERANK_API_KEY" not in rendered
    assert "CONTEXT_LLM_MODEL" in rendered
    assert "volumes:" in rendered
    assert "__GATEWAY_API_KEY_SECRET__" not in rendered
    assert "Gateway keys off" in r.stdout


# --- CI-rehearsal overrides never reach the release path --------------------

PATCHING_KUBECTL = f"""#!{__import__("sys").executable}
import json, sys, yaml
args = sys.argv[1:]
if args[:2] != ["patch", "--local"]:
    sys.exit(0)

def merge(base, patch):
    if isinstance(base, dict) and isinstance(patch, dict):
        out = dict(base)
        for key, value in patch.items():
            out[key] = merge(base[key], value) if key in base else value
        return out
    if (isinstance(base, list) and isinstance(patch, list)
            and all(isinstance(x, dict) and "name" in x for x in base + patch)):
        out = [dict(x) for x in base]
        for item in patch:
            for index, existing in enumerate(out):
                if existing["name"] == item["name"]:
                    out[index] = merge(existing, item)
                    break
            else:
                out.append(item)
        return out
    return patch

doc = yaml.safe_load(open(args[args.index("-f") + 1]))
sys.stdout.write(yaml.safe_dump(merge(doc, json.loads(args[args.index("-p") + 1]))))
"""

RESOURCE_PATCH = {"spec": {"template": {"spec": {"containers": [{
    "name": "ingest",
    "resources": {"requests": {"cpu": "250m", "memory": "512Mi"},
                  "limits": {"cpu": "1", "memory": "1Gi"}}}]}}}}


def _write_patch(tree, patch, name="patch.json"):
    import json

    path = tree[0] / name
    path.write_text(json.dumps(patch))
    return str(path)


def _container_patch(**fields):
    return {"spec": {"template": {"spec": {"containers": [{"name": "ingest", **fields}]}}}}


def _use_patching_kubectl(tree):
    for name in ("kubectl", "oc"):
        write_stub(tree[0] / "bin" / name, PATCHING_KUBECTL)


@pytest.mark.parametrize("operator_file", [False, True], ids=["release-path", "operator-file"])
def test_extra_patch_is_refused_without_ci_rehearsal(ingest_tree, operator_file):
    """The opt-in is process environment only: airgap.env travels to the air gap."""
    _use_patching_kubectl(ingest_tree)
    patch = _write_patch(ingest_tree, RESOURCE_PATCH)
    if operator_file:
        (ingest_tree[0] / "airgap.env").write_text("CI_REHEARSAL=1\n")
    r = _run_ingest(ingest_tree, ("INGEST_EXTRA_PATCH", patch))
    assert r.returncode != 0
    assert "INGEST_EXTRA_PATCH is a CI-rehearsal override" in r.stderr
    rendered = ingest_tree[0] / "dist/ingest-rendered.yaml"
    assert not rendered.exists() or "cpu: 250m" not in rendered.read_text()


def test_resource_only_patch_is_accepted_in_a_ci_rehearsal(ingest_tree):
    _use_patching_kubectl(ingest_tree)
    patch = _write_patch(ingest_tree, RESOURCE_PATCH)
    r = _run_ingest(ingest_tree, ("INGEST_EXTRA_PATCH", patch), ("CI_REHEARSAL", "1"))
    assert r.returncode == 0, r.stderr
    rendered = (ingest_tree[0] / "dist/ingest-rendered.yaml").read_text()
    assert "cpu: 250m" in rendered


@pytest.mark.parametrize("patch", [
    _container_patch(env=[{"name": "EMBED_MODE", "value": "hash"}]),
    _container_patch(env=[{"name": "ALLOW_HASH_MODE", "value": "true"}]),
    _container_patch(image="evil.example/ingest:latest"),
    _container_patch(securityContext={"privileged": True}),
    _container_patch(volumeMounts=[{"name": "extra", "mountPath": "/extra"}]),
    {"spec": {"template": {"spec": {"containers": [{"name": "sidecar", "image": "evil/x"}]}}}},
    {"spec": {"template": {"spec": {"volumes": [{"name": "h", "hostPath": {"path": "/"}}]}}}},
    {"spec": {"template": {"spec": {"serviceAccountName": "cluster-admin"}}}},
], ids=["hash-mode", "allow-hash", "image", "privileged", "mount", "sidecar", "hostpath", "serviceaccount"])
def test_hostile_patch_is_refused_after_the_patch_is_applied(ingest_tree, patch):
    _use_patching_kubectl(ingest_tree)
    path = _write_patch(ingest_tree, patch)
    r = _run_ingest(ingest_tree, ("INGEST_EXTRA_PATCH", path), ("CI_REHEARSAL", "1"))
    assert r.returncode != 0
    assert "INGEST_EXTRA_PATCH may only change container resources" in r.stderr


@pytest.mark.parametrize("value", ["true", "yes", "TRUE"])
def test_ingest_dryrun_spellings_never_apply_or_delete(ingest_tree, value):
    """The natural spelling of a preview must not mutate the cluster."""
    r = _run_ingest(ingest_tree, ("AIRGAP_DRYRUN", value))
    assert r.returncode == 0, r.stderr
    log = ingest_tree[1].read_text() if ingest_tree[1].exists() else ""
    assert "apply" not in log and "delete" not in log
    assert "[dryrun]" in r.stdout


@pytest.mark.parametrize("value", [" 1", "1\n", "on", "2"])
def test_ingest_refuses_unknown_dryrun_values_before_any_call(ingest_tree, value):
    r = _run_ingest(ingest_tree, ("AIRGAP_DRYRUN", value))
    assert r.returncode != 0
    assert "AIRGAP_DRYRUN must be" in r.stderr
    assert not ingest_tree[1].exists()


@pytest.mark.parametrize("delete_fails", [False, True])
def test_ingest_replacement_waits_for_prior_writer(ingest_tree, delete_fails):
    """A deleted Job can still have a terminating pod holding the writer lock."""
    tree, _ = ingest_tree
    (tree / "old-writer").touch()
    write_stub(tree / "bin/kubectl", """#!/bin/sh
case "$*" in
  *"get pvc ingest-work"*) echo persistentvolumeclaim/ingest-work ;;
  *"delete job ingest"*)
    [ "$DELETE_FAILS" != true ] || exit 23
    case "$*" in
      *--cascade=foreground*--wait=true*) rm old-writer ;;
    esac
    ;;
  *"apply -f dist/ingest-rendered.yaml"*)
    if [ -e old-writer ]; then echo 'prior writer still holds lock' >&2; exit 24; fi
    touch replacement-applied
    ;;
  *"get pods"*) echo Succeeded ;;
  *"wait --for=condition=complete"*) test -e replacement-applied ;;
  *"wait --for=condition=failed"*) exec sleep 60 ;;
esac
""")
    result = _run_ingest(ingest_tree, ('AIRGAP_DRYRUN', '0'), ('DELETE_FAILS', str(delete_fails).lower()))
    if delete_fails:
        assert result.returncode == 23, result.stderr
        assert (tree / "old-writer").exists()
        assert not (tree / "replacement-applied").exists()
    else:
        assert result.returncode == 0, result.stderr
        assert not (tree / "old-writer").exists()
        assert (tree / "replacement-applied").exists()


@pytest.mark.parametrize("job_succeeds", [
    False,  # a failed Job; the success path reaps through the same stop_job_observers call
])
def test_ingest_logs_follow_retry_and_stop_owned_stream(ingest_tree, job_succeeds):
    """A failed first pod must not hide the retry or leave its logs child alive."""
    import os
    from pathlib import Path

    tree, _ = ingest_tree
    write_stub(tree / "bin/kubectl", """#!/usr/bin/env python3
import os,signal,sys,time
from pathlib import Path
a=sys.argv[1:]
if 'pvc' in a:
 print('persistentvolumeclaim/ingest-work')
elif 'pods' in a:
 if any('items[0].status.phase' in x for x in a):print('Failed')
 elif Path('first-followed').exists():print('ingest-first Failed\\ningest-second Running')
 else:print('ingest-first Failed')
elif 'logs' in a:
 if 'ingest-second' in a:
  def stopped(*_):
   Path('stream-stopped').touch()
   sys.exit(0)
  signal.signal(signal.SIGTERM,stopped)
  print('second pod progress',flush=True)
  Path('stream-pid').write_text(str(os.getpid()))
  Path('second-followed').touch()
  time.sleep(60)
 else:
  print('first pod failure',flush=True)
  Path('first-followed').touch()
  sys.exit(1)
elif '--for=condition=failed' in a and os.environ['JOB_SUCCEEDS']=='true':
 time.sleep(60)
elif 'wait' in a:
 deadline=time.monotonic()+8
 while not Path('second-followed').exists():
  if time.monotonic()>deadline:sys.exit(2)
  time.sleep(.02)
 sys.exit(0 if os.environ['JOB_SUCCEEDS']=='true' else 1)
""")
    result = _run_ingest(ingest_tree, ('AIRGAP_DRYRUN', '0'), ('JOB_SUCCEEDS', str(job_succeeds).lower()))
    assert "first pod failure" in result.stdout
    assert "second pod progress" in result.stdout, result.stdout + result.stderr
    assert result.returncode == (0 if job_succeeds else 1)
    assert (tree / "stream-stopped").exists(), "launcher did not terminate its stream"
    pid = int((tree / "stream-pid").read_text())
    assert not Path(f"/proc/{pid}").exists(), f"owned logs child {pid} survived launcher exit"
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_ingest_returns_at_once_when_the_job_has_failed_for_good(ingest_tree):
    """The Failed condition ends the launcher in follow mode too, long before INGEST_TIMEOUT, so a
    chained `ingest && deploy` skips the deploy while the earlier release keeps answering."""
    import time

    tree, _ = ingest_tree
    write_stub(tree / "bin/kubectl", """#!/bin/sh
case "$*" in
  *"get pvc ingest-work"*) echo persistentvolumeclaim/ingest-work ;;
  *"get pods"*) echo "ingest-a Failed" ;;
  *"logs"*) echo "ingest pod log" ;;
  *"wait --for=condition=complete"*) exec sleep 120 ;;
  *"wait --for=condition=failed"*) sleep 1; exit 0 ;;
esac
""")
    started = time.monotonic()
    result = _run_ingest(ingest_tree, ("AIRGAP_DRYRUN", "0"), ("INGEST_TIMEOUT", "86400"))
    elapsed = time.monotonic() - started
    assert result.returncode == 1, result.stdout + result.stderr
    assert "ingest Job did not complete successfully" in result.stderr
    assert elapsed < 60, f"the launcher waited {elapsed:.0f}s for a Job that had already failed"
    assert not (tree / "dist" / "ingest-failed").exists()


@pytest.mark.parametrize(("cancel_signal", "cancel_stage", "read_only_dist"), [
    ("SIGTERM", "logs", ""), ("SIGINT", "pods", ""),
    # dist/ turns read-only under the run (a remount, a permission change), before the stop
    # (no stop record can be written) or as the stop lands (the record cannot be removed):
    # the stop still ends the launcher and its observers as usual.
    pytest.param("SIGTERM", "logs", "wait", id="SIGTERM-logs-dist-read-only-before-the-stop"),
    pytest.param("SIGTERM", "logs", "stop", id="SIGTERM-logs-dist-read-only-at-the-stop"),
])
def test_ingest_cancellation_reaps_local_observers(ingest_tree, cancel_signal, cancel_stage, read_only_dist):
    import os
    import signal
    import subprocess
    import time
    from pathlib import Path

    tree, _ = ingest_tree
    write_stub(tree / "bin/kubectl", """#!/usr/bin/env python3
import os,signal,sys,time
from pathlib import Path
a=sys.argv[1:]
with open('operations', 'a') as f: f.write(' '.join(a)+'\\n')
if 'pvc' in a:
 print('persistentvolumeclaim/ingest-work')
elif '--for=condition=failed' in a:
 time.sleep(60)
elif 'wait' in a or os.environ['CANCEL_STAGE'] in a:
 name='wait' if 'wait' in a else 'observer'
 if name=='wait' and os.environ['READ_ONLY_DIST']=='wait':
  os.chmod('dist', 0o555)
 if os.environ['READ_ONLY_DIST']=='stop':
  def stopped(*_):
   os.chmod('dist', 0o555)
   os._exit(143)
  signal.signal(signal.SIGTERM, stopped)
 # Publish the pid atomically: the test reads the file as soon as it exists.
 Path(name+'-pid.tmp').write_text(str(os.getpid()))
 os.replace(name+'-pid.tmp', name+'-pid')
 time.sleep(60)
elif 'pods' in a:
 print('ingest-first Running')
""")

    def start(script, env, cwd):
        return subprocess.Popen(["sh", str(script)], env=env, cwd=cwd,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, start_new_session=True)

    # Repeat to prove no stale process/output handle blocks the next invocation.
    for _ in range(2):
        for name in ("wait-pid", "observer-pid"):
            (tree / name).unlink(missing_ok=True)
        proc = _run_ingest(ingest_tree, ('AIRGAP_DRYRUN', '0'), ('CANCEL_STAGE', cancel_stage),
                           ('READ_ONLY_DIST', read_only_dist), runner=start)
        try:
            deadline = time.monotonic() + 10
            while not all((tree / name).exists() for name in ("wait-pid", "observer-pid")):
                if proc.poll() is not None:
                    pytest.fail(f"launcher exited before observers started: {proc.communicate()}")
                assert time.monotonic() < deadline, "observers did not start"
                time.sleep(.02)
            children = [int((tree / name).read_text()) for name in ("wait-pid", "observer-pid")]
            operations = (tree / "operations").read_text()
            proc.send_signal(getattr(signal, cancel_signal))
            proc.wait(timeout=5)
            assert session_processes(proc.pid) == [], f"an observer outlived the launcher (exit {proc.returncode})"
            _, stderr = proc.communicate(timeout=5)
            assert proc.returncode == (143 if cancel_signal == "SIGTERM" else 130), stderr
            assert "job/ingest in namespace test-ns may still be running" in stderr
            assert (tree / "operations").read_text() == operations
            for pid in children:
                assert not Path(f"/proc/{pid}").exists(), f"owned observer {pid} survived"
        finally:
            # Kill the group even when an assertion fails, so a regression leaks no children.
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate(timeout=5)
            if read_only_dist:
                (tree / "dist").chmod(0o755)


def test_an_ingest_whose_dist_turns_read_only_still_ends_with_the_job(ingest_tree):
    """dist/ turns read-only while the Job runs (a remount, a permission change); the Job
    completes: the launcher still exits 0 and leaves no observer behind."""
    import os
    import signal

    tree, _ = ingest_tree
    write_stub(tree / "bin/kubectl", f"""#!/bin/sh
case "$*" in
  *"get pvc ingest-work"*) echo persistentvolumeclaim/ingest-work ;;
  *--for=condition=complete*) chmod 555 "{tree / 'dist'}" ;;
  *--for=condition=failed*) exec sleep 60 ;;
esac
exit 0
""")

    def start(script, env, cwd):
        return subprocess.Popen(["sh", str(script)], env=env, cwd=cwd, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, start_new_session=True)

    proc = _run_ingest(ingest_tree, ("AIRGAP_DRYRUN", "0"), runner=start)
    try:
        proc.wait(timeout=15)
        assert session_processes(proc.pid) == [], f"an observer outlived the launcher (exit {proc.returncode})"
        _, stderr = proc.communicate(timeout=5)
        assert proc.returncode == 0, stderr
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate(timeout=5)
        (tree / "dist").chmod(0o755)


@pytest.mark.parametrize("variable", ["STOP_MARKER", "OSJ_STOP_RECORD"])
def test_an_inherited_variable_never_stands_in_for_the_stop_record(ingest_tree, variable):
    """The launcher names its stop record itself: a variable in its environment that names
    an existing file is not read as a stop, and the file is left alone."""
    tree, _ = ingest_tree
    foreign = tree / "dist" / "foreign-stop"
    foreign.parent.mkdir(exist_ok=True)
    foreign.write_text("not the launcher's\n")
    result = _run_ingest(ingest_tree, ("AIRGAP_DRYRUN", "0"), (variable, "dist/foreign-stop"))
    assert result.returncode == 0, result.stderr
    assert "observer cancelled" not in result.stderr
    assert foreign.read_text() == "not the launcher's\n"


@fork_window_proof
def test_ingest_ends_when_the_stop_reaches_a_child_before_its_own_code(ingest_tree):
    """The Job completes at once; the log observer (and the failed-Job probe's client)
    take the launcher's stop before their first command. The launcher still exits 0
    within seconds and leaves no process behind. A run usually takes under a second; a stop
    that lands just before a held child starts its hold leaves that hold to run out (5 s,
    helpers_airgap.HOLD_NEW_CHILD_C), so a run can take about 5.3 s, and the 15 s bound
    allows for that."""
    import os
    import signal
    import time

    tree, _ = ingest_tree
    preload = hold_preload(tree)
    proof = tree / "hold-proof"
    write_stub(tree / "bin/kubectl", """#!/bin/sh
case "$*" in
  *"get pvc ingest-work"*) echo persistentvolumeclaim/ingest-work ;;
  *"wait --for=condition=failed"*) exec sleep 60 ;;
esac
exit 0
""")

    def start(script, env, cwd):
        env = {**env, "LD_PRELOAD": str(preload), "HOLD_AFTER_TRAP": "1", "HOLD_PROOF": str(proof)}
        return subprocess.Popen(["sh", str(script)], env=env, cwd=cwd, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, start_new_session=True)

    proc = _run_ingest(ingest_tree, ("AIRGAP_DRYRUN", "0"), runner=start)
    try:
        started = time.monotonic()
        try:
            _, stderr = proc.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            pytest.fail(f"launcher still running 15 s after the Job completed: {session_processes(proc.pid)}")
        assert proc.returncode == 0, stderr
        assert time.monotonic() - started < 15
        assert session_processes(proc.pid) == [], "a child outlived the launcher"
        assert proof.exists(), "no stop reached a held child: the window was not placed"
        assert not list((tree / "dist").glob("*-stopping.*")), "the stop record outlived the launcher"
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate(timeout=5)

# --- a ResourceQuota refusal stops the wait instead of the timeout --

QUOTA_STUB = """#!/usr/bin/env python3
import os,signal,sys,time
from pathlib import Path
a=sys.argv[1:]
with open('operations', 'a') as f: f.write(' '.join(a)+'\\n')
if 'pvc' in a:
 print('persistentvolumeclaim/ingest-work')
elif 'wait' in a and '--for=delete' in a:
 pass
elif 'wait' in a and '--for=condition=failed' in a:
 time.sleep(60)
elif 'delete' in a:
 # The pre-apply replacement runs before the wait; only a later delete is the refusal cleanup.
 if Path('wait-pid').exists():
  if os.environ.get('REFUSAL_DELETE_FAILS') == 'true': sys.exit(1)
  if os.environ.get('REFUSAL_DELETE_SECONDS'):
   Path('delete-pid.tmp').write_text(str(os.getpid()))
   os.replace('delete-pid.tmp', 'delete-pid')
   time.sleep(float(os.environ['REFUSAL_DELETE_SECONDS']))
elif 'events' in a and '--field-selector' in a:
 Path('events-checked').touch()
 if os.environ.get('EVENTS_FAIL') == 'true': sys.exit(1)
 selector=a[a.index('--field-selector')+1]
 if selector == 'involvedObject.uid=' + os.environ['EVENT_UID'] + ',reason=FailedCreate':
  print(os.environ['EVENT_MESSAGE'])
elif 'job' in a and any('metadata.uid' in x for x in a):
 print(os.environ['JOB_UID'], end='')
elif 'pods' in a and 'batch.kubernetes.io/controller-uid=' + os.environ['JOB_UID'] in a:
 Path('pods-checked').touch()
 print(os.environ.get('POD_LIST', ''), end='')
elif 'job' in a and any('status.active' in x for x in a):
 Path('status-checked').touch()
 status=os.environ['JOB_STATUS']
 if not any('uncountedTerminatedPods' in x for x in a): status=status.split('{')[0]
 print(status, end='')
elif 'wait' in a:
 Path('wait-pid').write_text(str(os.getpid()))
 deadline=time.monotonic()+float(os.environ['WAIT_SECONDS'])
 while time.monotonic() < deadline:
  if os.environ.get('WAIT_FOR') and Path(os.environ['WAIT_FOR']).exists():
   time.sleep(.3)
   sys.exit(0)
  time.sleep(.02)
 sys.exit(1)
"""

# Sentinel figures and quota name: the event text must never reach the output.
QUOTA_EVENT = ('Error creating: pods "ingest-7q2xk" is forbidden: exceeded quota: sentinel-quota-name, '
               'requested: {requested}, used: limits.cpu=5551,limits.memory=5552Gi, '
               'limited: limits.cpu=12341,limits.memory=12342Gi')


QUOTA_JOB_UID = "0b5e3c1a-0000-4000-8000-000000000001"


def _quota_env(**overrides):
    env = {'AIRGAP_DRYRUN': '0', 'INGEST_TIMEOUT': '3600', 'JOB_UID': QUOTA_JOB_UID, 'EVENT_UID': QUOTA_JOB_UID,
           'JOB_STATUS': '   {}', 'WAIT_SECONDS': '60', 'WAIT_FOR': '',
           'EVENT_MESSAGE': QUOTA_EVENT.format(requested='limits.cpu=7771,limits.memory=7772Gi')}
    env.update(overrides)
    return tuple(env.items())


@pytest.mark.parametrize(("requested", "keys", "other"), [
    pytest.param('limits.cpu=7771,limits.memory=7772Gi', ['INGEST_CPU_LIMIT', 'INGEST_MEMORY_LIMIT'], False,
                 id='limits'),
    pytest.param('requests.cpu=7771', ['INGEST_CPU_REQUEST'], False, id='cpu-request'),
    pytest.param('memory=7772Gi', ['INGEST_MEMORY_REQUEST'], False, id='bare-memory-is-request'),
    pytest.param('pods=7773', [], True, id='unsized-resource'),
    pytest.param(None, [], True, id='failed-quota-unset-resource'),
])
def test_ingest_quota_refusal_fails_fast_with_fixed_message(ingest_tree, requested, keys, other):
    import time
    from pathlib import Path

    tree, _ = ingest_tree
    write_stub(tree / "bin/kubectl", QUOTA_STUB)
    started = time.monotonic()
    message = (QUOTA_EVENT.format(requested=requested) if requested else
               'Error creating: pods "ingest-7q2xk" is forbidden: failed quota: sentinel-quota-name: '
               'must specify requests.ephemeral-storage')
    result = _run_ingest(ingest_tree, *_quota_env(EVENT_MESSAGE=message))
    elapsed = time.monotonic() - started
    output = result.stdout + result.stderr
    assert result.returncode == 1, output
    assert elapsed < 30, f"quota refusal waited {elapsed:.0f}s"
    assert "ResourceQuota refused the ingest Job's pod" in result.stderr
    named = re.findall(r"lower ([A-Z_, ]+) in airgap\.env", result.stderr)
    assert [k.strip() for k in named[0].split(",")] == keys if keys else not named
    labels = {'INGEST_CPU_REQUEST': 'CPU requests', 'INGEST_MEMORY_REQUEST': 'memory requests',
              'INGEST_CPU_LIMIT': 'CPU limits', 'INGEST_MEMORY_LIMIT': 'memory limits'}
    for key in keys:
        assert labels[key] in result.stderr
    assert ("quota resource the INGEST_* sizing keys do not set" in result.stderr) is other
    assert "the refused ingest Job was removed; rerun airgap:ingest" in result.stderr
    for sentinel in ("sentinel-quota-name", "7771", "7772", "7773", "5551", "12341", "ingest-7q2xk"):
        assert sentinel not in output
    assert "did not complete successfully" not in result.stderr
    operations = (tree / "operations").read_text()
    assert "--sort-by=.lastTimestamp" not in operations  # no unscoped events dump
    deletes = [line for line in operations.splitlines() if "delete job ingest" in line]
    assert len(deletes) == 1  # the pre-apply replacement
    # The refused Job is deleted only under its own uid (another Job named
    # ingest is never removed), foreground, with the API request bounded.
    refused = [line for line in operations.splitlines() if line.startswith("delete --raw ")]
    assert refused == [("delete --raw /apis/batch/v1/namespaces/test-ns/jobs/ingest "
                        "-f dist/ingest-delete-options.json --request-timeout=30s")]
    options = json.loads((tree / "dist" / "ingest-delete-options.json").read_text())
    assert options == {"kind": "DeleteOptions", "apiVersion": "v1", "propagationPolicy": "Foreground",
                       "preconditions": {"uid": QUOTA_JOB_UID}}
    assert any(line.startswith("-n test-ns wait --for=delete job/ingest --timeout=300s") for line in
               operations.splitlines())
    pid = int((tree / "wait-pid").read_text())
    assert not Path(f"/proc/{pid}").exists(), f"owned wait child {pid} survived"
    assert not (tree / "dist" / "ingest-quota-refused").exists()


@pytest.mark.parametrize("case", [
    pytest.param({'EVENT_UID': 'uid-old', 'WAIT_FOR': 'events-checked'}, id='stale-event-of-replaced-job'),
    pytest.param({'JOB_STATUS': '1   {}', 'WAIT_FOR': 'status-checked'}, id='pod-created-after-refusal'),
    # The Job's counters lag: a pod exists before .status.active counts it.
    pytest.param({'POD_LIST': 'pod/ingest-7q2xk', 'WAIT_FOR': 'pods-checked'}, id='pod-listed-before-counters'),
    # A finished pod waits in uncountedTerminatedPods before succeeded/failed rise.
    pytest.param({'JOB_STATUS': '   {"succeeded":["uid-pod"]}', 'WAIT_FOR': 'status-checked'},
                 id='pod-uncounted-after-finishing'),
    pytest.param({'EVENTS_FAIL': 'true', 'WAIT_FOR': 'events-checked'}, id='events-unreadable'),
])
def test_ingest_quota_check_never_stops_a_progressing_job(ingest_tree, case):
    """Only a refusal of this run's Job, before any pod, ends the wait."""
    tree, _ = ingest_tree
    write_stub(tree / "bin/kubectl", QUOTA_STUB)
    result = _run_ingest(ingest_tree, *_quota_env(WAIT_SECONDS='15', **case))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "ResourceQuota" not in result.stderr
    assert (tree / case['WAIT_FOR']).exists()
    operations = (tree / "operations").read_text().splitlines()
    assert sum("delete job ingest" in line for line in operations) == 1  # pre-apply replacement only
    assert not any(line.startswith("delete --raw ") for line in operations)


def test_ingest_quota_refusal_delete_failure_still_fails_with_instruction(ingest_tree):
    tree, _ = ingest_tree
    write_stub(tree / "bin/kubectl", QUOTA_STUB)
    result = _run_ingest(ingest_tree, *_quota_env(REFUSAL_DELETE_FAILS='true'))
    assert result.returncode == 1, result.stdout + result.stderr
    assert "ResourceQuota refused the ingest Job's pod" in result.stderr
    assert "could not remove the refused ingest Job; delete it with: kubectl -n test-ns delete job ingest" in result.stderr
    assert "was removed" not in result.stderr


@pytest.mark.parametrize(("cancel_signal", "to_group", "exit_code"), [("SIGTERM", False, 143), ("SIGINT", True, 130)])
def test_ingest_refused_job_delete_stays_interruptible(ingest_tree, cancel_signal, to_group, exit_code):
    """The observers' cleanup ignores TERM/INT; the delete must not."""
    import os
    import signal
    import subprocess
    import time
    from pathlib import Path

    tree, _ = ingest_tree
    write_stub(tree / "bin/kubectl", QUOTA_STUB)

    def start(script, env, cwd):
        return subprocess.Popen(["sh", str(script)], env=env, cwd=cwd, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, start_new_session=True)

    proc = _run_ingest(ingest_tree, *_quota_env(REFUSAL_DELETE_SECONDS='60'), runner=start)
    try:
        deadline = time.monotonic() + 20
        while not (tree / "delete-pid").exists():
            if proc.poll() is not None:
                pytest.fail(f"launcher exited before the delete started: {proc.communicate()}")
            assert time.monotonic() < deadline, "refused-Job delete did not start"
            time.sleep(.02)
        delete_pid = int((tree / "delete-pid").read_text())
        sent = time.monotonic()
        if to_group:
            os.killpg(proc.pid, getattr(signal, cancel_signal))
        else:
            proc.send_signal(getattr(signal, cancel_signal))
        _, stderr = proc.communicate(timeout=10)
        assert time.monotonic() - sent < 5
        assert proc.returncode == exit_code, stderr
        assert "delete it with: kubectl -n test-ns delete job ingest" in stderr
        assert "was removed" not in stderr
        assert not Path(f"/proc/{delete_pid}").exists(), f"delete child {delete_pid} survived"
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate(timeout=5)


def test_ingest_quota_check_is_off_without_the_job_uid(ingest_tree):
    tree, _ = ingest_tree
    write_stub(tree / "bin/kubectl", QUOTA_STUB)
    result = _run_ingest(ingest_tree, *_quota_env(JOB_UID='', WAIT_SECONDS='1'))
    # The wait alone decides: here it times out and the old failure path runs.
    assert result.returncode == 1
    assert "did not complete successfully" in result.stderr
    operations = (tree / "operations").read_text()
    assert " events --field-selector" not in operations
    # A timeout may leave a running ingest: the generic failure path never deletes.
    assert sum("delete job ingest" in line for line in operations.splitlines()) == 1
    assert "delete --raw" not in operations


@pytest.mark.parametrize("extra_env,exit_code,messages", [
    pytest.param({'EMBED_MODEL_REVISION': '  '}, None, ('EMBED_MODEL_REVISION must be a non-blank',),
                 id='ingest_whitespace_embed_revision_fails_closed'),
    pytest.param({'INGEST_ALIAS_PUBLISH': 'false'}, None, ('in-place ingest was retired',),
                 id='ingest_retired_in_place_switch_fails_closed'),
    pytest.param({'INGEST_ALIAS_PUBLISH': 'true', 'INGEST_RETIRE_DOCS': 'SA22-0000-00@'}, None, ("empty side of '@'",),
                 id='ingest_retire_docs_empty_side_fails_closed'),
    pytest.param({'INGEST_ALIAS_PUBLISH': 'true', 'INGEST_RETIRE_DOCS': 'SA22-0000-00"bad'}, None, ('malformed INGEST_RETIRE_DOCS',),
                 id='ingest_malformed_retire_docs_fails_closed'),
    pytest.param({'INGEST_REINGEST': 'maybe'}, None, ('must be true/false',),
                 id='ingest_invalid_maintenance_bool_fails_closed'),
    pytest.param({'STORAGE_CLASS': 'nfs-storage-class'}, 1, ('looks like NFS',),
                 id='ingest_refuses_nfs_storage'),
    pytest.param({'CORPUS_PVC': ''}, 1, ('required variables unset: CORPUS_PVC',),
                 id='ingest_missing_corpus_pvc_fails_closed'),
    pytest.param({'GATEWAY_API_KEY_SECRET': 'Bad_Name!'}, 1, ('GATEWAY_API_KEY_SECRET must be a DNS-subdomain name',),
                 id='ingest_gateway_secret_bad_name_fails_closed'),
])
def test_invalid_configuration_fails_closed(ingest_tree, extra_env, exit_code, messages):
    result = _run_ingest(ingest_tree, *extra_env.items())
    assert result.returncode != 0 if exit_code is None else result.returncode == exit_code, result.stderr
    for message in messages:
        assert message in result.stderr


# ------------------------------------------------------- Qdrant least privilege

def _ingest_qdrant_block(rendered):
    lines = rendered.splitlines()
    start = next(i for i, l in enumerate(lines) if "- name: QDRANT_API_KEY" in l)
    return "\n".join(lines[start : start + 5])


@pytest.mark.parametrize("copresent", [False, True], ids=["readonly-only", "copresent-readonly"])
def test_ingest_qdrant_readonly_key_fails_closed(ingest_tree, copresent):
    """Ingest owns corpus mutation: a render wiring the read-only key must stop
    the run, and a co-present read-only key must not hide behind api-key."""
    tmp_path, _ = ingest_tree
    stub = (tmp_path / "charts/mainframe-rag/templates/ingest-job.yaml")
    text = stub.read_text()
    if not copresent:
        stub.write_text("\n".join(
            l.replace("key: api-key", "key: read-only-api-key") if l.strip() == "key: api-key" else l
            for l in text.splitlines()) + "\n")
        needle = "key api-key"
    else:
        anchor = "                  key: api-key\n"
        assert anchor in text
        stub.write_text(text.replace(anchor, anchor + (
            "            - name: QDRANT_READ_API_KEY\n"
            "              valueFrom:\n"
            "                secretKeyRef:\n"
            "                  key: read-only-api-key\n"
            "                  name: qdrant-apikey\n")))
        needle = "read-only"
    r = _run_ingest(ingest_tree)
    assert r.returncode != 0
    assert needle in r.stderr


def test_ingest_retire_docs_rendered_with_alias_publish(ingest_tree):
    r = _run_ingest(
        ingest_tree,
        ("INGEST_ALIAS_PUBLISH", "true"),
        ("INGEST_REINGEST", "true"),
        ("INGEST_RETIRE_DOCS", "SA22-0000-00,\nSA22-7777-01@rev-1"),
    )
    assert r.returncode == 0, r.stderr
    rendered = (ingest_tree[0] / "dist" / "ingest-rendered.yaml").read_text()
    assert "--reingest" in rendered_container(rendered, "ingest")["args"]
    assert rendered_container(rendered, "ingest")["args"][-4:-2] == ["--retire-doc", "SA22-0000-00"]
    assert rendered_container(rendered, "ingest")["args"][-2:] == ["--retire-doc", "SA22-7777-01@rev-1"]
    assert "INGEST_ALIAS_PUBLISH" not in rendered_env(rendered, "ingest")
    assert_no_placeholders(rendered)


@pytest.mark.parametrize("with_retire", [True, False])
def test_ingest_authorize_from_catalog_renders_only_with_retire_docs(ingest_tree, with_retire):
    """Mapped end to end into the production Job; without INGEST_RETIRE_DOCS it refuses
    before rendering."""
    extra = [("INGEST_ALIAS_PUBLISH", "true"), ("INGEST_AUTHORIZE_FROM_CATALOG", "true")]
    if with_retire:
        extra.append(("INGEST_RETIRE_DOCS", "SA22-0000-00@ibm|zos|2.5|abc"))
    r = _run_ingest(ingest_tree, *extra)
    if not with_retire:
        assert r.returncode != 0
        assert "INGEST_AUTHORIZE_FROM_CATALOG requires INGEST_RETIRE_DOCS" in r.stderr
        return
    assert r.returncode == 0, r.stderr
    rendered = (ingest_tree[0] / "dist" / "ingest-rendered.yaml").read_text()
    assert rendered_container(rendered, "ingest")["args"][-3:] == [
        "--retire-doc", "SA22-0000-00@ibm|zos|2.5|abc", "--authorize-from-catalog",
    ]
    assert_no_placeholders(rendered)


@pytest.mark.parametrize("with_retire", [True, False])
def test_ingest_authorize_from_catalog_from_airgap_env_file_only(ingest_tree, with_retire):
    """Set only in airgap.env (not exported), it still reaches map_values.py."""
    tmp_path, _ = ingest_tree
    lines = ["INGEST_AUTHORIZE_FROM_CATALOG=true"]
    if with_retire:
        lines.append("INGEST_RETIRE_DOCS='SA22-0000-00@ibm|zos|2.5|abc'")
    env_file = tmp_path / "site.env"
    env_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    r = _run_ingest(ingest_tree, ("AIRGAP_ENV", str(env_file)))
    if not with_retire:
        assert r.returncode != 0
        assert "INGEST_AUTHORIZE_FROM_CATALOG requires INGEST_RETIRE_DOCS" in r.stderr
        return
    assert r.returncode == 0, r.stderr
    rendered = (tmp_path / "dist" / "ingest-rendered.yaml").read_text()
    assert rendered_container(rendered, "ingest")["args"][-3:] == [
        "--retire-doc", "SA22-0000-00@ibm|zos|2.5|abc", "--authorize-from-catalog",
    ]
    assert_no_placeholders(rendered)


def test_ingest_retire_docs_preserves_interior_spaces_in_product_label(ingest_tree):
    """Interior spaces survive word splitting; per-entry outer whitespace is stripped;
    the args validate against retirement planning."""
    import yaml

    from mainframe_rag.ingest.identity import source_rev_key
    from mainframe_rag.ingest.inventory import InventoryRecord
    from mainframe_rag.ingest.publish import plan_approved_removals

    rev = source_rev_key("IBM", "z/OS communications server", "3.1", "a" * 64)
    assert "z/os communications server" in rev

    retire_input = f"  SA23-1380-09@{rev}  ,  SA22-0000-00  "
    r = _run_ingest(ingest_tree, ('INGEST_ALIAS_PUBLISH', 'true'), ('INGEST_RETIRE_DOCS', retire_input))
    assert r.returncode == 0, r.stderr
    rendered = (ingest_tree[0] / "dist" / "ingest-rendered.yaml").read_text()
    assert_no_placeholders(rendered)

    parsed = yaml.safe_load(rendered)
    container = parsed["spec"]["template"]["spec"]["containers"][0]
    args = container["args"]

    retire_args = [args[i + 1] for i, arg in enumerate(args) if arg == '--retire-doc' and i + 1 < len(args)]
    assert retire_args == [f"SA23-1380-09@{rev}", "SA22-0000-00"]

    # The backend retirement planner accepts exactly the parsed args.
    inv = {
        "/corpus/doc1.pdf": InventoryRecord(
            path="/corpus/doc1.pdf",
            sha256="a" * 64,
            rules_version="r" * 16,
            status="upserted",
            chunks=1,
            doc_id="SA23-1380-09",
            source_rev=rev,
        ),
        "/corpus/doc2.pdf": InventoryRecord(
            path="/corpus/doc2.pdf",
            sha256="b" * 64,
            rules_version="r" * 16,
            status="upserted",
            chunks=1,
            doc_id="SA22-0000-00",
            source_rev="rev2",
        ),
    }
    plan, retired = plan_approved_removals(tuple(retire_args), inv)
    assert retired == frozenset({"SA23-1380-09", "SA22-0000-00"})
    assert plan["SA23-1380-09"]["revs"] == {rev}
    assert plan["SA22-0000-00"]["whole"] is True


def test_ingest_collection_policy_absent_fails_closed(ingest_tree):
    """No preset and no explicit selection: refuse before rendering, never a silent 1/1/1 downgrade."""
    r = _run_ingest(ingest_tree, policy=None)
    assert r.returncode == 1
    assert "collection distribution policy is incomplete" in r.stderr
    assert "1/1/1" in r.stderr


def test_ingest_collection_policy_preset_supplies_production_tuple(ingest_tree):
    """The checked-in preset is the lowest-precedence default: an unset
    operator selection renders the production 6/3/2 tuple."""
    _copy_collection_preset(ingest_tree)
    r = _run_ingest(ingest_tree, policy=None)
    assert r.returncode == 0, r.stderr
    rendered = (ingest_tree[0] / "dist" / "ingest-rendered.yaml").read_text()
    assert re.search(r'(?m)^\s*- name: QDRANT_SHARD_NUMBER\n\s*value: "6"$', rendered)
    assert re.search(r'(?m)^\s*- name: QDRANT_REPLICATION_FACTOR\n\s*value: "3"$', rendered)
    assert re.search('(?m)^\\s*- name: QDRANT_WRITE_CONSISTENCY_FACTOR\\n\\s*value: "2"$', rendered)
    assert_no_placeholders(rendered)


def test_ingest_collection_policy_precedence_caller_over_file_over_preset(ingest_tree):
    _copy_collection_preset(ingest_tree)
    env_file = ingest_tree[0] / "policy.env"
    env_file.write_text(
        "QDRANT_SHARD_NUMBER=2\n"
        "QDRANT_REPLICATION_FACTOR=2\n"
        "QDRANT_WRITE_CONSISTENCY_FACTOR=1\n"
    )
    r = _run_ingest(ingest_tree, ('AIRGAP_ENV', str(env_file)), policy=None)
    assert r.returncode == 0, r.stderr
    rendered = (ingest_tree[0] / "dist" / "ingest-rendered.yaml").read_text()
    assert re.search(r'(?m)^\s*- name: QDRANT_SHARD_NUMBER\n\s*value: "2"$', rendered)
    assert re.search(r'(?m)^\s*- name: QDRANT_REPLICATION_FACTOR\n\s*value: "2"$', rendered)
    assert re.search('(?m)^\\s*- name: QDRANT_WRITE_CONSISTENCY_FACTOR\\n\\s*value: "1"$', rendered)
    # An explicit caller selection beats both the file and the preset.
    r = _run_ingest(ingest_tree, ("AIRGAP_ENV", str(env_file)), policy=("6", "3", "2"))
    assert r.returncode == 0, r.stderr
    rendered = (ingest_tree[0] / "dist" / "ingest-rendered.yaml").read_text()
    assert re.search(r'(?m)^\s*- name: QDRANT_SHARD_NUMBER\n\s*value: "6"$', rendered)
    assert re.search(r'(?m)^\s*- name: QDRANT_REPLICATION_FACTOR\n\s*value: "3"$', rendered)
    assert re.search('(?m)^\\s*- name: QDRANT_WRITE_CONSISTENCY_FACTOR\\n\\s*value: "2"$', rendered)


def test_ingest_collection_policy_invalid_fails_closed(ingest_tree):
    for bad in ("two", "0", "-1", "1.5", "2x"):
        r = _run_ingest(ingest_tree, ("QDRANT_REPLICATION_FACTOR", bad))
        assert r.returncode != 0, bad
        assert "QDRANT_REPLICATION_FACTOR" in r.stderr, bad


def test_production_preset_is_the_owner_decision():
    """The checked-in preset is the owner decision (6 shards / RF 3 / W 2),
    not an inferred default. Local lanes override it explicitly."""
    from tests.helpers_airgap import REPO as repo

    text = (repo / "scripts" / "airgap" / "collection-policy.env").read_text()
    for line in (
        "QDRANT_SHARD_NUMBER=6",
        "QDRANT_REPLICATION_FACTOR=3",
        "QDRANT_WRITE_CONSISTENCY_FACTOR=2",
    ):
        assert line in text.splitlines()


def test_ingest_follows_the_agent_tracing_decision(ingest_tree):
    # The Job follows the agent's tracing decision (bundled OpenObserve unless an
    # endpoint is given); the retired JAEGER_ENABLED switch is refused.
    r = _run_ingest(ingest_tree)
    assert r.returncode == 0, r.stderr
    rendered = (ingest_tree[0] / "dist" / "ingest-rendered.yaml").read_text()
    assert rendered_env(rendered, "ingest")["OTEL_EXPORTER_OTLP_ENDPOINT"] == "http://openobserve:5080/api/default"
    r = _run_ingest(ingest_tree, ("OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector.platform:4318"))
    assert r.returncode == 0, r.stderr
    rendered = (ingest_tree[0] / "dist" / "ingest-rendered.yaml").read_text()
    assert rendered_env(rendered, "ingest")["OTEL_EXPORTER_OTLP_ENDPOINT"] == "http://collector.platform:4318"


def test_ingest_pull_secret_wired_when_set(ingest_tree):
    r = _run_ingest(ingest_tree, ("PULL_SECRET", "custom-registry-secret"))
    assert r.returncode == 0, r.stderr
    rendered = (ingest_tree[0] / "dist" / "ingest-rendered.yaml").read_text()
    assert "name: custom-registry-secret" in rendered
    # The wired item must stay inside the pod-spec mapping: a fixed-indent insert
    # escapes it and kubectl rejects the manifest ("did not find expected key").
    assert_pull_secret_wired(rendered, "custom-registry-secret")


def test_ingest_cli_corpus_pvc_beats_env_file(ingest_tree):
    env_file = ingest_tree[0] / "case.env"
    env_file.write_text("CORPUS_PVC=file-pvc-should-lose\n")
    r = _run_ingest(ingest_tree, ("AIRGAP_ENV", str(env_file)))
    assert r.returncode == 0, r.stderr
    rendered = (ingest_tree[0] / "dist" / "ingest-rendered.yaml").read_text()
    assert "claimName: my-manuals-pvc" in rendered
    assert "file-pvc-should-lose" not in rendered


def test_ingest_gateway_keys_wired_when_secret_set(ingest_tree):
    import re

    r = _run_ingest(ingest_tree, ("GATEWAY_API_KEY_SECRET", "gateway-api-keys"))
    assert r.returncode == 0, r.stderr
    rendered = (ingest_tree[0] / "dist" / "ingest-rendered.yaml").read_text()
    for env_name, data_key in (
        ("EMBED_API_KEY", "embed-api-key"),
        ("CONTEXT_LLM_API_KEY", "context-llm-api-key"),
    ):
        assert rendered_env(rendered, "ingest")[env_name] == {
            "secretKeyRef": {"key": data_key, "name": "gateway-api-keys"}
        }
    # The ingest Job never touches the reasoning/rerank legs (anchored:
    # CONTEXT_LLM_API_KEY contains LLM_API_KEY as a substring).
    assert not re.search(r"^- name: LLM_API_KEY$", rendered, re.MULTILINE)
    assert "RERANK_API_KEY" not in rendered
    assert "__GATEWAY_API_KEY_SECRET__" not in rendered
    assert_no_placeholders(rendered)
    assert "Gateway keys wired" in r.stdout


@pytest.mark.parametrize(("override", "via_task"), [(False, False), (True, True)])
def test_ingest_direct_peers_roundtrip_and_precedence(ingest_tree, override, via_task):
    file_peers = "http://peer-0:6333, http://peer-1:6333,\n\thttp://peer-2:6333"
    caller_peers = " http://override-0:6333 ,\thttp://override-1:6333,http://override-2:6333 "
    env_file = ingest_tree[0] / "peers.env"
    env_file.write_text("QDRANT_PEER_URLS='" + file_peers + "'\n")
    extra = [("AIRGAP_ENV", str(env_file)), ("INGEST_ALIAS_PUBLISH", "true")]
    if override:
        extra.append(("QDRANT_PEER_URLS", caller_peers))
    runner = run_sh
    if via_task:
        shutil.copy(REPO / "Taskfile.yml", ingest_tree[0])
        shutil.copytree(REPO / "taskfiles", ingest_tree[0] / "taskfiles")

        def runner(script, env, cwd):
            cli = ["QDRANT_PEER_URLS=" + env.pop("QDRANT_PEER_URLS")] if override else []
            return subprocess.run(
                [str(REPO / ".tools/bin/task"), "airgap:ingest", *cli],
                env=env, cwd=cwd, text=True, capture_output=True, check=False,
            )

    result = _run_ingest(ingest_tree, *extra, policy=("6", "3", "2"), runner=runner)
    assert result.returncode == 0, result.stderr
    rendered = (ingest_tree[0] / "dist/ingest-rendered.yaml").read_text()
    assert rendered_env(rendered, 'ingest')['QDRANT_PEER_URLS'] == (caller_peers if override else file_peers)


def test_ingest_does_not_infer_direct_peers(ingest_tree):
    result = _run_ingest(ingest_tree, ("INGEST_ALIAS_PUBLISH", "true"), policy=("6", "3", "2"))
    assert result.returncode == 0, result.stderr
    rendered = (ingest_tree[0] / "dist/ingest-rendered.yaml").read_text()
    assert "QDRANT_PEER_URLS" not in rendered_env(rendered, "ingest")


@pytest.mark.parametrize("via_task", [True])
def test_shared_gateway_ingest_and_context_refs(ingest_tree, via_task):
    path = ingest_tree[0] / "gateway.env"
    path.write_text("GATEWAY_BASE_URL=https://file-gateway/v1\nGATEWAY_API_KEY_SECRET_KEY=file-key\n")
    runner = run_sh
    if via_task:
        shutil.copy(REPO / "Taskfile.yml", ingest_tree[0])
        shutil.copytree(REPO / "taskfiles", ingest_tree[0] / "taskfiles")

        def runner(script, env, cwd):
            cli = [f"{key}={env.pop(key)}" for key in ("GATEWAY_BASE_URL", "GATEWAY_API_KEY_SECRET_KEY")]
            env["GATEWAY_BASE_URL"] = "https://ambient-gateway/v1"
            return subprocess.run([str(REPO / ".tools/bin/task"), "airgap:ingest", *cli],
                                  env=env, cwd=cwd, text=True, capture_output=True, check=False)

    result = _run_ingest(ingest_tree, ("AIRGAP_ENV", str(path)), ("EMBED_BASE_URL", ""),
                         ("GATEWAY_BASE_URL", "https://sample-api/v1"),
                         ("GATEWAY_API_KEY_SECRET", "shared"), ("GATEWAY_API_KEY_SECRET_KEY", "api-key"),
                         ("EMBED_MODEL", "embedding-v1"), ("CONTEXTUAL_EMBED_ENABLED", "true"),
                         ("CONTEXT_LLM_MODEL", "fast"), runner=runner)
    assert result.returncode == 0, result.stderr
    rendered = (ingest_tree[0] / "dist/ingest-rendered.yaml").read_text()
    values = rendered_env(rendered, "ingest")
    assert values["EMBED_BASE_URL"] == "https://sample-api/v1"
    assert values["CONTEXT_LLM_BASE_URL"] == "https://sample-api/v1"
    assert values["EMBED_MODEL"] == "embedding-v1"
    assert values["CONTEXT_LLM_MODEL"] == "fast"
    entries = {entry["name"]: entry for entry in rendered_container(rendered, "ingest")["env"]}
    for key in ("EMBED_API_KEY", "CONTEXT_LLM_API_KEY"):
        assert entries[key]["valueFrom"]["secretKeyRef"] == {"name": "shared", "key": "api-key"}


# ------------------------------------------------- registry image identity

INGEST_REF = f"reg.internal:5000/qdrant-pdf-rag-ingest:{IMAGE_SHA}"
INGEST_CONFIG = "sha256:" + "c" * 64
INGEST_STUB_SKOPEO = r"""#!/bin/sh
printf 'skopeo %s\n' "$*" >> "$KC_LOG"
for a in "$@"; do case "$a" in docker://*) ref="${a#docker://}" ;; esac; done
f="$SKOPEO_REGISTRY/$(printf '%s' "$ref" | tr '/:@' '___').raw"
[ -f "$f" ] || { echo "manifest unknown" >&2; exit 1; }
cat "$f"
"""


def _release_ingest(tree, config=INGEST_CONFIG):
    """Packed MANIFEST + loaded registry; returns the registry manifest digest."""
    import hashlib
    import json

    tmp_path, _ = tree
    write_stub(tmp_path / "bin" / "skopeo", INGEST_STUB_SKOPEO)
    # A claimed release: signed MANIFEST chain and a resolvable checkout.
    write_signed_manifest(tmp_path / "dist", f"sha: {IMAGE_SHA}\ningest_config_digest: {INGEST_CONFIG}\n")
    write_git_identity_stub(tmp_path, IMAGE_SHA)
    raw = json.dumps({"config": {"digest": config}, "layers": [{"digest": "sha256:" + "e" * 64}]}).encode() + b"\n"
    reg = tmp_path / "registry"
    reg.mkdir(exist_ok=True)
    (reg / (INGEST_REF.replace("/", "_").replace(":", "_") + ".raw")).write_bytes(raw)
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _run_release_ingest(tree):
    return _run_ingest(tree, ('AIRGAP_DRYRUN', '0'), ('SKOPEO_REGISTRY', str(tree[0] / 'registry')))


def test_ingest_release_renders_job_image_by_verified_digest(ingest_tree):
    digest = _release_ingest(ingest_tree)
    r = _run_release_ingest(ingest_tree)
    assert r.returncode == 0, r.stderr
    rendered = (ingest_tree[0] / "dist" / "ingest-rendered.yaml").read_text()
    assert f"image: reg.internal:5000/qdrant-pdf-rag-ingest@{digest}" in rendered
    assert f"qdrant-pdf-rag-ingest:{IMAGE_SHA}" not in rendered.replace("value:", "")


@pytest.mark.parametrize(("damage", "needle"), [
    ("swapped", "is not the packed image"),
    ("missing", f"cannot read back registry image {INGEST_REF}"),
], ids=["swapped-tag", "missing-image"])
def test_ingest_registry_identity_refuses_before_any_cluster_call(ingest_tree, damage, needle):
    """A tag that is not the packed image, or an image the registry does not
    serve, refuses before any cluster call; a reload makes the next run pass."""
    if damage == "swapped":
        _release_ingest(ingest_tree, config="sha256:" + "f" * 64)
    else:
        _release_ingest(ingest_tree)
        (ingest_tree[0] / "registry" / (INGEST_REF.replace("/", "_").replace(":", "_") + ".raw")).unlink()
    r = _run_release_ingest(ingest_tree)
    assert r.returncode != 0
    assert needle in r.stderr
    assert not ingest_tree[1].exists() or "apply" not in ingest_tree[1].read_text().split()
    _release_ingest(ingest_tree)  # the registry now serves the packed image
    assert _run_release_ingest(ingest_tree).returncode == 0


OWUI_SEVEN_INPUTS = (
    ("OPENWEBUI_ENABLED", "true"), ("OPENWEBUI_SECRET", "owui-secrets"),
    ("OPENWEBUI_HOST", "docs.apps.example.internal"),
    ("OPENWEBUI_OIDC_PROVIDER_URL", "https://idp.example.internal/.well-known/openid-configuration"),
    ("OPENWEBUI_OIDC_CLIENT_ID", "docs-frontend"), ("OPENWEBUI_OIDC_ALLOWED_ROLES", "staff"),
    ("OPENWEBUI_OIDC_ADMIN_ROLES", "docs-admins"), ("OPENWEBUI_IDP_EGRESS_CIDRS", "10.20.0.0/24"),
)


def test_ingest_with_the_seven_openwebui_inputs_renders_only_the_job(ingest_tree):
    """A configured default-on site without ROUTE_DESTINATION_CA_FILE (deploy-only) still ingests."""
    r = _run_ingest(ingest_tree, *OWUI_SEVEN_INPUTS)
    assert r.returncode == 0, r.stderr
    assert "ROUTE_DESTINATION_CA_FILE" not in r.stderr
    rendered = (ingest_tree[0] / "dist" / "ingest-rendered.yaml").read_text()
    assert "claimName: my-manuals-pvc" in rendered and "rag-openwebui" not in rendered


# --- first-class ingest sizing ----------------------------------------------

INGEST_SIZING = {
    "INGEST_CPU_REQUEST": "750m", "INGEST_MEMORY_REQUEST": "3Gi",
    "INGEST_CPU_LIMIT": "3", "INGEST_MEMORY_LIMIT": "6Gi",
}


def _chart_ingest_resources():
    import yaml

    return yaml.safe_load((REPO / "charts/mainframe-rag/values.yaml").read_text())["ingest"]["resources"]


def test_ingest_sizing_defaults_and_keys_reach_the_rendered_job(ingest_tree):
    r = _run_ingest(ingest_tree)
    assert r.returncode == 0, r.stderr
    rendered = (ingest_tree[0] / "dist/ingest-rendered.yaml").read_text()
    assert rendered_container(rendered, "ingest")["resources"] == _chart_ingest_resources()
    r = _run_ingest(ingest_tree, *INGEST_SIZING.items())
    assert r.returncode == 0, r.stderr
    rendered = (ingest_tree[0] / "dist/ingest-rendered.yaml").read_text()
    assert rendered_container(rendered, "ingest")["resources"] == {
        "requests": {"cpu": "750m", "memory": "3Gi"}, "limits": {"cpu": "3", "memory": "6Gi"}}


def test_ingest_sizing_equals_what_the_resource_patch_produced(ingest_tree):
    """The keys replace INGEST_EXTRA_PATCH: same Job, byte for byte."""
    _use_patching_kubectl(ingest_tree)
    patch = _write_patch(ingest_tree, {"spec": {"template": {"spec": {"containers": [{
        "name": "ingest", "resources": {"requests": {"cpu": "750m", "memory": "3Gi"},
                                         "limits": {"cpu": "3", "memory": "6Gi"}}}]}}}})
    old = _run_ingest(ingest_tree, ("INGEST_EXTRA_PATCH", patch), ("CI_REHEARSAL", "1"))
    assert old.returncode == 0, old.stderr
    patched = rendered_container((ingest_tree[0] / "dist/ingest-rendered.yaml").read_text(), "ingest")
    new = _run_ingest(ingest_tree, *INGEST_SIZING.items())
    assert new.returncode == 0, new.stderr
    keyed = rendered_container((ingest_tree[0] / "dist/ingest-rendered.yaml").read_text(), "ingest")
    assert keyed == patched


@pytest.mark.parametrize("name,value", [
    ("INGEST_CPU_REQUEST", "lots"), ("INGEST_MEMORY_LIMIT", "500m"),
    ("INGEST_CPU_LIMIT", "2"), ("INGEST_MEMORY_REQUEST", "33Gi"),
])
def test_invalid_ingest_sizing_is_refused_before_any_cluster_call(ingest_tree, name, value):
    r = _run_ingest(ingest_tree, (name, value))
    assert r.returncode != 0
    assert name in r.stderr and value not in r.stderr
    assert not ingest_tree[1].exists(), "no kubectl call may precede the refusal"


def test_extra_patch_outside_ci_names_the_sizing_keys_to_use(ingest_tree):
    patch = _write_patch(ingest_tree, RESOURCE_PATCH)
    r = _run_ingest(ingest_tree, ("INGEST_EXTRA_PATCH", patch))
    assert r.returncode != 0
    assert "INGEST_EXTRA_PATCH is a CI-rehearsal override" in r.stderr
    for key in INGEST_SIZING:
        assert key in r.stderr, key


# --- Retired airgap.env keys ---


def test_ingest_refuses_a_d53595e_shaped_env_before_any_cluster_call(ingest_tree):
    from tests.helpers_airgap import D53595E_SHAPED_ENV, RETIRED_ENV_KEYS, retired_keys_listed

    env_file = ingest_tree[0] / "d53595e.env"
    env_file.write_text(D53595E_SHAPED_ENV)
    r = _run_ingest(ingest_tree, ("AIRGAP_ENV", str(env_file)))
    assert r.returncode != 0, r.stdout
    assert sorted(retired_keys_listed(r.stderr)) == sorted(RETIRED_ENV_KEYS), r.stderr
    assert "sentinel-" not in r.stdout + r.stderr
    log = ingest_tree[1]
    assert not log.exists() or log.read_text() == ""
    assert not ((ingest_tree[0]) / "dist").exists() or not list((ingest_tree[0] / "dist").glob("*rendered*"))


# --- a gap rehearsal's ingest never targets the live namespace ---------


def test_gap_rehearsal_ingest_refuses_the_live_namespace_before_any_cluster_write(ingest_tree):
    """A rehearsal airgap.env copied from the live one names the live namespace:
    refused before any apply so the candidate's data never reaches the live release."""
    tmp_path, kc_log = ingest_tree
    _release_ingest(ingest_tree)
    write_signed_manifest(tmp_path / "dist", f"sha: {IMAGE_SHA}\ningest_config_digest: {INGEST_CONFIG}\n",
                          origin="gap", key=gap_release_key())
    copy_gap_tools(tmp_path)
    (tmp_path / "airgap.env").write_text("NAMESPACE='test-ns'\n")
    installed_workspace(tmp_path, "NAMESPACE='test-ns'\nINTERNAL_REGISTRY='reg.live'\n")
    stage = (("NAMESPACE", ""), ("AIRGAP_DRYRUN", "0"), ("SKOPEO_REGISTRY", str(tmp_path / "registry")),
             ("SNEAKERNET_TRUSTED_PUB", str(release_anchor())),
             ("SNEAKERNET_GAP_TRUSTED_PUB", str(gap_release_anchor())),
             ("AIRGAP_UNVERIFIED_CHECKOUT", ""), ("CI_REHEARSAL", ""),
             ("GAP_REHEARSAL_INSTALLED_WORKSPACE", str(tmp_path / "installed")),
             ("GAP_REHEARSAL_KUBE_CONTEXT", "rehearsal-ctx"))
    refused = _run_ingest(ingest_tree, *stage)
    assert refused.returncode == 1
    assert "the rehearsal deploy would target the installed release's namespace" in refused.stderr
    calls = kc_log.read_text().splitlines() if kc_log.exists() else []
    assert set(calls) <= {"config", "current-context"}, "only the context lookup ran"
    assert not (tmp_path / "dist" / "ingest-rendered.yaml").exists()


def test_the_next_ingest_from_a_promoted_gap_workspace_needs_its_identity(ingest_tree):
    """Refused until the promotion is declared with that bundle's identity, then runs."""
    tmp_path, kc_log = ingest_tree
    _release_ingest(ingest_tree)
    write_signed_manifest(tmp_path / "dist", f"sha: {IMAGE_SHA}\ningest_config_digest: {INGEST_CONFIG}\n",
                          origin="gap", key=gap_release_key())
    anchors = (("AIRGAP_DRYRUN", "0"), ("SKOPEO_REGISTRY", str(tmp_path / "registry")),
               ("SNEAKERNET_TRUSTED_PUB", str(release_anchor())),
               ("SNEAKERNET_GAP_TRUSTED_PUB", str(gap_release_anchor())),
               ("AIRGAP_UNVERIFIED_CHECKOUT", ""), ("CI_REHEARSAL", ""))
    refused = _run_ingest(ingest_tree, *anchors)
    assert refused.returncode == 1
    assert "this checkout is a gap release (origin: gap)" in refused.stderr
    assert not kc_log.exists(), "no cluster call before the stage is known"
    ok = _run_ingest(ingest_tree, *anchors, ("GAP_PROMOTE_IDENTITY", release_identity(tmp_path / "dist")))
    assert ok.returncode == 0, ok.stderr
    assert "==> Gap release promotion: release identity" in ok.stdout
    assert (tmp_path / "dist" / "ingest-rendered.yaml").exists()
    # A declared ingest records no promotion (only a promotion deploy
    # that rolls out does), so the next undeclared ingest is still refused.
    assert not (tmp_path / "dist" / "gap-promotion.txt").exists()
    assert "recorded" not in ok.stdout
    (tmp_path / "dist" / "ingest-rendered.yaml").unlink()
    kc_log.unlink(missing_ok=True)
    still = _run_ingest(ingest_tree, *anchors)
    assert still.returncode == 1
    assert "this checkout is a gap release (origin: gap)" in still.stderr
    assert not kc_log.exists()
    # Once a promotion deploy has recorded it, the next ingest needs no export.
    record_gap_promotion(tmp_path, release_identity(tmp_path / "dist"), "test-ns", "reg.internal:5000")
    again = _run_ingest(ingest_tree, *anchors)
    assert again.returncode == 0, again.stderr
    assert "(recorded at promotion in dist/gap-promotion.txt)" in again.stdout
    assert (tmp_path / "dist" / "ingest-rendered.yaml").exists()


def test_ingest_render_opts_out_of_the_splunk_gateway(ingest_tree):
    """The Job render switches Open WebUI off, so the gateway goes off too; no gateway input is read."""
    r = _run_ingest(ingest_tree, ("SPLUNK_GATEWAY_ENABLED", "true"), ("SPLUNK_GATEWAY_SECRET", "splunk-gw"))
    assert r.returncode == 0, r.stderr
    dist = ingest_tree[0] / "dist"
    assert "teamTools" not in (dist / "mainframe-rag-ingest-values.yaml").read_text()
    assert "rag-splunk-gateway" not in (dist / "ingest-rendered.yaml").read_text()


def test_ingest_render_opts_out_of_the_gitlab_gateway(ingest_tree):
    """Likewise for the GitLab gateway: Open WebUI off would refuse it, so the Job render turns it off."""
    r = _run_ingest(ingest_tree, ("GITLAB_GATEWAY_ENABLED", "true"), ("GITLAB_GATEWAY_SECRET", "gitlab-gw"))
    assert r.returncode == 0, r.stderr
    dist = ingest_tree[0] / "dist"
    assert "teamTools" not in (dist / "mainframe-rag-ingest-values.yaml").read_text()
    assert "rag-gitlab-gateway" not in (dist / "ingest-rendered.yaml").read_text()


def test_ingest_render_opts_out_of_zos_reads(ingest_tree):
    """Open WebUI off would leave the z/OS role guard no role list, so z/OS reads go off too;
    no z/OS input (not even the CA file) is read."""
    r = _run_ingest(ingest_tree, ("ZOS_READ_ENABLED", "true"), ("ZOS_READ_SECRET", "zos-read"),
                    ("ZOS_FTP_TRANSPORT_MODE", "ftps"), ("ZOS_FTP_CA_FILE", "/nonexistent/zq-site-ca.pem"))
    assert r.returncode == 0, r.stderr
    dist = ingest_tree[0] / "dist"
    assert "zosRead" not in (dist / "mainframe-rag-ingest-values.yaml").read_text()
    assert "rag-mcp-ftp" not in (dist / "ingest-rendered.yaml").read_text()

def test_ingest_render_opts_out_of_tool_research(ingest_tree):
    """Tool research is an answer-path mode: with dataset_read listed, the Job render that
    switches z/OS reads off must switch the mode off too, not refuse."""
    env_file = ingest_tree[0] / "site.env"
    env_file.write_text("ZOS_READ_ENABLED=true\nTOOL_RESEARCH_ENABLED=true\n"
                        "TOOL_RESEARCH_TOOLS=dataset_read,manuals_search\n"
                        "TOOL_RESEARCH_PIPE_SECRET=tool-research-pipe\n", encoding="utf-8")
    r = _run_ingest(ingest_tree, ("AIRGAP_ENV", str(env_file)))
    assert r.returncode == 0, r.stderr
    assert "toolResearch" not in (ingest_tree[0] / "dist" / "mainframe-rag-ingest-values.yaml").read_text()
