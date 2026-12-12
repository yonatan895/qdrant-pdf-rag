"""Operator key registry (`scripts/airgap/operator_keys.py`) and airgap:config show/check.

The registry stays in exact sync with common.sh, taskfiles/airgap.yml,
airgap.env.example and the extension-surface fixture. Every OPERATOR_ENV_KEYS
entry set only in airgap.env reaches map_values.py and model_config.py, while
CI_REHEARSAL, AIRGAP_UNVERIFIED_CHECKOUT and GAP_* stay process-env-only.
"""

from __future__ import annotations

import ast
import builtins
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.helpers_airgap import (
    REPO,
    STUB_TOOL,
    connected_checkout,
    copy_chart,
    install_rendering_helm,
    make_bin_tree,
    run_sh,
    system_path,
    write_stub,
)

REGISTRY = REPO / "scripts" / "airgap" / "operator_keys.py"
CONFIG_TOOL = REPO / "scripts" / "airgap" / "config_tool.py"
CONFIG_SH = REPO / "scripts" / "airgap" / "config.sh"


def _run_isolated_py(script: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    clean_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    if env:
        clean_env.update(env)
    return subprocess.run(
        [sys.executable, "-I", str(script), *args],
        cwd=REPO,
        env=clean_env,
        capture_output=True,
        text=True,
        check=False,
    )


# ------------------------------------------------------------------ Registry & Sync


def test_registry_and_config_tool_are_stdlib_only_under_python_I():
    for script in (REGISTRY, CONFIG_TOOL):
        r = _run_isolated_py(script, "--help")
        assert r.returncode == 0, f"{script.name} failed under python3 -I: {r.stderr}"
    r = _run_isolated_py(REGISTRY, "--check")
    assert r.returncode == 0, f"operator_keys --check failed:\n{r.stdout}\n{r.stderr}"


# The operator's host runs these with its own python3, 3.9 or newer (pyproject.toml, the note
# on bastion scripts); the documented bastion pod's 3.14 would hide a newer construct.
HOST_PYTHON_SCRIPTS = sorted((REPO / "scripts" / "airgap").glob("*.py"))
# The registry, the tunables it reads and the scripts that import them: standard library only.
HOST_PYTHON_IMPORT_CHAIN = ("tunables", "model_config", "operator_keys", "map_values", "config_tool")


def _evaluated_type_unions(tree: ast.Module) -> list[tuple[int, str]]:
    """`X | Y` between types where Python evaluates it (TypeError before 3.10): everywhere
    but an annotation of a module with `from __future__ import annotations`."""
    deferred = any(isinstance(node, ast.ImportFrom) and node.module == "__future__"
                   and any(alias.name == "annotations" for alias in node.names) for node in tree.body)
    annotations: set[int] = set()
    for node in ast.walk(tree) if deferred else ():
        for field in ("annotation", "returns"):
            held = getattr(node, field, None)
            if isinstance(held, ast.AST):
                annotations.update(id(part) for part in ast.walk(held))

    def is_type(node: ast.expr) -> bool:
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
            return is_type(node.left) or is_type(node.right)
        if isinstance(node, ast.Subscript):
            return is_type(node.value)
        if isinstance(node, ast.Constant):
            return node.value is None
        return isinstance(node, ast.Name) and isinstance(getattr(builtins, node.id, None), type)

    unions = [node for node in ast.walk(tree) if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr)]
    inner = {id(part) for node in unions for part in (node.left, node.right)}
    return [(node.lineno, ast.unparse(node)) for node in unions
            if id(node) not in inner and id(node) not in annotations and is_type(node)]


def test_the_operator_scripts_run_on_the_hosts_python_39():
    """Each script parses as Python 3.9 and evaluates no type union at run time (an
    annotation is not evaluated; a module-level alias, a cast or an isinstance argument is).
    With a python3.9 on PATH, that interpreter also imports the registry chain, so an
    import-time construct the reading misses fails there; without one the reading alone
    decides, and the test never skips (a skipped test fails the unit lanes)."""
    assert _evaluated_type_unions(ast.parse("from __future__ import annotations\nA = int | None\n")) == [
        (2, "int | None")]
    assert _evaluated_type_unions(ast.parse("A: int | None = None\n")) == [(1, "int | None")]
    assert _evaluated_type_unions(ast.parse(
        "from __future__ import annotations\nA: int | None = None\nB = C | frozenset({1})\n")) == []
    assert {path.name for path in HOST_PYTHON_SCRIPTS} >= {f"{name}.py" for name in HOST_PYTHON_IMPORT_CHAIN}
    found = []
    for path in HOST_PYTHON_SCRIPTS:
        source = path.read_text(encoding="utf-8")
        ast.parse(source, filename=str(path), feature_version=(3, 9))  # match, except*, 3.10+ syntax
        found += [(path.name, *union) for union in _evaluated_type_unions(ast.parse(source))]
    assert found == []
    python39 = sys.executable if sys.version_info[:2] == (3, 9) else shutil.which("python3.9")
    if python39 is None:
        return
    program = ("import sys; sys.path.append(sys.argv[1]); "
               + "; ".join(f"import {name}" for name in HOST_PYTHON_IMPORT_CHAIN))
    r = subprocess.run([python39, "-I", "-c", program, str(REPO / "scripts" / "airgap")],
                       cwd=REPO, env={"PATH": "/usr/bin:/bin"}, capture_output=True, text=True, check=False)
    assert r.returncode == 0, r.stderr


def test_registry_entries_are_complete_and_well_typed():
    from scripts.airgap.operator_keys import (
        KEY_TYPES,
        OPERATOR_KEYS,
        OPERATOR_KEYS_BY_NAME,
        VALID_SURFACES,
    )

    assert len(OPERATOR_KEYS) >= 128
    assert len(OPERATOR_KEYS_BY_NAME) == len(OPERATOR_KEYS), "duplicate key name in registry"
    for entry in OPERATOR_KEYS:
        assert re.fullmatch(r"[A-Z][A-Z0-9_]+", entry.name), entry.name
        assert entry.section.strip(), entry.name
        assert entry.key_type in KEY_TYPES, (entry.name, entry.key_type)
        assert entry.description.strip(), entry.name
        assert entry.surfaces and entry.surfaces <= VALID_SURFACES, (entry.name, entry.surfaces)
        assert "shell_snapshot" in entry.surfaces, entry.name
        # A site tunable is set in the operator file or the environment; the Task bridge does not carry it.
        assert ("task_bridge" in entry.surfaces) != ("tunable" in entry.surfaces), entry.name
        if entry.key_type == "enum":
            assert entry.allowed_values, f"enum key {entry.name} must declare allowed_values"
        if "mapper" in entry.surfaces:
            assert entry.helm_path, f"mapper key {entry.name} must declare helm_path"


def test_registry_matches_common_sh_taskfile_example_and_extension_surface():
    from scripts.airgap.model_config import RETIRED_KEYS
    from scripts.airgap.operator_keys import (
        OPERATOR_KEYS,
        ci_only_example_keys,
        example_keys,
        operator_env_keys,
        render_taskfile_bridge,
        task_bridge_keys,
    )

    common_text = (REPO / "scripts" / "airgap" / "common.sh").read_text(encoding="utf-8")
    m = re.search(r'^OPERATOR_ENV_KEYS="([^"]+)"', common_text, re.MULTILINE)
    assert m is not None
    assert m.group(1).split() == list(operator_env_keys())

    taskfile_text = (REPO / "taskfiles" / "airgap.yml").read_text(encoding="utf-8")
    m_task = re.search(r'^\s+TASK_OP_KEYS:\s*"([^"]+)"', taskfile_text, re.MULTILINE)
    assert m_task is not None
    assert m_task.group(1).split() == list(task_bridge_keys())
    expected_block = render_taskfile_bridge()
    assert expected_block in taskfile_text, (
        "taskfiles/airgap.yml operator_env block drifted from operator_keys.render_taskfile_bridge()"
    )

    example_text = (REPO / "airgap.env.example").read_text(encoding="utf-8")
    found_example_keys = set(re.findall(r"(?m)^#?[ \t]*([A-Z][A-Z0-9_]*)=.*", example_text))
    expected_example_keys = set(example_keys()) | set(ci_only_example_keys(REPO))
    assert found_example_keys == expected_example_keys

    # Every registry section for example keys appears verbatim as `# --- <section> ---`
    example_sections = set(re.findall(r"(?m)^# --- (.+?) ---$", example_text))
    for entry in OPERATOR_KEYS:
        if "example" in entry.surfaces:
            assert entry.section in example_sections, (entry.name, entry.section)

    ext = json.loads((REPO / "tests" / "fixtures" / "extension-surface.json").read_text(encoding="utf-8"))
    assert set(ext["current"]["airgap_env_keys"]) == expected_example_keys
    assert set(ext["current"]["retired_env_keys"]) == {k for k, _, _ in RETIRED_KEYS}


def test_registry_mapper_helm_paths_match_extension_surface_chart_values():
    from scripts.airgap.operator_keys import OPERATOR_KEYS

    ext = json.loads((REPO / "tests" / "fixtures" / "extension-surface.json").read_text(encoding="utf-8"))
    chart_paths = {p.split(":", 1)[1] for p in ext["current"]["chart_values"] if p.startswith("mainframe-rag:")}
    for entry in OPERATOR_KEYS:
        if "mapper" not in entry.surfaces:
            continue
        assert entry.helm_path is not None
        # Either exact leaf path or prefix of nested paths (e.g. images.agent -> images.agent.repository)
        assert entry.helm_path in chart_paths or any(
            p.startswith(entry.helm_path + ".") for p in chart_paths
        ), f"{entry.name} declares helm_path={entry.helm_path!r} not in chart_values"


def test_every_operator_env_key_from_airgap_env_file_only_reaches_map_values_and_model_config(tmp_path):
    """Process-env-only keys (CI_REHEARSAL, AIRGAP_UNVERIFIED_CHECKOUT) assigned in
    airgap.env are never honored."""
    from scripts.airgap.operator_keys import operator_env_keys

    make_bin_tree(tmp_path, ["common.sh"])
    write_stub(tmp_path / "bin" / "helm", "#!/bin/sh\necho v4.3.0+g0000000\n")
    keys = list(operator_env_keys())

    map_log = tmp_path / "map_env.json"
    mc_log = tmp_path / "mc_env.json"
    (tmp_path / "scripts" / "airgap" / "map_values.py").write_text(
        f"import json, os\nopen({str(map_log)!r}, 'w').write(json.dumps(dict(os.environ)))\n",
        encoding="utf-8",
    )
    (tmp_path / "scripts" / "airgap" / "model_config.py").write_text(
        f"import json, os\nopen({str(mc_log)!r}, 'w').write(json.dumps(dict(os.environ)))\n",
        encoding="utf-8",
    )

    # Plain unexported assignments, plus process-env-only keys the file must not set.
    expected = {k: f"from-file-{k}" for k in keys}
    expected["AIRGAP_DRYRUN"] = "0"
    expected["AIRGAP_ENV"] = str(tmp_path / "airgap.env")
    expected["OPENWEBUI_OIDC_ALLOWED_ROLES"] = "users"
    expected["OPENWEBUI_OIDC_ADMIN_ROLES"] = "admins"
    lines = [f"{k}='{v}'" for k, v in expected.items()]
    lines.append("CI_REHEARSAL=1")
    lines.append("AIRGAP_UNVERIFIED_CHECKOUT=1")
    (tmp_path / "airgap.env").write_text("\n".join(lines) + "\n", encoding="utf-8")

    harness = tmp_path / "scripts" / "airgap" / "probe.sh"
    harness.write_text(
        "#!/bin/sh\n"
        '. "$(dirname -- "$0")/common.sh"\n'
        "validate_model_config\n"
        "map_app_values\n",
        encoding="utf-8",
    )
    # Clean caller env: no OPERATOR_ENV_KEYS entry is exported.
    env = {"PATH": system_path(tmp_path / "bin")}
    r = run_sh(harness, env, tmp_path)
    assert r.returncode == 0, f"probe failed: {r.stderr}\n{r.stdout}"

    mc_seen = json.loads(mc_log.read_text(encoding="utf-8"))
    map_seen = json.loads(map_log.read_text(encoding="utf-8"))
    for k, want in expected.items():
        if k == "AIRGAP_ENV":
            # AIRGAP_ENV assigned inside airgap.env still reaches both children.
            assert mc_seen.get(k) == want, f"model_config missed {k}"
            assert map_seen.get(k) == want, f"map_values missed {k}"
        else:
            assert mc_seen.get(k) == want, f"model_config missed {k}: got {mc_seen.get(k)!r}"
            assert map_seen.get(k) == want, f"map_values missed {k}: got {map_seen.get(k)!r}"

    # Process-env-only opt-ins assigned in airgap.env must stay empty / unhonored
    assert mc_seen.get("CI_REHEARSAL", "") == ""
    assert map_seen.get("CI_REHEARSAL", "") == ""
    assert mc_seen.get("AIRGAP_UNVERIFIED_CHECKOUT", "") == ""
    assert map_seen.get("AIRGAP_UNVERIFIED_CHECKOUT", "") == ""


# ------------------------------------------------------------------ airgap:config show & check


def _run_config_sh(tmp_path: Path, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["sh", str(tmp_path / "scripts" / "airgap" / "config.sh"), *args],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_config_show_groups_by_section_marks_default_vs_set_and_protects_secrets(tmp_path):
    """CLI/env > file > default precedence; secret refs shown by Secret name only;
    sensitive values redacted."""
    make_bin_tree(tmp_path, ["common.sh", "config.sh"])
    env_file = tmp_path / "site.env"
    env_file.write_text(
        "INTERNAL_REGISTRY=reg.site.internal/rag\n"
        "NAMESPACE=file-ns\n"
        "STORAGE_CLASS=gp3-csi\n"
        "GATEWAY_BASE_URL=https://gw.site.internal/v1\n"
        "GATEWAY_API_KEY_SECRET=site-gw-secret\n"
        "TRACE_QUERY_PASSWORD=super-secret-trace-pw\n",
        encoding="utf-8",
    )
    env = {
        "PATH": system_path(tmp_path / "bin"),
        "AIRGAP_ENV": str(env_file),
        "NAMESPACE": "cli-override-ns",
        "LLM_API_KEY": "sk-ambient-must-never-appear",
    }
    r = _run_config_sh(tmp_path, env, "show")
    assert r.returncode == 0, r.stderr
    out = r.stdout

    assert "[Internal registry (push from air-gap, pulled in-cluster)]" in out
    assert "[Target namespace / cluster]" in out
    assert "[Gateway API key (LiteLLM, all model legs)]" in out

    assert "NAMESPACE = cli-override-ns" in out
    assert "[set (env)]" in out
    assert "INTERNAL_REGISTRY = reg.site.internal/rag" in out
    assert "[set (file)]" in out
    assert "QDRANT_RELEASE = qdrant" in out
    assert "[default]" in out

    assert "GATEWAY_API_KEY_SECRET = site-gw-secret (secret-ref)" in out
    assert "TRACE_QUERY_PASSWORD = <redacted>" in out
    assert "super-secret-trace-pw" not in out + r.stderr
    assert "sk-ambient-must-never-appear" not in out + r.stderr


def test_config_check_passes_for_valid_airgap_env(tmp_path):
    make_bin_tree(tmp_path, ["common.sh", "config.sh"])
    env_file = tmp_path / "valid.env"
    env_file.write_text(
        "INTERNAL_REGISTRY=reg.example.internal/rag\n"
        "NAMESPACE=mainframe-rag\n"
        "STORAGE_CLASS=gp3-csi\n"
        "EMBED_BASE_URL=https://gw.example.internal/v1\n"
        "EMBED_MODEL=embed-v1\n"
        "DENSE_DIM=4096\n"
        "EMBED_MODEL_REVISION=rev-2026-11\n"
        "OPENWEBUI_ENABLED=false\n"
        "QDRANT_SHARD_NUMBER=6\n"
        "QDRANT_REPLICATION_FACTOR=3\n"
        "QDRANT_WRITE_CONSISTENCY_FACTOR=2\n",
        encoding="utf-8",
    )
    env = {"PATH": system_path(tmp_path / "bin"), "AIRGAP_ENV": str(env_file)}
    r = _run_config_sh(tmp_path, env, "check")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "OK:" in r.stdout


def test_config_check_catches_unknown_key_with_did_you_mean(tmp_path):
    make_bin_tree(tmp_path, ["common.sh", "config.sh"])
    env_file = tmp_path / "typo.env"
    env_file.write_text(
        "EMBED_MODLE=secret-value-never-echo\n"
        "INGEST_WORKER=8\n"
        "TOTALLY_UNKNOWN_XYZ=123\n",
        encoding="utf-8",
    )
    env = {"PATH": system_path(tmp_path / "bin"), "AIRGAP_ENV": str(env_file)}
    r = _run_config_sh(tmp_path, env, "check")
    assert r.returncode != 0
    combined = r.stdout + r.stderr
    assert "EMBED_MODLE" in combined and "did you mean" in combined and "EMBED_MODEL" in combined
    assert "INGEST_WORKER" in combined and "INGEST_WORKERS" in combined
    assert "TOTALLY_UNKNOWN_XYZ" in combined
    assert "secret-value-never-echo" not in combined


def test_config_check_catches_type_bound_mutual_exclusion_and_deprecated_issues(tmp_path):
    make_bin_tree(tmp_path, ["common.sh", "config.sh"])
    env_file = tmp_path / "bad.env"
    env_file.write_text(
        "CHAT_MAX_TURNS=999\n"
        "REQUEST_DEADLINE_S=300\n"
        "LLM_EFFORT_TRANSPORT=invalid-transport\n"
        "CHAT_CONDENSE_ENABLED=true\n"
        "CHAT_FOLLOWUP_ANCHOR_ENABLED=true\n"
        "INGEST_AUTHORIZE_FROM_CATALOG=true\n"
        "SERVICEMONITOR_ENABLED=true\n"
        "METRICS_ENABLED=false\n"
        "EMBED_MODE=hash\n"
        "STORAGE_CLASS=nfs-csi\n"
        "OPENWEBUI_ENABLED=false\n"
        "CI_REHEARSAL=1\n",
        encoding="utf-8",
    )
    env = {"PATH": system_path(tmp_path / "bin"), "AIRGAP_ENV": str(env_file)}
    r = _run_config_sh(tmp_path, env, "check")
    assert r.returncode != 0
    combined = r.stdout + r.stderr
    assert "CHAT_MAX_TURNS" in combined
    assert "REQUEST_DEADLINE_S" in combined
    assert "LLM_EFFORT_TRANSPORT" in combined
    assert "CHAT_CONDENSE_ENABLED and CHAT_FOLLOWUP_ANCHOR_ENABLED are mutually exclusive" in combined
    assert "INGEST_AUTHORIZE_FROM_CATALOG requires INGEST_RETIRE_DOCS" in combined
    assert "SERVICEMONITOR_ENABLED" in combined
    assert "EMBED_MODE=hash" in combined
    assert "STORAGE_CLASS" in combined
    assert "CI_REHEARSAL" in combined
    assert "invalid-transport" not in combined


@pytest.mark.parametrize("key", ["GAP_PROMOTE_IDENTITY", "GAP_REHEARSAL_INSTALLED_WORKSPACE",
                                 "GAP_REHEARSAL_KUBE_CONTEXT"])
def test_config_check_names_the_gap_stage_declarations_process_environment_only(tmp_path, key):
    """common.sh ignores an airgap.env stage declaration; config check names it as such,
    not as an unknown key."""
    make_bin_tree(tmp_path, ["common.sh", "config.sh"])
    env_file = tmp_path / "gap.env"
    env_file.write_text(f"OPENWEBUI_ENABLED=false\n{key}='declared-in-file'\n", encoding="utf-8")
    env = {"PATH": system_path(tmp_path / "bin"), "AIRGAP_ENV": str(env_file)}
    r = _run_config_sh(tmp_path, env, "check")
    combined = r.stdout + r.stderr
    assert r.returncode != 0, combined
    assert f"{key} is honored from the process environment only and must not be set in airgap.env" in combined
    assert "unknown key" not in combined
    assert "declared-in-file" not in combined


def test_config_check_reports_deprecated_and_retired_keys(tmp_path):
    make_bin_tree(tmp_path, ["common.sh", "config.sh"])
    dep_file = tmp_path / "deprecated.env"
    dep_file.write_text(
        "INGEST_ALIAS_PUBLISH=true\n"
        "OPENWEBUI_ENABLED=false\n",
        encoding="utf-8",
    )
    env = {"PATH": system_path(tmp_path / "bin"), "AIRGAP_ENV": str(dep_file)}
    r = _run_config_sh(tmp_path, env, "check")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "WARNING:" in r.stdout + r.stderr and "INGEST_ALIAS_PUBLISH" in r.stdout + r.stderr

    ret_file = tmp_path / "retired.env"
    ret_file.write_text("REGISTRY_INTERNAL=secret-old-reg\nOPENWEBUI_ENABLED=false\n", encoding="utf-8")
    env["AIRGAP_ENV"] = str(ret_file)
    r2 = _run_config_sh(tmp_path, env, "check")
    assert r2.returncode != 0
    assert "REGISTRY_INTERNAL" in r2.stdout + r2.stderr
    assert "secret-old-reg" not in r2.stdout + r2.stderr


def _validate_tree(tmp_path):
    make_bin_tree(tmp_path, ["common.sh", "validate.sh"])
    copy_chart(tmp_path)
    # validate renders the release with deploy's preflight: the Qdrant
    # values file and the pinned Helm.
    shutil.copy(REPO / "charts" / "qdrant-openshift.values.yaml", tmp_path / "charts")
    for name in ("skopeo", "helm", "kubectl", "oc"):
        write_stub(tmp_path / "bin" / name, STUB_TOOL)
    install_rendering_helm(tmp_path)


def test_validate_runs_config_check_as_non_fatal_warning(tmp_path):
    """An unknown-key typo emits a WARNING with its suggestion without failing validate.sh."""
    _validate_tree(tmp_path)
    env_file = tmp_path / "typo.env"
    env_file.write_text("EMBED_MODLE=typo-value\n", encoding="utf-8")
    env = {
        "PATH": system_path(tmp_path / "bin"),
        "AIRGAP_DRYRUN": "1",
        "AIRGAP_ENV": str(env_file),
        "IMAGE_SHA": "b" * 40,
        "INTERNAL_REGISTRY": "reg.internal:5000",
        "NAMESPACE": "mainframe-rag",
        "STORAGE_CLASS": "standard",
        "EMBED_MODEL": "ibm-granite/granite-embedding-125m-english",
        "DENSE_DIM": "768",
        "EMBED_MODEL_REVISION": "rev-1",
        "EMBED_BASE_URL": "http://vllm:8000/v1",
        "OPENWEBUI_ENABLED": "false",
        "QDRANT_SHARD_NUMBER": "1",
        "QDRANT_REPLICATION_FACTOR": "1",
        "QDRANT_WRITE_CONSISTENCY_FACTOR": "1",
    }
    connected_checkout(env, set())
    r = run_sh(tmp_path / "scripts" / "airgap" / "validate.sh", env, tmp_path)
    assert r.returncode == 0, r.stderr
    combined = r.stdout + r.stderr
    assert "WARNING:" in combined
    assert "EMBED_MODLE" in combined
    assert "EMBED_MODEL" in combined
    assert "typo-value" not in combined


def test_validate_clean_env_emits_no_config_check_warning(tmp_path):
    _validate_tree(tmp_path)
    env_file = tmp_path / "clean.env"
    env_file.write_text(
        "INTERNAL_REGISTRY=reg.internal:5000\n"
        "NAMESPACE=mainframe-rag\n"
        "STORAGE_CLASS=standard\n"
        "EMBED_MODEL=ibm-granite/granite-embedding-125m-english\n"
        "DENSE_DIM=768\n"
        "EMBED_MODEL_REVISION=rev-1\n"
        "EMBED_BASE_URL=http://vllm:8000/v1\n"
        "OPENWEBUI_ENABLED=false\n"
        "QDRANT_SHARD_NUMBER=1\n"
        "QDRANT_REPLICATION_FACTOR=1\n"
        "QDRANT_WRITE_CONSISTENCY_FACTOR=1\n",
        encoding="utf-8",
    )
    env = {
        "PATH": system_path(tmp_path / "bin"),
        "AIRGAP_DRYRUN": "1",
        "AIRGAP_ENV": str(env_file),
        "IMAGE_SHA": "b" * 40,
    }
    connected_checkout(env, set())
    r = run_sh(tmp_path / "scripts" / "airgap" / "validate.sh", env, tmp_path)
    assert r.returncode == 0, r.stderr
    assert "WARNING: config check:" not in r.stdout + r.stderr


def test_registry_chart_env_declarations_exist_in_chart_templates():
    from scripts.airgap.operator_keys import OPERATOR_KEYS

    templates = REPO / "charts" / "mainframe-rag" / "templates"
    templates_text = "\n".join(
        p.read_text(encoding="utf-8") for p in sorted([*templates.glob("*.yaml"), *templates.glob("*.tpl")])
    )
    for entry in OPERATOR_KEYS:
        if "chart_env" not in entry.surfaces:
            continue
        assert entry.chart_env, f"{entry.name} declares chart_env surface without env var names"
        for var in entry.chart_env:
            assert var in templates_text, f"{entry.name} chart_env {var!r} not found in chart templates"


def test_operator_keys_check_detects_surface_drift(tmp_path):
    from scripts.airgap.operator_keys import check_sync

    for rel in (
        "scripts/airgap/common.sh",
        "taskfiles/airgap.yml",
        "airgap.env.example",
        "tests/fixtures/extension-surface.json",
        "charts/mainframe-rag/values.schema.json",
    ):
        dst = tmp_path / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO / rel, dst)

    assert check_sync(tmp_path) == []

    common = tmp_path / "scripts/airgap/common.sh"
    before = common.read_text(encoding="utf-8")
    assert before.count(" TRACE_TIMEOUT ") == 1  # only in OPERATOR_ENV_KEYS
    common.write_text(before.replace(" TRACE_TIMEOUT ", " "), encoding="utf-8")
    findings = check_sync(tmp_path)
    assert any("OPERATOR_ENV_KEYS" in f and "TRACE_TIMEOUT" in f for f in findings)

    # Drop a key from _RETIRED_ENV_KEYS in common.sh: the exported retired-key
    # guard must match model_config.RETIRED_KEYS, not a hand-kept copy.
    before = common.read_text(encoding="utf-8")
    assert before.count(' UI_ENABLED VLLM_BASE_URL"') == 1
    common.write_text(before.replace(' UI_ENABLED VLLM_BASE_URL"', ' UI_ENABLED"'), encoding="utf-8")
    findings = check_sync(tmp_path)
    assert any("_RETIRED_ENV_KEYS" in f and "VLLM_BASE_URL" in f for f in findings)


def test_check_sync_compares_schema_and_preflight_bounds(tmp_path, monkeypatch):
    """`operator_keys.py --check` itself (not only pytest) catches chart schema or
    preflight bounds drift."""
    from scripts.airgap import model_config
    from scripts.airgap.operator_keys import check_sync

    for rel in ("scripts/airgap/common.sh", "taskfiles/airgap.yml", "airgap.env.example",
                "tests/fixtures/extension-surface.json"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO / rel, tmp_path / rel)
    schema_rel = "charts/mainframe-rag/values.schema.json"
    (tmp_path / schema_rel).parent.mkdir(parents=True)
    schema = (REPO / schema_rel).read_text(encoding="utf-8")
    drifted = '"maxInputChars": { "type": "integer", "minimum": 999, "maximum": 1000000 }'
    assert schema.count('"maxInputChars": { "type": "integer", "minimum": 1000, "maximum": 1000000 }') == 1
    original = '"maxInputChars": { "type": "integer", "minimum": 1000, "maximum": 1000000 }'
    (tmp_path / schema_rel).write_text(schema.replace(original, drifted), encoding="utf-8")
    assert any("models.embedding.maxInputChars" in f and "EMBED_MAX_INPUT_CHARS" in f for f in check_sync(tmp_path))

    (tmp_path / schema_rel).write_text(schema, encoding="utf-8")
    assert check_sync(tmp_path) == []
    monkeypatch.setitem(model_config.INGEST_SECONDS_FIELDS, "EMBED_TIMEOUT_S", ("embedTimeoutSeconds", 9, 600))
    assert any("INGEST_SECONDS_FIELDS" in f and "EMBED_TIMEOUT_S" in f for f in check_sync(tmp_path))


def test_config_check_catches_remaining_cross_key_and_plaintext_rules(tmp_path):
    from scripts.airgap.config_tool import check_config

    env_file = tmp_path / "all_cross.env"
    env_file.write_text(
        "LLM_API_KEY=sk-secret-must-not-leak\n"
        "CI_APPROVED_REGISTRY=reg.ci.internal\n",
        encoding="utf-8",
    )
    errors, warnings = check_config(
        {
            "OPENWEBUI_ENABLED": "false",
            "OPENWEBUI_RATINGS_ENABLED": "true",
            "FEEDBACK_ENABLED": "false",
            "GATEWAY_API_KEY_SECRET_KEY": "api-key",
            "OPENOBSERVE_RUN_AS_ID": "10001",
            "OTEL_EXPORTER_OTLP_ENDPOINT": "off",
            "QDRANT_SHARD_NUMBER": "6",
            "QDRANT_REPLICATION_FACTOR": "2",
            "QDRANT_WRITE_CONSISTENCY_FACTOR": "3",
            "REQUEST_MAX_CONCURRENT": "4",
            "REQUEST_QUEUE_WAIT_S": "0",
            "LLM_MODEL_REASONING": "reasoner",
            "CONTEXTUAL_EMBED_ENABLED": "true",
        },
        env_file=env_file,
    )
    joined_errors = "\n".join(errors)
    assert "LLM_API_KEY" in joined_errors and "sk-secret-must-not-leak" not in joined_errors
    assert "OPENWEBUI_RATINGS_ENABLED=true requires FEEDBACK_ENABLED=true" in joined_errors
    assert "GATEWAY_API_KEY_SECRET_KEY requires GATEWAY_API_KEY_SECRET" in joined_errors
    assert "OPENOBSERVE_RUN_AS_ID requires the bundled OpenObserve" in joined_errors
    assert "QDRANT_WRITE_CONSISTENCY_FACTOR must not exceed QDRANT_REPLICATION_FACTOR" in joined_errors
    assert "REQUEST_QUEUE_WAIT_S must be greater than 0" in joined_errors
    assert "LLM_BASE_URL is required when LLM_MODEL_REASONING is set" in joined_errors
    assert "CONTEXT_LLM_MODEL is required when CONTEXTUAL_EMBED_ENABLED is set" in joined_errors
    assert any("CI_APPROVED_REGISTRY" in w for w in warnings)


def test_config_check_refuses_body_budget_below_cap_with_chart_defaults():
    """Budget >= cap; an empty side counts as its chart default (24 MiB / 128 MiB)."""
    from scripts.airgap.config_tool import check_config

    rule = "REQUEST_BODY_BUDGET_BYTES must be at least REQUEST_MAX_BODY_BYTES"
    for chosen, refused in (
        ({}, False),
        ({"REQUEST_MAX_BODY_BYTES": "134217728"}, False),
        ({"REQUEST_MAX_BODY_BYTES": "134217729"}, True),
        ({"REQUEST_BODY_BUDGET_BYTES": "25165823"}, True),
        ({"REQUEST_MAX_BODY_BYTES": "268435456", "REQUEST_BODY_BUDGET_BYTES": "4294967296"}, False),
        ({"REQUEST_MAX_BODY_BYTES": "33554432", "REQUEST_BODY_BUDGET_BYTES": "33554431"}, True),
    ):
        errors, _ = check_config({"OPENWEBUI_ENABLED": "false", **chosen})
        joined = "\n".join(errors)
        assert (rule in joined) is refused, chosen
        assert not any(value in joined for value in chosen.values())


def test_config_check_refuses_agent_sizing_like_the_deploy_path():
    from scripts.airgap.config_tool import check_config

    base = {"OPENWEBUI_ENABLED": "false", "EMBED_MODEL": "m", "EMBED_BASE_URL": "http://e/v1"}
    assert not [e for e in check_config(base)[0] if "AGENT_" in e]
    lone_limit, _ = check_config({**base, "AGENT_MEMORY_LIMIT": "400Mi"})  # default request 512Mi
    assert "AGENT_MEMORY_LIMIT must not be below AGENT_MEMORY_REQUEST" in lone_limit
    malformed, _ = check_config({**base, "AGENT_CPU_REQUEST": "lots"})
    assert any(e.startswith("AGENT_CPU_REQUEST must be a positive CPU quantity") for e in malformed)
    assert not any("lots" in e or "400Mi" in e for e in lone_limit + malformed)
    sized, _ = check_config({**base, "AGENT_CPU_REQUEST": "500m", "AGENT_MEMORY_REQUEST": "1Gi",
                             "AGENT_CPU_LIMIT": "3", "AGENT_MEMORY_LIMIT": "3Gi"})
    assert not [e for e in sized if "AGENT_" in e]


def test_config_check_mirrors_the_splunk_gateway_refusals(tmp_path):
    """Same refusals and fixed text as map_values.py (one owner, team_tools_config), no value
    echoed; a valid enabled selection and the default (off) pass."""
    from scripts.airgap.config_tool import check_config

    config = tmp_path / "splunk-gateway.json"
    config.write_text(json.dumps({"gateway": "splunk", "backend": {
        "ca_file": "/etc/mainframe-rag/splunk-gateway/ca-bundle.crt", "base_url": "https://splunk.example.test"}}))
    ca = tmp_path / "splunk-ca.pem"
    ca.write_text((REPO / "tests" / "fixtures" / "extension-surface-idp-ca.pem").read_text())
    enabled = {
        "SPLUNK_GATEWAY_ENABLED": "true", "SPLUNK_GATEWAY_AUTH_MODE": "bearer", "SPLUNK_GATEWAY_SECRET": "splunk-gw",
        "SPLUNK_GATEWAY_CONFIG_FILE": str(config), "SPLUNK_GATEWAY_CA_FILE": str(ca),
        "SPLUNK_EGRESS_CIDRS": "192.0.2.10/32", "TEAM_MODEL_EGRESS_CIDRS": "198.51.100.0/24",
        "LLM_MODEL_REASONING": "reasoner", "GATEWAY_BASE_URL": "https://llm.example.test/v1",
        "GATEWAY_API_KEY_SECRET": "gw-keys",
        # Bearer mode with every sign-in and admin role approved (the bearer-mode guard's first
        # form; no team group).
        "OPENWEBUI_OIDC_ALLOWED_ROLES": "zq-team", "OPENWEBUI_OIDC_ADMIN_ROLES": "zq-leads",
        "SPLUNK_GATEWAY_APPROVED_ROLES": "zq-team,zq-leads",
    }

    def team_errors(values):
        errors, _ = check_config(values)
        return [e for e in errors if "SPLUNK" in e or "TEAM_" in e]

    assert team_errors({"OPENWEBUI_ENABLED": "false"}) == []
    # GATEWAY_BASE_URL stands in for LLM_BASE_URL, as everywhere else.
    assert team_errors(enabled) == []
    # The bearer-mode guard (ADR-0015 D7, the guards of ADR-0014 D4): every admin role approved in
    # this gateway's own list, and every sign-in role too without the team group; oidc mode and
    # a gateway that is off are not subject to it.
    guard_b = ("SPLUNK_GATEWAY_ENABLED=true (bearer mode) refused: every role in OPENWEBUI_OIDC_ADMIN_ROLES must be "
               "listed in SPLUNK_GATEWAY_APPROVED_ROLES, and every role in OPENWEBUI_OIDC_ALLOWED_ROLES too unless "
               "TEAM_TOOLS_GROUP_ID names the team group (ADR-0015 D7, ADR-0014 D4 guard (b)); role names are not shown")
    group = {"TEAM_TOOLS_GROUP_ID": "0f8fad5b-d9cb-469f-a165-70867728950e"}
    elsewhere = {"SPLUNK_GATEWAY_APPROVED_ROLES": "", "GITLAB_GATEWAY_APPROVED_ROLES": "zq-team,zq-leads",
                 "ZOS_READ_APPROVED_ROLES": "zq-team,zq-leads"}
    for chosen in ({"SPLUNK_GATEWAY_APPROVED_ROLES": ""}, {"SPLUNK_GATEWAY_APPROVED_ROLES": "zq-leads"}, elsewhere,
                   {"OPENWEBUI_OIDC_ALLOWED_ROLES": "", "OPENWEBUI_OIDC_ADMIN_ROLES": ""},
                   {**group, "SPLUNK_GATEWAY_APPROVED_ROLES": ""}, {**group, "SPLUNK_GATEWAY_APPROVED_ROLES": "zq-team"},
                   {**group, "SPLUNK_GATEWAY_APPROVED_ROLES": "ZQ-LEADS"}, {**group, **elsewhere}):
        errors = team_errors({**enabled, **chosen})
        assert any(guard_b in e for e in errors), (chosen, errors)
        assert not any("zq-" in e or "ZQ-" in e or "0f8fad5b" in e for e in errors), errors
        assert team_errors({**enabled, **chosen, "SPLUNK_GATEWAY_ENABLED": "false"}) == []
    assert team_errors({**enabled, **group, "SPLUNK_GATEWAY_APPROVED_ROLES": "zq-leads"}) == []
    assert any("SPLUNK_GATEWAY_APPROVED_ROLES must be a comma-separated list of role names" in e
               for e in team_errors({"SPLUNK_GATEWAY_APPROVED_ROLES": "zq-team, zq-leads"}))
    for chosen, rule in (
        ({"OPENWEBUI_ENABLED": "false"}, "SPLUNK_GATEWAY_ENABLED=true requires OPENWEBUI_ENABLED=true"),
        ({"SPLUNK_GATEWAY_SECRET": ""}, "required inputs are missing: SPLUNK_GATEWAY_SECRET."),
        ({"SPLUNK_GATEWAY_AUTH_MODE": "oidc"}, "required inputs are missing: SPLUNK_GATEWAY_IDP_EGRESS_CIDRS."),
        ({"SPLUNK_GATEWAY_AUTH_MODE": "mtls"}, "SPLUNK_GATEWAY_AUTH_MODE must be oidc or bearer"),
        ({"TEAM_TOOLS_GROUP_ID": "splunk-team"}, "TEAM_TOOLS_GROUP_ID must be an Open WebUI group id"),
        ({"SPLUNK_GATEWAY_CA_FILE": str(config)}, "SPLUNK_GATEWAY_CA_FILE must hold only PEM certificates"),
    ):
        errors = team_errors({**enabled, **chosen})
        assert any(rule in e for e in errors), (chosen, errors)
        assert not any(v in e for e in errors for v in chosen.values() if v not in ("", "oidc")), errors


def test_config_check_mirrors_the_gitlab_gateway_refusals(tmp_path):
    """The GitLab gateway's refusals through the same owner (team_tools_config), alone and
    beside an enabled Splunk gateway; no value echoed; off passes."""
    from scripts.airgap.config_tool import check_config

    ca = tmp_path / "gitlab-ca.pem"
    ca.write_text((REPO / "tests" / "fixtures" / "extension-surface-idp-ca.pem").read_text())
    config = tmp_path / "gitlab-gateway.json"
    config.write_text(json.dumps({"gateway": "gitlab", "backend": {
        "ca_file": "/etc/mainframe-rag/gitlab-gateway/ca-bundle.crt", "base_url": "https://gitlab.example.test",
        "allowed_groups": ["team-example"]}}))
    splunk_config = tmp_path / "splunk-gateway.json"
    splunk_config.write_text(json.dumps({"gateway": "splunk", "backend": {
        "ca_file": "/etc/mainframe-rag/splunk-gateway/ca-bundle.crt", "base_url": "https://splunk.example.test"}}))
    enabled = {
        "GITLAB_GATEWAY_ENABLED": "true", "GITLAB_GATEWAY_AUTH_MODE": "bearer", "GITLAB_GATEWAY_SECRET": "gitlab-gw",
        "GITLAB_GATEWAY_CONFIG_FILE": str(config), "GITLAB_GATEWAY_CA_FILE": str(ca),
        "GITLAB_GATEWAY_EGRESS_CIDRS": "192.0.2.30/32", "TEAM_MODEL_EGRESS_CIDRS": "198.51.100.0/24",
        "LLM_MODEL_REASONING": "reasoner", "GATEWAY_BASE_URL": "https://llm.example.test/v1",
        "GATEWAY_API_KEY_SECRET": "gw-keys",
        # Bearer mode with the team group's grant (ADR-0014 D4 guard (b), second form); no admin
        # role is set here, so there is none to approve.
        "TEAM_TOOLS_GROUP_ID": "0f8fad5b-d9cb-469f-a165-70867728950e",
    }
    with_splunk = {
        **enabled, "SPLUNK_GATEWAY_ENABLED": "true", "SPLUNK_GATEWAY_AUTH_MODE": "bearer",
        "SPLUNK_GATEWAY_SECRET": "splunk-gw", "SPLUNK_GATEWAY_CONFIG_FILE": str(splunk_config),
        "SPLUNK_GATEWAY_CA_FILE": str(ca), "SPLUNK_EGRESS_CIDRS": "192.0.2.10/32",
        # The Splunk gateway's own list approves both roles used below, so the GitLab gateway's
        # rule is the one that answers.
        "SPLUNK_GATEWAY_APPROVED_ROLES": "zq-team,zq-leads",
    }

    def team_errors(values):
        errors, _ = check_config(values)
        return [e for e in errors if "GITLAB" in e or "SPLUNK" in e or "TEAM_" in e]

    assert team_errors({"OPENWEBUI_ENABLED": "false"}) == []
    assert team_errors(enabled) == []
    assert team_errors(with_splunk) == []
    # ADR-0014 D4 guard (b) as enforced: bearer mode needs every admin role approved, and every
    # sign-in role too without the team group; oidc mode and a gateway that is off are not
    # subject to it.
    guard_b = "unless TEAM_TOOLS_GROUP_ID names the team group (ADR-0014 D4 guard (b)); role names are not shown"
    sign_in = {"OPENWEBUI_OIDC_ALLOWED_ROLES": "zq-team", "OPENWEBUI_OIDC_ADMIN_ROLES": "zq-leads"}
    for base in (enabled, with_splunk):
        no_group = {**base, **sign_in, "TEAM_TOOLS_GROUP_ID": ""}
        for chosen in ({}, {"GITLAB_GATEWAY_APPROVED_ROLES": "zq-team"}, {"ZOS_READ_APPROVED_ROLES": "zq-team,zq-leads"}):
            errors = team_errors({**no_group, **chosen})
            assert any(guard_b in e for e in errors), (chosen, errors)
            assert not any("zq-" in e for e in errors), errors
        # No role at all establishes neither form. Beside a bearer-mode Splunk gateway, that
        # gateway's refusal (the same rule, its own key) answers first.
        errors = team_errors({**no_group, "OPENWEBUI_OIDC_ALLOWED_ROLES": "", "OPENWEBUI_OIDC_ADMIN_ROLES": ""})
        first = guard_b if base is enabled else guard_b.replace("(ADR-0014", "(ADR-0015 D7, ADR-0014")
        assert any(first in e for e in errors), errors
        assert not any("zq-" in e for e in errors), errors
        assert team_errors({**no_group, "GITLAB_GATEWAY_APPROVED_ROLES": "zq-leads,zq-team"}) == []
        # With the team group, the admin role still has to be approved; the sign-in role does not.
        for chosen in ({}, {"GITLAB_GATEWAY_APPROVED_ROLES": "zq-team"}, {"GITLAB_GATEWAY_APPROVED_ROLES": "ZQ-LEADS"},
                       {"ZOS_READ_APPROVED_ROLES": "zq-team,zq-leads"}):
            errors = team_errors({**base, **sign_in, **chosen})
            assert any(guard_b in e for e in errors), (chosen, errors)
            assert not any("zq-" in e or "ZQ-" in e or "0f8fad5b" in e for e in errors), errors
        assert team_errors({**base, **sign_in, "GITLAB_GATEWAY_APPROVED_ROLES": "zq-leads"}) == []
        assert team_errors({**no_group, "GITLAB_GATEWAY_ENABLED": "false"}) == []
        assert team_errors({**base, **sign_in, "GITLAB_GATEWAY_ENABLED": "false"}) == []
    assert any("GITLAB_GATEWAY_APPROVED_ROLES must be a comma-separated list of role names" in e
               for e in team_errors({"GITLAB_GATEWAY_APPROVED_ROLES": "zq-team, zq-leads"}))
    for base in (enabled, with_splunk):
        for chosen, rule in (
            ({"OPENWEBUI_ENABLED": "false"}, "requires OPENWEBUI_ENABLED=true"),
            ({"GITLAB_GATEWAY_SECRET": ""}, "required inputs are missing: GITLAB_GATEWAY_SECRET."),
            ({"GITLAB_GATEWAY_AUTH_MODE": "oidc"}, "required inputs are missing: GITLAB_GATEWAY_IDP_EGRESS_CIDRS."),
            ({"GITLAB_GATEWAY_AUTH_MODE": "token"}, "GITLAB_GATEWAY_AUTH_MODE must be oidc or bearer"),
            ({"GITLAB_GATEWAY_CA_FILE": str(config)}, "GITLAB_GATEWAY_CA_FILE must hold only PEM certificates"),
            ({"GITLAB_GATEWAY_CONFIG_FILE": str(splunk_config)},
             'GITLAB_GATEWAY_CONFIG_FILE must set "gateway" to "gitlab"'),
        ):
            errors = team_errors({**base, **chosen})
            assert any(rule in e for e in errors), (chosen, errors)
            assert not any(v in e for e in errors for v in chosen.values() if v not in ("", "oidc")), errors


def test_config_check_mirrors_the_zos_read_refusals():
    """Same refusals and fixed text as map_values.py (one owner, zos_read_config), ADR-0012's
    unsafe combinations included, no value echoed; valid enabled and default (off) pass."""
    from scripts.airgap.config_tool import check_config

    enabled = {
        "OPENWEBUI_ENABLED": "true", "OPENWEBUI_OIDC_ALLOWED_ROLES": "staff", "OPENWEBUI_OIDC_ADMIN_ROLES": "docs-admins",
        "ZOS_READ_ENABLED": "true", "ZOS_READ_SECRET": "zos-read", "ZOS_READ_APPROVED_ROLES": "staff,docs-admins",
        "ZOS_READ_AUDIT_SECRET": "zos-audit", "ZOS_BRIDGE_TOKEN_SECRET": "zos-bridge",
        "ZOS_READ_PIPE_SECRET": "zos-pipe",
        "ZOS_READ_DATASET_ALLOWLIST": "SYS1.PARMLIB(IEASYS00)", "ZOS_FTP_HOST": "192.0.2.44",
        "ZOS_FTP_PASSIVE_PORTS": "50000-50100", "ZOS_FTP_TRANSPORT_MODE": "plain", "ZOS_FTP_PLAIN_ACCEPTED": "true",
    }

    def zos_errors(values):
        errors, _ = check_config(values)
        return [e for e in errors if "ZOS_" in e]

    assert zos_errors({}) == []
    assert zos_errors(enabled) == []
    for chosen, rule in (
        ({"OPENWEBUI_OIDC_ADMIN_ROLES": "zq-site-admins"}, "must be listed in ZOS_READ_APPROVED_ROLES"),
        ({"AGENT_NETWORK_POLICY": "false"}, "ZOS_READ_ENABLED=true refused with AGENT_NETWORK_POLICY=false"),
        ({"AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES": "zq-tools"}, "refused with AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES"),
        ({"ZOS_FTP_TRANSPORT_MODE": "zq-auto"}, "ZOS_FTP_TRANSPORT_MODE must be ftps or plain"),
        ({"ZOS_READ_ENABLED_TOOLS": "zq_write"}, "ZOS_READ_ENABLED_TOOLS must be a subset"),
        ({"ZOS_READ_AUDIT_SECRET": ""}, "ZOS_READ_ENABLED=true refused without ZOS_READ_AUDIT_SECRET"),
        # The docs Pipe's secret, required and in a Secret of its own.
        ({"ZOS_READ_PIPE_SECRET": ""}, "ZOS_READ_ENABLED=true refused without ZOS_READ_PIPE_SECRET"),
        ({"ZOS_READ_PIPE_SECRET": "zos-bridge"}, "ZOS_READ_PIPE_SECRET must differ from ZOS_READ_SECRET"),
        ({"ZOS_READ_PIPE_SECRET": "zq_pipe"}, "ZOS_READ_PIPE_SECRET must be a DNS-subdomain Secret name"),
    ):
        errors = zos_errors({**enabled, **chosen})
        assert any(rule in e for e in errors), (chosen, errors)
        assert not any(v in e for e in errors for v in chosen.values() if v not in ("", "true", "false")), errors


def test_config_check_mirrors_the_site_eval_refusals():
    """Same fixed texts as map_values.py (one owner, site_eval_config), each key against its
    range whatever the switch says, no value echoed; unset and the documented bounds pass."""
    from scripts.airgap.config_tool import check_config

    def site_errors(values):
        errors, _ = check_config(values)
        return [e for e in errors if "SITE_EVAL" in e]

    assert site_errors({}) == []
    assert site_errors({"SITE_EVAL_ENABLED": "true", "SITE_EVAL_START": "00:00", "SITE_EVAL_WINDOW_MINUTES": "720",
                        "SITE_EVAL_MAX_CALLS": "102", "SITE_EVAL_PAUSE_S": "0.25", "SITE_EVAL_ROWS": "48",
                        "SITE_EVAL_CONCURRENCY": "4", "SITE_EVAL_STOP_AFTER_FAILURES": "1"}) == []
    for chosen, rule in (
        ({"SITE_EVAL_ENABLED": "on"}, "SITE_EVAL_ENABLED must be true/false"),
        ({"SITE_EVAL_START": "24:00"}, "SITE_EVAL_START must be a time HH:MM from 00:00 to 23:59"),
        ({"SITE_EVAL_START": "7:15"}, "SITE_EVAL_START must be a time HH:MM from 00:00 to 23:59"),
        ({"SITE_EVAL_WINDOW_MINUTES": "29"}, "SITE_EVAL_WINDOW_MINUTES must be an integer from 30 to 720"),
        ({"SITE_EVAL_MAX_CALLS": "20001"}, "SITE_EVAL_MAX_CALLS must be an integer from 102 to 20000"),
        ({"SITE_EVAL_MAX_CALLS": "101"}, "SITE_EVAL_MAX_CALLS must be an integer from 102 to 20000"),
        ({"SITE_EVAL_MAX_CALLS": "0"}, "SITE_EVAL_MAX_CALLS must be an integer from 102 to 20000"),
        ({"SITE_EVAL_PAUSE_S": "90"}, "SITE_EVAL_PAUSE_S must be a number from 0 to 60"),
        ({"SITE_EVAL_ROWS": "401"}, "SITE_EVAL_ROWS must be an integer from 48 to 400"),
        ({"SITE_EVAL_CONCURRENCY": "0"}, "SITE_EVAL_CONCURRENCY must be an integer from 1 to 4"),
        ({"SITE_EVAL_STOP_AFTER_FAILURES": "11"}, "SITE_EVAL_STOP_AFTER_FAILURES must be an integer from 1 to 10"),
        ({"SITE_EVAL_CONCURRENCY": "4", "REQUEST_MAX_CONCURRENT": "3"},
         "SITE_EVAL_CONCURRENCY must not exceed REQUEST_MAX_CONCURRENT when that is set"),
    ):
        errors = site_errors({"SITE_EVAL_ENABLED": "false", **chosen})
        assert errors == [rule], (chosen, errors)
    # The agent's limit unset (0 admits any number) or at least the night's width: accepted.
    for admitted in ("0", "2", "4"):
        assert site_errors({"SITE_EVAL_CONCURRENCY": "2", "REQUEST_MAX_CONCURRENT": admitted}) == [], admitted
    assert site_errors({"REQUEST_MAX_CONCURRENT": "1"}) == []      # the night's default is one


def test_config_check_refuses_an_arm_the_night_could_not_run_without_echoing_it():
    """SITE_EVAL_ARMS, each refusal a fixed text naming the arm by position and at most a
    registry key: the grammar; a key that is not an operator key, or not one an arm may set; a
    value outside its key's range or equal to the serving value; a reranker the site does not
    configure, a research tunable with research mode off, research mode without a request
    deadline, an effort the served template does not list. A valid list reaches the chart as
    typed (the night reads it the same way)."""
    from scripts.airgap import model_config
    from scripts.airgap.config_tool import check_config

    def site_errors(values):
        return [e for e in check_config(values)[0] if "SITE_EVAL" in e]

    grammar = ("SITE_EVAL_ARMS must be none, default, or arms of one to four KEY:value pairs joined by '+', "
               "arms joined by ',', for example ANSWER_HIT_LIMIT:32,ANSWER_SELECT_ENABLED:false+ANSWER_HIT_LIMIT:24")
    for arms, extra, rule in (
        ("ANSWER_HIT_LIMIT:32,", {}, grammar),
        ("ANSWER_HIT_LIMIT=32;ANSWER_SELECT_ENABLED=false", {}, grammar),        # the retired form
        (" ANSWER_HIT_LIMIT:32", {}, grammar),                                    # the night refuses it too
        ("CANARYKEY:1", {}, "SITE_EVAL_ARMS arm 1 sets a key that is not an operator key"),
        ("ANSWER_HIT_LIMIT:32,TOOL_RESEARCH_ENABLED:true", {},
         "SITE_EVAL_ARMS arm 2: TOOL_RESEARCH_ENABLED is not a key an arm may set"),
        ("ANSWER_HIT_LIMIT:99999", {}, "SITE_EVAL_ARMS arm 1: ANSWER_HIT_LIMIT must be an integer from 1 to 100"),
        ("ANSWER_HIT_LIMIT:20", {"ANSWER_HIT_LIMIT": "20"},
         "SITE_EVAL_ARMS arm 1: ANSWER_HIT_LIMIT is set to the serving value; an arm must change what it names"),
        ("ANSWER_HIT_LIMIT:32,ANSWER_HIT_LIMIT:032", {}, "SITE_EVAL_ARMS arm 2 repeats an earlier arm"),
        ("RERANK_ENABLED:true", {},
         "SITE_EVAL_ARMS arm 1 turns RERANK_ENABLED on, but RERANK_BASE_URL is not set at the site"),
        ("RESEARCH_MAX_ROUNDS:1", {},
         "SITE_EVAL_ARMS arm 1 sets a research-mode key while RESEARCH_MODE_ENABLED stays off"),
        ("RESEARCH_MODE_ENABLED:true", {},
         "SITE_EVAL_ARMS arm 1 turns RESEARCH_MODE_ENABLED on, but REQUEST_DEADLINE_S is not set above 0 at the site"),
        ("LLM_REASONING_EFFORT_SIMPLE:high", {},
         "SITE_EVAL_ARMS arm 1: LLM_REASONING_EFFORT_SIMPLE is an effort LLM_REASONING_EFFORTS does not list"),
        ("RESEARCH_SELECT_ENABLED:true", {},
         "SITE_EVAL_ARMS arm 1 sets a research-mode key while RESEARCH_MODE_ENABLED stays off"),
        ("ANSWER_WINDOW_PER_SIDE:33", {}, "SITE_EVAL_ARMS arm 1: ANSWER_WINDOW_PER_SIDE must be an integer from 1 to 32"),
    ):
        errors = site_errors({"SITE_EVAL_ARMS": arms, **extra})
        assert errors == [rule], (arms, errors)
        assert "CANARY" not in errors[0] and "99999" not in errors[0]
    assert site_errors({"SITE_EVAL_ARMS": "ANSWER_HIT_LIMIT:032+ANSWER_EXPAND_ENABLED:false"}) == []
    assert site_errors({"SITE_EVAL_ARMS": "ANSWER_SELECT_CANDIDATES:64,READ_WHOLE_ENABLED:true,"
                                          "ANSWER_WINDOW_ENABLED:true+ANSWER_WINDOW_BUDGET:512+"
                                          "ANSWER_WINDOW_HITS:16+ANSWER_WINDOW_PER_SIDE:4"}) == []
    assert site_errors({"SITE_EVAL_ARMS": "RESEARCH_MODE_ENABLED:true+RESEARCH_SELECT_ENABLED:true",
                        "REQUEST_DEADLINE_S": "270"}) == []
    assert model_config.site_eval_config({"SITE_EVAL_ARMS": "ANSWER_HIT_LIMIT:032+ANSWER_EXPAND_ENABLED:false"}) == {
        "arms": "ANSWER_HIT_LIMIT:032+ANSWER_EXPAND_ENABLED:false"}
    assert model_config.site_eval_config({"SITE_EVAL_ARMS": "none"}) == {"arms": "none"}
    assert model_config.site_eval_config({"SITE_EVAL_ARMS": "default"}) == {"arms": "default"}
    assert site_errors({"SITE_EVAL_ARMS": "RERANK_ENABLED:true", "RERANK_BASE_URL": "http://rerank.invalid"}) == []
    assert site_errors({"SITE_EVAL_ARMS": "RESEARCH_MAX_ROUNDS:1", "RESEARCH_MODE_ENABLED": "TRUE",
                        "REQUEST_DEADLINE_S": "270"}) == []


def test_config_sh_help_and_argument_errors(tmp_path):
    make_bin_tree(tmp_path, ["common.sh", "config.sh"])
    env = {"PATH": system_path(tmp_path / "bin")}
    r_help = _run_config_sh(tmp_path, env, "--help")
    assert r_help.returncode == 0
    assert "usage:" in r_help.stdout
    for bad_args in ((), ("unknown",), ("show", "check")):
        r_bad = _run_config_sh(tmp_path, env, *bad_args)
        assert r_bad.returncode == 2
        assert "FAIL:" in r_bad.stderr


def test_airgap_config_task_runs_show_and_check_with_cli_precedence(tmp_path):
    env_file = tmp_path / "task.env"
    env_file.write_text(
        "INTERNAL_REGISTRY=reg.task.internal/rag\n"
        "NAMESPACE=file-ns\n"
        "STORAGE_CLASS=gp3-csi\n"
        "EMBED_BASE_URL=https://gw.task.internal/v1\n"
        "EMBED_MODEL=embed-v1\n"
        "DENSE_DIM=4096\n"
        "EMBED_MODEL_REVISION=rev-1\n"
        "OPENWEBUI_ENABLED=false\n"
        "QDRANT_SHARD_NUMBER=1\n"
        "QDRANT_REPLICATION_FACTOR=1\n"
        "QDRANT_WRITE_CONSISTENCY_FACTOR=1\n",
        encoding="utf-8",
    )
    r_show = subprocess.run(
        [
            "sh",
            "scripts/tools/run-task.sh",
            "airgap:config",
            f"AIRGAP_ENV={env_file}",
            "NAMESPACE=cli-task-ns",
            "--",
            "show",
        ],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_show.returncode == 0, r_show.stdout + r_show.stderr
    assert "NAMESPACE = cli-task-ns  [set (env)]" in r_show.stdout
    assert "INTERNAL_REGISTRY = reg.task.internal/rag  [set (file)]" in r_show.stdout

    r_check = subprocess.run(
        ["sh", "scripts/tools/run-task.sh", "airgap:config", f"AIRGAP_ENV={env_file}", "--", "check"],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_check.returncode == 0, r_check.stdout + r_check.stderr
    assert "OK:" in r_check.stdout


def test_unchanged_airgap_env_renders_byte_identical_values_and_manifests(tmp_path):
    """Same inputs via airgap.env (file-only) or exported env: identical values and manifests."""
    from tests.helpers_airgap import install_rendering_helm

    def _render_pair(workdir: Path, *, via_file: bool) -> dict[str, bytes]:
        workdir.mkdir(parents=True, exist_ok=True)
        make_bin_tree(workdir, ["common.sh", "deploy.sh", "ingest.sh"])
        copy_chart(workdir)
        for name in ("skopeo", "kubectl", "oc"):
            write_stub(workdir / "bin" / name, STUB_TOOL)
        write_stub(workdir / "bin" / "helm", STUB_TOOL)
        install_rendering_helm(workdir)
        shutil.copy2(REPO / "images.txt", workdir / "images.txt")
        shutil.copy2(REPO / "charts/qdrant-openshift.values.yaml", workdir / "charts/qdrant-openshift.values.yaml")
        for tgz in (REPO / "charts").glob("qdrant-*.tgz"):
            shutil.copy2(tgz, workdir / "charts" / tgz.name)
        cfg = {
            "IMAGE_SHA": "a" * 40,
            "INTERNAL_REGISTRY": "registry.example.internal/mainframe-rag",
            "NAMESPACE": "mainframe-rag",
            "STORAGE_CLASS": "gp3-csi",
            "CORPUS_PVC": "corpus-pvc",
            "EMBED_MODEL": "ibm-granite/granite-embedding-278m-multilingual",
            "DENSE_DIM": "768",
            "EMBED_MODEL_REVISION": "dryrun-rev-1",
            "EMBED_BASE_URL": "http://vllm.inference.svc.cluster.local:8000/v1",
            "OPENWEBUI_ENABLED": "false",
            "QDRANT_SHARD_NUMBER": "6",
            "QDRANT_REPLICATION_FACTOR": "3",
            "QDRANT_WRITE_CONSISTENCY_FACTOR": "2",
        }
        env = {"PATH": system_path(workdir / "bin"), "AIRGAP_DRYRUN": "1"}
        if via_file:
            env_file = workdir / "unchanged.env"
            env_file.write_text("\n".join(f"{k}={v}" for k, v in cfg.items()) + "\n", encoding="utf-8")
            env["AIRGAP_ENV"] = str(env_file)
        else:
            empty = workdir / "empty.env"
            empty.write_text("", encoding="utf-8")
            env["AIRGAP_ENV"] = str(empty)
            env.update(cfg)
        r_dep = run_sh(workdir / "scripts/airgap/deploy.sh", env, workdir)
        assert r_dep.returncode == 0, r_dep.stderr
        r_ing = run_sh(workdir / "scripts/airgap/ingest.sh", env, workdir)
        assert r_ing.returncode == 0, r_ing.stderr
        return {
            name: (workdir / "dist" / name).read_bytes()
            for name in (
                "mainframe-rag-release-values.yaml",
                "mainframe-rag-ingest-values.yaml",
                "agent-rendered.yaml",
                "ingest-rendered.yaml",
                "ingest-work-rendered.yaml",
            )
        }

    from_file = _render_pair(tmp_path / "from_file", via_file=True)
    from_env = _render_pair(tmp_path / "from_env", via_file=False)
    assert from_file == from_env


def test_registry_defaults_match_values_yaml_and_settings(tmp_path):
    """values.yaml when the chart sets the key, else `Settings()` (the pod inherits its
    runtime default)."""
    import yaml
    from scripts.airgap.operator_keys import OPERATOR_KEYS, OPERATOR_KEYS_BY_NAME

    from mainframe_rag.config import Settings

    settings = Settings()
    values = yaml.safe_load((REPO / "charts" / "mainframe-rag" / "values.yaml").read_text(encoding="utf-8"))

    # Required/placeholder or list-encoded env keys whose values.yaml placeholder
    # is not a runtime default.
    skip_values_yaml = {
        "INTERNAL_REGISTRY",
        "STORAGE_CLASS",
        "IMAGE_SHA",
        "EMBED_BASE_URL",
        "EMBED_MODEL",
        "DENSE_DIM",
        "EMBED_MODEL_REVISION",
        "AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES",
        "OPENWEBUI_IDP_EGRESS_CIDRS",
        # Comma-separated strings in airgap.env, lists in values.yaml.
        "TEAM_MODEL_EGRESS_CIDRS",
        "SPLUNK_EGRESS_CIDRS",
        "SPLUNK_GATEWAY_IDP_EGRESS_CIDRS",
        "GITLAB_GATEWAY_EGRESS_CIDRS",
        "GITLAB_GATEWAY_IDP_EGRESS_CIDRS",
        "GITLAB_GATEWAY_APPROVED_ROLES",
        "SPLUNK_GATEWAY_APPROVED_ROLES",
        # Comma-separated strings in airgap.env, lists or a FIRST-LAST object in values.yaml.
        "ZOS_READ_APPROVED_ROLES",
        "ZOS_READ_DATASET_ALLOWLIST",
        "ZOS_READ_LIBRARY_ALLOWLIST",
        "ZOS_READ_ENABLED_TOOLS",
        "ZOS_READ_JES_JOBNAME_PREFIXES",
        "ZOS_READ_JES_OWNER_PREFIXES",
        "ZOS_FTP_PASSIVE_PORTS",
        "ZOS_BRIDGE_NODES",
        "TOOL_RESEARCH_TOOLS",
        # name=value strings in airgap.env, objects under toolResearch.splunk.smf (no default).
        "TOOL_RESEARCH_SPLUNK_SMF30",
        "TOOL_RESEARCH_SPLUNK_SMF14_15",
        "TOOL_RESEARCH_SPLUNK_SMF62_64",
        "INGEST_RETIRE_DOCS",
        "OPENOBSERVE_RUN_AS_ID",
        "SERVICEMONITOR_ENABLED",
        "OPENWEBUI_RATINGS_ENABLED",
        "LLM_EXTRA_BODY",
    }

    def _lookup(doc: dict, dotted: str) -> tuple[bool, object]:
        cur: object = doc
        for part in dotted.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return False, None
            cur = cur[part]
        return True, cur

    assert OPERATOR_KEYS_BY_NAME["LLM_STREAM"].default is False
    for entry in OPERATOR_KEYS:
        if "mapper" not in entry.surfaces or entry.name in skip_values_yaml or not entry.helm_path:
            continue
        present, chart_val = _lookup(values, entry.helm_path)
        if present:
            assert entry.default == chart_val, (
                f"{entry.name}: registry default {entry.default!r} != values.yaml {entry.helm_path}={chart_val!r}"
            )
        else:
            field_name = entry.name.lower()
            assert hasattr(settings, field_name), f"{entry.name}: absent from values.yaml and Settings"
            runtime_val = getattr(settings, field_name)
            assert entry.default == runtime_val, (
                f"{entry.name}: registry default {entry.default!r} != Settings().{field_name}={runtime_val!r}"
            )

    make_bin_tree(tmp_path, ["common.sh", "config.sh"])
    empty = tmp_path / "empty.env"
    empty.write_text("", encoding="utf-8")
    r = _run_config_sh(tmp_path, {"PATH": system_path(tmp_path / "bin"), "AIRGAP_ENV": str(empty)}, "show")
    assert r.returncode == 0, r.stderr
    assert "LLM_STREAM = false  [default]" in r.stdout


def test_config_check_matches_map_values_for_metrics_enabled_spelling(tmp_path):
    """map_values.py enables metrics only on exact `true`; config check rejects
    METRICS_ENABLED=1 with SERVICEMONITOR_ENABLED=true like validate.sh/deploy.sh."""
    make_bin_tree(tmp_path, ["common.sh", "config.sh"])
    bad_file = tmp_path / "metrics_one.env"
    bad_file.write_text(
        "OPENWEBUI_ENABLED=false\n"
        "METRICS_ENABLED=1\n"
        "SERVICEMONITOR_ENABLED=true\n",
        encoding="utf-8",
    )
    r_bad = _run_config_sh(
        tmp_path,
        {"PATH": system_path(tmp_path / "bin"), "AIRGAP_ENV": str(bad_file)},
        "check",
    )
    assert r_bad.returncode != 0
    assert "SERVICEMONITOR_ENABLED=true requires METRICS_ENABLED=true" in r_bad.stdout + r_bad.stderr

    good_file = tmp_path / "metrics_true.env"
    good_file.write_text(
        "OPENWEBUI_ENABLED=false\n"
        "METRICS_ENABLED=true\n"
        "SERVICEMONITOR_ENABLED=true\n",
        encoding="utf-8",
    )
    r_good = _run_config_sh(
        tmp_path,
        {"PATH": system_path(tmp_path / "bin"), "AIRGAP_ENV": str(good_file)},
        "check",
    )
    assert r_good.returncode == 0, r_good.stdout + r_good.stderr


def _copies_not_naming(names: tuple[str, ...]) -> list[str]:
    """The operator-facing copies of the agent's tool table that do not name exactly `names`, in order."""
    from scripts.airgap import operator_keys

    listed = ", ".join(names)
    missing = []
    if f"a subset of {listed} (ADR-0017 D10)" not in operator_keys.OPERATOR_KEYS_BY_NAME["TOOL_RESEARCH_TOOLS"].description:
        missing.append("operator_keys: TOOL_RESEARCH_TOOLS help")
    example = (REPO / "airgap.env.example").read_text(encoding="utf-8").splitlines()
    if f"(catalogue: {listed})" not in " ".join(line.removeprefix("#").strip() for line in example if line.startswith("#")):
        missing.append("airgap.env.example: the tool-research catalogue comment")
    return missing


def test_the_tool_list_help_and_the_example_catalogue_name_every_declared_tool():
    """TOOL_RESEARCH_TOOLS's help and the example file's catalogue comment copy the agent's tool
    table for the operator: a tool added to the table (a stub here) fails here, naming each copy."""
    from mainframe_rag.config import TOOL_RESEARCH_TOOL_NAMES

    assert _copies_not_naming(TOOL_RESEARCH_TOOL_NAMES) == []
    assert _copies_not_naming((*TOOL_RESEARCH_TOOL_NAMES, "splunk_stub")) == [
        "operator_keys: TOOL_RESEARCH_TOOLS help", "airgap.env.example: the tool-research catalogue comment"]
