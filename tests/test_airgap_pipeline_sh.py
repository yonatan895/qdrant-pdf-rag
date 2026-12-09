"""scripts/airgap/pipeline.sh orchestrator tests against hermetic stubs.

Stage order and refusals, the Task entry point, the documented release-gate
recipe, and gap release stage declarations.
"""


import hashlib
import os
import shutil

import pytest

from tests.helpers_airgap import (
    REPO,
    connected_checkout,
    copy_chart,
    install_rendering_helm,
    make_bin_tree,
    system_path,
    write_stub,
)

IMAGE_SHA = "e" * 40

STUB_PIPE_TOOL = "#!/bin/sh\nexit 0\n"


@pytest.fixture
def pipe_tree(tmp_path):
    make_bin_tree(
        tmp_path,
        ["common.sh", "validate.sh", "load.sh", "deploy.sh", "ingest.sh", "smoke.sh", "pipeline.sh", "map_values.py"],
    )
    copy_chart(tmp_path)
    shutil.copy(REPO / "charts" / "qdrant-openshift.values.yaml", tmp_path / "charts")
    for name in ("skopeo", "helm", "kubectl", "oc"):
        write_stub(tmp_path / "bin" / name, STUB_PIPE_TOOL)
    install_rendering_helm(tmp_path)
    return tmp_path


def _run_pipeline(pipe_tree, *args, extra_env=None):
    import subprocess as _sp

    # An empty regular file (not /dev/null) keeps the env-only shape and ignores ./airgap.env.
    empty_env = pipe_tree / "empty.env"
    empty_env.write_text("")
    env = {
        "PATH": system_path(pipe_tree / 'bin'),
        "AIRGAP_DRYRUN": "1",
        "AIRGAP_ENV": str(empty_env),
        "IMAGE_SHA": IMAGE_SHA,
        "INTERNAL_REGISTRY": "reg.internal:5000",
        "NAMESPACE": "mainframe-rag",
        "STORAGE_CLASS": "standard",
        "EMBED_MODEL": "ibm-granite/granite-embedding-125m-english",
        "DENSE_DIM": "768",
        "EMBED_MODEL_REVISION": "rev-1",
        "EMBED_BASE_URL": "http://vllm:8000/v1",
        "OPENWEBUI_ENABLED": "false",  # default-on (ADR-0008): fixtures opt out explicitly
        # Explicit 1/1/1 non-HA profile; the production preset is tested elsewhere.
        "QDRANT_SHARD_NUMBER": "1",
        "QDRANT_REPLICATION_FACTOR": "1",
        "QDRANT_WRITE_CONSISTENCY_FACTOR": "1",
    }
    if extra_env:
        for k, v in extra_env.items():
            env[k] = v
    connected_checkout(env, set(extra_env or {}))
    return _sp.run(
        ["sh", str(pipe_tree / "scripts" / "airgap" / "pipeline.sh"), *args],
        capture_output=True,
        text=True,
        env=env,
        cwd=pipe_tree,
        check=False,
    )


def test_pipeline_refusals_precede_every_stage(pipe_tree):
    """An unknown argument and an invalid probe budget both refuse before stage one."""
    r = _run_pipeline(pipe_tree, "--skip-laod")
    assert r.returncode != 0
    assert "unknown argument: --skip-laod" in r.stderr
    assert "STAGE" not in r.stdout
    for bad in ("0", "4097", "bad"):
        r = _run_pipeline(pipe_tree, extra_env={"GATEWAY_PROBE_MAX_TOKENS": bad})
        assert r.returncode != 0, bad
        assert "GATEWAY_PROBE_MAX_TOKENS must be" in r.stderr
        assert "STAGE" not in r.stdout


def test_pipeline_dryrun_full(pipe_tree):
    r = _run_pipeline(pipe_tree, "--skip-load", extra_env={"CORPUS_PVC": "test-corpus"})
    assert r.returncode == 0, r.stderr
    assert "STAGE 1/5: PRE-FLIGHT VALIDATION" in r.stdout
    assert "STAGE 3/5: STACK DEPLOYMENT" in r.stdout
    assert "exec deploy/rag-agent -- python3 /app/scripts/probe_gateway.py" in r.stdout
    assert "STAGE 4/5: CORPUS INGESTION" in r.stdout
    assert "STAGE 5/5: SMOKE VERIFICATION" in r.stdout
    assert "PIPELINE DRY-RUN COMPLETE: rendering passed; live acceptance NOT RUN" in r.stdout


@pytest.mark.parametrize(("probe_exit", "skip_ingest", "budget"), [
    (0, False, "16"), (0, True, "512"), (1, False, "16"),
])
def test_pipeline_live_gateway_probe_gates_ingest(pipe_tree, probe_exit, skip_ingest, budget):
    # The gateway command runs between deploy and ingest with the selected cluster client.
    log = pipe_tree / "stages.log"
    for stage in ("validate", "load", "deploy", "ingest", "smoke"):
        write_stub(
            pipe_tree / "scripts" / "airgap" / f"{stage}.sh",
            f'#!/bin/sh\necho {stage} >> "$STAGE_LOG"\n',
        )
    write_stub(
        pipe_tree / "bin" / "custom-kc",
        '#!/bin/sh\nprintf "probe %s\\n" "$*" >> "$STAGE_LOG"\n'
        f'exit {probe_exit}\n',
    )
    r = _run_pipeline(pipe_tree, *(["--skip-ingest"] if skip_ingest else []), extra_env={
        "AIRGAP_DRYRUN": "0", "CORPUS_PVC": "test-corpus",
        "KC": "custom-kc", "STAGE_LOG": str(log), "GATEWAY_PROBE_MAX_TOKENS": budget,
    })
    stages = log.read_text().splitlines()
    assert stages[:4] == [
        "validate", "load", "deploy",
        f"probe -n mainframe-rag exec deploy/rag-agent -- python3 /app/scripts/probe_gateway.py --max-tokens {budget}",
    ]
    if probe_exit:
        assert r.returncode != 0
        assert len(stages) == 4
        assert "OPERATIONAL & ACCEPTED" not in r.stdout
    else:
        assert r.returncode == 0, r.stderr
        assert stages[4:] == (["smoke"] if skip_ingest else ["ingest", "smoke"])
        assert "PIPELINE STAGES COMPLETE" in r.stdout
        assert ("ingest NOT RUN" in r.stdout) is skip_ingest
        assert "Full application/release acceptance remains separate" in r.stdout
    assert "OPERATIONAL & ACCEPTED" not in r.stdout


# --- Upgrade across an extraction-rules change: build first, then deploy -------------------

REFUSING_DEPLOY = """#!/bin/sh
# deploy.sh's rules-change refusal (made before any cluster change): the record, then exit 1.
if [ ! -e deploy-refused-once ]; then
    : > deploy-refused-once
    echo deploy-refused >> "$STAGE_LOG"
    mkdir -p dist
    printf '%s\n' mainframe_manuals__genA > dist/stored-rules-changed
    echo "FAIL: E_RULES_CHANGED: the live generation mainframe_manuals__genA" >&2
    exit 1
fi
echo deploy >> "$STAGE_LOG"
exit "${SECOND_DEPLOY_EXIT:-0}"
"""


def _rules_change_pipeline(pipe_tree, *args, ingest_exit=0, **env):
    log = pipe_tree / "stages.log"
    for stage, body in (("validate", ""), ("load", ""), ("smoke", ""),
                        ("ingest", f"exit {ingest_exit}\n")):
        write_stub(pipe_tree / "scripts" / "airgap" / f"{stage}.sh",
                   f'#!/bin/sh\necho {stage} >> "$STAGE_LOG"\n{body}')
    write_stub(pipe_tree / "scripts" / "airgap" / "deploy.sh", REFUSING_DEPLOY)
    write_stub(pipe_tree / "bin" / "custom-kc", '#!/bin/sh\necho probe >> "$STAGE_LOG"\n')
    r = _run_pipeline(pipe_tree, *args, extra_env={
        "AIRGAP_DRYRUN": "0", "KC": "custom-kc", "STAGE_LOG": str(log), "CORPUS_PVC": "corpus",
        "INGEST_REINGEST": "true", "INGEST_TIMEOUT": "86400", **env})
    return r, (log.read_text().splitlines() if log.exists() else [])


def test_a_rules_change_builds_the_new_generation_before_the_deploy(pipe_tree):
    r, stages = _rules_change_pipeline(pipe_tree)
    assert r.returncode == 0, r.stderr
    assert stages == ["validate", "load", "deploy-refused", "ingest", "deploy", "probe", "smoke"]
    assert "CORPUS INGESTION FIRST (PVC: corpus)" in r.stdout
    assert ("retire_legacy.sh --rollback --confirm mainframe_manuals --to mainframe_manuals__genA, then"
            in r.stdout)
    assert "STAGE 4/5: CORPUS INGESTION (DONE before the deploy)" in r.stdout
    assert "Remove INGEST_REINGEST from airgap.env now" in r.stdout
    assert "deployment, ingest and smoke passed" in r.stdout


@pytest.mark.parametrize(("env", "args", "named"), [
    ({"INGEST_REINGEST": "false"}, (), "INGEST_REINGEST=true;"),
    ({"INGEST_REINGEST": ""}, (), "INGEST_REINGEST=true;"),
    ({"CORPUS_PVC": ""}, (), "CORPUS_PVC;"),
    ({"INGEST_TIMEOUT": "3600"}, (), "INGEST_TIMEOUT=86400;"),
    ({"INGEST_TIMEOUT": ""}, (), "INGEST_TIMEOUT=86400;"),
    ({}, ("--skip-ingest",), "no --skip-ingest;"),
])
def test_a_rules_change_without_the_operators_word_refuses_before_any_ingest(pipe_tree, env, args, named):
    r, stages = _rules_change_pipeline(pipe_tree, *args, **env)
    assert r.returncode != 0
    assert stages == ["validate", "load", "deploy-refused"]
    assert "E_RULES_CHANGED: the new generation must be built before this release is deployed" in r.stderr
    assert named in r.stderr
    assert "the current release keeps answering" in r.stderr


def test_a_failed_ingest_skips_the_deploy_and_names_the_state(pipe_tree):
    r, stages = _rules_change_pipeline(pipe_tree, ingest_exit=1)
    assert r.returncode != 0
    assert stages == ["validate", "load", "deploy-refused", "ingest"]
    assert "E_REEMBED_NOT_DEPLOYED" in r.stderr and "keeps answering" in r.stderr


def test_a_failed_deploy_after_the_switch_names_the_rerun_and_the_way_back(pipe_tree):
    r, stages = _rules_change_pipeline(pipe_tree, SECOND_DEPLOY_EXIT="1")
    assert r.returncode != 0
    assert stages == ["validate", "load", "deploy-refused", "ingest", "deploy"]
    assert "E_DEPLOY_AFTER_SWITCH" in r.stderr
    assert "airgap:pipeline again with the same airgap.env" in r.stderr
    assert "--to mainframe_manuals__genA" in r.stderr


def test_a_held_build_ends_the_pipeline_before_the_switch_with_nothing_deployed(pipe_tree):
    r, stages = _rules_change_pipeline(pipe_tree, INGEST_HOLD_BEFORE_SWITCH="true")
    assert r.returncode == 0, r.stderr
    assert stages == ["validate", "load", "deploy-refused", "ingest"]
    assert ("HELD before the switch: the new generation is built, sealed and verified; the alias still "
            "names mainframe_manuals__genA and the current release keeps answering. Nothing was deployed."
            in r.stdout)
    assert "remove INGEST_HOLD_BEFORE_SWITCH from airgap.env (keep INGEST_REINGEST=true)" in r.stdout
    assert "Remove INGEST_REINGEST from airgap.env now" not in r.stdout


def test_a_held_ordinary_ingest_says_nothing_was_published(pipe_tree):
    log = pipe_tree / "stages.log"
    for stage in ("validate", "load", "deploy", "ingest", "smoke"):
        write_stub(pipe_tree / "scripts" / "airgap" / f"{stage}.sh", f'#!/bin/sh\necho {stage} >> "$STAGE_LOG"\n')
    write_stub(pipe_tree / "bin" / "custom-kc", '#!/bin/sh\necho probe >> "$STAGE_LOG"\n')
    r = _run_pipeline(pipe_tree, extra_env={"AIRGAP_DRYRUN": "0", "KC": "custom-kc", "STAGE_LOG": str(log),
                                            "CORPUS_PVC": "corpus", "INGEST_HOLD_BEFORE_SWITCH": "true"})
    assert r.returncode == 0, r.stderr
    assert log.read_text().splitlines() == ["validate", "load", "deploy", "probe", "ingest", "smoke"]
    assert "INGEST_HOLD_BEFORE_SWITCH=true: the run stopped before the switch" in r.stdout


def test_any_other_deploy_failure_stops_the_pipeline_without_an_ingest(pipe_tree):
    log = pipe_tree / "stages.log"
    for stage in ("validate", "load", "ingest", "smoke"):
        write_stub(pipe_tree / "scripts" / "airgap" / f"{stage}.sh", f'#!/bin/sh\necho {stage} >> "$STAGE_LOG"\n')
    write_stub(pipe_tree / "scripts" / "airgap" / "deploy.sh", '#!/bin/sh\necho deploy >> "$STAGE_LOG"\nexit 7\n')
    (pipe_tree / "dist").mkdir(exist_ok=True)
    (pipe_tree / "dist" / "stored-rules-changed").write_text("stale-record\n")  # an earlier run's
    r = _run_pipeline(pipe_tree, extra_env={"AIRGAP_DRYRUN": "0", "STAGE_LOG": str(log), "CORPUS_PVC": "corpus",
                                            "INGEST_REINGEST": "true", "INGEST_TIMEOUT": "86400"})
    assert r.returncode == 7
    assert log.read_text().splitlines() == ["validate", "load", "deploy"]


def test_pipeline_dryrun_including_load(pipe_tree):
    # load.sh honours dryrun without --skip-load.
    r = _run_pipeline(pipe_tree, extra_env={"CORPUS_PVC": "test-corpus"})
    assert r.returncode == 0, r.stderr
    assert "STAGE 2/5: IMAGE LOADING & INTEGRITY" in r.stdout
    assert "Loaded 5 images into reg.internal:5000 (dry-run)" in r.stdout
    assert "PIPELINE DRY-RUN COMPLETE: rendering passed; live acceptance NOT RUN" in r.stdout


def test_pipeline_skip_ingest_flag(pipe_tree):
    r = _run_pipeline(pipe_tree, "--skip-load", "--skip-ingest", extra_env={"CORPUS_PVC": "test-corpus"})
    assert r.returncode == 0, r.stderr
    assert "STAGE 4/5: CORPUS INGESTION (SKIPPED via --skip-ingest)" in r.stdout
    assert "PIPELINE DRY-RUN COMPLETE: rendering passed; live acceptance NOT RUN" in r.stdout


def test_pipeline_without_corpus_pvc_awaits_ingest(pipe_tree):
    r = _run_pipeline(pipe_tree, "--skip-load")
    assert r.returncode == 0, r.stderr
    assert "STAGE 4/5: CORPUS INGESTION (SKIPPED — CORPUS_PVC not set)" in r.stdout
    assert "PIPELINE DRY-RUN COMPLETE: rendering passed; live acceptance NOT RUN" in r.stdout


def test_incomplete_reasoning_stops_before_load_then_corrected_config_runs(pipe_tree):
    calls = pipe_tree / "stage-calls"
    for stage in ("load", "deploy", "ingest", "smoke"):
        write_stub(pipe_tree / "scripts/airgap" / f"{stage}.sh",
                   f'#!/bin/sh\nprintf "{stage}\\n" >> "{calls}"\n')
    config = {"LLM_MODEL_REASONING": "code", "CORPUS_PVC": "corpus"}
    result = _run_pipeline(pipe_tree, extra_env=config)
    assert result.returncode != 0
    assert "LLM_BASE_URL is required when LLM_MODEL_REASONING is set" in result.stderr
    assert not calls.exists()
    config["GATEWAY_BASE_URL"] = "https://shared.example/v1"
    result = _run_pipeline(pipe_tree, extra_env=config)
    assert result.returncode == 0, result.stderr
    assert calls.read_text().splitlines() == ["load", "deploy", "ingest", "smoke"]


def test_pipeline_dryrun_with_the_seven_openwebui_inputs_needs_the_ca_only_to_render(pipe_tree):
    """Validate passes without the service CA; the dry-run render then refuses with the
    Route-rendering message (live deploy fetches the CA), never at validation."""
    from tests.helpers_airgap import set_openwebui_pin

    shutil.copy(REPO / "images.txt", pipe_tree / "images.txt")
    set_openwebui_pin(pipe_tree, "sha256:" + "b" * 64)
    pipe = pipe_tree / "charts" / "mainframe-rag" / "files" / "openwebui" / "docs_pipe.py"
    pipe.write_text("class Pipe:\n    pass\n")
    inputs = {
        "OPENWEBUI_ENABLED": "true", "OPENWEBUI_SECRET": "owui-secrets",
        "OPENWEBUI_HOST": "docs.apps.example.internal",
        "OPENWEBUI_OIDC_PROVIDER_URL": "https://idp.example.internal/.well-known/openid-configuration",
        "OPENWEBUI_OIDC_CLIENT_ID": "docs-frontend", "OPENWEBUI_OIDC_ALLOWED_ROLES": "staff",
        "OPENWEBUI_OIDC_ADMIN_ROLES": "docs-admins", "OPENWEBUI_IDP_EGRESS_CIDRS": "10.20.0.0/24",
        "CORPUS_PVC": "test-corpus",
    }
    r = _run_pipeline(pipe_tree, "--skip-load", extra_env=inputs)
    assert "inputs are missing" not in r.stdout + r.stderr
    assert "STAGE 1/5" in r.stdout
    assert r.returncode != 0 and "needs ROUTE_DESTINATION_CA_FILE" in r.stderr
    assert "STAGE 3/5" in r.stdout
    ca = pipe_tree / "service-ca.crt"
    ca.write_text("-----BEGIN CERTIFICATE-----\nU0VSVklDRS1DQQ==\n-----END CERTIFICATE-----\n")
    r = _run_pipeline(pipe_tree, "--skip-load", extra_env={**inputs, "ROUTE_DESTINATION_CA_FILE": str(ca)})
    assert r.returncode == 0, r.stdout + r.stderr
    assert "STAGE 4/5: CORPUS INGESTION" in r.stdout


def test_pipeline_refuses_a_legacy_collection_at_validation_before_any_change(pipe_tree):
    from tests.helpers_airgap import FakeQdrant

    # Validate reads the Secret keys and OpenObserve credentials before the stored layout;
    # Helm stays the fixture's rendering Helm, logging its verbs.
    recording = r"""#!/bin/sh
printf '%s\n' "$0 $*" >> "$TOOL_LOG"
case "$*" in
  *'get secret openobserve-credentials '*'jsonpath='*) printf '%s' VGVzdC1wYXNzMQ== ;;
  *'go-template='*) echo present ;;
  *'get statefulset/qdrant '*) echo statefulset.apps/qdrant ;;
  *'exec -i deploy/rag-agent -- python3 -c '*)
    while [ "$1" != "--" ]; do shift; done; shift
    exec env QDRANT_URL="$FAKE_QDRANT_URL" QDRANT_API_KEY="$FAKE_READ_KEY" "$@" ;;
esac
exit 0
"""
    for name in ("skopeo", "kubectl", "oc"):
        write_stub(pipe_tree / "bin" / name, recording)
    qdrant = FakeQdrant()
    helm_log = pipe_tree / "helm.log"
    try:
        qdrant.add_collection("mainframe_manuals", [{"id": 1, "vector": {"dense": [0.0] * 4}}])
        log = pipe_tree / "tool.log"
        r = _run_pipeline(pipe_tree, extra_env={
            "AIRGAP_DRYRUN": "0", "TOOL_LOG": str(log), "HELM_LOG": str(helm_log),
            "FAKE_QDRANT_URL": qdrant.url, "FAKE_READ_KEY": FakeQdrant.READ_KEY})
    finally:
        qdrant.close()
    assert r.returncode != 0
    assert "E_LEGACY_COLLECTION" in r.stderr
    assert "STAGE 2/5" not in r.stdout
    calls = log.read_text()
    assert "skopeo copy" not in calls and " upgrade " not in calls
    assert " apply " not in calls and " delete " not in calls and " create " not in calls
    helm_verbs = {line for line in helm_log.read_text().splitlines()
                  if line in ("version", "lint", "template", "upgrade", "install", "uninstall", "rollback")}
    assert helm_verbs <= {"version", "lint", "template"}, helm_verbs


def test_pipeline_refuses_a_d53595e_shaped_env_before_stage_one(pipe_tree):
    from tests.helpers_airgap import D53595E_SHAPED_ENV, RETIRED_ENV_KEYS, retired_keys_listed

    log = pipe_tree / "stages.log"
    for stage in ("validate", "load", "deploy", "ingest", "smoke"):
        write_stub(
            pipe_tree / "scripts" / "airgap" / f"{stage}.sh",
            f'#!/bin/sh\necho {stage} >> "{log}"\n',
        )
    env_file = pipe_tree / "d53595e.env"
    env_file.write_text(D53595E_SHAPED_ENV)
    r = _run_pipeline(pipe_tree, "--skip-load", extra_env={"AIRGAP_ENV": str(env_file)})
    assert r.returncode != 0, r.stdout
    assert sorted(retired_keys_listed(r.stderr)) == sorted(RETIRED_ENV_KEYS), r.stderr
    assert "sentinel-" not in r.stdout + r.stderr
    assert "STAGE" not in r.stdout
    assert not log.exists()


# --- the Task dry-run renders the default-on Open WebUI from the
# documented fake site inputs; the operator path keeps failing closed.

def _task_tree(pipe_tree):
    from tests.test_taskfile_contracts import find_task

    task = find_task()
    if task is None:
        if os.environ.get("TASK_CONTRACTS_REQUIRE_RUNNER") == "1":
            pytest.fail("pinned Task unavailable; the required lane must fail, not skip")
        pytest.skip("pinned Task not provisioned; see scripts/tools/install-task.sh")
    shutil.copy(REPO / "Taskfile.yml", pipe_tree / "Taskfile.yml")
    shutil.copytree(REPO / "taskfiles", pipe_tree / "taskfiles")
    shutil.copy(REPO / "images.txt", pipe_tree / "images.txt")
    shutil.copy(REPO / "scripts/airgap/collection-policy.env", pipe_tree / "scripts/airgap")
    return task


def _run_task(pipe_tree, task, *args, extra_env=None):
    import subprocess as _sp

    env = {"PATH": system_path(pipe_tree / 'bin', os.path.dirname(task)),
           "HOME": str(pipe_tree), **(extra_env or {})}
    return _sp.run([task, "--taskfile", str(pipe_tree / "Taskfile.yml"), "--dir", str(pipe_tree), *args],
                   capture_output=True, text=True, env=env, cwd=pipe_tree, check=False, timeout=300)


def _subset(expected, actual, path="openwebui"):
    """Every value the fixture sets reaches the mapped release values."""
    if isinstance(expected, dict):
        for key, value in expected.items():
            assert isinstance(actual, dict) and key in actual, f"{path}.{key} missing"
            _subset(value, actual[key], f"{path}.{key}")
    else:
        assert actual == expected, path


def test_task_dryrun_renders_open_webui_from_the_site_fixture(pipe_tree):
    import yaml

    task = _task_tree(pipe_tree)
    # An ambient opt-out (as a CI job environment sets) does not mask the default-on path.
    r = _run_task(pipe_tree, task, "airgap:dryrun", extra_env={"OPENWEBUI_ENABLED": "false"})
    assert r.returncode == 0, r.stdout + r.stderr
    assert "PIPELINE DRY-RUN COMPLETE: rendering passed; live acceptance NOT RUN" in r.stdout
    fixture = yaml.safe_load((REPO / "charts/mainframe-rag/ci/openwebui-site-values.yaml").read_text())
    values = yaml.safe_load((pipe_tree / "dist/mainframe-rag-release-values.yaml").read_text())
    assert values["openwebui"]["enabled"] is True
    _subset(fixture["openwebui"], values["openwebui"])
    assert values["route"]["destinationCA"] == fixture["route"]["destinationCA"]
    assert (REPO / "charts/mainframe-rag/ci/openwebui-route-ca.pem").read_text() == fixture["route"]["destinationCA"]
    docs = [d for d in yaml.safe_load_all((pipe_tree / "dist/agent-rendered.yaml").read_text()) if d]
    kinds = {(d["kind"], d["metadata"]["name"]) for d in docs}
    assert {("Deployment", "rag-openwebui"), ("Route", "rag-openwebui")} <= kinds


@pytest.mark.parametrize("stage", ["preview", "live-deploy"])
def test_operator_path_without_site_inputs_still_refuses_with_the_opt_out(pipe_tree, stage):
    task = _task_tree(pipe_tree)
    helm_log = pipe_tree / "helm.log"
    empty_env = pipe_tree / "empty.env"
    empty_env.write_text("")
    operator = {"AIRGAP_ENV": str(empty_env), "IMAGE_SHA": IMAGE_SHA, "INTERNAL_REGISTRY": "reg.internal:5000",
                "STORAGE_CLASS": "standard", "EMBED_MODEL": "embed-v1", "DENSE_DIM": "768",
                "EMBED_MODEL_REVISION": "rev-1", "EMBED_BASE_URL": "http://vllm:8000/v1",
                "HELM_LOG": str(helm_log)}
    if stage == "preview":
        r = _run_task(pipe_tree, task, "airgap:pipeline", "AIRGAP_DRYRUN=1", extra_env=operator)
    else:
        # A live deploy reads the namespace service CA first (read-only); answer it
        # so the run reaches the site-input check that this test is about.
        write_stub(pipe_tree / "bin" / "kubectl", "#!/bin/sh\ncase \"$*\" in *openshift-service-ca.crt*)\n"
                   "printf -- '-----BEGIN CERTIFICATE-----\\nX\\n-----END CERTIFICATE-----\\n' ;; esac\nexit 0\n")
        # A plain tree, not a signed release: the connected opt-out,
        # carried through Task as ambient environment.
        r = _run_task(pipe_tree, task, "airgap:deploy", extra_env=connected_checkout(operator))
    assert r.returncode != 0
    assert "Open WebUI is enabled by default (ADR-0008) but required inputs are missing" in r.stderr
    assert "opt out with OPENWEBUI_ENABLED=false" in r.stderr
    assert "STAGE 3/5" not in r.stdout
    assert not helm_log.exists() or "upgrade" not in helm_log.read_text().split()


def _release_gate_recipe(pipe_tree):
    """The disposable-Kind release gate as docs/release-verification.md writes it, with
    the doc's shell variables bound to throwaway values."""
    import re

    doc = (REPO / "docs/release-verification.md").read_text()
    state = pipe_tree / "kind-state"
    state.mkdir()
    qdrant = re.search(r"`\$KIND_STATE/qdrant-sizing\.yaml`.*?```yaml\n(.*?)```", doc, re.DOTALL)
    ingest = re.search(r"`\$KIND_STATE/ingest-sizing\.json`:\n\n```json\n(.*?)```", doc, re.DOTALL)
    env = re.search(r'cat > "\$KIND_STATE/airgap\.env" <<EOF\n(.*?)\nEOF\n', doc, re.DOTALL)
    shell = re.search(r"in a clean operator shell.*?```sh\n(.*?)```", doc, re.DOTALL)
    assert qdrant and ingest and env and shell, "release gate recipe blocks moved"
    (state / "qdrant-sizing.yaml").write_text(qdrant.group(1))
    (state / "ingest-sizing.json").write_text(ingest.group(1))
    text = (env.group(1).replace("$KIND_NAMESPACE", "rag-kind-gate")
            .replace("$IMAGE_SHA", IMAGE_SHA).replace("$KIND_STATE", str(state)))
    (state / "airgap.env").write_text(text + "\n")
    exports = dict(re.findall(r"^export (\w+)=(\S+)$", shell.group(1), re.MULTILINE))
    return state / "airgap.env", exports


def _release_gate_owui_site_env(state):
    """The doc's Open WebUI site-key block, run as written; returns its private state directory."""
    import re
    import subprocess

    doc = (REPO / "docs/release-verification.md").read_text()
    setup = re.search(r'^(export APP_NS=.*\nOWUI=".*")$', doc, re.MULTILINE)
    block = re.search(r"Append the `OPENWEBUI_\*` site keys.*?```sh\n(.*?)```", doc, re.DOTALL)
    assert setup and block, "Open WebUI site-key blocks moved"
    r = subprocess.run(["sh", "-ec", setup.group(1) + "\n" + block.group(1)], cwd=REPO, capture_output=True,
                       text=True, check=False,
                       env={"PATH": system_path(), "KIND_STATE": str(state), "KIND_NAME": "rag-live-release",
                            "KIND_NAMESPACE": "rag-kind-gate"})
    assert r.returncode == 0, r.stderr
    owui_state = state / "owui-acceptance"
    # `$OWUI prepare` writes the test IdP's CA here before the first deploy reads it.
    (owui_state / "pki").mkdir(parents=True)
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
                    "-days", "1", "-subj", "/CN=gate test CA", "-keyout", str(owui_state / "pki" / "ca.key"),
                    "-out", str(owui_state / "pki" / "ca.crt")], capture_output=True, check=True)
    return owui_state


def test_release_gate_kind_recipe_runs_as_documented(pipe_tree):
    """Nothing added: it carries the test IdP's site keys and the process-env CI_REHEARSAL=1
    its Kind sizing overlay needs."""
    import re

    import yaml

    from tests.test_airgap_ingest_sh import PATCHING_KUBECTL

    task = _task_tree(pipe_tree)
    # The ingest stage applies the documented sizing patch client-side.
    for name in ("kubectl", "oc"):
        write_stub(pipe_tree / "bin" / name, PATCHING_KUBECTL)
    airgap_env, exports = _release_gate_recipe(pipe_tree)
    assert exports.get("CI_REHEARSAL") == "1"
    owui_state = _release_gate_owui_site_env(airgap_env.parent)
    assert "OPENWEBUI_ENABLED=false" not in airgap_env.read_text()
    # A live deploy reads the namespace service CA `$OWUI prepare` created; a dry run takes the fixture.
    route_ca = {"ROUTE_DESTINATION_CA_FILE": str(REPO / "charts/mainframe-rag/ci/openwebui-route-ca.pem")}
    r = _run_task(pipe_tree, task, "airgap:pipeline", "AIRGAP_DRYRUN=1",
                  extra_env={"AIRGAP_ENV": str(airgap_env), **exports, **route_ca})
    assert r.returncode == 0, r.stdout + r.stderr
    assert "PIPELINE DRY-RUN COMPLETE: rendering passed; live acceptance NOT RUN" in r.stdout
    # Stored render: the one-peer lab gets 1/1/1 over the 6/3/2 preset, and a non-root OpenObserve.
    values = yaml.safe_load((pipe_tree / "dist/mainframe-rag-release-values.yaml").read_text())
    assert values["openwebui"]["enabled"] is True
    assert values["openwebui"]["host"] == "owui.localhost"
    assert values["openwebui"]["oidc"]["caBundle"] == (owui_state / "pki" / "ca.crt").read_text()
    docs = [d for d in yaml.safe_load_all((pipe_tree / "dist/agent-rendered.yaml").read_text()) if d]
    assert {("Deployment", "rag-openwebui"), ("Route", "rag-openwebui")} <= {
        (d["kind"], d["metadata"]["name"]) for d in docs}
    assert values["openobserve"]["runAsId"] == 10001
    # The real models serve 4096 tokens, so the recipe carries the local lane's budget pins:
    # exactly those with an operator path (prompt-size pins have none).
    pins = dict(re.findall(r"\$\{([A-Z_]+):=([^}]+)\}", (REPO / "scripts/local_lane_budget.sh").read_text()))
    operator = re.search(r'^OPERATOR_ENV_KEYS="([^"]*)"', (REPO / "scripts/airgap/common.sh").read_text(),
                         re.MULTILINE)
    assert operator, "OPERATOR_ENV_KEYS moved"
    carried = {k: v for k, v in pins.items() if k in operator.group(1).split()}
    assert (len(pins), len(carried)) == (12, 7) and "LLM_REASONING_EFFORTS" in carried
    recipe = dict(line.split("=", 1) for line in airgap_env.read_text().splitlines() if "=" in line)
    assert {k: v for k, v in recipe.items() if k in pins} == carried
    reasoning = values["models"]["reasoning"]
    assert (reasoning["maxModelLen"], reasoning["reservedOutputTokens"], reasoning["thinkingReserveTokensSimple"],
            reasoning["thinkingReserveTokensComplex"], reasoning["reasoningEffortSimple"],
            reasoning["reasoningEffortComplex"], reasoning["reasoningEfforts"]) == (
                4096, 1536, 0, 1000, "low", "high", "low,medium,high")
    # Stored render: the pins reach the agent container's environment.
    (agent,) = [c for d in docs if (d["kind"], d["metadata"]["name"]) == ("Deployment", "rag-agent")
                for c in d["spec"]["template"]["spec"]["containers"] if c["name"] == "agent"]
    agent_env = {e["name"]: e.get("value") for e in agent["env"]}
    assert {k: agent_env.get(k) for k in carried} == carried
    job = yaml.safe_load((pipe_tree / "dist/ingest-rendered.yaml").read_text())
    (container,) = [c for c in job["spec"]["template"]["spec"]["containers"] if c["name"] == "ingest"]
    env = {e["name"]: e.get("value") for e in container["env"]}
    for key in ("QDRANT_SHARD_NUMBER", "QDRANT_REPLICATION_FACTOR", "QDRANT_WRITE_CONSISTENCY_FACTOR"):
        assert env[key] == "1", key
    # The documented sizing patch reached the Job.
    assert container["resources"]["limits"] == {"cpu": "2", "memory": "2Gi"}

    # The opt-in is load-bearing: without it the same recipe is refused.
    refused = _run_task(pipe_tree, task, "airgap:pipeline", "AIRGAP_DRYRUN=1",
                        extra_env={"AIRGAP_ENV": str(airgap_env), **route_ca})
    assert refused.returncode != 0
    assert "QDRANT_EXTRA_VALUES is a CI-rehearsal override" in refused.stderr


def _operator_lane():
    import yaml

    job = yaml.safe_load((REPO / ".github/workflows/e2e.yml").read_text())["jobs"]["kind-live-rehearsal"]
    return job, [s for s in job["steps"] if s.get("if") == "matrix.lane == 'openwebui-operator'"]


def test_release_gate_open_webui_pass_is_the_ci_operator_lane_with_real_models():
    """The lab's Open WebUI steps are kind-openwebui-operator's: same subcommands and order
    (aside from the steps that need the mock model or the mock z/OS bridge: `paced`, and the
    lane's closing tool-research turns under the slow model), same deploy-log assertions,
    same flag edits."""
    import re

    doc = (REPO / "docs/release-verification.md").read_text()
    _job, steps = _operator_lane()
    ci = "\n".join(s["run"] for s in steps)
    ci_order = re.findall(r"(?:acceptance\.sh operator|\$OWUI) ([a-z-]+)", ci)
    mock_only = ("paced", "tools-prepare", "tools-env", "paced-tools")
    assert all(ci_order.count(c) == 1 for c in mock_only)
    assert ci_order[-3:] == list(mock_only[1:]), "the tool-research turns close the lane"
    doc_order = re.findall(r"^(?:SKOPEO_NATIVE=0 )?\$OWUI ([a-z-]+)", doc, re.MULTILINE)
    assert doc_order == [c for c in ci_order if c not in mock_only]
    assert re.search(r'^OWUI="sh scripts/openwebui/acceptance\.sh operator"$', doc, re.MULTILINE)
    for marker in re.findall(r"grep -q '([^']+)'", ci):
        assert f"grep -q '{marker}'" in doc, marker
    for flag in re.findall(r"sed -i '(s\|\^OPENWEBUI_ENABLED=[^']+)'", ci):
        assert f"sed -i '{flag}' \"$AIRGAP_ENV\"" in doc, flag
    # The lab's runs are read like CI's: the deploy logs the greps read are the ones tee writes.
    for log in ("pipeline-first-pass", "deploy-second-pass", "deploy-off", "deploy-on"):
        assert f'| tee "$OWUI_STATE/logs/{log}.log"' in doc, log


def test_release_gate_kind_cluster_matches_the_operator_lane(tmp_path):
    """The doc's cluster config, executed, serves the alpha admission API the UID stand-in
    needs, as the operator lane's does, on the lane's own node image and tool pins."""
    import json
    import re
    import subprocess
    import sys

    doc = (REPO / "docs/release-verification.md").read_text()
    job, _steps = _operator_lane()
    code = re.search(r"python3 - <<'PY'\n(import json, os\nfrom pathlib import Path\nroot = .*?)\nPY\n", doc, re.DOTALL)
    assert code, "Kind config block moved"
    r = subprocess.run([sys.executable, "-", ], input=code.group(1), text=True, capture_output=True, check=False,
                       env={"KIND_STATE": str(tmp_path), "PATH": system_path()})
    assert r.returncode == 0, r.stderr
    lab = json.loads((tmp_path / "kind-config.json").read_text())
    create = next(s for s in job["steps"] if s.get("name") == "Start authenticated TLS registry + Kind")
    ci_code = create["run"].split("<<'PY_KIND'\n", 1)[1].split("\nPY_KIND", 1)[0]
    subprocess.run([sys.executable, "-", str(tmp_path / "ci.json"), "/trust", "openwebui-operator"],
                   input=ci_code, text=True, check=True)
    ci = json.loads((tmp_path / "ci.json").read_text())
    for key in ("featureGates", "runtimeConfig"):
        assert lab[key] == ci[key], key
    assert [n["role"] for n in lab["nodes"]] == [n["role"] for n in ci["nodes"]] == ["control-plane"]
    node = re.search(r'--image "(kindest/node:[^"]+)"', create["run"]).group(1)
    assert doc.count(f"--image {node}") == 1 and f"`{node}`" in doc
    workflow = (REPO / ".github/workflows/e2e.yml").read_text()
    kind = re.search(r"KIND_VERSION=v([0-9.]+)", workflow).group(1)
    kubectl = re.search(r"KUBECTL_VERSION=v([0-9.]+)", workflow).group(1)
    assert f"Kind {kind}, kubectl {kubectl}, Helm 4.3.0" in " ".join(doc.split())
    # The pinned Skopeo the doc pulls for `$OWUI images` is the image its registry adapter runs.
    pin = re.search(r"^SKOPEO_IMAGE=(\S+)$", (REPO / "scripts/openwebui/pins.txt").read_text(), re.MULTILINE).group(1)
    assert pin in doc


RECORDING_KUBECTL = f"""#!{__import__("sys").executable}
import json, os, sys
args = sys.argv[1:]
out = os.environ["SECRET_CAPTURE"]
if "create" in args and "secret" in args:
    name = args[args.index("generic") + 1]
    data = {{}}
    for arg in args:
        if arg.startswith("--from-file="):
            key, path = arg[len("--from-file="):].split("=", 1)
            data[key] = open(path, encoding="utf-8").read()
    with open(out, "w", encoding="utf-8") as f:
        json.dump({{"name": name, "namespace": args[args.index("-n") + 1], "data": data}}, f)
"""


def test_release_gate_kind_recipe_creates_a_valid_openobserve_secret(pipe_tree):
    """A live deploy refuses without the four-key openobserve-credentials Secret or with a
    weak root password; the doc's block, run as written, produces one that passes."""
    import base64
    import re
    import subprocess

    doc = (REPO / "docs/release-verification.md").read_text()
    block = re.search(r"create its\ncredentials Secret too.*?```sh\n(.*?)```", doc, re.DOTALL)
    assert block, "OpenObserve credentials block moved"
    write_stub(pipe_tree / "bin" / "kubectl", RECORDING_KUBECTL)
    capture = pipe_tree / "secret.json"
    state = pipe_tree / "kind-state"
    state.mkdir()
    r = subprocess.run(["sh", "-ec", block.group(1)], capture_output=True, text=True, check=False,
                       env={"PATH": system_path(pipe_tree / 'bin'), "KIND_STATE": str(state),
                            "KIND_NAMESPACE": "rag-kind-gate", "SECRET_CAPTURE": str(capture)})
    assert r.returncode == 0, r.stderr
    secret = __import__("json").loads(capture.read_text())
    assert (secret["name"], secret["namespace"]) == ("openobserve-credentials", "rag-kind-gate")
    data = secret["data"]
    assert sorted(data) == ["metrics-auth", "otlp-headers", "root-user-email", "root-user-password"]
    assert all(data.values())
    # deploy.sh's rule: 8-128 characters with lower, upper, digit and special.
    password = data["root-user-password"]
    assert 8 <= len(password) <= 128
    for cls in ("[a-z]", "[A-Z]", "[0-9]", "[^A-Za-z0-9]"):
        assert re.search(cls, password), cls
    token = base64.b64encode(f"{data['root-user-email']}:{password}".encode()).decode()
    assert data["otlp-headers"] == f"Authorization=Basic {token}"
    assert data["metrics-auth"] == f"Basic {token}"
    # Values never reach output.
    assert password not in r.stdout + r.stderr


# --- a gap rehearsal through the documented entry point -----------------


@pytest.mark.parametrize("target", ["rehearsal", "live"])
def test_task_pipeline_carries_the_gap_rehearsal_declaration_to_every_writing_stage(pipe_tree, target):
    """Runbook step 7: GAP_REHEARSAL_* exports reach deploy and ingest through Task, the
    rehearsal airgap.env does not leak into the installed workspace, and a live namespace is refused."""
    from tests.helpers_airgap import (
        copy_gap_tools,
        gap_release_key,
        installed_workspace,
        write_signed_manifest,
    )

    task = _task_tree(pipe_tree)
    copy_gap_tools(pipe_tree)
    write_stub(pipe_tree / "bin" / "kubectl",
               "#!/bin/sh\n[ \"$*\" = 'config current-context' ] && echo rehearsal-ctx\nexit 0\n")
    write_signed_manifest(pipe_tree / "dist", f"sha: {IMAGE_SHA}\n", origin="gap", key=gap_release_key())
    namespace = "mfr-reh" if target == "rehearsal" else "mfr-prod"
    (pipe_tree / "airgap.env").write_text(f"NAMESPACE='{namespace}'\nINTERNAL_REGISTRY='reg.internal:5000'\n")
    installed = installed_workspace(pipe_tree, "NAMESPACE='mfr-prod'\nINTERNAL_REGISTRY='reg.live'\n")
    operator = {"IMAGE_SHA": IMAGE_SHA, "STORAGE_CLASS": "standard", "EMBED_MODEL": "embed-v1",
                "DENSE_DIM": "768", "EMBED_MODEL_REVISION": "rev-1", "EMBED_BASE_URL": "http://vllm:8000/v1",
                "OPENWEBUI_ENABLED": "false", "CORPUS_PVC": "corpus-pvc",
                "GAP_REHEARSAL_INSTALLED_WORKSPACE": str(installed),
                "GAP_REHEARSAL_KUBE_CONTEXT": "rehearsal-ctx"}
    r = _run_task(pipe_tree, task, "airgap:pipeline", "AIRGAP_DRYRUN=1", extra_env=operator)
    if target == "rehearsal":
        assert r.returncode == 0, r.stdout + r.stderr
        guarded = "==> Gap release rehearsal: namespace=mfr-reh registry=reg.internal:5000 context=rehearsal-ctx"
        assert r.stdout.count(guarded) == 2, r.stdout  # deploy and ingest
        assert "PIPELINE DRY-RUN COMPLETE" in r.stdout
        assert "-n mfr-prod" not in r.stdout
    else:
        assert r.returncode != 0
        assert "the rehearsal deploy would target the installed release's namespace" in r.stderr
        assert "STAGE 4/5" not in r.stdout and "-n mfr-prod" not in r.stdout


# --- an airgap.env export never declares a gap release stage -----------------


def _gap_pipeline_tree(pipe_tree, airgap_env: str, *, dryrun: bool):
    """A signed gap bundle in a Task workspace whose clients log their args to tool.log;
    returns (task, log, operator environment)."""
    from tests.helpers_airgap import (
        copy_gap_tools,
        gap_release_anchor,
        gap_release_key,
        release_anchor,
        release_identity,
        write_git_identity_stub,
        write_signed_manifest,
    )

    task = _task_tree(pipe_tree)
    copy_gap_tools(pipe_tree)
    write_git_identity_stub(pipe_tree, IMAGE_SHA)
    log = pipe_tree / "tool.log"
    # The namespace has the Secret keys and OpenObserve credentials validate reads.
    recording = ('#!/bin/sh\nprintf \'%s %s\\n\' "${0##*/}" "$*" >> "$TOOL_LOG"\n'
                 '[ "$*" = \'config current-context\' ] && echo rehearsal-ctx\n'
                 'case "$*" in *"get secret openobserve-credentials "*jsonpath=*) printf %s VGVzdC1wYXNzMQ== ;;\n'
                 '  *go-template=*) echo present ;; esac\nexit 0\n')
    for name in ("kubectl", "oc"):
        write_stub(pipe_tree / "bin" / name, recording)
    if dryrun:
        write_stub(pipe_tree / "bin" / "skopeo", recording)
        write_signed_manifest(pipe_tree / "dist", f"sha: {IMAGE_SHA}\n", origin="gap", key=gap_release_key())
    else:
        # A complete signed gap bundle, so a run past the guard reaches the
        # first push (the load suite's bundle and registry stub, its gap key).
        from tests.helpers_airgap import GAP_MANIFEST_LINES
        from tests.helpers_task_artifact import copy_task_tools
        from tests.test_airgap_load_sh import (
            STUB_SKOPEO,
            _edit_manifest_and_resign,
            _make_artifacts,
        )

        artdir = pipe_tree / "dist"
        _make_artifacts(artdir, sha=IMAGE_SHA)
        shutil.copy(gap_release_key(), artdir / "signing.key")
        (artdir / "sneakernet-signing.pub").unlink()
        # The packed MANIFEST binds the vendored chart (deploy's preflight, which
        # stage 1 runs), as pack.sh writes it.
        chart_sha = hashlib.sha256(next((pipe_tree / "charts").glob("qdrant-*.tgz")).read_bytes()).hexdigest()
        _edit_manifest_and_resign(artdir, lambda text: text.replace("origin: upstream\n",
                                                                    "origin: gap\n" + GAP_MANIFEST_LINES)
                                  + f"chart_sha256: {chart_sha}\n")
        copy_task_tools(pipe_tree)
        write_stub(pipe_tree / "bin" / "skopeo", STUB_SKOPEO)
    identity = release_identity(pipe_tree / "dist")
    (pipe_tree / "airgap.env").write_text(airgap_env.format(identity=identity, root=pipe_tree))
    operator = {"IMAGE_SHA": IMAGE_SHA, "STORAGE_CLASS": "standard", "EMBED_MODEL": "embed-v1",
                "DENSE_DIM": "768", "EMBED_MODEL_REVISION": "rev-1", "EMBED_BASE_URL": "http://vllm:8000/v1",
                "OPENWEBUI_ENABLED": "false", "CORPUS_PVC": "corpus-pvc", "TOOL_LOG": str(log),
                "HELM_LOG": str(log), "SKOPEO_LOG": str(log), "SKOPEO_STATE": str(pipe_tree / "skopeo-state"),
                "AIRGAP_DRYRUN": "1" if dryrun else "0",
                "SNEAKERNET_TRUSTED_PUB": str(release_anchor()),
                "SNEAKERNET_GAP_TRUSTED_PUB": str(gap_release_anchor())}
    return task, log, operator


_LIVE_WORKSPACE_ENV = "NAMESPACE='mfr-prod'\nINTERNAL_REGISTRY='reg.live'\n"
_FILE_DECLARATIONS = {
    # An airgap.env copied from the promoted (live) workspace, whose runbook
    # step 8 shell line was pasted into the file as an export.
    "promotion": "export GAP_PROMOTE_IDENTITY='{identity}'\n",
    # A file-declared rehearsal against a decoy "installed" workspace that does
    # not name the live namespace, so the rehearsal guard alone would pass.
    "rehearsal": ("export GAP_REHEARSAL_INSTALLED_WORKSPACE='{root}/installed'\n"
                  "export GAP_REHEARSAL_KUBE_CONTEXT='rehearsal-ctx'\n"),
}


@pytest.mark.parametrize("dryrun", [True, False], ids=["dry-run", "live"])
@pytest.mark.parametrize("declared", list(_FILE_DECLARATIONS))
def test_task_pipeline_ignores_a_gap_stage_exported_from_airgap_env(pipe_tree, declared, dryrun):
    """pipeline.sh sources airgap.env, but stage declarations come from the process env only:
    the file's export is ignored and the undeclared gap bundle is refused before any write call."""
    from tests.helpers_airgap import installed_workspace

    task, log, operator = _gap_pipeline_tree(pipe_tree, _LIVE_WORKSPACE_ENV + _FILE_DECLARATIONS[declared],
                                             dryrun=dryrun)
    installed_workspace(pipe_tree, "NAMESPACE='mfr-old'\nINTERNAL_REGISTRY='reg.old'\n")
    r = _run_task(pipe_tree, task, "airgap:pipeline", extra_env=operator)
    assert r.returncode != 0, r.stdout + r.stderr
    assert "this checkout is a gap release (origin: gap): it runs only as a declared" in r.stderr, r.stderr
    assert "Gap release promotion" not in r.stdout and "Gap release rehearsal" not in r.stdout
    # Dry-run load previews before its guard; deploy (stage 3) then refuses.
    assert "-n mfr-prod" not in r.stdout and "STAGE 4/5" not in r.stdout
    assert "PIPELINE DRY-RUN COMPLETE" not in r.stdout
    calls = log.read_text().splitlines() if log.exists() else []
    # The registry stub logs "copy ..."; the cluster stubs log "<client> <args>";
    # the helm stub one argument per line.
    writes = [c for c in calls if c.split()[:1] == ["copy"] or c.split()[:2] == ["skopeo", "copy"] or
              set(c.split()) & {"upgrade", "install", "apply", "create", "delete", "new-project", "patch"}]
    assert writes == [], writes


def test_task_pipeline_operator_rehearsal_wins_over_a_promotion_exported_from_airgap_env(pipe_tree):
    """The file's export is ignored, not merged: no 'both declared' refusal; its identity
    reaches no stage."""
    from tests.helpers_airgap import installed_workspace

    task, _log, operator = _gap_pipeline_tree(
        pipe_tree, "NAMESPACE='mfr-reh'\nINTERNAL_REGISTRY='reg.internal:5000'\n" + _FILE_DECLARATIONS["promotion"],
        dryrun=True)
    # A space in the declared path survives the restore and the re-export.
    installed = installed_workspace(pipe_tree / "live workspace", _LIVE_WORKSPACE_ENV)
    operator.update({"GAP_REHEARSAL_INSTALLED_WORKSPACE": str(installed),
                     "GAP_REHEARSAL_KUBE_CONTEXT": "rehearsal-ctx"})
    r = _run_task(pipe_tree, task, "airgap:pipeline", extra_env=operator)
    assert r.returncode == 0, r.stdout + r.stderr
    guarded = "==> Gap release rehearsal: namespace=mfr-reh registry=reg.internal:5000 context=rehearsal-ctx"
    assert r.stdout.count(guarded) == 2, r.stdout  # deploy and ingest
    assert "declares both" not in r.stderr and "Gap release promotion" not in r.stdout
    assert "-n mfr-prod" not in r.stdout


def test_task_pipeline_runs_a_recorded_promotion_without_the_export(pipe_tree):
    """A declared promotion whose deploy fails records nothing (next undeclared run refused at
    stage 2); once recorded, the next undeclared run proceeds as that promotion, and a changed
    NAMESPACE is refused before any write."""
    from tests.helpers_airgap import record_gap_promotion, release_identity

    task, log, operator = _gap_pipeline_tree(pipe_tree, _LIVE_WORKSPACE_ENV, dryrun=False)
    identity = release_identity(pipe_tree / "dist")

    def copies():
        calls = log.read_text().splitlines() if log.exists() else []
        return [c for c in calls if c.split()[:1] == ["copy"] or c.split()[:2] == ["skopeo", "copy"]]

    first = _run_task(pipe_tree, task, "airgap:pipeline", extra_env={**operator, "GAP_PROMOTE_IDENTITY": identity})
    assert first.returncode != 0, "the fixture's deploy stage fails after the guard"
    assert copies(), first.stdout + first.stderr
    assert "recorded" not in first.stdout
    assert not (pipe_tree / "dist" / "gap-promotion.txt").exists()
    log.unlink(missing_ok=True)
    refused = _run_task(pipe_tree, task, "airgap:pipeline", extra_env=operator)
    assert refused.returncode != 0
    assert "this checkout is a gap release (origin: gap)" in refused.stderr
    assert copies() == []

    record_gap_promotion(pipe_tree, identity, "mfr-prod", "reg.live")
    second = _run_task(pipe_tree, task, "airgap:pipeline", extra_env=operator)
    assert "this checkout is a gap release (origin: gap)" not in second.stderr, second.stdout + second.stderr
    recorded = (f"==> Gap release promotion: release identity {identity} (recorded at promotion in "
                "dist/gap-promotion.txt)")
    # Read by every writing stage the run reaches: load (stage 2) and deploy (stage 3).
    assert second.stdout.count(recorded) == 2, second.stdout + second.stderr
    assert copies(), "the recorded promotion loads without the export"
    # Counterexample: the workspace now names another target; refused at stage 2.
    log.unlink(missing_ok=True)
    (pipe_tree / "airgap.env").write_text("NAMESPACE='mfr-other'\nINTERNAL_REGISTRY='reg.live'\n")
    moved = _run_task(pipe_tree, task, "airgap:pipeline", extra_env=operator)
    assert moved.returncode != 0
    assert "the gap promotion marker (dist/gap-promotion.txt) does not hold here (namespace differs)" in moved.stderr
    assert copies() == []
