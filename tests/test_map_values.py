"""map_values.py: the mapping table, the --bundle-decisions the shell stages
consume, fail-closed refusals and the producer chain env -> values file ->
helm template -> parsed resources. No cluster; helm round-trips skip without helm."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
MAPPER = REPO / "scripts" / "airgap" / "map_values.py"
CHART = REPO / "charts" / "mainframe-rag"

IMAGE_SHA = "a" * 40

OPENWEBUI_KEYS = [
    "OPENWEBUI_ENABLED", "OPENWEBUI_SECRET", "OPENWEBUI_HOST", "OPENWEBUI_RETENTION_DAYS",
    "OPENWEBUI_STORAGE_SIZE", "OPENWEBUI_OIDC_PROVIDER_URL", "OPENWEBUI_OIDC_CLIENT_ID",
    "OPENWEBUI_OIDC_GROUP_CLAIM", "OPENWEBUI_OIDC_ROLES_CLAIM", "OPENWEBUI_OIDC_ALLOWED_ROLES",
    "OPENWEBUI_OIDC_ADMIN_ROLES", "OPENWEBUI_IDP_EGRESS_CIDRS", "OPENWEBUI_IDP_EGRESS_PORT",
    "ROUTE_DESTINATION_CA_FILE", "IMAGE_DIGEST_OPENWEBUI", "IMAGE_DIGEST_OPENWEBUI_PROXY",
    "OPENWEBUI_IDP_CA_FILE", "OPENWEBUI_OIDC_SCOPES", "OPENWEBUI_OIDC_EMAIL_CLAIM",
    "OPENWEBUI_OIDC_USERNAME_CLAIM", "OPENWEBUI_RATINGS_ENABLED",
]
TEAM_TOOLS_KEYS = [
    "TEAM_TOOLS_GROUP_ID", "TEAM_MODEL_EGRESS_CIDRS", "TEAM_MODEL_EGRESS_PORT", "SPLUNK_GATEWAY_ENABLED",
    "SPLUNK_GATEWAY_AUTH_MODE", "SPLUNK_GATEWAY_SECRET", "SPLUNK_GATEWAY_CONFIG_FILE", "SPLUNK_GATEWAY_CA_FILE",
    "SPLUNK_EGRESS_CIDRS", "SPLUNK_EGRESS_PORT", "SPLUNK_GATEWAY_IDP_EGRESS_CIDRS", "SPLUNK_GATEWAY_IDP_EGRESS_PORT",
    "SPLUNK_GATEWAY_CPU_REQUEST", "SPLUNK_GATEWAY_MEMORY_REQUEST", "SPLUNK_GATEWAY_CPU_LIMIT",
    "SPLUNK_GATEWAY_MEMORY_LIMIT", "GATEWAY_BASE_URL", "SPLUNK_GATEWAY_APPROVED_ROLES",
]
ZOS_KEYS = (
    "ZOS_READ_ENABLED", "ZOS_READ_DRY_RUN", "ZOS_READ_SECRET", "ZOS_READ_AUDIT_SECRET", "ZOS_READ_AUDIT_SECRET_KEY",
    "ZOS_READ_APPROVED_ROLES", "ZOS_READ_PIPE_SECRET",
    "ZOS_READ_DATASET_ALLOWLIST", "ZOS_READ_LIBRARY_ALLOWLIST", "ZOS_READ_ENABLED_TOOLS",
    "ZOS_READ_JES_JOBNAME_PREFIXES", "ZOS_READ_JES_OWNER_PREFIXES", "ZOS_FTP_HOST", "ZOS_FTP_PORT", "ZOS_FTP_HOST_IP", "ZOS_FTP_PASSIVE_PORTS",
    "ZOS_FTP_TRANSPORT_MODE", "ZOS_FTP_PLAIN_ACCEPTED", "ZOS_FTP_CA_FILE", "ZOS_FTP_ENCODING",
    "ZOS_BRIDGE_CPU_REQUEST", "ZOS_BRIDGE_MEMORY_REQUEST", "ZOS_BRIDGE_CPU_LIMIT", "ZOS_BRIDGE_MEMORY_LIMIT",
    "ZOS_BRIDGE_NODES",
)
TOOL_RESEARCH_KEYS = ("TOOL_RESEARCH_ENABLED", "TOOL_RESEARCH_TOOLS", "TOOL_RESEARCH_PIPE_SECRET",
                      "TOOL_RESEARCH_AUDIT_SECRET", "TOOL_RESEARCH_AUDIT_SECRET_KEY", "TOOL_RESEARCH_SPLUNK_SECRET",
                      "TOOL_RESEARCH_SPLUNK_SMF30", "TOOL_RESEARCH_SPLUNK_SMF14_15", "TOOL_RESEARCH_SPLUNK_SMF62_64",
                      "TOOL_RESEARCH_GITLAB_SECRET")
SITE_EVAL_KEYS = ("SITE_EVAL_ENABLED", "SITE_EVAL_START", "SITE_EVAL_WINDOW_MINUTES", "SITE_EVAL_MAX_CALLS",
                  "SITE_EVAL_PAUSE_S", "SITE_EVAL_ROWS", "SITE_EVAL_ARMS")
MAPPER_KEYS = [
    *OPENWEBUI_KEYS,
    *TEAM_TOOLS_KEYS,
    *ZOS_KEYS,
    *TOOL_RESEARCH_KEYS,
    *SITE_EVAL_KEYS,
    "INTERNAL_REGISTRY", "REGISTRY_INTERNAL", "NAMESPACE", "OPENSHIFT_NAMESPACE",
    "QDRANT_RELEASE", "IMAGE_SHA", "EMBED_BASE_URL", "VLLM_BASE_URL",
    "EMBED_MODEL", "DENSE_DIM", "EMBED_MODEL_REVISION",
    "LLM_BASE_URL", "LLM_MODEL_REASONING", "CHAT_CONDENSE_ENABLED",
    "LLM_MAX_MODEL_LEN", "LLM_RESERVED_OUTPUT_TOKENS",
    "LLM_THINKING_RESERVE_TOKENS_SIMPLE", "LLM_THINKING_RESERVE_TOKENS_COMPLEX",
    "LLM_REASONING_EFFORT_SIMPLE", "LLM_REASONING_EFFORT_COMPLEX", "LLM_REASONING_EFFORTS", "LLM_STREAM",
    "LLM_EXTRA_BODY", "LLM_EFFORT_TRANSPORT", "LLM_TOKEN_COUNT_SOURCE", "CHAT_MAX_PRIOR_TURN_CHARS", "CHAT_MAX_TURNS",
    "CHAT_FOLLOWUP_ANCHOR_ENABLED", "ANSWER_HIT_LIMIT", "RETRIEVE_MAX_CHUNKS_PER_DOC", "ANSWER_CODING_MODE_ENABLED", "CHAT_IMAGES_ENABLED",
    "LLM_IMAGE_TOKEN_RESERVE", "ANSWER_SELECT_ENABLED", "ANSWER_EXPAND_ENABLED", "CHAT_IMAGE_MAX_BYTES",
    "CHAT_IMAGE_MAX_COUNT", "CHAT_IMAGE_MAX_PIXELS", "RESEARCH_MODE_ENABLED",
    "REQUEST_DEADLINE_S", "REQUEST_MAX_CONCURRENT", "REQUEST_QUEUE_MAX", "REQUEST_QUEUE_WAIT_S",
    "REQUEST_MAX_BODY_BYTES", "REQUEST_BODY_BUDGET_BYTES", "ROUTE_TIMEOUT_S",
    "RERANK_ENABLED", "RERANK_BASE_URL", "RERANK_MODEL", "RERANK_ENDPOINT_ORDER",
    "GATEWAY_API_KEY_SECRET", "GATEWAY_API_KEY_SECRET_KEY", "GATEWAY_CA_CONFIGMAP", "PULL_SECRET",
    "OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_ENDPOINT_RESOLVED", "OTEL_TRACING_ENABLED",
    "OTEL_DEPLOYMENT_ENVIRONMENT", "OTEL_SERVICE_NAME",
    "METRICS_ENABLED", "SERVICEMONITOR_ENABLED", "AGENT_ROUTE", "ROUTE_DESTINATION_CA_FILE",
    "UI_ENABLED", "AGENT_NETWORK_POLICY", "AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES",
    "FEEDBACK_ENABLED", "FEEDBACK_SECRET", "FEEDBACK_STORAGE_SIZE", "FEEDBACK_RETENTION_DAYS",
    "IMAGE_DIGEST_AGENT", "IMAGE_DIGEST_INGEST", "IMAGE_DIGEST_OPENOBSERVE", "IMAGE_DIGEST_OTELCOL",
    "STORAGE_CLASS", "CORPUS_PVC", "INGEST_WORKERS", "INGEST_WORK_SIZE",
    "EMBED_REQUEST_MAX_CHARS", "EMBED_REQUEST_MAX_INPUTS", "EMBED_MAX_INPUT_CHARS",
    "EMBED_TIMEOUT_S", "QDRANT_INGEST_TIMEOUT_S",
    "INGEST_CPU_REQUEST", "INGEST_MEMORY_REQUEST", "INGEST_CPU_LIMIT", "INGEST_MEMORY_LIMIT",
    "AGENT_CPU_REQUEST", "AGENT_MEMORY_REQUEST", "AGENT_CPU_LIMIT", "AGENT_MEMORY_LIMIT",
    "QDRANT_DATA_SIZE", "QDRANT_SNAPSHOT_SIZE", "QDRANT_CPU_REQUEST", "QDRANT_MEMORY_REQUEST",
    "QDRANT_CPU_LIMIT", "QDRANT_MEMORY_LIMIT",
    "INGEST_ALIAS_PUBLISH", "INGEST_REINGEST", "INGEST_RETIRE_DOCS",
    "INGEST_AUTHORIZE_FROM_CATALOG",
    "CONTEXTUAL_EMBED_ENABLED", "CONTEXT_LLM_BASE_URL", "CONTEXT_LLM_MODEL",
    "QDRANT_PEER_URLS", "QDRANT_SHARD_NUMBER", "QDRANT_REPLICATION_FACTOR", "QDRANT_WRITE_CONSISTENCY_FACTOR",
]

BASE_ENV = {
    "INTERNAL_REGISTRY": "reg.internal",
    "NAMESPACE": "ns",
    "QDRANT_RELEASE": "qdrant",
    "IMAGE_SHA": IMAGE_SHA,
    "EMBED_BASE_URL": "http://vllm:8000/v1",
    "EMBED_MODEL": "embed-model",
    "DENSE_DIM": "768",
    "EMBED_MODEL_REVISION": "rev-1",
    "STORAGE_CLASS": "standard",
    "OPENWEBUI_ENABLED": "false",  # default-on (ADR-0008): base mapping opts out explicitly
    "QDRANT_SHARD_NUMBER": "6",
    "QDRANT_REPLICATION_FACTOR": "3",
    "QDRANT_WRITE_CONSISTENCY_FACTOR": "2",
}


@pytest.fixture
def mapper_env(monkeypatch):
    """Clean all mapper inputs, then install the base mapping."""
    for key in MAPPER_KEYS:
        monkeypatch.delenv(key, raising=False)
    for key in ("LLM_API_KEY", "EMBED_API_KEY", "RERANK_API_KEY", "CONTEXT_LLM_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    for key, val in BASE_ENV.items():
        monkeypatch.setenv(key, val)

    def run_mapper(*argv):
        out = Path(tempfile.mkdtemp()) / "release-values.yaml"
        r = subprocess.run(
            ["python3", str(MAPPER), "--out", str(out), *argv],
            capture_output=True, text=True, cwd=REPO, check=False,
        )
        return r, out

    return run_mapper


def load_values(path: Path) -> dict:
    return yaml.safe_load(path.read_text())


def mapped(mapper_env, *argv) -> dict:
    """Run the mapper on the fixture environment, require success, parse values."""
    r, out = mapper_env(*argv)
    assert r.returncode == 0, r.stderr
    return load_values(out)


def test_full_mapping_table(mapper_env):
    v = mapped(mapper_env)
    assert v["images"]["agent"] == {
        "repository": "reg.internal/qdrant-pdf-rag-agent",
        "tag": IMAGE_SHA, "pullPolicy": "IfNotPresent",
    }
    assert v["images"]["ingest"]["tag"] == IMAGE_SHA
    assert "jaeger" not in v["images"]
    assert "oauthProxy" not in v["images"]  # the retired console sidecar (ADR-0018)
    assert v["qdrantRelease"] == "qdrant"
    assert v["models"]["embedding"] == {
        "baseUrl": "http://vllm:8000/v1", "model": "embed-model",
        "revision": "rev-1", "dimension": 768,
    }
    assert isinstance(v["models"]["embedding"]["dimension"], int)
    assert v["models"]["rerank"]["model"] == "BAAI/bge-reranker-v2-m3"
    assert v["models"]["rerank"]["endpointOrder"] == "score_first"
    assert v['tracing'] == {'enabled': True, 'endpoint': '', 'deploymentEnvironment': '', 'serviceName': ''}
    assert v["metrics"] == {"enabled": False, "serviceMonitor": {"enabled": False}}
    assert v["route"] == {"timeoutSeconds": 300, "destinationCA": ""}
    assert v["storage"] == {"className": "standard"}
    assert v["ingest"]["enabled"] is False  # no CORPUS_PVC
    assert v["pullSecret"] == {"name": ""}
    assert v["replicaCount"] == 3 == yaml.safe_load((CHART / "values.yaml").read_text())["replicaCount"]


def test_removed_legacy_env_names_are_refused_not_ignored(monkeypatch, mapper_env):
    monkeypatch.delenv("EMBED_BASE_URL")
    monkeypatch.setenv("VLLM_BASE_URL", "http://vllm:8000/v1")
    r, _ = mapper_env()
    assert r.returncode != 0 and "VLLM_BASE_URL (retired in 547d04d)" in r.stderr
    monkeypatch.delenv("VLLM_BASE_URL")
    monkeypatch.setenv("EMBED_BASE_URL", "http://vllm:8000/v1")
    monkeypatch.delenv("INTERNAL_REGISTRY", raising=False)
    monkeypatch.setenv("REGISTRY_INTERNAL", "old.example:5000")
    r, _ = mapper_env()
    assert r.returncode != 0 and "REGISTRY_INTERNAL (retired in 547d04d)" in r.stderr
    assert "old.example" not in r.stderr
    monkeypatch.delenv("REGISTRY_INTERNAL")
    r, _ = mapper_env()
    assert r.returncode != 0 and "INTERNAL_REGISTRY is not set" in r.stderr


@pytest.mark.parametrize("token,enabled,endpoint", [
    ("", True, ""),
    ("off", False, ""), ("OFF", False, ""),
    ("http://collector:4318", True, "http://collector:4318"),
])
def test_otel_mirror(monkeypatch, mapper_env, token, enabled, endpoint):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", token)
    t = mapped(mapper_env)["tracing"]
    assert t["enabled"] is enabled and t["endpoint"] == endpoint


def test_otel_bad_value_fails_closed(monkeypatch, mapper_env):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "jaeger:4318")
    r, _ = mapper_env()
    assert r.returncode != 0
    assert "OTEL_EXPORTER_OTLP_ENDPOINT" in r.stderr


def test_otel_is_owned_by_the_mapper_not_stale_shell_state(monkeypatch, mapper_env):
    monkeypatch.setenv("OTEL_TRACING_ENABLED", "0")
    monkeypatch.setenv("OTEL_ENDPOINT_RESOLVED", "")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector:4318")
    t = mapped(mapper_env)["tracing"]
    assert (t["enabled"], t["endpoint"]) == (True, "http://collector:4318")
    assert "jaeger" not in t


@pytest.mark.parametrize(("environment", "expected"), [
    ({}, {"OTEL_TRACING_ENABLED": "1", "OTEL_ENDPOINT_RESOLVED": "",
          "OTEL_BUNDLED": "1", "OTEL_COLLECTOR": "0", "SERVICEMONITOR_DEPLOY": "0"}),
    ({"OTEL_EXPORTER_OTLP_ENDPOINT": "off"},
     {"OTEL_TRACING_ENABLED": "0", "OTEL_ENDPOINT_RESOLVED": "",
      "OTEL_BUNDLED": "0", "OTEL_COLLECTOR": "0", "SERVICEMONITOR_DEPLOY": "0"}),
    ({"OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector.platform:4318"},
     {"OTEL_TRACING_ENABLED": "1", "OTEL_ENDPOINT_RESOLVED": "http://collector.platform:4318",
      "OTEL_BUNDLED": "0", "OTEL_COLLECTOR": "0", "SERVICEMONITOR_DEPLOY": "0"}),
    ({"METRICS_ENABLED": "true"},
     {"OTEL_TRACING_ENABLED": "1", "OTEL_ENDPOINT_RESOLVED": "",
      "OTEL_BUNDLED": "1", "OTEL_COLLECTOR": "1", "SERVICEMONITOR_DEPLOY": "1"}),
])
def test_bundle_decisions_match_the_rendered_release(monkeypatch, mapper_env, environment, expected):
    """The shell stages `eval` --bundle-decisions; the release renders the same booleans."""
    for key, value in environment.items():
        monkeypatch.setenv(key, value)
    r = subprocess.run(["python3", str(MAPPER), "--bundle-decisions"], capture_output=True,
                       text=True, cwd=REPO, check=False)
    assert r.returncode == 0, r.stderr
    decisions = dict(line.split("=", 1) for line in r.stdout.splitlines())
    decisions["OTEL_ENDPOINT_RESOLVED"] = decisions["OTEL_ENDPOINT_RESOLVED"].strip("'")
    assert decisions == expected
    r2, out = mapper_env()
    assert r2.returncode == 0, r2.stderr
    v = load_values(out)
    assert ("openobserve" in v["images"]) is (expected["OTEL_BUNDLED"] == "1")
    # The chart renders otelcol only with the bundled backend and metrics on.
    assert ("otelcol" in v["images"]) is (expected["OTEL_COLLECTOR"] == "1")
    assert v["metrics"]["serviceMonitor"]["enabled"] is (expected["SERVICEMONITOR_DEPLOY"] == "1")


def test_bundle_decisions_quote_operator_endpoints_for_shell_eval(monkeypatch):
    endpoint = "https://c.example:4318/$(touch pwned)'`id`"
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", endpoint)
    r = subprocess.run(["python3", str(MAPPER), "--bundle-decisions"], capture_output=True,
                       text=True, cwd=REPO, check=False)
    assert r.returncode == 0, r.stderr
    shell = subprocess.run(["sh", "-c", r.stdout + '\nprintf %s "$OTEL_ENDPOINT_RESOLVED"'],
                           capture_output=True, text=True, cwd=REPO, check=False)
    assert shell.stdout == endpoint
    assert not (REPO / "pwned").exists()


@pytest.mark.parametrize("raw,expected", [
    ("", False), ("YES", True), ("anything-else", False),
])
def test_lenient_rerank_bool(monkeypatch, mapper_env, raw, expected):
    monkeypatch.setenv("RERANK_ENABLED", raw)
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    assert load_values(out)["models"]["rerank"]["enabled"] is expected


def test_metrics_literal_true_only(monkeypatch, mapper_env):
    monkeypatch.setenv("METRICS_ENABLED", "1")
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    assert load_values(out)["metrics"] == {"enabled": False, "serviceMonitor": {"enabled": False}}
    monkeypatch.setenv("METRICS_ENABLED", "true")
    assert mapped(mapper_env)["metrics"] == {"enabled": True, "serviceMonitor": {"enabled": True}}


@pytest.mark.parametrize("raw,accepted", [("true", True), ("false", False)])
def test_retired_in_place_switch(monkeypatch, mapper_env, raw, accepted):
    """In-place ingest is retired: unset or true renders with no chart switch; an
    explicit false fails closed, never rendering a publication nobody asked for."""
    monkeypatch.setenv("CORPUS_PVC", "corpus-pvc")
    monkeypatch.setenv("INGEST_ALIAS_PUBLISH", raw)
    r, out = mapper_env()
    if accepted:
        assert r.returncode == 0, r.stderr
        assert "aliasPublish" not in load_values(out)["ingest"]
    else:
        assert r.returncode != 0
        assert "in-place ingest was retired" in r.stderr





@pytest.mark.parametrize("raw,expected", [
    ("", True), ("true", True), ("1", True), ("YES", True),
    ("false", False), ("0", False), ("no", False),
])
def test_agent_network_policy_selection_defaults_on(monkeypatch, mapper_env, raw, expected):
    """Unset keeps the default true; an explicit false survives the mapping instead of
    becoming the default true."""
    monkeypatch.setenv("AGENT_NETWORK_POLICY", raw)
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    assert load_values(out)["networkPolicy"] == {"enabled": expected, "allowedNamespaces": []}


@pytest.mark.parametrize(("env", "message", "echoed"), [
    ({"INGEST_REINGEST": "maybe", "CORPUS_PVC": "corpus-pvc"}, "INGEST_REINGEST", ()),
    ({"AGENT_NETWORK_POLICY": "maybe"}, "AGENT_NETWORK_POLICY must be true/false", ()),
    # This leg's shared parser names the rejected value; the others do not.
    ({"SERVICEMONITOR_ENABLED": "maybe"}, "SERVICEMONITOR_ENABLED", ("maybe",)),
    # An invalid value is refused, never read as false.
    ({"CONTEXTUAL_EMBED_ENABLED": "on"}, "CONTEXTUAL_EMBED_ENABLED must be true/false", ()),
    ({"CORPUS_PVC": "corpus-pvc", "GATEWAY_API_KEY_SECRET": "gw-keys",
      "INGEST_RETIRE_DOCS": "SA22-0000-00", "INGEST_AUTHORIZE_FROM_CATALOG": "yes please"},
     "INGEST_AUTHORIZE_FROM_CATALOG", ()),
], ids=["ingest-reingest", "agent-network-policy", "servicemonitor",
        "contextual-embed", "authorize-from-catalog"])
def test_strict_boolean_garbage_is_refused(monkeypatch, mapper_env, env, message, echoed):
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    r, _ = mapper_env()
    assert r.returncode != 0
    assert message in r.stderr
    # the key is named; a value not echoed by its parser never reaches the diagnostic
    for value in ("maybe", "yes please"):
        if value not in echoed:
            assert value not in r.stderr


@pytest.mark.parametrize(("raw", "expected"), [
    ("mcp,tools-1,a", ["mcp", "tools-1", "a"]),
    ("a" * 63, ["a" * 63]),  # the DNS-label limit is inclusive
], ids=["list", "63-char-limit"])
def test_agent_network_policy_allowed_namespaces_round_trip(monkeypatch, mapper_env, raw, expected):
    monkeypatch.setenv("AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES", raw)
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    assert load_values(out)["networkPolicy"] == {"enabled": True, "allowedNamespaces": expected}


@pytest.mark.parametrize("raw", [
    " mcp", "mcp ", "mcp, tools", "mcp,", ",mcp", "mcp,,tools", "MCP", "mcp_tools",
    "-mcp", "mcp-", "mcp.tools", "a" * 64, "mcp,mcp", "*", "mcp;tools",
])
def test_agent_network_policy_allowed_namespaces_are_strict(monkeypatch, mapper_env, raw):
    monkeypatch.setenv("AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES", raw)
    r, out = mapper_env()
    assert r.returncode != 0
    assert "AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES must" in r.stderr
    assert not out.exists()


def test_agent_network_policy_allow_list_requires_the_policy(monkeypatch, mapper_env):
    monkeypatch.setenv("AGENT_NETWORK_POLICY", "false")
    monkeypatch.setenv("AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES", "mcp")
    r, out = mapper_env()
    assert r.returncode != 0
    assert "requires AGENT_NETWORK_POLICY to be enabled" in r.stderr
    assert not out.exists()


def test_ingest_enabled_block_and_tricky_retire(monkeypatch, mapper_env):
    tricky = "SA22-7777-01@vendor|product with spaces|v1|abc123 & more"
    monkeypatch.setenv("CORPUS_PVC", "corpus-pvc")
    monkeypatch.setenv("INGEST_WORKERS", "8")
    monkeypatch.setenv("INGEST_REINGEST", "true")
    monkeypatch.setenv("INGEST_RETIRE_DOCS", f"SA22-0000-00,\n{tricky}\n")
    monkeypatch.setenv("GATEWAY_API_KEY_SECRET", "gw-keys")
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    ing = load_values(out)["ingest"]
    assert ing["enabled"] is True
    assert ing["corpusPVC"] == "corpus-pvc"
    assert ing["workers"] == 8 and isinstance(ing["workers"], int)
    assert ing["reingest"] is True and "aliasPublish" not in ing
    assert ing["retireDocs"] == ["SA22-0000-00", tricky]
    assert ing['collectionPolicy'] == {'shardNumber': 6, 'replicationFactor': 3, 'writeConsistencyFactor': 2}
    assert ing["authorizeFromCatalog"] is False, "the catalog authority is off by default"


def _rendered_ingest_env(values_path: Path) -> dict:
    rendered = subprocess.run(
        [str(REPO / ".tools/bin/helm"), "template", "app", str(CHART), "-f", str(values_path),
         "--namespace", "ns", "--show-only", "templates/ingest-job.yaml"],
        capture_output=True, text=True, check=False,
    )
    assert rendered.returncode == 0, rendered.stderr
    containers = yaml.safe_load(rendered.stdout)["spec"]["template"]["spec"]["containers"]
    ingest = next(c for c in containers if c["name"] == "ingest")
    return {entry["name"]: entry.get("value") for entry in ingest["env"]}


def test_embed_request_bounds_reach_rendered_ingest_job(monkeypatch, mapper_env):
    """Exact values reach the ingest Job; unset keeps them out so the Settings defaults
    apply; the mapper's limits are the Settings limits."""
    from scripts.airgap import model_config

    from mainframe_rag.config import Settings

    monkeypatch.setenv("CORPUS_PVC", "corpus-pvc")
    monkeypatch.setenv("GATEWAY_API_KEY_SECRET", "gw-keys")
    result, output = mapper_env()
    assert result.returncode == 0, result.stderr
    assert not {"embedRequestMaxChars", "embedRequestMaxInputs"} & set(load_values(output)["ingest"])
    env = _rendered_ingest_env(output)
    assert not {"EMBED_REQUEST_MAX_CHARS", "EMBED_REQUEST_MAX_INPUTS"} & set(env)

    selected = {"EMBED_REQUEST_MAX_CHARS": "32000", "EMBED_REQUEST_MAX_INPUTS": "8"}
    for name, value in selected.items():
        monkeypatch.setenv(name, value)
    result, output = mapper_env()
    assert result.returncode == 0, result.stderr
    ingest = load_values(output)["ingest"]
    assert (ingest["embedRequestMaxChars"], ingest["embedRequestMaxInputs"]) == (32000, 8)
    env = _rendered_ingest_env(output)
    assert {name: env.get(name) for name in selected} == selected
    for name, setting in (("EMBED_REQUEST_MAX_CHARS", "embed_request_max_chars"),
                          ("EMBED_REQUEST_MAX_INPUTS", "embed_request_max_inputs")):
        bounds = {type(m).__name__: m for m in Settings.model_fields[setting].metadata}
        _field, low, high = model_config.INGEST_INTEGER_FIELDS[name]
        assert (low, high) == (bounds["Ge"].ge, bounds["Le"].le)


@pytest.mark.parametrize("selected", ["", "1000", "8000", "1000000"])
def test_embed_max_input_chars_reaches_agent_and_ingest_alike(monkeypatch, mapper_env, selected):
    """Both pods refuse on it, so one value renders into both exactly (no exponent
    form); unset renders in neither."""
    from mainframe_rag.config import Settings

    monkeypatch.setenv("CORPUS_PVC", "corpus-pvc")
    monkeypatch.setenv("GATEWAY_API_KEY_SECRET", "gw-keys")
    monkeypatch.setenv("EMBED_MAX_INPUT_CHARS", selected)
    result, output = mapper_env()
    assert result.returncode == 0, result.stderr
    embedding = load_values(output)["models"]["embedding"]
    agent, ingest = _rendered_agent_env(output), _rendered_ingest_env(output)
    if selected == "":
        assert "maxInputChars" not in embedding
        assert "EMBED_MAX_INPUT_CHARS" not in agent and "EMBED_MAX_INPUT_CHARS" not in ingest
        return
    assert embedding["maxInputChars"] == int(selected)
    assert agent["EMBED_MAX_INPUT_CHARS"] == ingest["EMBED_MAX_INPUT_CHARS"] == selected
    rendered = Settings(_env_file=None, embed_max_input_chars=agent["EMBED_MAX_INPUT_CHARS"])
    assert rendered.embed_max_input_chars == int(selected)


@pytest.mark.parametrize("embed_timeout,qdrant_timeout", [("", ""), ("10", "30"), ("45.5", "300"), ("600", "600")])
def test_ingest_timeouts_reach_the_ingest_job_only(monkeypatch, mapper_env, embed_timeout, qdrant_timeout):
    """Decimal seconds are kept; the agent's embed timeout is not keyed, so the agent
    renders neither; unset renders nothing."""
    from mainframe_rag.config import Settings

    monkeypatch.setenv("CORPUS_PVC", "corpus-pvc")
    monkeypatch.setenv("GATEWAY_API_KEY_SECRET", "gw-keys")
    selected = {"EMBED_TIMEOUT_S": embed_timeout, "QDRANT_INGEST_TIMEOUT_S": qdrant_timeout}
    for name, value in selected.items():
        monkeypatch.setenv(name, value)
    result, output = mapper_env()
    assert result.returncode == 0, result.stderr
    ingest_values = load_values(output)["ingest"]
    agent, ingest = _rendered_agent_env(output), _rendered_ingest_env(output)
    assert not set(selected) & set(agent)
    if embed_timeout == "":
        assert not {"embedTimeoutSeconds", "qdrantIngestTimeoutSeconds"} & set(ingest_values)
        assert not set(selected) & set(ingest)
        return
    assert {name: ingest.get(name) for name in selected} == selected
    settings = Settings(_env_file=None, embed_timeout_s=ingest["EMBED_TIMEOUT_S"],
                        qdrant_ingest_timeout_s=ingest["QDRANT_INGEST_TIMEOUT_S"])
    assert (settings.embed_timeout_s, settings.qdrant_ingest_timeout_s) == (float(embed_timeout), int(qdrant_timeout))


@pytest.mark.parametrize("path,bad", [
    *((("models", "embedding", "maxInputChars"), bad) for bad in (-1, 0, 26, 999, 1000001, 1.5, "8000")),
    *((("ingest", "embedTimeoutSeconds"), bad) for bad in (9.5, 601, "60")),
    *((("ingest", "qdrantIngestTimeoutSeconds"), bad) for bad in (29, 601, 120.5)),
])
def test_chart_schema_refuses_invalid_operator_bounds(monkeypatch, mapper_env, path, bad):
    """The chart refuses what preflight refuses, before any render."""
    monkeypatch.setenv("CORPUS_PVC", "corpus-pvc")
    monkeypatch.setenv("GATEWAY_API_KEY_SECRET", "gw-keys")
    result, output = mapper_env()
    assert result.returncode == 0, result.stderr
    values = load_values(output)
    node = values
    for part in path[:-1]:
        node = node[part]
    node[path[-1]] = bad
    output.write_text(yaml.safe_dump(values))
    rendered = subprocess.run(
        [str(REPO / ".tools/bin/helm"), "template", "app", str(CHART), "-f", str(output),
         "--namespace", "ns", "--show-only", "templates/ingest-job.yaml"],
        capture_output=True, text=True, check=False,
    )
    assert rendered.returncode != 0
    assert path[-1] in rendered.stderr


@pytest.mark.parametrize("name,raw,accepted", [
    ("EMBED_MAX_INPUT_CHARS", "", True), ("EMBED_MAX_INPUT_CHARS", "1000", True),
    ("EMBED_MAX_INPUT_CHARS", "1000000", True), ("EMBED_MAX_INPUT_CHARS", "0", False),
    ("EMBED_MAX_INPUT_CHARS", "26", False), ("EMBED_MAX_INPUT_CHARS", "999", False),
    ("EMBED_MAX_INPUT_CHARS", "1000001", False), ("EMBED_MAX_INPUT_CHARS", "8000.0", False),
    ("EMBED_MAX_INPUT_CHARS", "8k", False),
    ("EMBED_TIMEOUT_S", "10", True), ("EMBED_TIMEOUT_S", "45.5", True), ("EMBED_TIMEOUT_S", "600.000", True),
    ("EMBED_TIMEOUT_S", "9.999", False), ("EMBED_TIMEOUT_S", "600.001", False),
    ("EMBED_TIMEOUT_S", "60.0001", False), ("EMBED_TIMEOUT_S", "1e2", False),
    ("QDRANT_INGEST_TIMEOUT_S", "30", True), ("QDRANT_INGEST_TIMEOUT_S", "600", True),
    ("QDRANT_INGEST_TIMEOUT_S", "29", False), ("QDRANT_INGEST_TIMEOUT_S", "601", False),
    ("QDRANT_INGEST_TIMEOUT_S", "120.0", False),
])
def test_preflight_bounds_operator_keys(name, raw, accepted):
    """validate_model_config applies the operator range and never echoes the supplied text."""
    from scripts.airgap import model_config

    overrides = (model_config.embedding_overrides if name == "EMBED_MAX_INPUT_CHARS"
                 else model_config.ingest_overrides)
    if accepted:
        tables = {**model_config.INGEST_INTEGER_FIELDS, **model_config.INGEST_SECONDS_FIELDS,
                  **model_config.EMBEDDING_INTEGER_FIELDS}
        expected = {tables[name][0]: float(raw) if "." in raw else int(raw)} if raw else {}
        assert overrides({name: raw}) == expected
        return
    with pytest.raises(ValueError, match=f"{name} must be an? (integer|number) from") as caught:
        model_config.validate_model_config({name: raw})
    assert raw == "0" or raw not in str(caught.value)


def test_bounded_operator_keys_share_one_range():
    """Registry, preflight table and chart schema carry one range per bounded key,
    inside the Settings range and holding the Settings default, except
    EMBED_MAX_INPUT_CHARS, whose 0 (unbounded) is kept by leaving the key unset."""
    from scripts.airgap import model_config
    from scripts.airgap.operator_keys import OPERATOR_KEYS_BY_NAME

    from mainframe_rag.config import Settings

    schema = json.loads((CHART / "values.schema.json").read_text())
    seconds = model_config.INGEST_SECONDS_FIELDS
    tables = {**model_config.INGEST_INTEGER_FIELDS, **seconds, **model_config.EMBEDDING_INTEGER_FIELDS}
    assert {"EMBED_MAX_INPUT_CHARS", "EMBED_TIMEOUT_S", "QDRANT_INGEST_TIMEOUT_S"} <= set(tables)
    for name, (field, low, high) in tables.items():
        key = OPERATOR_KEYS_BY_NAME[name]
        assert key.helm_path is not None and key.helm_path.rsplit(".", 1)[-1] == field, name
        node = schema
        for part in key.helm_path.split("."):
            node = node["properties"][part]
        assert node["type"] == ("number" if name in seconds else "integer"), name
        assert key.key_type == ("float" if name in seconds else "int"), name
        assert (key.min_value, key.max_value) == (low, high) == (node["minimum"], node["maximum"]), name
        setting = Settings.model_fields[name.lower()]
        bounds = {type(m).__name__: m for m in setting.metadata}
        settings_low = bounds["Ge"].ge if "Ge" in bounds else float("-inf")
        settings_high = bounds["Le"].le if "Le" in bounds else float("inf")
        assert settings_low <= low <= high <= settings_high, name
        assert key.default == setting.default, name
        if name == "EMBED_MAX_INPUT_CHARS":
            assert setting.default == 0
        else:
            assert low <= setting.default <= high, name


@pytest.mark.parametrize("retire", ["SA22-0000-00@ibm|zos|2.5|abc", ""])
def test_authorize_from_catalog_maps_only_with_retire_docs(monkeypatch, mapper_env, retire):
    """Alone it is refused at map time with a fixed message, never silently dropped."""
    monkeypatch.setenv("CORPUS_PVC", "corpus-pvc")
    monkeypatch.setenv("GATEWAY_API_KEY_SECRET", "gw-keys")
    monkeypatch.setenv("INGEST_AUTHORIZE_FROM_CATALOG", "true")
    if retire:
        monkeypatch.setenv("INGEST_RETIRE_DOCS", retire)
    r, out = mapper_env()
    if retire:
        assert r.returncode == 0, r.stderr
        ing = load_values(out)["ingest"]
        assert ing["authorizeFromCatalog"] is True
        assert ing["retireDocs"] == [retire]
    else:
        assert r.returncode != 0
        assert "INGEST_AUTHORIZE_FROM_CATALOG requires INGEST_RETIRE_DOCS" in r.stderr


@pytest.mark.parametrize("retired", [
    {"route": {"timeoutSeconds": 300, "enabled": False}},
    {"images": {"oauthProxy": {"repository": "r"}}},
    {"images": {"oauthProxy": {"tag": "t"}}},
    {"images": {"oauthProxy": {"pullPolicy": "IfNotPresent"}}},
    {"images": {"oauthProxy": {"digest": "sha256:" + "0" * 64}}},
], ids=["route.enabled", "images.oauthProxy.repository", "images.oauthProxy.tag",
        "images.oauthProxy.pullPolicy", "images.oauthProxy.digest"])
def test_mapper_refuses_release_values_that_set_a_retired_console_value(monkeypatch, mapper_env, retired):
    """ADR-0018: a patched mapper (or values overlay merged into its output) that sets the
    retired console Route or sidecar values is refused with one fixed message."""
    from scripts.airgap import map_values

    original = map_values.build_values

    def patched(**kwargs):
        values = original(**kwargs)
        for key, block in retired.items():
            values[key] = {**values.get(key, {}), **block}
        return values

    monkeypatch.setattr(map_values, "build_values", patched)
    out = Path(tempfile.mkdtemp()) / "values.yaml"
    with pytest.raises(SystemExit) as caught:
        map_values.main(["--out", str(out)])
    assert caught.value.code == 1
    assert not out.exists()
    monkeypatch.setattr(map_values, "build_values", original)
    assert map_values.main(["--out", str(out)]) == 0
    assert "oauthProxy" not in out.read_text() and "enabled" not in load_values(out)["route"]


@pytest.mark.parametrize("value", ["true", "false"])
def test_retired_agent_route_is_refused_by_the_mapper_without_echoing_it(monkeypatch, mapper_env, value):
    """ADR-0018: no value selects a console Route any more; the mapper refuses before rendering."""
    monkeypatch.setenv("AGENT_ROUTE", value)
    r, out = mapper_env()
    assert r.returncode != 0
    assert "AGENT_ROUTE (retired in " in r.stderr and ": remove it" in r.stderr
    assert not out.exists() or not out.read_text()
    monkeypatch.setenv("AGENT_ROUTE", "")
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    assert load_values(out)["route"] == {"timeoutSeconds": 300, "destinationCA": ""}


@pytest.mark.parametrize("key,val", [
    ("IMAGE_SHA", "HEAD"), ("IMAGE_SHA", "abc123"),
    ("DENSE_DIM", "0"), ("DENSE_DIM", "abc"), ("EMBED_MODEL_REVISION", "   "),
    ("INTERNAL_REGISTRY", ""),
    ("INGEST_WORKERS", "0"),
])
def test_fail_closed_inputs(monkeypatch, mapper_env, key, val):
    if key == "INGEST_WORKERS":
        monkeypatch.setenv("CORPUS_PVC", "corpus-pvc")
    monkeypatch.setenv(key, val)
    if key == "INTERNAL_REGISTRY":
        monkeypatch.delenv("REGISTRY_INTERNAL", raising=False)
    r, _ = mapper_env()
    assert r.returncode != 0, f"accepted invalid {key}={val!r}"
    assert "FAIL" in r.stderr


def test_without_ingest_job_mode(monkeypatch, mapper_env):
    monkeypatch.setenv("CORPUS_PVC", "corpus-pvc")
    monkeypatch.delenv("QDRANT_SHARD_NUMBER")
    monkeypatch.delenv("QDRANT_REPLICATION_FACTOR")
    monkeypatch.delenv("QDRANT_WRITE_CONSISTENCY_FACTOR")
    r, out = mapper_env("--without-ingest-job")
    assert r.returncode == 0, r.stderr
    assert load_values(out)["ingest"]["enabled"] is False


def test_generations_mode_never_enables_the_ingest_job(monkeypatch, mapper_env):
    monkeypatch.setenv("CORPUS_PVC", "corpus-pvc")
    monkeypatch.setenv("QDRANT_PEER_URLS", "http://p0:6333,http://p1:6333")
    r, out = mapper_env("--generations-arg", "list", "--generations-arg", "--keep", "--generations-arg", "2")
    assert r.returncode == 0, r.stderr
    ingest = load_values(out)["ingest"]
    assert ingest["enabled"] is False and ingest["corpusPVC"] == ""
    assert ingest["generations"] == {"args": ["list", "--keep", "2"]}
    assert ingest["peerUrls"] == "http://p0:6333,http://p1:6333"
    r, _ = mapper_env("--without-ingest-job", "--generations-arg", "list")
    assert r.returncode == 1 and "exclusive" in r.stderr
    # Data disposal reaches the Job through generations.sh's reader stop.
    r, out = mapper_env("--generations-arg", "dispose", "--generations-arg", "--build-id",
                        "--generations-arg", "aaaaaaaa-0000-4000-8000-000000000001")
    assert r.returncode == 0, r.stderr
    assert load_values(out)["ingest"]["generations"] == {
        "args": ["dispose", "--build-id", "aaaaaaaa-0000-4000-8000-000000000001"]}
    for first in ("purge", "--execute"):
        r, _ = mapper_env("--generations-arg", first, "--generations-arg", "dispose")
        assert r.returncode == 1 and "only list, dispose-snapshots or dispose" in r.stderr


def test_no_secret_material_leaks(monkeypatch, mapper_env):
    monkeypatch.setenv("LLM_API_KEY", "sk-fake-llm")
    monkeypatch.setenv("EMBED_API_KEY", "sk-fake-embed")
    monkeypatch.setenv("GATEWAY_API_KEY_SECRET", "gw-keys")
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    text = out.read_text()
    assert "sk-fake-llm" not in text and "sk-fake-embed" not in text


def test_emitter_round_trip_byte_exact():
    import importlib.util
    spec = importlib.util.spec_from_file_location("map_values", str(MAPPER))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    tricky = "a|b /c &d \"q\" 's'\ttab\nnewline snowman"
    lines = mod.emit_yaml({"k": tricky, "n": 6, "b": True, "l": [tricky], "e": ""})
    parsed = yaml.safe_load("\n".join(lines))
    assert parsed == {"k": tricky, "n": 6, "b": True, "l": [tricky], "e": ""}


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm is required for the round-trip")
def test_mapper_to_helm_round_trip(mapper_env, tmp_path):
    tricky = "SA22-7777-01@vendor|product with spaces|v1|abc123 & more"
    os.environ["CORPUS_PVC"] = "corpus-pvc"
    os.environ["INGEST_RETIRE_DOCS"] = tricky
    os.environ["RERANK_ENABLED"] = "true"
    os.environ["RERANK_BASE_URL"] = "http://rerank:8002/v1"
    try:
        out = tmp_path / "release-values.yaml"
        r = subprocess.run(
            ["python3", str(MAPPER), "--out", str(out)], capture_output=True,
            text=True, cwd=REPO, check=False,
        )
        assert r.returncode == 0, r.stderr
        t = subprocess.run(
            ["helm", "template", "app", str(CHART), "-f", str(out),
             "--namespace", "ns", "--show-only", "templates/ingest-job.yaml"],
            capture_output=True, text=True, cwd=REPO, check=False,
        )
        assert t.returncode == 0, t.stderr
        job = yaml.safe_load(t.stdout)
        containers = job["spec"]["template"]["spec"]["containers"]
        ingest = next(c for c in containers if c["name"] == "ingest")
        assert ingest["args"] == [
            "--src", "/corpus", "--progress", "/work/inventory.jsonl",
            "--retire-doc", tricky,
        ]
        env = {e["name"]: e for e in ingest["env"]}
        assert "RERANK_ENABLED" not in env  # agent-only key
        assert env["QDRANT_SHARD_NUMBER"]["value"] == "6"
        assert "INGEST_ALIAS_PUBLISH" not in env  # retired switch
    finally:
        for k in ("CORPUS_PVC", "INGEST_ALIAS_PUBLISH", "INGEST_RETIRE_DOCS",
                  "RERANK_ENABLED", "RERANK_BASE_URL"):
            os.environ.pop(k, None)


def test_reasoning_leg_is_mapped_only_when_model_is_set(monkeypatch, mapper_env):
    monkeypatch.delenv("LLM_MODEL_REASONING", raising=False)
    monkeypatch.setenv("LLM_BASE_URL", "http://litellm:4000/v1")
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    assert load_values(out)["models"]["reasoning"] == {"baseUrl": "", "model": "", "condenseEnabled": False}
    monkeypatch.setenv("LLM_MODEL_REASONING", "mock-reasoning")
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    assert load_values(out)["models"]["reasoning"] == {
        "baseUrl": "http://litellm:4000/v1", "model": "mock-reasoning", "condenseEnabled": False}


def test_reasoning_fails_closed_when_model_set_without_base_url(monkeypatch, mapper_env):
    monkeypatch.setenv("LLM_MODEL_REASONING", "mock-reasoning")
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    r, _ = mapper_env()
    assert r.returncode != 0
    assert "LLM_BASE_URL is required when LLM_MODEL_REASONING is set" in r.stderr


@pytest.mark.parametrize("missing", ["CONTEXT_LLM_BASE_URL", "CONTEXT_LLM_MODEL"])
def test_contextual_pair_matches_preflight_validation(monkeypatch, mapper_env, missing):
    monkeypatch.setenv("CONTEXTUAL_EMBED_ENABLED", "true")
    monkeypatch.setenv("CONTEXT_LLM_BASE_URL", "https://context/v1")
    monkeypatch.setenv("CONTEXT_LLM_MODEL", "context-model")
    monkeypatch.delenv(missing, raising=False)
    result, output = mapper_env()
    assert result.returncode != 0
    assert f"{missing} is required when CONTEXTUAL_EMBED_ENABLED is set" in result.stderr
    assert not output.exists()



def test_namespace_rejects_invalid_label_before_values_write(mapper_env, monkeypatch):
    for namespace in ["bad\nfield: value", "Upper", "-bad", "a" * 64]:
        monkeypatch.setenv("NAMESPACE", namespace)
        result, out = mapper_env("--without-ingest-job")
        assert result.returncode != 0, namespace
        assert "NAMESPACE must be a DNS label" in result.stderr
        assert not out.exists()


@pytest.mark.parametrize("raw,want", [("", False), ("true", True)])
def test_chat_condensation_operator_mapping(monkeypatch, mapper_env, raw, want):
    monkeypatch.setenv("CHAT_CONDENSE_ENABLED", raw)
    assert mapped(mapper_env)["models"]["reasoning"]["condenseEnabled"] is want


@pytest.mark.parametrize("raw,want", [("", None), ("true", True), ("no", False)])
def test_follow_up_anchoring_operator_mapping(monkeypatch, mapper_env, raw, want):
    """Unset writes no key (pod default on); an explicit spelling, false included, is a boolean."""
    monkeypatch.setenv("CHAT_FOLLOWUP_ANCHOR_ENABLED", raw)
    assert mapped(mapper_env)["models"]["reasoning"].get("followupAnchorEnabled") is want


def test_condense_with_anchor_unset_maps_without_refusal(monkeypatch, mapper_env):
    """No anchor key is written, so the pod's Settings turn the anchor default off
    (tests/test_config.py)."""
    monkeypatch.setenv("CHAT_CONDENSE_ENABLED", "true")
    monkeypatch.delenv("CHAT_FOLLOWUP_ANCHOR_ENABLED", raising=False)
    reasoning = mapped(mapper_env)["models"]["reasoning"]
    assert reasoning["condenseEnabled"] is True
    assert "followupAnchorEnabled" not in reasoning


@pytest.mark.parametrize("raw,want", [("", None), ("false", False), ("0", False), ("true", True)])
def test_coding_mode_operator_mapping(monkeypatch, mapper_env, raw, want):
    """Unset writes no key (pod default true); an explicit false is carried as a boolean."""
    monkeypatch.setenv("ANSWER_CODING_MODE_ENABLED", raw)
    assert mapped(mapper_env)["models"]["reasoning"].get("codingModeEnabled") is want


@pytest.mark.parametrize("raw,want", [("", None), ("false", False), ("1", True), ("true", True)])
def test_spl_mode_operator_mapping(monkeypatch, mapper_env, raw, want):
    """Unset writes no key (pod default off); an explicit boolean reaches models.reasoning.splModeEnabled."""
    monkeypatch.setenv("ANSWER_SPL_MODE_ENABLED", raw)
    assert mapped(mapper_env)["models"]["reasoning"].get("splModeEnabled") is want


@pytest.mark.parametrize("raw,want", [("", None), ("false", False), ("1", True), ("true", True)])
def test_chat_images_operator_mapping(monkeypatch, mapper_env, raw, want):
    """Unset writes no key (pod and Open WebUI default off); an explicit true is a boolean."""
    monkeypatch.setenv("CHAT_IMAGES_ENABLED", raw)
    assert mapped(mapper_env)["models"]["reasoning"].get("chatImagesEnabled") is want


@pytest.mark.parametrize("raw,want", [("", None), ("false", False), ("1", True), ("true", True)])
def test_research_mode_operator_mapping(monkeypatch, mapper_env, raw, want):
    """ADR-0013 D5: unset writes no key (the agent and the Open WebUI render keep the
    mode off); an explicit boolean is carried to models.reasoning.researchModeEnabled,
    the one value both sides read."""
    monkeypatch.setenv("RESEARCH_MODE_ENABLED", raw)
    assert mapped(mapper_env)["models"]["reasoning"].get("researchModeEnabled") is want


@pytest.mark.parametrize("name,field", [("ANSWER_SELECT_ENABLED", "answerSelectEnabled"),
                                        ("ANSWER_EXPAND_ENABLED", "answerExpandEnabled")])
@pytest.mark.parametrize("raw,want", [("", None), ("false", False), ("0", False), ("true", True)])
def test_answer_select_and_expand_operator_mapping(monkeypatch, mapper_env, name, field, raw, want):
    """Unset writes no key (pod default on); an explicit boolean, false included, reaches models.reasoning."""
    monkeypatch.setenv(name, raw)
    assert mapped(mapper_env)["models"]["reasoning"].get(field) is want


@pytest.mark.parametrize("anchor,condense", [("true", "true"), ("1", "yes")])
def test_condense_and_anchor_together_fail_without_artifact(monkeypatch, mapper_env, anchor, condense):
    """The mapper refuses the pair with the application's fixed message."""
    from scripts.airgap import model_config

    from mainframe_rag.config import CHAT_FOLLOWUP_MODES_CONFLICT

    assert model_config.CHAT_FOLLOWUP_MODES_CONFLICT == CHAT_FOLLOWUP_MODES_CONFLICT
    monkeypatch.setenv("CHAT_FOLLOWUP_ANCHOR_ENABLED", anchor)
    monkeypatch.setenv("CHAT_CONDENSE_ENABLED", condense)
    result, output = mapper_env()
    assert result.returncode != 0
    assert CHAT_FOLLOWUP_MODES_CONFLICT in result.stderr
    assert not output.exists()
    with pytest.raises(ValueError, match="mutually exclusive"):
        model_config.validate_operator_booleans(
            {"CHAT_FOLLOWUP_ANCHOR_ENABLED": anchor, "CHAT_CONDENSE_ENABLED": condense})
    model_config.validate_operator_booleans({"CHAT_FOLLOWUP_ANCHOR_ENABLED": anchor})


def test_chat_history_limits_reach_rendered_agent(monkeypatch, mapper_env):
    """Exact values; the mapper's limits are the Settings limits."""
    from scripts.airgap import model_config

    from mainframe_rag.config import Settings

    selected = {"CHAT_MAX_PRIOR_TURN_CHARS": "4000", "CHAT_MAX_TURNS": "50"}
    for name, value in selected.items():
        monkeypatch.setenv(name, value)
    result, output = mapper_env()
    assert result.returncode == 0, result.stderr
    reasoning = load_values(output)["models"]["reasoning"]
    assert (reasoning["chatMaxPriorTurnChars"], reasoning["chatMaxTurns"]) == (4000, 50)
    rendered = subprocess.run(
        [str(REPO / ".tools/bin/helm"), "template", "app", str(CHART), "-f", str(output),
         "--namespace", "ns", "--show-only", "templates/agent-deployment.yaml"],
        capture_output=True, text=True, check=False,
    )
    assert rendered.returncode == 0, rendered.stderr
    agent = yaml.safe_load(rendered.stdout)["spec"]["template"]["spec"]["containers"][0]
    actual = {entry["name"]: entry.get("value") for entry in agent["env"]}
    assert {name: actual.get(name) for name in selected} == selected
    for name, setting in (("CHAT_MAX_PRIOR_TURN_CHARS", "chat_max_prior_turn_chars"),
                          ("CHAT_MAX_TURNS", "chat_max_turns")):
        bounds = {type(m).__name__: m for m in Settings.model_fields[setting].metadata}
        _field, low, high = model_config.REASONING_INTEGER_FIELDS[name]
        assert (low, high) == (bounds["Ge"].ge, bounds["Le"].le)


def test_answer_depth_reaches_rendered_agent(monkeypatch, mapper_env):
    """Depth inputs, selection/expansion switches and image limits reach the pod exactly;
    the mapper's limits are the Settings limits."""
    from scripts.airgap import model_config

    from mainframe_rag.config import Settings

    selected = {"ANSWER_HIT_LIMIT": "16", "RETRIEVE_MAX_CHUNKS_PER_DOC": "5",
                "LLM_IMAGE_TOKEN_RESERVE": "8192", "ANSWER_SELECT_ENABLED": "false",
                "ANSWER_EXPAND_ENABLED": "false", "CHAT_IMAGE_MAX_BYTES": "2097152",
                "CHAT_IMAGE_MAX_COUNT": "2", "CHAT_IMAGE_MAX_PIXELS": "1048576"}
    for name, value in selected.items():
        monkeypatch.setenv(name, value)
    result, output = mapper_env()
    assert result.returncode == 0, result.stderr
    reasoning = load_values(output)["models"]["reasoning"]
    assert (reasoning["answerHitLimit"], reasoning["retrieveMaxChunksPerDoc"],
            reasoning["imageTokenReserve"]) == (16, 5, 8192)
    assert (reasoning["answerSelectEnabled"], reasoning["answerExpandEnabled"],
            reasoning["chatImageMaxBytes"], reasoning["chatImageMaxCount"],
            reasoning["chatImageMaxPixels"]) == (False, False, 2097152, 2, 1048576)
    rendered = subprocess.run(
        [str(REPO / ".tools/bin/helm"), "template", "app", str(CHART), "-f", str(output),
         "--namespace", "ns", "--show-only", "templates/agent-deployment.yaml"],
        capture_output=True, text=True, check=False,
    )
    assert rendered.returncode == 0, rendered.stderr
    agent = yaml.safe_load(rendered.stdout)["spec"]["template"]["spec"]["containers"][0]
    actual = {entry["name"]: entry.get("value") for entry in agent["env"]}
    assert {name: actual.get(name) for name in selected} == selected
    for name, setting in (("ANSWER_HIT_LIMIT", "answer_hit_limit"),
                          ("RETRIEVE_MAX_CHUNKS_PER_DOC", "retrieve_max_chunks_per_doc"),
                          ("LLM_IMAGE_TOKEN_RESERVE", "llm_image_token_reserve"),
                          ("CHAT_IMAGE_MAX_BYTES", "chat_image_max_bytes"),
                          ("CHAT_IMAGE_MAX_COUNT", "chat_image_max_count"),
                          ("CHAT_IMAGE_MAX_PIXELS", "chat_image_max_pixels")):
        bounds = {type(m).__name__: m for m in Settings.model_fields[setting].metadata}
        _field, low, high = model_config.REASONING_INTEGER_FIELDS[name]
        assert (low, high) == (bounds["Ge"].ge, bounds["Le"].le)


@pytest.mark.parametrize("stream,simple_reserve,complex_effort,efforts", [
    ("true", "512", "medium", "low,medium,high"),
    ("false", "0", "xhigh", " xhigh, low,medium"),  # accepted spelling reaches the pod canonically
])
def test_selected_model_budgets_reach_rendered_agent(monkeypatch, mapper_env, stream, simple_reserve, complex_effort,
                                                     efforts):
    selected = {
        "LLM_MAX_MODEL_LEN": "16384",
        "LLM_RESERVED_OUTPUT_TOKENS": "2048",
        "LLM_THINKING_RESERVE_TOKENS_SIMPLE": simple_reserve,
        "LLM_THINKING_RESERVE_TOKENS_COMPLEX": "2048",
        "LLM_REASONING_EFFORT_SIMPLE": "low",
        "LLM_REASONING_EFFORT_COMPLEX": complex_effort,
        "LLM_REASONING_EFFORTS": efforts,
        "LLM_STREAM": stream,
        "CHAT_CONDENSE_ENABLED": "true", "RERANK_ENABLED": "false",
    }
    for name, value in selected.items():
        monkeypatch.setenv(name, value)
    result, output = mapper_env()
    assert result.returncode == 0, result.stderr
    rendered = subprocess.run(
        [str(REPO / ".tools/bin/helm"), "template", "app", str(CHART), "-f", str(output),
         "--namespace", "ns", "--show-only", "templates/agent-deployment.yaml"],
        capture_output=True, text=True, check=False,
    )
    assert rendered.returncode == 0, rendered.stderr
    deployment = yaml.safe_load(rendered.stdout)
    agent = deployment["spec"]["template"]["spec"]["containers"][0]
    actual = {entry["name"]: entry.get("value") for entry in agent["env"]}
    expected = {**selected, "LLM_REASONING_EFFORTS": ",".join(
        effort for effort in ("low", "medium", "high", "xhigh")
        if effort in {part.strip() for part in efforts.split(",")})}
    assert {name: actual.get(name) for name in selected} == expected


@pytest.mark.parametrize("name,bad", [
    ("LLM_MAX_MODEL_LEN", "511"),
    ("LLM_MAX_MODEL_LEN", "16384.0"),
    pytest.param("LLM_MAX_MODEL_LEN", "9" * 5000, id="oversized-integer"),
    ("LLM_RESERVED_OUTPUT_TOKENS", "65537"),
    ("LLM_THINKING_RESERVE_TOKENS_SIMPLE", "-1"),
    ("LLM_REASONING_EFFORT_SIMPLE", "unsupported-private-value"),
    ("LLM_REASONING_EFFORTS", "unsupported-private-value"),
    ("LLM_REASONING_EFFORTS", "low,low,high"),
    ("LLM_STREAM", "unsupported-private-value"),
    ("CHAT_MAX_PRIOR_TURN_CHARS", "199"), ("CHAT_MAX_PRIOR_TURN_CHARS", "200001"),
    ("CHAT_MAX_PRIOR_TURN_CHARS", "4000.0"), ("CHAT_MAX_TURNS", "0"), ("CHAT_MAX_TURNS", "201"),
    ("ANSWER_HIT_LIMIT", "0"), ("ANSWER_HIT_LIMIT", "101"), ("ANSWER_HIT_LIMIT", "16.0"),
    ("RETRIEVE_MAX_CHUNKS_PER_DOC", "0"), ("RETRIEVE_MAX_CHUNKS_PER_DOC", "11"),
    ("LLM_IMAGE_TOKEN_RESERVE", "255"), ("LLM_IMAGE_TOKEN_RESERVE", "65537"),
    ("LLM_IMAGE_TOKEN_RESERVE", "6144.0"),
    ("CHAT_FOLLOWUP_ANCHOR_ENABLED", "unsupported-private-value"),
    ("ANSWER_CODING_MODE_ENABLED", "unsupported-private-value"),
    ("CHAT_IMAGES_ENABLED", "unsupported-private-value"),
    ("RESEARCH_MODE_ENABLED", "unsupported-private-value"),
    ("TOOL_RESEARCH_ENABLED", "unsupported-private-value"),
    ("ANSWER_SELECT_ENABLED", "unsupported-private-value"),
    ("ANSWER_EXPAND_ENABLED", "unsupported-private-value"),
    ("CHAT_IMAGE_MAX_BYTES", "1023"), ("CHAT_IMAGE_MAX_BYTES", "20971521"),
    ("CHAT_IMAGE_MAX_BYTES", "5MiB"), ("CHAT_IMAGE_MAX_COUNT", "0"), ("CHAT_IMAGE_MAX_COUNT", "9"),
    ("CHAT_IMAGE_MAX_PIXELS", "4095"), ("CHAT_IMAGE_MAX_PIXELS", "33554433"),
    ("EMBED_REQUEST_MAX_CHARS", "999"), ("EMBED_REQUEST_MAX_CHARS", "1000001"),
    ("EMBED_REQUEST_MAX_CHARS", "48000.0"), ("EMBED_REQUEST_MAX_INPUTS", "0"),
    ("EMBED_REQUEST_MAX_INPUTS", "257"),
    ("EMBED_MAX_INPUT_CHARS", "-1"), ("EMBED_MAX_INPUT_CHARS", "1000001"),
    ("EMBED_MAX_INPUT_CHARS", "8000.0"), ("EMBED_MAX_INPUT_CHARS", "999"),
    ("EMBED_TIMEOUT_S", "9.999"), ("EMBED_TIMEOUT_S", "600.001"), ("EMBED_TIMEOUT_S", "1e2"),
    ("QDRANT_INGEST_TIMEOUT_S", "29"), ("QDRANT_INGEST_TIMEOUT_S", "601"), ("QDRANT_INGEST_TIMEOUT_S", "120.0"),
])
def test_model_budget_invalid_selection_fails_without_artifact(monkeypatch, mapper_env, name, bad):
    monkeypatch.setenv(name, bad)
    result, output = mapper_env()
    assert result.returncode != 0
    assert name in result.stderr
    assert not output.exists()
    if bad == "unsupported-private-value":
        assert bad not in result.stderr + result.stdout


@pytest.mark.parametrize("selected,field", [
    # A served domain without a selected effort. medium is the
    # default and served by every shipped domain, so xhigh is selected explicitly;
    # an unserved default (domain without medium) is refused too.
    ({"LLM_REASONING_EFFORTS": "low,medium,high", "LLM_REASONING_EFFORT_SIMPLE": "low",
      "LLM_REASONING_EFFORT_COMPLEX": "xhigh"}, "LLM_REASONING_EFFORT_COMPLEX"),
    ({"LLM_REASONING_EFFORTS": "low,medium,high", "LLM_REASONING_EFFORT_COMPLEX": "high",
      "LLM_REASONING_EFFORT_SIMPLE": "xhigh"}, "LLM_REASONING_EFFORT_SIMPLE"),
    ({"LLM_REASONING_EFFORTS": "low,high"}, "LLM_REASONING_EFFORT_SIMPLE"),
])
def test_effort_outside_served_set_fails_before_artifact(monkeypatch, mapper_env, selected, field):
    for name, value in selected.items():
        monkeypatch.setenv(name, value)
    result, output = mapper_env()
    assert result.returncode != 0
    assert f"{field} must be one of LLM_REASONING_EFFORTS" in result.stderr
    assert not output.exists()


def _rendered_agent_env(output):
    rendered = subprocess.run(
        [str(REPO / ".tools/bin/helm"), "template", "app", str(CHART), "-f", str(output),
         "--namespace", "ns", "--show-only", "templates/agent-deployment.yaml"],
        capture_output=True, text=True, check=False,
    )
    assert rendered.returncode == 0, rendered.stderr
    agent = yaml.safe_load(rendered.stdout)["spec"]["template"]["spec"]["containers"][0]
    return {entry["name"]: entry.get("value") for entry in agent["env"]}


# Operator text chosen to break a careless serializer: YAML-significant keys,
# quotes, a backslash, a non-BMP character, an escaped-backslash look-alike of
# a surrogate pair, nested objects and every JSON scalar type.
_HOSTILE_EXTRA_BODY = {
    "top_k": 20, "repetition_penalty": 1.05, "stop": ["</done>", "a\"b", "c\\d", "\U0001F600", "\\ud83d\\ude00"],
    "key: with #yaml {chars}": True, "- dash": None,
    "chat_template_kwargs": {"enable_thinking": False, "nested": {"budget": 256, "list": [1, 2.5, None, "x"]}},
}


@pytest.mark.parametrize("transport", ["chat_template", "none", "top_level"])
def test_model_request_arguments_round_trip_to_the_agent_settings(monkeypatch, mapper_env, transport):
    """JSON text -> values -> chart -> pod env -> Settings yields the same arguments
    across delimiters and nesting."""
    from mainframe_rag.config import Settings

    monkeypatch.setenv("LLM_EXTRA_BODY", "  " + json.dumps(_HOSTILE_EXTRA_BODY) + " ")
    monkeypatch.setenv("LLM_EFFORT_TRANSPORT", transport)
    result, output = mapper_env()
    assert result.returncode == 0, result.stderr
    pod = _rendered_agent_env(output)
    settings = Settings(_env_file=None, llm_extra_body=pod["LLM_EXTRA_BODY"],
                        llm_effort_transport=pod["LLM_EFFORT_TRANSPORT"])
    args = settings.model_request_args()
    assert args.extra_body == _HOSTILE_EXTRA_BODY and args.effort_transport == transport


@pytest.mark.parametrize("source", ["tokenize", "completion_usage", "auto", "estimate"])
def test_token_count_source_round_trips_to_the_agent_settings(monkeypatch, mapper_env, source):
    from mainframe_rag.config import Settings

    monkeypatch.setenv("LLM_TOKEN_COUNT_SOURCE", source)
    result, output = mapper_env()
    assert result.returncode == 0, result.stderr
    assert load_values(output)["models"]["reasoning"]["tokenCountSource"] == source
    pod = _rendered_agent_env(output)
    assert Settings(_env_file=None, llm_token_count_source=pod["LLM_TOKEN_COUNT_SOURCE"]).llm_token_count_source == source


def test_unset_token_count_source_renders_no_environment(monkeypatch, mapper_env):
    """Unset or empty keeps the shipped default: no pod variable."""
    monkeypatch.setenv("LLM_TOKEN_COUNT_SOURCE", "")
    result, output = mapper_env()
    assert result.returncode == 0, result.stderr
    assert "tokenCountSource" not in load_values(output)["models"]["reasoning"]
    assert "LLM_TOKEN_COUNT_SOURCE" not in _rendered_agent_env(output)


def test_unset_model_request_arguments_render_no_environment(monkeypatch, mapper_env):
    for name in ("LLM_EXTRA_BODY", "LLM_EFFORT_TRANSPORT"):
        monkeypatch.setenv(name, "")
    monkeypatch.setenv("LLM_EXTRA_BODY", " {} ")  # an empty object is no arguments
    result, output = mapper_env()
    assert result.returncode == 0, result.stderr
    assert not {"LLM_EXTRA_BODY", "LLM_EFFORT_TRANSPORT"} & set(_rendered_agent_env(output))


_REFUSED_MODEL_ARGUMENTS = [
    *[({"LLM_EXTRA_BODY": json.dumps({key: 1})}, key) for key in ("model", "messages", "stream", "stream_options")],
    ({"LLM_EXTRA_BODY": '{"max_tokens": 9}'}, "LLM_RESERVED_OUTPUT_TOKENS"),
    ({"LLM_EXTRA_BODY": '{"max_completion_tokens": 9}'}, "LLM_RESERVED_OUTPUT_TOKENS"),
    ({"LLM_EXTRA_BODY": '{"temperature": 1.5}'}, "LLM_TEMPERATURE"),
    ({"LLM_EXTRA_BODY": '{"reasoning_effort": "low"}'}, "LLM_EFFORT_TRANSPORT"),
    ({"LLM_EXTRA_BODY": '{"chat_template_kwargs": {"reasoning_effort": "low"}}'}, "LLM_EFFORT_TRANSPORT=none"),
    ({"LLM_EXTRA_BODY": '{"chat_template_kwargs": {"reasoning_effort": "low"}}',
      "LLM_EFFORT_TRANSPORT": "chat_template"}, "LLM_EFFORT_TRANSPORT=none"),
    ({"LLM_EXTRA_BODY": '{"chat_template_kwargs": "unsupported-private-value"}'}, "chat_template_kwargs must be"),
    ({"LLM_EXTRA_BODY": '["unsupported-private-value"]'}, "one JSON object"),
    ({"LLM_EXTRA_BODY": '{"top_k": 1, "top_k": 2}'}, "unique"),
    ({"LLM_EXTRA_BODY": '{"": 1}'}, "nonempty keys"),
    ({"LLM_EXTRA_BODY": '{"top_p": NaN}'}, "finite"),
    ({"LLM_EXTRA_BODY": '{"top_p": 1e999}'}, "finite"),
    ({"LLM_EXTRA_BODY": '{"stop": "\\ud83d"}'}, "one JSON object"),
    ({"LLM_EXTRA_BODY": '{"unsupported-private-value": '}, "one JSON object"),
    ({"LLM_EXTRA_BODY": json.dumps({"pad": "x" * 4096})}, "at most 4096"),
    ({"LLM_EFFORT_TRANSPORT": "unsupported-private-value"}, "top_level"),
    ({"LLM_TOKEN_COUNT_SOURCE": "unsupported-private-value"}, "completion_usage"),
]


@pytest.mark.parametrize(("selected", "named"), _REFUSED_MODEL_ARGUMENTS)
def test_refused_model_request_arguments_fail_in_preflight_as_at_startup(monkeypatch, mapper_env, selected, named):
    """The bastion preflight cannot import the application's validator; both
    refuse the same selections with the same field-only message."""
    from pydantic import ValidationError

    from mainframe_rag.config import Settings

    for name, value in selected.items():
        monkeypatch.setenv(name, value)
    result, output = mapper_env()
    assert result.returncode != 0 and not output.exists()
    assert named in result.stderr and "unsupported-private-value" not in result.stderr + result.stdout
    with pytest.raises(ValidationError) as caught:
        Settings(_env_file=None, **{name.lower(): value for name, value in selected.items()})
    message = "; ".join(error["msg"] for error in caught.value.errors())
    assert named in message


@pytest.mark.parametrize(("name", "bad"), [
    # Helm reads numbers as 64-bit floats: a larger integer would be changed in transit.
    ("LLM_EXTRA_BODY", '{"seed": 9007199254740993}'),
])
def test_model_argument_values_the_chart_cannot_carry_are_refused(monkeypatch, mapper_env, name, bad):
    monkeypatch.setenv(name, bad)
    result, output = mapper_env()
    assert result.returncode != 0 and not output.exists()
    assert name in result.stderr and "unsupported-private-value" not in result.stderr + result.stdout


def test_preflight_model_argument_mirror_matches_the_application():
    from scripts.airgap import model_config

    from mainframe_rag import model_args

    assert set(model_config.EXTRA_BODY_PROTECTED_KEYS) == model_args.PROTECTED_BODY_KEYS
    assert model_config.EXTRA_BODY_OWNED_KEYS == model_args.OWNED_BODY_KEYS
    assert model_config.EXTRA_BODY_MAX_CHARS == model_args.EXTRA_BODY_MAX_CHARS
    assert model_config.EFFORT_TRANSPORTS == model_args.EFFORT_TRANSPORTS
    schema = json.loads((CHART / "values.schema.json").read_text())["properties"]["models"]["properties"]["reasoning"]
    refused = set(schema["properties"]["extraBody"]["propertyNames"]["not"]["enum"])
    assert refused == model_args.PROTECTED_BODY_KEYS | set(model_args.OWNED_BODY_KEYS)
    assert tuple(schema["properties"]["effortTransport"]["enum"]) == model_args.EFFORT_TRANSPORTS


def test_preflight_token_count_source_mirror_matches_settings():
    """The bastion preflight cannot import pydantic; its mirror must not drift."""
    from scripts.airgap import model_config

    from mainframe_rag.config import TOKEN_COUNT_SOURCES

    assert model_config.TOKEN_COUNT_SOURCES == TOKEN_COUNT_SOURCES
    schema = json.loads((CHART / "values.schema.json").read_text())["properties"]["models"]["properties"]["reasoning"]
    assert tuple(schema["properties"]["tokenCountSource"]["enum"]) == TOKEN_COUNT_SOURCES


def test_preflight_effort_mirror_matches_settings():
    from scripts.airgap import model_config

    from mainframe_rag.config import REASONING_EFFORTS, Settings

    assert model_config.REASONING_EFFORTS == REASONING_EFFORTS
    fields = Settings.model_fields
    expected = {
        name.upper(): fields[name].default
        for name in ("llm_reasoning_effort_simple", "llm_reasoning_effort_complex", "llm_reasoning_efforts")}
    assert expected == model_config.REASONING_EFFORT_DEFAULTS


def test_empty_model_budget_inputs_preserve_application_defaults(monkeypatch, mapper_env):
    for name in ("LLM_MAX_MODEL_LEN", "LLM_RESERVED_OUTPUT_TOKENS",
                 "LLM_THINKING_RESERVE_TOKENS_SIMPLE", "LLM_THINKING_RESERVE_TOKENS_COMPLEX",
                 "LLM_REASONING_EFFORT_SIMPLE", "LLM_REASONING_EFFORT_COMPLEX", "LLM_REASONING_EFFORTS",
                 "LLM_STREAM", "LLM_TOKEN_COUNT_SOURCE", "CHAT_MAX_PRIOR_TURN_CHARS", "CHAT_MAX_TURNS",
                 "CHAT_FOLLOWUP_ANCHOR_ENABLED", "ANSWER_HIT_LIMIT", "RETRIEVE_MAX_CHUNKS_PER_DOC", "ANSWER_CODING_MODE_ENABLED",
                 "CHAT_IMAGES_ENABLED", "LLM_IMAGE_TOKEN_RESERVE", "ANSWER_SELECT_ENABLED",
                 "ANSWER_EXPAND_ENABLED", "CHAT_IMAGE_MAX_BYTES", "CHAT_IMAGE_MAX_COUNT",
                 "CHAT_IMAGE_MAX_PIXELS", "RESEARCH_MODE_ENABLED"):
        monkeypatch.setenv(name, "")
    result, output = mapper_env()
    assert result.returncode == 0, result.stderr
    assert load_values(output)["models"]["reasoning"] == {
        "baseUrl": "", "model": "", "condenseEnabled": False,
    }


def test_decoupled_backend_flags_follow_the_parent_by_default(mapper_env):
    """The release carries the effective boolean; the chart never re-derives it."""
    v = mapped(mapper_env)
    assert "jaeger" not in v["tracing"]
    assert v["metrics"]["serviceMonitor"] == {"enabled": v["metrics"]["enabled"]}


@pytest.mark.parametrize("raw,expected", [("true", True), ("false", False)])
def test_servicemonitor_enabled_selection(monkeypatch, mapper_env, raw, expected):
    monkeypatch.setenv("METRICS_ENABLED", "true")
    monkeypatch.setenv("SERVICEMONITOR_ENABLED", raw)
    assert mapped(mapper_env)["metrics"] == {"enabled": True, "serviceMonitor": {"enabled": expected}}


def test_monitor_for_disabled_metrics_fails_closed(monkeypatch, mapper_env):
    monkeypatch.setenv("SERVICEMONITOR_ENABLED", "true")
    r, _ = mapper_env()
    assert r.returncode != 0
    assert "SERVICEMONITOR_ENABLED=true requires METRICS_ENABLED=true" in r.stderr


@pytest.mark.parametrize("endpoint,enabled", [
    ("", True), ("http://collector.platform:4318", False), ("off", False),
])
def test_openobserve_and_otelcol_images_follow_tracing(monkeypatch, mapper_env, endpoint, enabled):
    """Never a digest (images.txt holds it); tracing off or an external endpoint emits
    neither, and the OTEL_BUNDLED decision agrees."""
    bundled = enabled
    decisions = subprocess.run(
        [sys.executable, "scripts/airgap/map_values.py", "--bundle-decisions"],
        capture_output=True, text=True, cwd=REPO, check=False,
        env={**os.environ, "OTEL_EXPORTER_OTLP_ENDPOINT": endpoint})
    assert decisions.returncode == 0, decisions.stderr
    assert f"OTEL_BUNDLED={int(bundled)}" in decisions.stdout.split()
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", endpoint)
    monkeypatch.setenv("METRICS_ENABLED", "true")  # otelcol renders only with metrics on
    monkeypatch.setenv("IMAGE_DIGEST_OPENOBSERVE", "sha256:" + "c" * 64)
    monkeypatch.setenv("IMAGE_DIGEST_OTELCOL", "sha256:" + "d" * 64)
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    images = load_values(out)["images"]
    if not enabled:
        assert "openobserve" not in images and "otelcol" not in images
        assert load_values(out)["tracing"]["endpoint"] == (endpoint if endpoint != "off" else "")
        return
    assert images["openobserve"] == {
        "repository": "reg.internal/openobserve/openobserve", "tag": "v1.1.2",
        "pullPolicy": "IfNotPresent"}
    assert images["otelcol"] == {
        "repository": "reg.internal/otel/opentelemetry-collector-contrib", "tag": "0.160.0",
        "pullPolicy": "IfNotPresent"}


def test_openobserve_run_as_id_maps_only_when_set_and_bundled(monkeypatch, mapper_env):
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    assert "runAsId" not in load_values(out).get("openobserve", {})
    monkeypatch.setenv("OPENOBSERVE_RUN_AS_ID", "10001")
    assert mapped(mapper_env)["openobserve"]["runAsId"] == 10001
    for bad in ("0", "abc", "70000"):
        monkeypatch.setenv("OPENOBSERVE_RUN_AS_ID", bad)
        assert mapper_env()[0].returncode != 0, bad
    monkeypatch.setenv("OPENOBSERVE_RUN_AS_ID", "10001")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector.platform:4318")
    r, _ = mapper_env()
    assert r.returncode != 0 and "requires the bundled OpenObserve" in r.stderr


def test_mapper_to_helm_round_trip_decoupled(mapper_env, tmp_path):
    os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"] = "http://collector.platform:4318"
    os.environ["METRICS_ENABLED"] = "true"
    os.environ["SERVICEMONITOR_ENABLED"] = "false"
    try:
        out = tmp_path / "release-values.yaml"
        r = subprocess.run(
            ["python3", str(MAPPER), "--out", str(out)], capture_output=True,
            text=True, cwd=REPO, check=False,
        )
        assert r.returncode == 0, r.stderr
        v = load_values(out)
        assert "jaeger" not in v["tracing"]
        assert v["metrics"]["serviceMonitor"] == {"enabled": False}
        t = subprocess.run(
            ["helm", "template", "app", str(CHART), "-f", str(out),
             "--namespace", "ns"],
            capture_output=True, text=True, cwd=REPO, check=False,
        )
        assert t.returncode == 0, t.stderr
        kinds = {(d["kind"], d["metadata"]["name"]) for d in yaml.safe_load_all(t.stdout) if d}
        assert ("ServiceMonitor", "rag-agent") not in kinds
        agent = next(d for d in yaml.safe_load_all(t.stdout) if d
                     and (d["kind"], d["metadata"]["name"]) == ("Deployment", "rag-agent"))
        env = {e["name"]: e["value"] for e in agent["spec"]["template"]["spec"]["containers"][0]["env"]
               if "value" in e}
        assert env["OTEL_EXPORTER_OTLP_ENDPOINT"] == "http://collector.platform:4318"
        assert env["METRICS_ENABLED"] == "true"
    finally:
        for k in ("OTEL_EXPORTER_OTLP_ENDPOINT", "METRICS_ENABLED", "SERVICEMONITOR_ENABLED"):
            os.environ.pop(k, None)



# ------------------------------------------------- verified image digests

def test_image_digest_env_renders_digest_per_image(monkeypatch, mapper_env):
    monkeypatch.setenv("IMAGE_DIGEST_AGENT", "sha256:" + "a" * 64)
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    images = load_values(out)["images"]
    assert images["agent"]["digest"] == "sha256:" + "a" * 64
    assert "digest" not in images["ingest"]
    assert images["agent"]["tag"] == IMAGE_SHA  # the tag stays informational
    monkeypatch.delenv("IMAGE_DIGEST_AGENT")
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    assert all("digest" not in image for image in load_values(out)["images"].values())


@pytest.mark.parametrize("bad", ["latest", "sha256:" + "G" * 64],
                         ids=["tag", "non-hex-digest"])
def test_malformed_image_digest_fails_closed(monkeypatch, mapper_env, bad):
    monkeypatch.setenv("IMAGE_DIGEST_INGEST", bad)
    r, out = mapper_env()
    assert r.returncode == 1
    assert "IMAGE_DIGEST_INGEST must be a sha256 manifest digest" in r.stderr
    assert not out.exists()


# ------------------------------------------------ feedback service

FEEDBACK_ON = {"FEEDBACK_ENABLED": "true", "FEEDBACK_SECRET": "fb-secret"}


def test_feedback_is_absent_from_the_release_values_by_default(mapper_env):
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    values = load_values(out)
    assert "feedback" not in values and set(values["resources"]) == {"agent"}
    assert "feedback" not in out.read_text().lower()


def test_feedback_selection_round_trips_with_independent_defaults(monkeypatch, mapper_env):
    for key, value in FEEDBACK_ON.items():
        monkeypatch.setenv(key, value)
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    values = load_values(out)
    # ADR-0005 retention and the default size apply when the operator is silent.
    assert values["feedback"] == {"enabled": True, "secretName": "fb-secret",
                                  "storageSize": "10Gi", "retentionDays": 180}
    assert values["resources"]["feedback"] == {"requests": {"cpu": "50m", "memory": "64Mi"},
                                               "limits": {"cpu": "250m", "memory": "256Mi"}}
    monkeypatch.setenv("FEEDBACK_STORAGE_SIZE", "1Ti")
    monkeypatch.setenv("FEEDBACK_RETENTION_DAYS", "3650")
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    assert load_values(out)["feedback"] == {"enabled": True, "secretName": "fb-secret",
                                            "storageSize": "1Ti", "retentionDays": 3650}


@pytest.mark.parametrize("env,message", [
    ({"FEEDBACK_ENABLED": "maybe"}, "FEEDBACK_ENABLED must be true/false"),
    ({"FEEDBACK_ENABLED": "true"}, "FEEDBACK_SECRET is required"),
    ({**FEEDBACK_ON, "FEEDBACK_SECRET": "Bad_Name"}, "FEEDBACK_SECRET must be"),
    ({**FEEDBACK_ON, "FEEDBACK_SECRET": "a" * 254}, "FEEDBACK_SECRET must be"),
    ({**FEEDBACK_ON, "FEEDBACK_STORAGE_SIZE": "10"}, "FEEDBACK_STORAGE_SIZE must be"),
    ({**FEEDBACK_ON, "FEEDBACK_STORAGE_SIZE": "0Gi"}, "FEEDBACK_STORAGE_SIZE must be"),
    ({**FEEDBACK_ON, "FEEDBACK_STORAGE_SIZE": "10 Gi"}, "FEEDBACK_STORAGE_SIZE must be"),
    ({**FEEDBACK_ON, "FEEDBACK_RETENTION_DAYS": "0"}, "FEEDBACK_RETENTION_DAYS must be"),
    ({**FEEDBACK_ON, "FEEDBACK_RETENTION_DAYS": "3651"}, "FEEDBACK_RETENTION_DAYS must be"),
    ({**FEEDBACK_ON, "FEEDBACK_RETENTION_DAYS": "1e2"}, "FEEDBACK_RETENTION_DAYS must be"),
    ({**FEEDBACK_ON, "FEEDBACK_RETENTION_DAYS": "-5"}, "FEEDBACK_RETENTION_DAYS must be"),
    ({**FEEDBACK_ON, "AGENT_NETWORK_POLICY": "false"}, "requires AGENT_NETWORK_POLICY to be enabled"),
    # Shapes are checked even while the feature is off: a typo fails today.
    ({"FEEDBACK_RETENTION_DAYS": "forever"}, "FEEDBACK_RETENTION_DAYS must be"),
])
def test_feedback_selection_is_strict_and_writes_nothing(monkeypatch, mapper_env, env, message):
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    r, out = mapper_env()
    assert r.returncode != 0
    assert message in r.stderr
    assert not out.exists()
    for value in env.values():
        if len(value) > 4:
            assert value not in r.stderr  # the key is named, the value is not echoed


def test_feedback_off_with_the_network_policy_off_is_still_accepted(monkeypatch, mapper_env):
    monkeypatch.setenv("AGENT_NETWORK_POLICY", "false")
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    assert "feedback" not in load_values(out)


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm is required for the round-trip")
def test_feedback_mapper_to_helm_round_trip(monkeypatch, mapper_env, tmp_path):
    """The pod and claim the operator asked for render; the default env renders no feedback."""
    for key, value in {**FEEDBACK_ON, "FEEDBACK_STORAGE_SIZE": "30Gi", "FEEDBACK_RETENTION_DAYS": "45",
                       "METRICS_ENABLED": "true"}.items():
        monkeypatch.setenv(key, value)
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    rendered = subprocess.run(["helm", "template", "app", str(CHART), "-f", str(out), "--namespace", "ns"],
                              capture_output=True, text=True, cwd=REPO, check=False)
    assert rendered.returncode == 0, rendered.stderr
    docs = {(d["kind"], d["metadata"]["name"]): d for d in yaml.safe_load_all(rendered.stdout) if d}
    pvc = docs["PersistentVolumeClaim", "rag-feedback-data"]
    assert pvc["spec"]["resources"]["requests"]["storage"] == "30Gi"
    assert pvc["spec"]["storageClassName"] == "standard"
    pod = docs["StatefulSet", "rag-feedback"]["spec"]["template"]["spec"]["containers"][0]
    env = {e["name"]: e for e in pod["env"]}
    assert env["FEEDBACK_RETENTION_DAYS"]["value"] == "45"
    assert env["FEEDBACK_SERVICE_TOKEN"]["valueFrom"]["secretKeyRef"] == {
        "key": "service-token", "name": "fb-secret"}
    assert ("ServiceMonitor", "rag-feedback") in docs and ("NetworkPolicy", "rag-feedback-ingress") in docs


# ------------------------------------------- scheduled site evaluation


def test_site_eval_unset_maps_nothing_and_set_keys_map_alone(monkeypatch, mapper_env):
    """Unset renders nothing (no siteEval block, the chart default applies); each set key maps
    to its own chart value and nothing else, whatever the switch says. The arms reach the
    release values as typed, and only those: the ingest and generations values carry none."""
    default = mapped(mapper_env)
    assert "siteEval" not in default and "site_eval" not in json.dumps(default).lower()
    monkeypatch.setenv("SITE_EVAL_START", "08:09")
    assert mapped(mapper_env)["siteEval"] == {"start": "08:09"}
    for key, value in {"SITE_EVAL_ENABLED": "TRUE", "SITE_EVAL_WINDOW_MINUTES": "30", "SITE_EVAL_MAX_CALLS": "102",
                       "SITE_EVAL_PAUSE_S": "0.5", "SITE_EVAL_ROWS": "400", "SITE_EVAL_CONCURRENCY": "2",
                       "SITE_EVAL_STOP_AFTER_FAILURES": "5", "SITE_EVAL_ARMS": "ANSWER_HIT_LIMIT:032"}.items():
        monkeypatch.setenv(key, value)
    values = mapped(mapper_env)
    assert values["siteEval"] == {"enabled": True, "start": "08:09", "windowMinutes": 30, "maxCalls": 102,
                                  "pauseSeconds": 0.5, "rows": 400, "concurrency": 2, "stopAfterFailures": 5}
    assert {k: v for k, v in values.items() if k != "siteEval"} == default
    assert mapped(mapper_env, "--without-ingest-job")["siteEval"]["arms"] == "ANSWER_HIT_LIMIT:032"
    monkeypatch.setenv("SITE_EVAL_ENABLED", "no")
    monkeypatch.setenv("SITE_EVAL_PAUSE_S", "60")
    assert mapped(mapper_env)["siteEval"]["enabled"] is False
    assert mapped(mapper_env)["siteEval"]["pauseSeconds"] == 60


@pytest.mark.parametrize(("env", "message"), [
    ({"SITE_EVAL_ENABLED": "maybe"}, "SITE_EVAL_ENABLED must be true/false"),
    ({"SITE_EVAL_START": "25:00"}, "SITE_EVAL_START must be a time HH:MM from 00:00 to 23:59"),
    ({"SITE_EVAL_START": "1:30"}, "SITE_EVAL_START must be a time HH:MM from 00:00 to 23:59"),
    ({"SITE_EVAL_START": "12:60"}, "SITE_EVAL_START must be a time HH:MM from 00:00 to 23:59"),
    ({"SITE_EVAL_START": "01:30 "}, "SITE_EVAL_START must be a time HH:MM from 00:00 to 23:59"),
    ({"SITE_EVAL_WINDOW_MINUTES": "5"}, "SITE_EVAL_WINDOW_MINUTES must be an integer from 30 to 720"),
    ({"SITE_EVAL_WINDOW_MINUTES": "721"}, "SITE_EVAL_WINDOW_MINUTES must be an integer from 30 to 720"),
    ({"SITE_EVAL_WINDOW_MINUTES": "240.0"}, "SITE_EVAL_WINDOW_MINUTES must be an integer from 30 to 720"),
    ({"SITE_EVAL_MAX_CALLS": "20001"}, "SITE_EVAL_MAX_CALLS must be an integer from 102 to 20000"),
    ({"SITE_EVAL_MAX_CALLS": "-1"}, "SITE_EVAL_MAX_CALLS must be an integer from 102 to 20000"),
    # Below the rehearsal's upper bound: no night could ever make progress.
    ({"SITE_EVAL_MAX_CALLS": "101"}, "SITE_EVAL_MAX_CALLS must be an integer from 102 to 20000"),
    ({"SITE_EVAL_PAUSE_S": "61"}, "SITE_EVAL_PAUSE_S must be a number from 0 to 60"),
    ({"SITE_EVAL_PAUSE_S": "60.001"}, "SITE_EVAL_PAUSE_S must be a number from 0 to 60"),
    ({"SITE_EVAL_PAUSE_S": "1e1"}, "SITE_EVAL_PAUSE_S must be a number from 0 to 60"),
    ({"SITE_EVAL_ROWS": "47"}, "SITE_EVAL_ROWS must be an integer from 48 to 400"),
    ({"SITE_EVAL_ROWS": "401"}, "SITE_EVAL_ROWS must be an integer from 48 to 400"),
    ({"SITE_EVAL_CONCURRENCY": "5"}, "SITE_EVAL_CONCURRENCY must be an integer from 1 to 4"),
    ({"SITE_EVAL_CONCURRENCY": "2.5"}, "SITE_EVAL_CONCURRENCY must be an integer from 1 to 4"),
    ({"SITE_EVAL_STOP_AFTER_FAILURES": "11"}, "SITE_EVAL_STOP_AFTER_FAILURES must be an integer from 1 to 10"),
    ({"SITE_EVAL_STOP_AFTER_FAILURES": "-3"}, "SITE_EVAL_STOP_AFTER_FAILURES must be an integer from 1 to 10"),
    # More answers at once than the night's own agent admits: refused before any night.
    ({"SITE_EVAL_CONCURRENCY": "4", "REQUEST_MAX_CONCURRENT": "3"},
     "SITE_EVAL_CONCURRENCY must not exceed REQUEST_MAX_CONCURRENT when that is set"),
    # Checked while the switch is on and while it is off: a typo fails today.
    ({"SITE_EVAL_ENABLED": "true", "SITE_EVAL_ROWS": "1000000"}, "SITE_EVAL_ROWS must be an integer from 48 to 400"),
])
def test_site_eval_selection_is_strict_and_writes_nothing(monkeypatch, mapper_env, env, message):
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    r, out = mapper_env()
    assert r.returncode != 0 and message in r.stderr
    assert not out.exists()
    for value in env.values():
        if value not in ("true",):
            assert f"{value}" not in r.stderr.replace(message, ""), value  # the value is never echoed


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm is required for the round-trip")
def test_site_eval_mapper_to_helm_round_trip(monkeypatch, mapper_env):
    """The schedule and the four numbers the operator set reach the CronJob; the smallest
    ceiling and a zero pause render as set, not as the default."""
    for key, value in {"SITE_EVAL_ENABLED": "true", "SITE_EVAL_START": "08:09", "SITE_EVAL_WINDOW_MINUTES": "60",
                       "SITE_EVAL_MAX_CALLS": "102", "SITE_EVAL_PAUSE_S": "0", "SITE_EVAL_ROWS": "48",
                       "SITE_EVAL_CONCURRENCY": "4", "SITE_EVAL_STOP_AFTER_FAILURES": "10"}.items():
        monkeypatch.setenv(key, value)
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    rendered = subprocess.run(["helm", "template", "app", str(CHART), "-f", str(out), "--namespace", "ns"],
                              capture_output=True, text=True, cwd=REPO, check=False)
    assert rendered.returncode == 0, rendered.stderr
    docs = {(d["kind"], d["metadata"]["name"]): d for d in yaml.safe_load_all(rendered.stdout) if d}
    cron = docs["CronJob", "rag-site-eval"]
    assert cron["spec"]["schedule"] == "9 8 * * *"
    job = cron["spec"]["jobTemplate"]["spec"]
    assert job["activeDeadlineSeconds"] == 60 * 60 + 1200
    env = {e["name"]: e.get("value") for e in job["template"]["spec"]["containers"][0]["env"]}
    assert [env[k] for k in ("SITE_EVAL_WINDOW_MINUTES", "SITE_EVAL_MAX_CALLS", "SITE_EVAL_PAUSE_S",
                             "SITE_EVAL_ROWS", "SITE_EVAL_CONCURRENCY", "SITE_EVAL_STOP_AFTER_FAILURES")] == [
        "60", "102", "0", "48", "4", "10"]
    assert docs["PersistentVolumeClaim", "rag-site-eval"]["spec"]["storageClassName"] == "standard"


# ------------------------------------------- Open WebUI front end

OWUI_ON = {
    "OPENWEBUI_ENABLED": "true", "OPENWEBUI_SECRET": "owui-secrets",
    "OPENWEBUI_HOST": "docs.apps.example.internal",
    "OPENWEBUI_OIDC_PROVIDER_URL": "https://idp.example.internal/realms/x/.well-known/openid-configuration",
    "OPENWEBUI_OIDC_CLIENT_ID": "docs-frontend", "OPENWEBUI_OIDC_ALLOWED_ROLES": "staff",
    "OPENWEBUI_OIDC_ADMIN_ROLES": "docs-admins", "OPENWEBUI_IDP_EGRESS_CIDRS": "10.20.0.0/24, 10.21.0.8/32",
}
OWUI_CA = "-----BEGIN CERTIFICATE-----\nT1dVSS1DQQ==\n-----END CERTIFICATE-----\n"


def _owui_env(monkeypatch, tmp_path, **extra):
    ca = tmp_path / "service-ca.crt"
    ca.write_text(OWUI_CA)
    for key, value in {**OWUI_ON, "ROUTE_DESTINATION_CA_FILE": str(ca), **extra}.items():
        monkeypatch.setenv(key, value)


def test_openwebui_opt_out_renders_only_the_explicit_off_switch(mapper_env):
    """The chart default is on, so the opt-out must be written; nothing else of the
    front end is emitted (ADR-0007 K1)."""
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    values = load_values(out)
    assert values["openwebui"] == {"enabled": False}
    assert "openwebui" not in values["images"] and "openwebuiProxy" not in values["images"]


def test_openwebui_unset_is_enabled_and_fails_closed_naming_the_opt_out(monkeypatch, mapper_env):
    monkeypatch.delenv("OPENWEBUI_ENABLED", raising=False)
    r, out = mapper_env()
    assert r.returncode != 0 and not out.exists()
    assert ("inputs are missing: OPENWEBUI_SECRET, OPENWEBUI_HOST, OPENWEBUI_OIDC_PROVIDER_URL, "
            "OPENWEBUI_OIDC_CLIENT_ID, OPENWEBUI_OIDC_ALLOWED_ROLES, OPENWEBUI_OIDC_ADMIN_ROLES, "
            "OPENWEBUI_IDP_EGRESS_CIDRS. Set them, or opt out with "
            "OPENWEBUI_ENABLED=false") in r.stderr


def test_openwebui_selection_round_trips_with_the_decided_defaults(monkeypatch, mapper_env, tmp_path):
    _owui_env(monkeypatch, tmp_path)
    values = mapped(mapper_env)
    # groups/roles are the Open WebUI claim names; 443 is the IdP port.
    assert values["openwebui"] == {
        "enabled": True, "secretName": "owui-secrets", "host": "docs.apps.example.internal",
        "retentionDays": 30, "storageSize": "10Gi",
        "oidc": {"providerUrl": OWUI_ON["OPENWEBUI_OIDC_PROVIDER_URL"], "clientId": "docs-frontend",
                 "groupClaim": "groups", "rolesClaim": "roles", "allowedRoles": "staff",
                 "adminRoles": "docs-admins", "scopes": "openid email profile groups offline_access",
                 "emailClaim": "email", "usernameClaim": "name"},
        "idpEgress": {"cidrs": ["10.20.0.0/24", "10.21.0.8/32"], "port": 443},
    }
    assert values["images"]["openwebui"] == {
        "repository": "reg.internal/qdrant-pdf-rag-openwebui", "tag": "v0.13.4-slim",
        "pullPolicy": "IfNotPresent"}
    # The namespace service CA is the Open WebUI Route's destination CA.
    assert values["route"] == {"timeoutSeconds": 300, "destinationCA": OWUI_CA}
    digest = "sha256:" + "d" * 64
    monkeypatch.setenv("IMAGE_DIGEST_OPENWEBUI", digest)
    monkeypatch.setenv("OPENWEBUI_RETENTION_DAYS", "7")
    _, out = mapper_env()
    values = load_values(out)
    assert values["images"]["openwebui"]["digest"] == digest
    assert values["openwebui"]["retentionDays"] == 7


@pytest.mark.parametrize(("raw", "feedback", "want"), [
    ("", False, None), ("", True, None),  # unset: the chart follows feedback.enabled
    ("false", True, {"enabled": False}), ("no", False, {"enabled": False}),
    ("true", True, {"enabled": True}),
])
def test_openwebui_ratings_operator_mapping(monkeypatch, mapper_env, tmp_path, raw, feedback, want):
    """Unset writes no chart value (ratings follow the feedback store); an explicit
    spelling, false included, is carried."""
    _owui_env(monkeypatch, tmp_path, OPENWEBUI_RATINGS_ENABLED=raw)
    if feedback:
        for key, value in FEEDBACK_ON.items():
            monkeypatch.setenv(key, value)
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    assert load_values(out)["openwebui"].get("ratings") == want


@pytest.mark.parametrize(("raw", "message"), [
    ("true", "OPENWEBUI_RATINGS_ENABLED=true requires FEEDBACK_ENABLED=true"),
    ("on", "OPENWEBUI_RATINGS_ENABLED must be true/false"),
])
def test_openwebui_ratings_refusals_write_no_values(monkeypatch, mapper_env, tmp_path, raw, message):
    _owui_env(monkeypatch, tmp_path, OPENWEBUI_RATINGS_ENABLED=raw)
    monkeypatch.delenv("FEEDBACK_ENABLED", raising=False)
    r, out = mapper_env()
    assert r.returncode != 0 and not out.exists()
    assert message in r.stderr


def test_openwebui_allow_list_proxy_image_is_rendered_with_its_verified_digest(monkeypatch, mapper_env, tmp_path):
    """ADR-0007 E1 sidecar; absent when the front end is off."""
    _owui_env(monkeypatch, tmp_path)
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    assert load_values(out)["images"]["openwebuiProxy"] == {
        "repository": "reg.internal/nginxinc/nginx-unprivileged", "tag": "1.30.6-alpine",
        "pullPolicy": "IfNotPresent"}
    digest = "sha256:" + "f" * 64
    monkeypatch.setenv("IMAGE_DIGEST_OPENWEBUI_PROXY", digest)
    r, out = mapper_env()
    assert load_values(out)["images"]["openwebuiProxy"]["digest"] == digest
    monkeypatch.setenv("IMAGE_DIGEST_OPENWEBUI_PROXY", "not-a-digest")
    r, _ = mapper_env()
    assert r.returncode != 0 and "IMAGE_DIGEST_OPENWEBUI_PROXY must be a sha256 manifest digest" in r.stderr


@pytest.mark.parametrize("env,message", [
    ({"OPENWEBUI_ENABLED": "maybe"}, "OPENWEBUI_ENABLED must be true/false"),
    ({"OPENWEBUI_SECRET": ""}, "inputs are missing: OPENWEBUI_SECRET"),
    ({"OPENWEBUI_SECRET": "Bad_Name"}, "OPENWEBUI_SECRET must be"),
    ({"OPENWEBUI_HOST": ""}, "inputs are missing: OPENWEBUI_HOST"),
    ({"OPENWEBUI_HOST": "https://docs.example.internal"}, "OPENWEBUI_HOST must be"),
    ({"OPENWEBUI_OIDC_PROVIDER_URL": "http://idp.example/.well-known/openid-configuration"},
     "OPENWEBUI_OIDC_PROVIDER_URL must be"),
    ({"OPENWEBUI_OIDC_PROVIDER_URL": ""}, "inputs are missing: OPENWEBUI_OIDC_PROVIDER_URL"),
    ({"OPENWEBUI_OIDC_CLIENT_ID": ""}, "inputs are missing: OPENWEBUI_OIDC_CLIENT_ID"),
    ({"OPENWEBUI_OIDC_ADMIN_ROLES": ""}, "inputs are missing: OPENWEBUI_OIDC_ADMIN_ROLES"),
    ({"OPENWEBUI_OIDC_ALLOWED_ROLES": "a,,b"}, "OPENWEBUI_OIDC_ALLOWED_ROLES must be"),
    # * or the AD FS baseline role would admit every signed-in user.
    ({"OPENWEBUI_OIDC_ALLOWED_ROLES": "*"}, "OPENWEBUI_OIDC_ALLOWED_ROLES must not contain * or signed-in"),
    ({"OPENWEBUI_OIDC_ALLOWED_ROLES": "staff,signed-in"},
     "OPENWEBUI_OIDC_ALLOWED_ROLES must not contain * or signed-in"),
    ({"OPENWEBUI_OIDC_ADMIN_ROLES": "signed-in"}, "OPENWEBUI_OIDC_ADMIN_ROLES must not contain * or signed-in"),
    ({"OPENWEBUI_OIDC_ADMIN_ROLES": "docs-admins,*"},
     "OPENWEBUI_OIDC_ADMIN_ROLES must not contain * or signed-in"),
    ({"OPENWEBUI_OIDC_GROUP_CLAIM": "group claim"}, "OPENWEBUI_OIDC_GROUP_CLAIM must be"),
    ({"OPENWEBUI_OIDC_EMAIL_CLAIM": "e mail"}, "OPENWEBUI_OIDC_EMAIL_CLAIM must be"),
    ({"OPENWEBUI_OIDC_USERNAME_CLAIM": "a,b"}, "OPENWEBUI_OIDC_USERNAME_CLAIM must be"),
    ({"OPENWEBUI_OIDC_SCOPES": "email profile"}, "OPENWEBUI_OIDC_SCOPES must be"),
    ({"OPENWEBUI_OIDC_SCOPES": "openid,email"}, "OPENWEBUI_OIDC_SCOPES must be"),
    ({"OPENWEBUI_OIDC_SCOPES": "openid  email"}, "OPENWEBUI_OIDC_SCOPES must be"),
    ({"OPENWEBUI_IDP_EGRESS_CIDRS": ""}, "inputs are missing: OPENWEBUI_IDP_EGRESS_CIDRS"),
    ({"OPENWEBUI_IDP_EGRESS_CIDRS": "idp.example.internal"}, "OPENWEBUI_IDP_EGRESS_CIDRS must be"),
    ({"OPENWEBUI_IDP_EGRESS_CIDRS": "10.0.0.300/32"}, "OPENWEBUI_IDP_EGRESS_CIDRS must be"),
    ({"OPENWEBUI_IDP_EGRESS_PORT": "0"}, "OPENWEBUI_IDP_EGRESS_PORT must be"),
    ({"OPENWEBUI_RETENTION_DAYS": "0"}, "OPENWEBUI_RETENTION_DAYS must be"),
    ({"OPENWEBUI_RETENTION_DAYS": "3651"}, "OPENWEBUI_RETENTION_DAYS must be"),
    ({"OPENWEBUI_STORAGE_SIZE": "10"}, "OPENWEBUI_STORAGE_SIZE must be"),
    ({"ROUTE_DESTINATION_CA_FILE": ""}, "needs ROUTE_DESTINATION_CA_FILE"),
    # Shapes are checked even while the feature is off: a typo fails today.
    ({"OPENWEBUI_ENABLED": "false", "OPENWEBUI_RETENTION_DAYS": "forever"}, "OPENWEBUI_RETENTION_DAYS must be"),
])
def test_openwebui_selection_is_strict_and_writes_nothing(monkeypatch, mapper_env, tmp_path, env, message):
    _owui_env(monkeypatch, tmp_path, **env)
    r, out = mapper_env()
    assert r.returncode != 0
    assert message in r.stderr
    assert not out.exists()


def _real_ca(tmp_path, name):
    """A real self-signed CA (PEM certificate text, PEM key text) from openssl."""
    key, crt = tmp_path / f"{name}.key", tmp_path / f"{name}.crt"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", f"/CN={name}", "-keyout", str(key), "-out", str(crt)],
                   check=True, capture_output=True)
    return crt.read_text(), key.read_text()


def _drop_line(pem):
    """One full 64-character body line missing: still valid base64."""
    lines = pem.splitlines(keepends=True)
    body = [i for i, line in enumerate(lines) if len(line.strip()) == 64]
    del lines[body[len(body) // 2]]
    return "".join(lines)


def test_openwebui_idp_ca_bundle_is_optional_and_round_trips_byte_exact(monkeypatch, mapper_env, tmp_path):
    """A public-CA IdP needs no bundle (no key emitted); a site bundle of real
    certificates reaches the chart byte-for-byte (both certificates, order kept)."""
    _owui_env(monkeypatch, tmp_path)
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    assert "caBundle" not in load_values(out)["openwebui"]["oidc"]
    bundle_text = _real_ca(tmp_path, "idp-root")[0] + _real_ca(tmp_path, "idp-issuing")[0]
    bundle = tmp_path / "idp-ca.pem"
    bundle.write_text(bundle_text)
    monkeypatch.setenv("OPENWEBUI_IDP_CA_FILE", str(bundle))
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    assert load_values(out)["openwebui"]["oidc"]["caBundle"] == bundle_text


@pytest.mark.parametrize("case,message", [
    ("missing", "OPENWEBUI_IDP_CA_FILE is unreadable"),
    ("empty", "OPENWEBUI_IDP_CA_FILE is blank"),
    ("blank", "OPENWEBUI_IDP_CA_FILE is blank"),
    ("binary", "OPENWEBUI_IDP_CA_FILE is unreadable"),
    ("garbage", "OPENWEBUI_IDP_CA_FILE must hold only PEM certificates"),
    ("trailing-text", "OPENWEBUI_IDP_CA_FILE must hold only PEM certificates"),
    ("not-base64", "OPENWEBUI_IDP_CA_FILE must hold only PEM certificates"),
    ("private-key", "OPENWEBUI_IDP_CA_FILE must hold only PEM certificates"),
    ("cert-plus-key", "OPENWEBUI_IDP_CA_FILE must hold only PEM certificates"),
    ("dropped-line", "OPENWEBUI_IDP_CA_FILE must hold only PEM certificates"),
    ("base64-not-a-cert", "OPENWEBUI_IDP_CA_FILE must hold only PEM certificates"),
])
def test_openwebui_idp_ca_bundle_refuses_unreadable_blank_or_garbage(monkeypatch, mapper_env, tmp_path,
                                                                     case, message):
    """Only certificates that load are accepted: a dropped body line keeps valid
    base64 but no longer loads, and a key is never a CA. Refusals are fixed text."""
    _owui_env(monkeypatch, tmp_path)
    good, key = _real_ca(tmp_path, "idp-root")
    bundle = tmp_path / "idp-ca.pem"
    contents = {
        "empty": "", "blank": "  \n", "garbage": "not a certificate\n",
        "trailing-text": good + "trailing junk\n",
        "not-base64": "-----BEGIN CERTIFICATE-----\n%%%\n-----END CERTIFICATE-----\n",
        "private-key": key, "cert-plus-key": good + key, "dropped-line": _drop_line(good),
        "base64-not-a-cert": "-----BEGIN CERTIFICATE-----\nQUJDREVGR0g=\n-----END CERTIFICATE-----\n",
    }
    if case == "binary":
        bundle.write_bytes(b"\x30\x82\xff\xfe" * 16)
    elif case != "missing":
        bundle.write_text(contents[case])
    monkeypatch.setenv("OPENWEBUI_IDP_CA_FILE", str(bundle))
    r, out = mapper_env()
    assert r.returncode != 0 and not out.exists()
    assert message in r.stderr
    # Fixed text: neither the path nor any content reaches the diagnostic.
    assert str(bundle) not in r.stderr and "junk" not in r.stderr and "PRIVATE" not in r.stderr
    for line in (good.splitlines()[1], key.splitlines()[1]):
        assert line not in r.stderr


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm is required for the round-trip")
def test_openwebui_mapper_to_helm_round_trip(monkeypatch, mapper_env, tmp_path):
    _owui_env(monkeypatch, tmp_path, OPENWEBUI_RETENTION_DAYS="14", OPENWEBUI_IDP_EGRESS_PORT="8443",
              OPENWEBUI_OIDC_SCOPES="openid profile email allatclaims", OPENWEBUI_OIDC_EMAIL_CLAIM="upn",
              OPENWEBUI_OIDC_USERNAME_CLAIM="unique_name")
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    chart = tmp_path / "mainframe-rag"
    shutil.copytree(CHART, chart)
    (chart / "files" / "openwebui" / "docs_pipe.py").write_text("class Pipe:\n    pass\n")
    rendered = subprocess.run(["helm", "template", "app", str(chart), "-f", str(out), "--namespace", "ns"],
                              capture_output=True, text=True, cwd=REPO, check=False)
    assert rendered.returncode == 0, rendered.stderr
    docs = {(d["kind"], d["metadata"]["name"]): d for d in yaml.safe_load_all(rendered.stdout) if d}
    dep = docs["Deployment", "rag-openwebui"]
    containers = {c["name"]: c for c in dep["spec"]["template"]["spec"]["containers"]}
    assert containers["openwebui"]["image"] == "reg.internal/qdrant-pdf-rag-openwebui:v0.13.4-slim"
    assert containers["chat-purge"]["args"][:2] == ["--days", "14"]
    env = {e["name"]: e for e in containers["openwebui"]["env"]}
    assert env["OAUTH_CLIENT_ID"]["value"] == "docs-frontend"
    assert env["OPENID_REDIRECT_URI"]["value"] == "https://docs.apps.example.internal/oauth/oidc/callback"
    assert env["OAUTH_SCOPES"]["value"] == "openid profile email allatclaims"
    assert env["OAUTH_EMAIL_CLAIM"]["value"] == "upn"
    assert env["OAUTH_USERNAME_CLAIM"]["value"] == "unique_name"
    route = docs["Route", "rag-openwebui"]["spec"]
    assert route["host"] == "docs.apps.example.internal"
    assert route["tls"]["destinationCACertificate"].strip() == OWUI_CA.strip()
    egress = docs["NetworkPolicy", "rag-openwebui"]["spec"]["egress"][2]
    assert egress == {"to": [{"ipBlock": {"cidr": "10.20.0.0/24"}}, {"ipBlock": {"cidr": "10.21.0.8/32"}}],
                      "ports": [{"protocol": "TCP", "port": 8443}]}
    assert ("Route", "rag-agent") not in docs


def test_unset_efforts_render_medium_on_the_agent_pod(monkeypatch, mapper_env):
    for name in ("LLM_REASONING_EFFORT_SIMPLE", "LLM_REASONING_EFFORT_COMPLEX", "LLM_REASONING_EFFORTS"):
        monkeypatch.setenv(name, "")
    result, output = mapper_env()
    assert result.returncode == 0, result.stderr
    reasoning = load_values(output)["models"]["reasoning"]
    assert "reasoningEffortSimple" not in reasoning and "reasoningEffortComplex" not in reasoning
    rendered = subprocess.run(
        [str(REPO / ".tools/bin/helm"), "template", "app", str(CHART), "-f", str(output),
         "--namespace", "ns", "--show-only", "templates/agent-deployment.yaml"],
        capture_output=True, text=True, check=False,
    )
    assert rendered.returncode == 0, rendered.stderr
    agent = yaml.safe_load(rendered.stdout)["spec"]["template"]["spec"]["containers"][0]
    actual = {entry["name"]: entry.get("value") for entry in agent["env"]}
    assert actual["LLM_REASONING_EFFORT_SIMPLE"] == actual["LLM_REASONING_EFFORT_COMPLEX"] == "medium"


def test_airgap_render_carries_the_request_deadline(mapper_env):
    result, output = mapper_env()
    assert result.returncode == 0, result.stderr
    assert "requestDeadlineSeconds" not in load_values(output)
    rendered = subprocess.run(
        [str(REPO / ".tools/bin/helm"), "template", "app", str(CHART), "-f", str(output),
         "--namespace", "ns", "--show-only", "templates/agent-deployment.yaml"],
        capture_output=True, text=True, check=False,
    )
    assert rendered.returncode == 0, rendered.stderr
    agent = yaml.safe_load(rendered.stdout)["spec"]["template"]["spec"]["containers"][0]
    actual = {entry["name"]: entry.get("value") for entry in agent["env"]}
    assert actual["REQUEST_DEADLINE_S"] == "270"
    assert yaml.safe_load(output.read_text())["route"]["timeoutSeconds"] > int(actual["REQUEST_DEADLINE_S"])


def _agent_env(output):
    rendered = subprocess.run(
        [str(REPO / ".tools/bin/helm"), "template", "app", str(CHART), "-f", str(output),
         "--namespace", "ns", "--show-only", "templates/agent-deployment.yaml"],
        capture_output=True, text=True, check=False,
    )
    assert rendered.returncode == 0, rendered.stderr
    agent = yaml.safe_load(rendered.stdout)["spec"]["template"]["spec"]["containers"][0]
    return {entry["name"]: entry.get("value") for entry in agent["env"]}


def test_request_bound_inputs_unset_keep_chart_deadline_and_admission(mapper_env):
    result, output = mapper_env()
    assert result.returncode == 0, result.stderr
    values = load_values(output)
    assert not {"requestDeadlineSeconds", "requestMaxConcurrent", "requestQueueMax",
                "requestQueueWaitSeconds"} & values.keys()
    actual = _agent_env(output)
    assert actual["REQUEST_DEADLINE_S"] == "270"
    assert [actual[n] for n in ("REQUEST_MAX_CONCURRENT", "REQUEST_QUEUE_MAX", "REQUEST_QUEUE_WAIT_S")] == ["4", "4", "30"]


def test_request_bound_operator_values_reach_the_pod_and_settings(monkeypatch, mapper_env):
    from mainframe_rag.config import Settings

    chosen = {"REQUEST_DEADLINE_S": "120", "REQUEST_MAX_CONCURRENT": "4",
              "REQUEST_QUEUE_MAX": "8", "REQUEST_QUEUE_WAIT_S": "2.5"}
    for name, value in chosen.items():
        monkeypatch.setenv(name, value)
    result, output = mapper_env()
    assert result.returncode == 0, result.stderr
    actual = _agent_env(output)
    assert {name: actual[name] for name in chosen} == chosen
    for name in chosen:
        monkeypatch.setenv(name, actual[name])
    settings = Settings(_env_file=None)
    assert (settings.request_deadline_s, settings.request_max_concurrent,
            settings.request_queue_max, settings.request_queue_wait_s) == (120.0, 4, 8, 2.5)


def test_request_bound_explicit_zero_is_retained(monkeypatch, mapper_env):
    for name in ("REQUEST_DEADLINE_S", "REQUEST_MAX_CONCURRENT", "REQUEST_QUEUE_MAX", "REQUEST_QUEUE_WAIT_S"):
        monkeypatch.setenv(name, "0")
    result, output = mapper_env()
    assert result.returncode == 0, result.stderr
    actual = _agent_env(output)
    assert [actual[n] for n in ("REQUEST_DEADLINE_S", "REQUEST_MAX_CONCURRENT",
                                "REQUEST_QUEUE_MAX", "REQUEST_QUEUE_WAIT_S")] == ["0"] * 4


@pytest.mark.parametrize("name,raw", [
    ("REQUEST_DEADLINE_S", "-1"), ("REQUEST_DEADLINE_S", "3601"), ("REQUEST_DEADLINE_S", "1.5"),
    ("REQUEST_DEADLINE_S", "300"), ("REQUEST_DEADLINE_S", "900"), ("REQUEST_DEADLINE_S", "private-value"),
    ("REQUEST_MAX_CONCURRENT", "1001"), ("REQUEST_MAX_CONCURRENT", "two"),
    ("REQUEST_QUEUE_MAX", "-3"), ("REQUEST_QUEUE_WAIT_S", "301"), ("REQUEST_QUEUE_WAIT_S", "1e2"),
    ("REQUEST_MAX_BODY_BYTES", "1048575"), ("REQUEST_MAX_BODY_BYTES", "268435457"),
    ("REQUEST_MAX_BODY_BYTES", "2.5e7"), ("REQUEST_MAX_BODY_BYTES", "private-value"),
    ("REQUEST_BODY_BUDGET_BYTES", "4294967297"), ("REQUEST_BODY_BUDGET_BYTES", "-1"),
    ("REQUEST_BODY_BUDGET_BYTES", "12345678901"),
])
def test_request_bound_invalid_values_fail_without_echo(monkeypatch, mapper_env, name, raw):
    monkeypatch.setenv(name, raw)
    result, _ = mapper_env()
    assert result.returncode != 0
    assert name in result.stderr
    assert "private-value" not in result.stderr
    if name.endswith("_BYTES"):
        assert raw not in result.stderr


def test_request_body_bounds_unset_keep_chart_defaults(monkeypatch, mapper_env):
    """Exact integers reach the pod and Settings reads them back."""
    from mainframe_rag.config import Settings

    result, output = mapper_env()
    assert result.returncode == 0, result.stderr
    assert not {"requestMaxBodyBytes", "requestBodyBudgetBytes"} & load_values(output).keys()
    actual = _agent_env(output)
    names = ("REQUEST_MAX_BODY_BYTES", "REQUEST_BODY_BUDGET_BYTES")
    assert [actual[n] for n in names] == ["25165824", "134217728"]
    for n in names:
        monkeypatch.setenv(n, actual[n])
    settings = Settings(_env_file=None)
    assert (settings.request_max_body_bytes, settings.request_body_budget_bytes) == (25165824, 134217728)


def test_request_body_bounds_operator_values_reach_the_pod_and_settings(monkeypatch, mapper_env):
    from mainframe_rag.config import Settings

    chosen = {"REQUEST_MAX_BODY_BYTES": "268435456", "REQUEST_BODY_BUDGET_BYTES": "4294967296"}
    for name, value in chosen.items():
        monkeypatch.setenv(name, value)
    result, output = mapper_env()
    assert result.returncode == 0, result.stderr
    assert load_values(output)["requestBodyBudgetBytes"] == 4294967296
    actual = _agent_env(output)
    assert {name: actual[name] for name in chosen} == chosen
    for name in chosen:
        monkeypatch.setenv(name, actual[name])
    settings = Settings(_env_file=None)
    assert (settings.request_max_body_bytes, settings.request_body_budget_bytes) == (268435456, 4294967296)


@pytest.mark.parametrize("chosen", [
    {"REQUEST_MAX_BODY_BYTES": "33554432", "REQUEST_BODY_BUDGET_BYTES": "33554431"},
    # An empty side counts as its chart default: a cap above the 128 MiB budget alone is refused.
    {"REQUEST_MAX_BODY_BYTES": "268435456"},
    {"REQUEST_BODY_BUDGET_BYTES": "16777216"},
])
def test_request_body_budget_below_cap_is_refused_without_echo(monkeypatch, mapper_env, chosen):
    for name, value in chosen.items():
        monkeypatch.setenv(name, value)
    result, _ = mapper_env()
    assert result.returncode != 0
    assert "REQUEST_BODY_BUDGET_BYTES must be at least REQUEST_MAX_BODY_BYTES" in result.stderr
    assert not any(value in result.stderr for value in chosen.values())


def test_request_body_defaults_mirror_the_chart():
    from scripts.airgap import model_config

    chart = yaml.safe_load((CHART / "values.yaml").read_text())
    assert model_config.REQUEST_BODY_DEFAULTS == {
        "requestMaxBodyBytes": chart["requestMaxBodyBytes"],
        "requestBodyBudgetBytes": chart["requestBodyBudgetBytes"],
    } == {"requestMaxBodyBytes": 25165824, "requestBodyBudgetBytes": 134217728}


def test_preflight_rejects_invalid_request_bound():
    """validate.sh / model_config.py shares the mapper's validator."""
    env = {**os.environ, "EMBED_MODEL": "m", "EMBED_BASE_URL": "http://e", "REQUEST_QUEUE_MAX": "x",
           "OPENWEBUI_ENABLED": "false"}
    result = subprocess.run([sys.executable, str(REPO / "scripts/airgap/model_config.py")],
                            env=env, capture_output=True, text=True, check=False)
    assert result.returncode == 1 and "REQUEST_QUEUE_MAX" in result.stderr


# --- Site sizing (quota-bound sites) -----------------------------------------

CHART_INGEST_RESOURCES = yaml.safe_load((CHART / "values.yaml").read_text())["ingest"]["resources"]
INGEST_SIZING_ENV = {
    "INGEST_CPU_REQUEST": "750m", "INGEST_MEMORY_REQUEST": "3Gi",
    "INGEST_CPU_LIMIT": "3", "INGEST_MEMORY_LIMIT": "6Gi",
}
INGEST_SIZING_EXPECTED = {
    "requests": {"cpu": "750m", "memory": "3Gi"}, "limits": {"cpu": "3", "memory": "6Gi"},
}


def test_ingest_sizing_defaults_partial_and_full(monkeypatch, mapper_env):
    assert load_values(mapper_env()[1])["ingest"]["resources"] == CHART_INGEST_RESOURCES
    monkeypatch.setenv("CORPUS_PVC", "corpus-pvc")
    assert load_values(mapper_env()[1])["ingest"]["resources"] == CHART_INGEST_RESOURCES
    monkeypatch.setenv("INGEST_MEMORY_LIMIT", "12Gi")
    expected = {k: dict(v) for k, v in CHART_INGEST_RESOURCES.items()}
    expected["limits"]["memory"] = "12Gi"
    assert load_values(mapper_env()[1])["ingest"]["resources"] == expected
    for key, val in INGEST_SIZING_ENV.items():
        monkeypatch.setenv(key, val)
    assert load_values(mapper_env()[1])["ingest"]["resources"] == INGEST_SIZING_EXPECTED


@pytest.mark.parametrize("key,val", [
    ("INGEST_CPU_REQUEST", "lots"), ("INGEST_CPU_REQUEST", "0"), ("INGEST_CPU_REQUEST", "-1"),
    ("INGEST_CPU_REQUEST", "1Gi"), ("INGEST_CPU_LIMIT", "20,x=1"), ("INGEST_CPU_LIMIT", "20 "),
    ("INGEST_MEMORY_REQUEST", "8"), ("INGEST_MEMORY_REQUEST", "8GB"), ("INGEST_MEMORY_REQUEST", "0Gi"),
    ("INGEST_MEMORY_LIMIT", "500m"), ("INGEST_MEMORY_LIMIT", "1e3Gi"),
    # A limit below the request, against the chart default for the other side.
    ("INGEST_CPU_LIMIT", "2"),          # default request is 4
    ("INGEST_MEMORY_LIMIT", "4Gi"),     # default request is 8Gi
    ("INGEST_CPU_REQUEST", "17"),       # default limit is 16
    ("INGEST_MEMORY_REQUEST", "33Gi"),  # default limit is 32Gi
])
def test_invalid_ingest_sizing_is_refused_with_a_fixed_message(monkeypatch, mapper_env, key, val):
    monkeypatch.setenv("CORPUS_PVC", "corpus-pvc")
    monkeypatch.setenv(key, val)
    r, out = mapper_env()
    assert r.returncode != 0 and not out.exists()
    assert key in r.stderr
    assert val not in r.stderr, "the refusal never echoes the supplied value"


def test_sizing_defaults_mirror_the_chart_values():
    """The limit-vs-request check compares against what will actually render."""
    from scripts.airgap.model_config import SIZING_DEFAULTS

    qdrant = yaml.safe_load((REPO / "charts" / "qdrant-openshift.values.yaml").read_text())
    assert SIZING_DEFAULTS["QDRANT"] == qdrant["resources"]
    assert SIZING_DEFAULTS["INGEST"] == CHART_INGEST_RESOURCES
    assert SIZING_DEFAULTS["AGENT"] == CHART_AGENT_RESOURCES


# --- Agent container sizing keys ---------------------------------------------

CHART_VALUES = yaml.safe_load((CHART / "values.yaml").read_text())
CHART_AGENT_RESOURCES = CHART_VALUES["resources"]["agent"]
AGENT_SIZING_ENV = {
    "AGENT_CPU_REQUEST": "500m", "AGENT_MEMORY_REQUEST": "1Gi",
    "AGENT_CPU_LIMIT": "3", "AGENT_MEMORY_LIMIT": "3Gi",
}


def test_agent_sizing_defaults_partial_and_full(monkeypatch, mapper_env):
    """Only resources.agent changes."""
    default = load_values(mapper_env()[1])
    assert default["resources"]["agent"] == CHART_AGENT_RESOURCES
    monkeypatch.setenv("AGENT_MEMORY_LIMIT", "1Gi")
    partial = load_values(mapper_env()[1])
    expected = {k: dict(v) for k, v in CHART_AGENT_RESOURCES.items()}
    expected["limits"]["memory"] = "1Gi"
    assert partial["resources"]["agent"] == expected
    for key, val in AGENT_SIZING_ENV.items():
        monkeypatch.setenv(key, val)
    full = load_values(mapper_env()[1])
    assert full["resources"]["agent"] == {
        "requests": {"cpu": "500m", "memory": "1Gi"}, "limits": {"cpu": "3", "memory": "3Gi"}}
    # Only the agent block moves: ingest and every other value stay as rendered by default.
    assert {**full, "resources": {**full["resources"], "agent": default["resources"]["agent"]}} == default


def test_agent_sizing_keeps_feedback_and_ingest_resources(monkeypatch, mapper_env):
    monkeypatch.setenv("CORPUS_PVC", "corpus-pvc")
    monkeypatch.setenv("FEEDBACK_ENABLED", "true")
    monkeypatch.setenv("FEEDBACK_SECRET", "fb")
    default = load_values(mapper_env()[1])
    for key, val in AGENT_SIZING_ENV.items():
        monkeypatch.setenv(key, val)
    sized = load_values(mapper_env()[1])
    assert sized["resources"]["feedback"] == default["resources"]["feedback"]
    assert sized["ingest"]["resources"] == default["ingest"]["resources"] == CHART_INGEST_RESOURCES


@pytest.mark.parametrize("key,val", [
    ("AGENT_CPU_REQUEST", "lots"), ("AGENT_CPU_REQUEST", "0"), ("AGENT_CPU_REQUEST", "1Gi"),
    ("AGENT_CPU_LIMIT", "2,x=1"), ("AGENT_MEMORY_REQUEST", "256"), ("AGENT_MEMORY_REQUEST", "256MB"),
    ("AGENT_MEMORY_LIMIT", "500m"), ("AGENT_MEMORY_LIMIT", "1e3Mi"),
    # A lone side compared against the chart default of the other side.
    ("AGENT_CPU_LIMIT", "200m"),         # default request is 250m
    ("AGENT_MEMORY_LIMIT", "400Mi"),     # default request is 512Mi
    ("AGENT_CPU_REQUEST", "2500m"),      # default limit is 2
    ("AGENT_MEMORY_REQUEST", "3Gi"),     # default limit is 2Gi
])
def test_invalid_agent_sizing_is_refused_with_a_fixed_message(monkeypatch, mapper_env, key, val):
    monkeypatch.setenv(key, val)
    r, out = mapper_env()
    assert r.returncode != 0 and not out.exists()
    assert key in r.stderr
    assert val not in r.stderr, "the refusal never echoes the supplied value"


def test_agent_limit_below_an_explicit_request_is_refused(monkeypatch, mapper_env):
    monkeypatch.setenv("AGENT_MEMORY_REQUEST", "2Gi")
    monkeypatch.setenv("AGENT_MEMORY_LIMIT", "1536Mi")
    r, out = mapper_env()
    assert r.returncode != 0 and not out.exists()
    assert "AGENT_MEMORY_LIMIT must not be below AGENT_MEMORY_REQUEST" in r.stderr


# --- Retired airgap.env keys ---

_EXAMPLE_ASSIGNMENT = re.compile(r"(?m)^(#?)\s*([A-Z][A-Z0-9_]+)=(\S*)")


def test_mapper_refuses_a_retired_key_before_rendering(monkeypatch, mapper_env):
    monkeypatch.setenv("REGISTRY_INTERNAL", "sentinel-registry-internal")
    monkeypatch.setenv("JAEGER_ENABLED", "false")
    r, out = mapper_env()
    assert r.returncode != 0
    assert not out.exists()
    assert "sentinel-" not in r.stdout + r.stderr
    assert re.findall(r"(?m)^  ([A-Z_]+) \(retired in ", r.stderr) == ["REGISTRY_INTERNAL", "JAEGER_ENABLED"]
    # An empty retired key is unset, not a refusal.
    monkeypatch.setenv("REGISTRY_INTERNAL", "")
    monkeypatch.delenv("JAEGER_ENABLED")
    assert mapper_env()[0].returncode == 0


@pytest.mark.parametrize("raw", ["true", "false"])
def test_mapper_refuses_the_retired_console_switch_whatever_its_value(monkeypatch, mapper_env, raw):
    """ADR-0018 D4: UI_ENABLED is a retired key. Any non-empty value, false included, is
    refused with the fixed migration line, no values file is written and the value is not
    echoed; empty is unset."""
    monkeypatch.setenv("UI_ENABLED", raw)
    r, out = mapper_env()
    assert r.returncode != 0
    assert not out.exists()
    assert re.findall(r"(?m)^  ([A-Z_]+) \(retired in ", r.stderr) == ["UI_ENABLED"]
    assert ("  UI_ENABLED (retired in 8a5e606): remove it; the operator console was removed "
            "and Open WebUI is the only front end") in r.stderr
    assert re.search(rf"\b{raw}\b", r.stdout + r.stderr) is None
    monkeypatch.setenv("UI_ENABLED", "")
    assert mapper_env()[0].returncode == 0


def test_mapper_refuses_release_values_that_set_the_retired_ui_value(mapper_env):
    """ADR-0018: the chart value ui.enabled is retired. The mapper's last guard refuses any
    release values that still carry it with one fixed message, and an ordinary mapping (every
    other default) never emits it."""
    from scripts.airgap import map_values

    for values in ({"ui": {"enabled": True}}, {"ui": {"enabled": False}}, {"ui": {}}):
        with pytest.raises(SystemExit) as caught:
            map_values.refuse_retired_ui_value({"replicaCount": 3, **values})
        assert caught.value.code == 1
    map_values.refuse_retired_ui_value({"replicaCount": 3, "openwebui": {"enabled": False}})
    # The real mapper entry point with a build step that still emits the value.
    script = (
        "import sys\nfrom scripts.airgap import map_values\n"
        "real = map_values.build_values\n"
        "map_values.build_values = lambda **kw: {**real(**kw), 'ui': {'enabled': True}}\n"
        "raise SystemExit(map_values.main(['--out', sys.argv[1]]))\n"
    )
    out = Path(tempfile.mkdtemp()) / "release-values.yaml"
    r = subprocess.run([sys.executable, "-c", script, str(out)],
                       capture_output=True, text=True, cwd=REPO, check=False)
    assert r.returncode == 1
    assert r.stderr == ("FAIL: the release values set the retired chart value ui.enabled; the operator "
                        "console was removed (ADR-0018): remove it\n")
    assert not out.exists()
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    assert "ui" not in load_values(out)


def test_current_airgap_env_example_is_not_refused():
    """Live and commented assignments in the shipped example name no retired key."""
    from scripts.airgap.model_config import RETIRED_KEYS, require_no_retired_keys

    text = (REPO / "airgap.env.example").read_text()
    live = {}
    for hash_, key, value in _EXAMPLE_ASSIGNMENT.findall(text):
        assert key not in {entry[0] for entry in RETIRED_KEYS}, key
        if not hash_ and value:
            live[key] = value
    require_no_retired_keys(live)


def test_retired_key_table_entries_are_complete_and_fixed():
    from scripts.airgap.model_config import RETIRED_KEYS, require_no_retired_keys

    assert [entry[0] for entry in RETIRED_KEYS] == [
        "REGISTRY_INTERNAL", "OPENSHIFT_NAMESPACE", "VLLM_BASE_URL",
        "JAEGER_ENABLED", "JAEGER_QUERY_URL", "AGENT_ROUTE", "UI_ENABLED",
    ]
    for _key, ref, message in RETIRED_KEYS:
        assert re.fullmatch(r"[0-9a-f]{7}", ref) and message
    with pytest.raises(ValueError) as caught:
        require_no_retired_keys({key: "sentinel-value" for key, _, _ in RETIRED_KEYS})
    assert "sentinel-value" not in str(caught.value)
    require_no_retired_keys({key: "" for key, _, _ in RETIRED_KEYS})


def test_vllm_base_url_migration_names_the_v1_suffix():
    """The old key was an origin that had /v1 appended; EMBED_BASE_URL is a
    base that clients append /embeddings to, so the message must say plus /v1."""
    from scripts.airgap.model_config import require_no_retired_keys

    with pytest.raises(ValueError) as caught:
        require_no_retired_keys({"VLLM_BASE_URL": "http://vllm:8000"})
    assert (
        "  VLLM_BASE_URL (retired in 547d04d): set EMBED_BASE_URL to the old value plus /v1 "
        "(clients append /embeddings to a base that must end in /v1; do not repeat /v1), "
        "then remove it"
    ) in str(caught.value)
    assert "http://vllm:8000" not in str(caught.value)



# --------------------------------------- Team tools: Splunk gateway (ADR-0015)

SPLUNK_CA_MOUNT = "/etc/mainframe-rag/splunk-gateway/ca-bundle.crt"
TEAM_GROUP = "0f8fad5b-d9cb-469f-a165-70867728950e"
# A marker only the site files carry: no refusal may echo file content.
PRIVATE_MARKER = "private-site-text-7731"


# OWUI_ON's sign-in and admin roles: what the Splunk fixture approves.
SPLUNK_TEAM_ROLES = ",".join([OWUI_ON["OPENWEBUI_OIDC_ALLOWED_ROLES"], OWUI_ON["OPENWEBUI_OIDC_ADMIN_ROLES"]])


def _gateway_doc(**top) -> dict:
    doc = {"gateway": "splunk",
           "backend": {"base_url": "https://splunk.example.test:8089", "ca_file": SPLUNK_CA_MOUNT,
                       "allowed_indexes": ["main"], "templates": [], "tool_name": PRIVATE_MARKER}}
    doc.update(top)
    return doc


def _splunk_env(monkeypatch, tmp_path, *, config: dict | bytes | None = None, ca: str | bytes | None = None,
                **env) -> tuple[Path, Path]:
    """Open WebUI on plus an enabled bearer-mode gateway with every sign-in and admin role
    approved (the bearer-mode guard's first form, no team group); env overrides (None unsets)."""
    _owui_env(monkeypatch, tmp_path)
    config_file, ca_file = tmp_path / "splunk-gateway.json", tmp_path / "splunk-ca.pem"
    raw = config if isinstance(config, bytes) else json.dumps(_gateway_doc() if config is None else config).encode()
    config_file.write_bytes(raw)
    if ca is None:
        ca = _real_ca(tmp_path, "splunk-ca")[0]
    ca_file.write_bytes(ca if isinstance(ca, bytes) else ca.encode())
    selected = {
        "SPLUNK_GATEWAY_ENABLED": "true", "SPLUNK_GATEWAY_AUTH_MODE": "bearer",
        "SPLUNK_GATEWAY_SECRET": "splunk-gw", "SPLUNK_GATEWAY_CONFIG_FILE": str(config_file),
        "SPLUNK_GATEWAY_CA_FILE": str(ca_file), "SPLUNK_EGRESS_CIDRS": "192.0.2.10/32",
        "TEAM_MODEL_EGRESS_CIDRS": "198.51.100.0/24", "LLM_MODEL_REASONING": "reasoner",
        "LLM_BASE_URL": "https://llm.example.test/v1", "GATEWAY_API_KEY_SECRET": "gw-keys",
        "SPLUNK_GATEWAY_APPROVED_ROLES": SPLUNK_TEAM_ROLES, **env,
    }
    for key, value in selected.items():
        if value is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, value)
    return config_file, ca_file


def test_team_tools_off_emits_nothing_and_writes_byte_identical_values(monkeypatch, mapper_env, tmp_path):
    """An explicit false with every other key set (missing files included) writes the same bytes as unset."""
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    unset = out.read_bytes()
    assert b"teamTools" not in unset
    for key, value in {
        "SPLUNK_GATEWAY_ENABLED": "false", "SPLUNK_GATEWAY_AUTH_MODE": "bearer", "SPLUNK_GATEWAY_SECRET": "splunk-gw",
        "SPLUNK_GATEWAY_CONFIG_FILE": str(tmp_path / "absent.json"), "SPLUNK_GATEWAY_CA_FILE": str(tmp_path / "absent.pem"),
        "SPLUNK_EGRESS_CIDRS": "192.0.2.10/32", "SPLUNK_EGRESS_PORT": "8089", "TEAM_MODEL_EGRESS_CIDRS": "198.51.100.0/24",
        "TEAM_MODEL_EGRESS_PORT": "443", "SPLUNK_GATEWAY_IDP_EGRESS_CIDRS": "203.0.113.0/28", "TEAM_TOOLS_GROUP_ID": TEAM_GROUP,
        "SPLUNK_GATEWAY_CPU_REQUEST": "100m", "SPLUNK_GATEWAY_MEMORY_LIMIT": "1Gi",
        "SPLUNK_GATEWAY_APPROVED_ROLES": "zq-team-leads,zq-team",
    }.items():
        monkeypatch.setenv(key, value)
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    assert out.read_bytes() == unset


def test_team_tools_bearer_selection_emits_the_exact_block(monkeypatch, mapper_env, tmp_path):
    config_file, ca_file = _splunk_env(monkeypatch, tmp_path, TEAM_TOOLS_GROUP_ID=TEAM_GROUP)
    values = mapped(mapper_env)
    assert values["teamTools"] == {
        "groupId": TEAM_GROUP,
        "model": {"egress": {"cidrs": ["198.51.100.0/24"], "port": 443}},
        "splunk": {
            "enabled": True, "authMode": "bearer", "secretName": "splunk-gw",
            "config": config_file.read_text(), "caBundle": ca_file.read_text(),
            "splunkEgress": {"cidrs": ["192.0.2.10/32"], "port": 8089},
            "idpEgress": {"cidrs": [], "port": 443},
            "resources": {"requests": {"cpu": "50m", "memory": "128Mi"}, "limits": {"cpu": "500m", "memory": "512Mi"}},
            "approvedRoles": ["staff", "docs-admins"],
        },
    }
    # The team model connection reuses the reasoning leg and the gateway key Secret.
    assert values["models"]["reasoning"]["baseUrl"] == "https://llm.example.test/v1"
    assert values["models"]["reasoning"]["model"] == "reasoner"
    assert values["gateway"]["apiKeySecretName"] == "gw-keys"


def test_team_tools_oidc_selection_carries_the_idp_egress_ports_and_sizing(monkeypatch, mapper_env, tmp_path):
    doc = _gateway_doc(auth={"allowed_groups": ["splunk-users"]},
                       token_exchange={"client_secret_env": "SPLUNK_GATEWAY_TOKEN_EXCHANGE_SECRET"},
                       limits={"tool_timeout_s": 45}, backend={**_gateway_doc()["backend"], "timeout_s": 40})
    _splunk_env(monkeypatch, tmp_path, config=doc, SPLUNK_GATEWAY_AUTH_MODE="oidc",
                SPLUNK_GATEWAY_IDP_EGRESS_CIDRS="203.0.113.0/28, 203.0.113.64/28", SPLUNK_GATEWAY_IDP_EGRESS_PORT="8443",
                SPLUNK_EGRESS_PORT="18089", TEAM_MODEL_EGRESS_PORT="4443", SPLUNK_GATEWAY_CPU_LIMIT="1",
                SPLUNK_GATEWAY_MEMORY_REQUEST="256Mi")
    splunk = mapped(mapper_env)["teamTools"]["splunk"]
    assert splunk["authMode"] == "oidc" and splunk["idpEgress"] == {
        "cidrs": ["203.0.113.0/28", "203.0.113.64/28"], "port": 8443}
    assert splunk["splunkEgress"]["port"] == 18089
    assert splunk["resources"] == {"requests": {"cpu": "50m", "memory": "256Mi"},
                                   "limits": {"cpu": "1", "memory": "512Mi"}}
    # An empty auth mode is the default (oidc), like the chart.
    monkeypatch.setenv("SPLUNK_GATEWAY_AUTH_MODE", "")
    assert mapped(mapper_env)["teamTools"]["splunk"]["authMode"] == "oidc"


_BACKEND = _gateway_doc()["backend"]
_MISSING = "SPLUNK_GATEWAY_ENABLED=true (bearer mode) but required inputs are missing: {}. " \
           "Set them, or keep SPLUNK_GATEWAY_ENABLED=false"
_TIMEOUT = ("SPLUNK_GATEWAY_CONFIG_FILE backend.timeout_s must be above 0, below 60 and below "
            "limits.tool_timeout_s (defaults 50 and 60)")
_CONFIG_SHAPE = "SPLUNK_GATEWAY_CONFIG_FILE must hold one JSON object with unique, nonempty keys"
_CA_SHAPE = ("SPLUNK_GATEWAY_CA_FILE must hold only PEM certificates that load "
             "(-----BEGIN CERTIFICATE----- blocks, no key or other text)")


@pytest.mark.parametrize(("env", "config", "ca", "message"), [
    ({"OPENWEBUI_ENABLED": "false"}, None, None,
     "SPLUNK_GATEWAY_ENABLED=true requires OPENWEBUI_ENABLED=true: team tools are reached only through Open WebUI"),
    ({"SPLUNK_GATEWAY_SECRET": None}, None, None, _MISSING.format("SPLUNK_GATEWAY_SECRET")),
    ({"SPLUNK_GATEWAY_CONFIG_FILE": None, "SPLUNK_GATEWAY_CA_FILE": None}, None, None,
     _MISSING.format("SPLUNK_GATEWAY_CONFIG_FILE, SPLUNK_GATEWAY_CA_FILE")),
    ({"SPLUNK_EGRESS_CIDRS": None, "TEAM_MODEL_EGRESS_CIDRS": None}, None, None,
     _MISSING.format("SPLUNK_EGRESS_CIDRS, TEAM_MODEL_EGRESS_CIDRS")),
    ({"LLM_MODEL_REASONING": None, "LLM_BASE_URL": None, "GATEWAY_API_KEY_SECRET": None}, None, None,
     _MISSING.format("LLM_MODEL_REASONING, LLM_BASE_URL (or GATEWAY_BASE_URL), GATEWAY_API_KEY_SECRET")),
    ({"SPLUNK_GATEWAY_AUTH_MODE": "oidc"}, _gateway_doc(auth={"allowed_groups": ["g"]}), None,
     ("SPLUNK_GATEWAY_ENABLED=true (oidc mode) but required inputs are missing: SPLUNK_GATEWAY_IDP_EGRESS_CIDRS. "
      "Set them, or keep SPLUNK_GATEWAY_ENABLED=false")),
    ({"SPLUNK_GATEWAY_AUTH_MODE": "Bearer"}, None, None, "SPLUNK_GATEWAY_AUTH_MODE must be oidc or bearer"),
    ({"SPLUNK_GATEWAY_AUTH_MODE": "mtls"}, None, None, "SPLUNK_GATEWAY_AUTH_MODE must be oidc or bearer"),
    ({"TEAM_TOOLS_GROUP_ID": "team-splunk-users"}, None, None,
     "TEAM_TOOLS_GROUP_ID must be an Open WebUI group id (a lowercase UUID)"),
    ({"TEAM_TOOLS_GROUP_ID": TEAM_GROUP.upper()}, None, None,
     "TEAM_TOOLS_GROUP_ID must be an Open WebUI group id (a lowercase UUID)"),
    ({"SPLUNK_GATEWAY_SECRET": "Splunk_GW"}, None, None, "SPLUNK_GATEWAY_SECRET must be a DNS-subdomain Secret name"),
    ({"SPLUNK_EGRESS_CIDRS": "192.0.2.300/32"}, None, None, "SPLUNK_EGRESS_CIDRS must be comma-separated IPv4 CIDRs"),
    ({"TEAM_MODEL_EGRESS_CIDRS": "198.51.100.0/24,198.51.100.0/24"}, None, None,
     "TEAM_MODEL_EGRESS_CIDRS must not repeat a CIDR"),
    ({"SPLUNK_GATEWAY_IDP_EGRESS_CIDRS": "idp.example.test"}, None, None,
     "SPLUNK_GATEWAY_IDP_EGRESS_CIDRS must be comma-separated IPv4 CIDRs"),
    ({"SPLUNK_EGRESS_PORT": "70000"}, None, None, "SPLUNK_EGRESS_PORT must be a TCP port from 1 to 65535"),
    ({"TEAM_MODEL_EGRESS_PORT": "https"}, None, None, "TEAM_MODEL_EGRESS_PORT must be a TCP port from 1 to 65535"),
    ({"SPLUNK_GATEWAY_CPU_REQUEST": "600m"}, None, None,
     "SPLUNK_GATEWAY_CPU_LIMIT must not be below SPLUNK_GATEWAY_CPU_REQUEST"),
    ({"SPLUNK_GATEWAY_MEMORY_LIMIT": "lots"}, None, None,
     "SPLUNK_GATEWAY_MEMORY_LIMIT must be a positive quantity with a unit (Ki, Mi, Gi or Ti)"),
    # Shapes are checked while the gateway is off too: a typo fails today.
    ({"SPLUNK_GATEWAY_ENABLED": "false", "TEAM_TOOLS_GROUP_ID": "team-splunk-users"}, None, None,
     "TEAM_TOOLS_GROUP_ID must be an Open WebUI group id (a lowercase UUID)"),
    ({"SPLUNK_GATEWAY_ENABLED": "maybe"}, None, None, "SPLUNK_GATEWAY_ENABLED must be true/false"),
    ({"SPLUNK_GATEWAY_CONFIG_FILE": "/nonexistent/private-site-text-7731.json"}, None, None,
     "SPLUNK_GATEWAY_CONFIG_FILE is unreadable (a UTF-8 text file is required)"),
    ({}, b"\xff\xfe" + PRIVATE_MARKER.encode(), None,
     "SPLUNK_GATEWAY_CONFIG_FILE is unreadable (a UTF-8 text file is required)"),
    ({}, b"  \n", None, "SPLUNK_GATEWAY_CONFIG_FILE is blank"),
    ({}, PRIVATE_MARKER.encode(), None, _CONFIG_SHAPE),
    ({}, json.dumps([_gateway_doc()]).encode(), None, _CONFIG_SHAPE),
    ({}, ('{"gateway": "splunk", "gateway": "' + PRIVATE_MARKER + '"}').encode(), None, _CONFIG_SHAPE),
    ({}, _gateway_doc(gateway="gitlab"), None, 'SPLUNK_GATEWAY_CONFIG_FILE must set "gateway" to "splunk"'),
    ({}, _gateway_doc(backend={**_BACKEND, "ca_file": "/etc/" + PRIVATE_MARKER}), None,
     ("SPLUNK_GATEWAY_CONFIG_FILE backend.ca_file must be /etc/mainframe-rag/splunk-gateway/ca-bundle.crt "
      "(where the chart mounts SPLUNK_GATEWAY_CA_FILE)")),
    ({}, {k: v for k, v in _gateway_doc().items() if k != "backend"}, None,
     "SPLUNK_GATEWAY_CONFIG_FILE backend.ca_file must be"),
    ({}, _gateway_doc(backend={**_BACKEND, "timeout_s": 60}), None, _TIMEOUT),
    ({}, _gateway_doc(backend={**_BACKEND, "timeout_s": 0}), None, _TIMEOUT),
    ({}, _gateway_doc(backend={**_BACKEND, "timeout_s": "50"}), None, _TIMEOUT),
    ({}, _gateway_doc(backend={**_BACKEND, "timeout_s": True}), None, _TIMEOUT),
    # The default 50 s backend timeout must stay below a lowered tool deadline.
    ({}, _gateway_doc(limits={"tool_timeout_s": 50}), None, _TIMEOUT),
    ({}, _gateway_doc(limits={"tool_timeout_s": -1}), None,
     "SPLUNK_GATEWAY_CONFIG_FILE limits.tool_timeout_s must be a positive number"),
    ({}, _gateway_doc(limits=[PRIVATE_MARKER]), None, "SPLUNK_GATEWAY_CONFIG_FILE limits must be an object"),
    ({"SPLUNK_GATEWAY_AUTH_MODE": "oidc", "SPLUNK_GATEWAY_IDP_EGRESS_CIDRS": "203.0.113.0/28"}, None, None,
     'SPLUNK_GATEWAY_CONFIG_FILE must have an "auth" object in oidc mode (SPLUNK_GATEWAY_AUTH_MODE)'),
    ({}, _gateway_doc(token_exchange={"client_secret_env": PRIVATE_MARKER}), None,
     "SPLUNK_GATEWAY_CONFIG_FILE token_exchange.client_secret_env must be SPLUNK_GATEWAY_TOKEN_EXCHANGE_SECRET"),
    ({}, None, "  \n", "SPLUNK_GATEWAY_CA_FILE is blank"),
    ({}, None, PRIVATE_MARKER + "\n", _CA_SHAPE),
    ({}, None, "-----BEGIN CERTIFICATE-----\nQUJDREVGR0g=\n-----END CERTIFICATE-----\n", _CA_SHAPE),
])
def test_team_tools_refusals_are_fixed_and_write_nothing(monkeypatch, mapper_env, tmp_path, env, config, ca, message):
    config_file, ca_file = _splunk_env(monkeypatch, tmp_path, config=config, ca=ca, **env)
    r, out = mapper_env()
    assert r.returncode != 0 and not out.exists()
    assert message in r.stderr
    # Fixed text: never a supplied value, a path or file content.
    assert PRIVATE_MARKER not in r.stderr
    assert str(config_file) not in r.stderr and str(ca_file) not in r.stderr
    for value in env.values():
        if value and value not in ("oidc", "false", "true"):
            assert value not in r.stderr, value


def test_team_tools_private_key_as_ca_is_refused_without_echo(monkeypatch, mapper_env, tmp_path):
    good, key = _real_ca(tmp_path, "splunk-ca")
    _splunk_env(monkeypatch, tmp_path, ca=good + key)
    r, out = mapper_env()
    assert r.returncode != 0 and not out.exists()
    assert _CA_SHAPE in r.stderr
    assert "PRIVATE" not in r.stderr and key.splitlines()[1] not in r.stderr


# CRLF line endings, a non-ASCII letter, a character outside the BMP (JSON
# would write a surrogate pair the chart's YAML reader refuses), a DEL and a
# tab (as JSON whitespace: JSON strings may not hold one raw).
_EXOTIC_CONFIG = ('{\r\n  "gateway": "splunk",\r\n  "backend": {"ca_file": "' + SPLUNK_CA_MOUNT + '",\r\n'
                  '\t"base_url": "https://splunk.example.test:8089",\r\n'
                  '    "description": "café \U0001F600 del\x7f end"}\r\n}\r\n')


def test_team_tools_config_and_ca_round_trip_byte_exact(monkeypatch, mapper_env, tmp_path):
    """No line-ending translation or rewritten characters; a two-certificate CA keeps its order."""
    ca_text = _real_ca(tmp_path, "splunk-root")[0] + _real_ca(tmp_path, "splunk-issuing")[0]
    _splunk_env(monkeypatch, tmp_path, config=_EXOTIC_CONFIG.encode(), ca=ca_text)
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    raw = out.read_text(encoding="utf-8")
    assert raw.isascii(), "the values file is ASCII (JSON-quoted strings)"
    splunk = load_values(out)["teamTools"]["splunk"]
    assert splunk["config"] == _EXOTIC_CONFIG
    assert splunk["caBundle"] == ca_text


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm is required for the round-trip")
def test_team_tools_mapper_to_helm_round_trip(monkeypatch, mapper_env, tmp_path):
    """The files reach the gateway ConfigMap byte-exact and the selection reaches
    the Deployment's Secret references."""
    ca_text = _real_ca(tmp_path, "splunk-root")[0]
    _splunk_env(monkeypatch, tmp_path, config=_EXOTIC_CONFIG.encode(), ca=ca_text, TEAM_TOOLS_GROUP_ID=TEAM_GROUP)
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    rendered = subprocess.run(["helm", "template", "app", str(CHART), "-f", str(out), "--namespace", "ns"],
                              capture_output=True, text=True, cwd=REPO, check=False)
    assert rendered.returncode == 0, rendered.stderr
    docs = {(d["kind"], d["metadata"]["name"]): d for d in yaml.safe_load_all(rendered.stdout) if d}
    data = docs["ConfigMap", "rag-splunk-gateway"]["data"]
    assert data["config.json"] == _EXOTIC_CONFIG and data["ca-bundle.crt"] == ca_text
    pod = docs["Deployment", "rag-splunk-gateway"]["spec"]["template"]["spec"]
    env = {e["name"]: e for e in pod["containers"][0]["env"]}
    assert env["SPLUNK_MCP_TOKEN"]["valueFrom"]["secretKeyRef"] == {"name": "splunk-gw", "key": "splunk-mcp-token"}
    assert env["SPLUNK_GATEWAY_BEARER_SECRET"]["valueFrom"]["secretKeyRef"] == {
        "name": "splunk-gw", "key": "bearer-secret"}
    assert ("Service", "rag-splunk-gateway") in docs and ("NetworkPolicy", "rag-splunk-gateway") in docs


def test_team_tools_sizing_defaults_mirror_the_chart_values():
    from scripts.airgap.model_config import SIZING_DEFAULTS

    assert SIZING_DEFAULTS["SPLUNK_GATEWAY"] == CHART_VALUES["teamTools"]["splunk"]["resources"]



def test_team_tools_timeout_defaults_are_the_gateways_own():
    from scripts.airgap import model_config

    from mainframe_rag.gateways import splunk

    assert splunk.SplunkBackend.__dataclass_fields__["timeout_s"].default == model_config.SPLUNK_BACKEND_TIMEOUT_DEFAULT
    assert splunk.LIMIT_DEFAULTS["tool_timeout_s"] == model_config.SPLUNK_TOOL_TIMEOUT_DEFAULT


# --------------------------------------- Team tools: GitLab gateway (ADR-0014)

GITLAB_CA_MOUNT = "/etc/mainframe-rag/gitlab-gateway/ca-bundle.crt"


def _gitlab_doc(**top) -> dict:
    doc = {"gateway": "gitlab",
           "backend": {"base_url": "https://gitlab.example.test", "ca_file": GITLAB_CA_MOUNT,
                       "allowed_groups": ["team-" + PRIVATE_MARKER]}}
    doc.update(top)
    return doc


def _gitlab_env(monkeypatch, tmp_path, *, config: dict | bytes | None = None, ca: str | bytes | None = None,
                splunk: bool = False, **env) -> tuple[Path, Path]:
    """Open WebUI on plus an enabled bearer-mode GitLab gateway granted to the team group, with
    the admin role approved (ADR-0014 D4 guard (b), second form), and the Splunk one when
    `splunk`; env overrides (None unsets). The Splunk gateway keeps its own approved list: unless
    `env` sets it, that list holds every role the test signs in or administers with, so the
    GitLab gateway's rule is the one that answers."""
    if splunk:
        roles = [role for key in ("OPENWEBUI_OIDC_ALLOWED_ROLES", "OPENWEBUI_OIDC_ADMIN_ROLES")
                 for role in (env.get(key, OWUI_ON[key]) or "").split(",") if role]
        _splunk_env(monkeypatch, tmp_path, SPLUNK_GATEWAY_APPROVED_ROLES=",".join(dict.fromkeys(roles)))
    else:
        _owui_env(monkeypatch, tmp_path)
    config_file, ca_file = tmp_path / "gitlab-gateway.json", tmp_path / "gitlab-ca.pem"
    raw = config if isinstance(config, bytes) else json.dumps(_gitlab_doc() if config is None else config).encode()
    config_file.write_bytes(raw)
    if ca is None:
        ca = _real_ca(tmp_path, "gitlab-ca")[0]
    ca_file.write_bytes(ca if isinstance(ca, bytes) else ca.encode())
    selected = {
        "GITLAB_GATEWAY_ENABLED": "true", "GITLAB_GATEWAY_AUTH_MODE": "bearer",
        "GITLAB_GATEWAY_SECRET": "gitlab-gw", "GITLAB_GATEWAY_CONFIG_FILE": str(config_file),
        "GITLAB_GATEWAY_CA_FILE": str(ca_file), "GITLAB_GATEWAY_EGRESS_CIDRS": "192.0.2.30/32",
        "TEAM_MODEL_EGRESS_CIDRS": "198.51.100.0/24", "LLM_MODEL_REASONING": "reasoner",
        "LLM_BASE_URL": "https://llm.example.test/v1", "GATEWAY_API_KEY_SECRET": "gw-keys",
        "TEAM_TOOLS_GROUP_ID": TEAM_GROUP,
        "GITLAB_GATEWAY_APPROVED_ROLES": OWUI_ON["OPENWEBUI_OIDC_ADMIN_ROLES"], **env,
    }
    for key, value in selected.items():
        if value is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, value)
    return config_file, ca_file


_GITLAB_RESOURCES = {"requests": {"cpu": "50m", "memory": "128Mi"}, "limits": {"cpu": "500m", "memory": "512Mi"}}


def test_gitlab_gateway_off_writes_byte_identical_values(monkeypatch, mapper_env, tmp_path):
    """An explicit false with every other GitLab key set (missing files included) writes the same
    bytes as unset, with the Splunk gateway off and with it on."""
    gitlab_keys = {
        "GITLAB_GATEWAY_ENABLED": "false", "GITLAB_GATEWAY_AUTH_MODE": "bearer", "GITLAB_GATEWAY_SECRET": "gitlab-gw",
        "GITLAB_GATEWAY_CONFIG_FILE": str(tmp_path / "absent.json"), "GITLAB_GATEWAY_CA_FILE": str(tmp_path / "absent.pem"),
        "GITLAB_GATEWAY_EGRESS_CIDRS": "192.0.2.30/32", "GITLAB_GATEWAY_EGRESS_PORT": "443",
        "GITLAB_GATEWAY_IDP_EGRESS_CIDRS": "203.0.113.0/28", "GITLAB_GATEWAY_CPU_REQUEST": "100m",
        "GITLAB_GATEWAY_MEMORY_LIMIT": "1Gi", "GITLAB_GATEWAY_APPROVED_ROLES": "nobody",
    }
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    unset = out.read_bytes()
    for key, value in gitlab_keys.items():
        monkeypatch.setenv(key, value)
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    assert out.read_bytes() == unset
    for key in gitlab_keys:
        monkeypatch.delenv(key)
    _splunk_env(monkeypatch, tmp_path, TEAM_TOOLS_GROUP_ID=TEAM_GROUP)
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    splunk_only = out.read_bytes()
    for key, value in gitlab_keys.items():
        monkeypatch.setenv(key, value)
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    assert out.read_bytes() == splunk_only


def test_gitlab_gateway_alone_emits_the_exact_block(monkeypatch, mapper_env, tmp_path):
    config_file, ca_file = _gitlab_env(monkeypatch, tmp_path, TEAM_TOOLS_GROUP_ID=TEAM_GROUP)
    values = mapped(mapper_env)
    assert values["teamTools"] == {
        "groupId": TEAM_GROUP,
        "model": {"egress": {"cidrs": ["198.51.100.0/24"], "port": 443}},
        "gitlab": {
            "enabled": True, "authMode": "bearer", "secretName": "gitlab-gw",
            "config": config_file.read_text(), "caBundle": ca_file.read_text(),
            "gitlabEgress": {"cidrs": ["192.0.2.30/32"], "port": 443},
            "idpEgress": {"cidrs": [], "port": 443},
            "resources": _GITLAB_RESOURCES,
            "approvedRoles": [OWUI_ON["OPENWEBUI_OIDC_ADMIN_ROLES"]],
        },
    }
    assert values["models"]["reasoning"]["model"] == "reasoner"
    assert values["gateway"]["apiKeySecretName"] == "gw-keys"


def test_both_gateways_emit_both_blocks_and_the_shared_team_model_inputs(monkeypatch, mapper_env, tmp_path):
    _gitlab_env(monkeypatch, tmp_path, splunk=True, TEAM_TOOLS_GROUP_ID=TEAM_GROUP)
    team = mapped(mapper_env)["teamTools"]
    assert list(team) == ["groupId", "model", "splunk", "gitlab"]
    assert team["splunk"]["secretName"] == "splunk-gw" and team["gitlab"]["secretName"] == "gitlab-gw"
    assert team["model"] == {"egress": {"cidrs": ["198.51.100.0/24"], "port": 443}}


def test_gitlab_gateway_oidc_selection_carries_the_idp_egress_ports_and_sizing(monkeypatch, mapper_env, tmp_path):
    doc = _gitlab_doc(auth={"allowed_groups": ["gitlab-users"]},
                      token_exchange={"client_secret_env": "GITLAB_GATEWAY_TOKEN_EXCHANGE_SECRET"},
                      limits={"tool_timeout_s": 45},
                      backend={**_gitlab_doc()["backend"], "max_job_log_read_s": 40})
    _gitlab_env(monkeypatch, tmp_path, config=doc, GITLAB_GATEWAY_AUTH_MODE="oidc",
                GITLAB_GATEWAY_IDP_EGRESS_CIDRS="203.0.113.0/28", GITLAB_GATEWAY_IDP_EGRESS_PORT="8443",
                GITLAB_GATEWAY_EGRESS_PORT="8443", GITLAB_GATEWAY_CPU_LIMIT="1", GITLAB_GATEWAY_MEMORY_REQUEST="256Mi")
    gitlab = mapped(mapper_env)["teamTools"]["gitlab"]
    assert gitlab["authMode"] == "oidc"
    assert gitlab["idpEgress"] == {"cidrs": ["203.0.113.0/28"], "port": 8443}
    assert gitlab["gitlabEgress"] == {"cidrs": ["192.0.2.30/32"], "port": 8443}
    assert gitlab["resources"] == {"requests": {"cpu": "50m", "memory": "256Mi"},
                                   "limits": {"cpu": "1", "memory": "512Mi"}}
    monkeypatch.setenv("GITLAB_GATEWAY_AUTH_MODE", "")
    assert mapped(mapper_env)["teamTools"]["gitlab"]["authMode"] == "oidc"


_GL_BACKEND = _gitlab_doc()["backend"]
_GL_MISSING = "GITLAB_GATEWAY_ENABLED=true (bearer mode) but required inputs are missing: {}. " \
              "Set them, or keep GITLAB_GATEWAY_ENABLED=false"
_GL_READ = ("GITLAB_GATEWAY_CONFIG_FILE backend.max_job_log_read_s must be above 0, at most 120 and below "
            "limits.tool_timeout_s (defaults 20 and 30)")


@pytest.mark.parametrize(("env", "config", "message"), [
    ({"OPENWEBUI_ENABLED": "false"}, None,
     "GITLAB_GATEWAY_ENABLED=true requires OPENWEBUI_ENABLED=true: team tools are reached only through Open WebUI"),
    ({"GITLAB_GATEWAY_SECRET": None}, None, _GL_MISSING.format("GITLAB_GATEWAY_SECRET")),
    ({"GITLAB_GATEWAY_CONFIG_FILE": None, "GITLAB_GATEWAY_CA_FILE": None}, None,
     _GL_MISSING.format("GITLAB_GATEWAY_CONFIG_FILE, GITLAB_GATEWAY_CA_FILE")),
    ({"GITLAB_GATEWAY_EGRESS_CIDRS": None, "TEAM_MODEL_EGRESS_CIDRS": None}, None,
     _GL_MISSING.format("GITLAB_GATEWAY_EGRESS_CIDRS, TEAM_MODEL_EGRESS_CIDRS")),
    ({"LLM_MODEL_REASONING": None, "LLM_BASE_URL": None, "GATEWAY_API_KEY_SECRET": None}, None,
     _GL_MISSING.format("LLM_MODEL_REASONING, LLM_BASE_URL (or GATEWAY_BASE_URL), GATEWAY_API_KEY_SECRET")),
    ({"GITLAB_GATEWAY_AUTH_MODE": "oidc"}, _gitlab_doc(auth={"allowed_groups": ["g"]}),
     ("GITLAB_GATEWAY_ENABLED=true (oidc mode) but required inputs are missing: GITLAB_GATEWAY_IDP_EGRESS_CIDRS. "
      "Set them, or keep GITLAB_GATEWAY_ENABLED=false")),
    ({"GITLAB_GATEWAY_AUTH_MODE": "token"}, None, "GITLAB_GATEWAY_AUTH_MODE must be oidc or bearer"),
    ({"GITLAB_GATEWAY_SECRET": "GitLab_GW"}, None, "GITLAB_GATEWAY_SECRET must be a DNS-subdomain Secret name"),
    ({"GITLAB_GATEWAY_EGRESS_CIDRS": "gitlab.example.test"}, None,
     "GITLAB_GATEWAY_EGRESS_CIDRS must be comma-separated IPv4 CIDRs"),
    ({"GITLAB_GATEWAY_IDP_EGRESS_CIDRS": "203.0.113.0/33"}, None,
     "GITLAB_GATEWAY_IDP_EGRESS_CIDRS must be comma-separated IPv4 CIDRs"),
    ({"GITLAB_GATEWAY_EGRESS_PORT": "0"}, None, "GITLAB_GATEWAY_EGRESS_PORT must be a TCP port from 1 to 65535"),
    ({"GITLAB_GATEWAY_CPU_REQUEST": "600m"}, None,
     "GITLAB_GATEWAY_CPU_LIMIT must not be below GITLAB_GATEWAY_CPU_REQUEST"),
    # Shapes are checked while the gateway is off too.
    ({"GITLAB_GATEWAY_ENABLED": "false", "GITLAB_GATEWAY_EGRESS_PORT": "https"}, None,
     "GITLAB_GATEWAY_EGRESS_PORT must be a TCP port from 1 to 65535"),
    ({"GITLAB_GATEWAY_ENABLED": "maybe"}, None, "GITLAB_GATEWAY_ENABLED must be true/false"),
    ({"GITLAB_GATEWAY_ENABLED": "false", "GITLAB_GATEWAY_APPROVED_ROLES": "zq-team, zq-leads"}, None,
     "GITLAB_GATEWAY_APPROVED_ROLES must be a comma-separated list of role names"),
    ({}, PRIVATE_MARKER.encode(), "GITLAB_GATEWAY_CONFIG_FILE must hold one JSON object with unique, nonempty keys"),
    ({}, _gitlab_doc(gateway="splunk"), 'GITLAB_GATEWAY_CONFIG_FILE must set "gateway" to "gitlab"'),
    ({}, _gitlab_doc(backend={**_GL_BACKEND, "ca_file": "/etc/" + PRIVATE_MARKER}),
     ("GITLAB_GATEWAY_CONFIG_FILE backend.ca_file must be /etc/mainframe-rag/gitlab-gateway/ca-bundle.crt "
      "(where the chart mounts GITLAB_GATEWAY_CA_FILE)")),
    # The gateway itself trusts the system store without ca_file; the chart's mount is the site CA.
    ({}, _gitlab_doc(backend={k: v for k, v in _GL_BACKEND.items() if k != "ca_file"}),
     "GITLAB_GATEWAY_CONFIG_FILE backend.ca_file must be"),
    # The gateway's own start-up rule: reading stops before the call is cancelled.
    ({}, _gitlab_doc(limits={"tool_timeout_s": 20}), _GL_READ),
    ({}, _gitlab_doc(backend={**_GL_BACKEND, "max_job_log_read_s": 30}), _GL_READ),
    ({}, _gitlab_doc(backend={**_GL_BACKEND, "max_job_log_read_s": 0}), _GL_READ),
    ({}, _gitlab_doc(backend={**_GL_BACKEND, "max_job_log_read_s": 121}, limits={"tool_timeout_s": 200}), _GL_READ),
    ({}, _gitlab_doc(backend={**_GL_BACKEND, "max_job_log_read_s": True}), _GL_READ),
    ({}, _gitlab_doc(limits={"tool_timeout_s": "60"}),
     "GITLAB_GATEWAY_CONFIG_FILE limits.tool_timeout_s must be a positive number"),
    ({"GITLAB_GATEWAY_AUTH_MODE": "oidc", "GITLAB_GATEWAY_IDP_EGRESS_CIDRS": "203.0.113.0/28"}, None,
     'GITLAB_GATEWAY_CONFIG_FILE must have an "auth" object in oidc mode (GITLAB_GATEWAY_AUTH_MODE)'),
    ({}, _gitlab_doc(token_exchange={"client_secret_env": "SPLUNK_GATEWAY_TOKEN_EXCHANGE_SECRET"}),
     "GITLAB_GATEWAY_CONFIG_FILE token_exchange.client_secret_env must be GITLAB_GATEWAY_TOKEN_EXCHANGE_SECRET"),
])
def test_gitlab_gateway_refusals_are_fixed_and_write_nothing(monkeypatch, mapper_env, tmp_path, env, config, message):
    config_file, ca_file = _gitlab_env(monkeypatch, tmp_path, config=config, **env)
    r, out = mapper_env()
    assert r.returncode != 0 and not out.exists()
    assert message in r.stderr
    assert PRIVATE_MARKER not in r.stderr
    assert str(config_file) not in r.stderr and str(ca_file) not in r.stderr
    for value in env.values():
        if value and value not in ("oidc", "false", "true"):
            assert value not in r.stderr, value


# ADR-0014 D4 guard (b) as enforced: in bearer mode the gateway knows no user. Every admin role
# is an approved team role, because an Open WebUI admin reaches the tools whatever is granted;
# every sign-in role is one too (the z/OS role guard's rule) unless the tool servers are
# granted to the team group.
_GL_GUARD_B = ("GITLAB_GATEWAY_ENABLED=true (bearer mode) refused: every role in OPENWEBUI_OIDC_ADMIN_ROLES "
               "must be listed in GITLAB_GATEWAY_APPROVED_ROLES, and every role in "
               "OPENWEBUI_OIDC_ALLOWED_ROLES too unless TEAM_TOOLS_GROUP_ID names the team group "
               "(ADR-0014 D4 guard (b)); role names are not shown. Approve the roles after the premise "
               "review, or keep GITLAB_GATEWAY_ENABLED=false")
_GL_TEAM_ROLES = ",".join([OWUI_ON["OPENWEBUI_OIDC_ALLOWED_ROLES"], OWUI_ON["OPENWEBUI_OIDC_ADMIN_ROLES"]])
# People outside the team sign in, and an admin role is not a team role.
_GL_WIDER_SIGN_IN = {"OPENWEBUI_OIDC_ALLOWED_ROLES": "zq-all-employees", "OPENWEBUI_OIDC_ADMIN_ROLES": "zq-it-admins"}
# People outside the team sign in for Docs, and the one admin role is a team role.
_GL_TEAM_ADMINS = {"OPENWEBUI_OIDC_ALLOWED_ROLES": "zq-all-employees", "OPENWEBUI_OIDC_ADMIN_ROLES": "zq-team-leads"}
# No team group and no approved list (the fixture sets both).
_GL_NO_GROUP = {"TEAM_TOOLS_GROUP_ID": None, "GITLAB_GATEWAY_APPROVED_ROLES": None}
_GL_GUARD_B_REFUSED = [
    ("nothing-approved", {}),
    ("wider-sign-in", _GL_WIDER_SIGN_IN),
    ("only-sign-in-roles-approved", {"GITLAB_GATEWAY_APPROVED_ROLES": OWUI_ON["OPENWEBUI_OIDC_ALLOWED_ROLES"]}),
    ("only-admin-roles-approved", {"GITLAB_GATEWAY_APPROVED_ROLES": OWUI_ON["OPENWEBUI_OIDC_ADMIN_ROLES"]}),
    ("extra-sign-in-role", {"GITLAB_GATEWAY_APPROVED_ROLES": _GL_TEAM_ROLES,
                            "OPENWEBUI_OIDC_ALLOWED_ROLES": OWUI_ON["OPENWEBUI_OIDC_ALLOWED_ROLES"] + ",zq-contractors"}),
    ("extra-admin-role", {"GITLAB_GATEWAY_APPROVED_ROLES": _GL_TEAM_ROLES,
                          "OPENWEBUI_OIDC_ADMIN_ROLES": OWUI_ON["OPENWEBUI_OIDC_ADMIN_ROLES"] + ",zq-site-admins"}),
    # Approval for z/OS reads rests on another premise (ADR-0012 E3) and does not count here.
    ("approved-for-zos-reads-only", {"ZOS_READ_APPROVED_ROLES": _GL_TEAM_ROLES}),
]


@pytest.mark.parametrize("env", [e for _, e in _GL_GUARD_B_REFUSED], ids=[i for i, _ in _GL_GUARD_B_REFUSED])
def test_gitlab_bearer_mode_without_approved_roles_or_the_team_group_is_refused(monkeypatch, mapper_env, tmp_path, env):
    _gitlab_env(monkeypatch, tmp_path, **{**_GL_NO_GROUP, **env})
    r, out = mapper_env()
    assert r.returncode != 0 and not out.exists()
    assert _GL_GUARD_B in r.stderr
    for role in ("staff", "docs-admins", "zq-"):
        assert role not in r.stderr


_GL_APPROVED = "GITLAB_GATEWAY_APPROVED_ROLES"
# The team group is set: an Open WebUI admin still reaches the tool server and the Team model
# without a grant, so an admin role that is not an approved team role is refused. The match
# is the exact name, as Open WebUI compares role names.
_GL_GROUP_REFUSED = [
    ("wider-sign-in-and-admin-nothing-approved", {**_GL_WIDER_SIGN_IN, _GL_APPROVED: None}),
    ("stock-roles-nothing-approved", {_GL_APPROVED: None}),
    ("empty-list", {**_GL_TEAM_ADMINS, _GL_APPROVED: ""}),
    ("sign-in-role-approved-admin-role-not", {**_GL_WIDER_SIGN_IN, _GL_APPROVED: "zq-all-employees"}),
    ("approved-in-another-case", {**_GL_TEAM_ADMINS, _GL_APPROVED: "ZQ-TEAM-LEADS"}),
    ("admin-role-in-another-case", {**_GL_TEAM_ADMINS, "OPENWEBUI_OIDC_ADMIN_ROLES": "ZQ-TEAM-LEADS",
                                    _GL_APPROVED: "zq-team-leads"}),
    ("admin-role-is-a-prefix-of-the-approved", {**_GL_TEAM_ADMINS, "OPENWEBUI_OIDC_ADMIN_ROLES": "zq-team",
                                                _GL_APPROVED: "zq-team-leads"}),
    ("approved-is-a-prefix-of-the-admin-role", {**_GL_TEAM_ADMINS, _GL_APPROVED: "zq-team"}),
    ("second-admin-role-not-approved", {**_GL_TEAM_ADMINS, "OPENWEBUI_OIDC_ADMIN_ROLES": "zq-team-leads,zq-it-admins",
                                        _GL_APPROVED: "zq-team-leads"}),
    ("first-admin-role-not-approved", {**_GL_TEAM_ADMINS, "OPENWEBUI_OIDC_ADMIN_ROLES": "zq-it-admins,zq-team-leads",
                                       _GL_APPROVED: "zq-team-leads"}),
    ("approved-for-zos-reads-only", {**_GL_TEAM_ADMINS, _GL_APPROVED: None,
                                     "ZOS_READ_APPROVED_ROLES": "zq-all-employees,zq-team-leads"}),
]


@pytest.mark.parametrize("env", [e for _, e in _GL_GROUP_REFUSED], ids=[i for i, _ in _GL_GROUP_REFUSED])
def test_gitlab_bearer_mode_with_the_team_group_is_refused_while_an_admin_role_is_not_approved(
        monkeypatch, mapper_env, tmp_path, env):
    """Second form, alone and beside the Splunk gateway: nothing is written, and neither a role
    nor the group id is shown."""
    for splunk in (False, True):
        _gitlab_env(monkeypatch, tmp_path, splunk=splunk, **env)
        r, out = mapper_env()
        assert r.returncode != 0 and not out.exists()
        assert _GL_GUARD_B in r.stderr
        for shown in ("staff", "docs-admins", "zq-", "ZQ-", TEAM_GROUP, TEAM_GROUP[:8]):
            assert shown not in r.stderr


@pytest.mark.parametrize("approved", ["zq-team-leads, zq-team", " zq-team-leads", "zq-team-leads,,zq-team", ","],
                         ids=["space-after-comma", "leading-space", "empty-item", "lone-comma"])
def test_gitlab_bearer_mode_with_the_team_group_refuses_a_malformed_approved_list(
        monkeypatch, mapper_env, tmp_path, approved):
    _gitlab_env(monkeypatch, tmp_path, **_GL_TEAM_ADMINS, GITLAB_GATEWAY_APPROVED_ROLES=approved)
    r, out = mapper_env()
    assert r.returncode != 0 and not out.exists()
    assert "GITLAB_GATEWAY_APPROVED_ROLES must be a comma-separated list of role names" in r.stderr
    assert "zq-" not in r.stderr


def test_gitlab_bearer_mode_with_the_team_group_and_every_admin_role_approved_is_accepted_whoever_signs_in(
        monkeypatch, mapper_env, tmp_path):
    """Second form: the sign-in roles may be wider than the team and unapproved; the tool-server
    grant is the team group, never everyone. A duplicate in the list is written once."""
    _gitlab_env(monkeypatch, tmp_path, **{**_GL_TEAM_ADMINS, "OPENWEBUI_OIDC_ADMIN_ROLES": "zq-team-leads,zq-team-owners"},
                GITLAB_GATEWAY_APPROVED_ROLES="zq-team-owners,zq-team-leads,zq-team-owners")
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    values = load_values(out)
    team = values["teamTools"]
    assert team["groupId"] == TEAM_GROUP
    assert team["gitlab"]["approvedRoles"] == ["zq-team-owners", "zq-team-leads"]
    assert values["openwebui"]["oidc"]["allowedRoles"] == "zq-all-employees"
    rendered = subprocess.run(["helm", "template", "app", str(CHART), "-f", str(out), "--namespace", "ns"],
                              capture_output=True, text=True, cwd=REPO, check=False)
    assert rendered.returncode == 0, rendered.stderr
    docs = {(d["kind"], d["metadata"]["name"]): d for d in yaml.safe_load_all(rendered.stdout) if d}
    owui = docs["Deployment", "rag-openwebui"]["spec"]["template"]["spec"]["containers"]
    owui_env = {e["name"]: e for c in owui if c["name"] == "openwebui" for e in c["env"]}
    (conn,) = json.loads(owui_env["TOOL_SERVER_CONNECTIONS"]["value"])
    assert conn["info"]["id"] == "gitlab"
    assert conn["config"]["access_grants"] == [
        {"principal_type": "group", "principal_id": TEAM_GROUP, "permission": "read"}]


def test_gitlab_bearer_mode_with_every_role_approved_is_accepted_without_a_group(monkeypatch, mapper_env, tmp_path):
    """First form: only team roles sign in. The list is written in first-seen order, once each,
    and the chart accepts it with an empty (admin-only) tool-server grant."""
    _gitlab_env(monkeypatch, tmp_path, TEAM_TOOLS_GROUP_ID=None,
                GITLAB_GATEWAY_APPROVED_ROLES="docs-admins,zq-also-approved,staff,docs-admins")
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    team = load_values(out)["teamTools"]
    assert team["groupId"] == ""
    assert team["gitlab"]["approvedRoles"] == ["docs-admins", "zq-also-approved", "staff"]
    rendered = subprocess.run(["helm", "template", "app", str(CHART), "-f", str(out), "--namespace", "ns"],
                              capture_output=True, text=True, cwd=REPO, check=False)
    assert rendered.returncode == 0, rendered.stderr
    docs = {(d["kind"], d["metadata"]["name"]): d for d in yaml.safe_load_all(rendered.stdout) if d}
    owui = docs["Deployment", "rag-openwebui"]["spec"]["template"]["spec"]["containers"]
    owui_env = {e["name"]: e for c in owui if c["name"] == "openwebui" for e in c["env"]}
    (conn,) = json.loads(owui_env["TOOL_SERVER_CONNECTIONS"]["value"])
    assert conn["info"]["id"] == "gitlab" and conn["config"]["access_grants"] == []
    assert "zq-also-approved" not in rendered.stdout


@pytest.mark.parametrize("group", [None, TEAM_GROUP], ids=["no-group", "team-group"])
def test_gitlab_approved_roles_reach_the_chart_exactly_with_domain_qualified_names(
        monkeypatch, mapper_env, tmp_path, group):
    """Role names travel unchanged from airgap.env to the chart's comparison (AD FS names carry a
    backslash); an admin role whose approval differs only in its separator is approved at
    neither layer, with the team group and without it."""
    sign_in = {"OPENWEBUI_OIDC_ALLOWED_ROLES": "CORP\\docs-users,CORP\\docs.readers",
               "OPENWEBUI_OIDC_ADMIN_ROLES": "CORP\\docs-admins"}
    approved = ["CORP\\docs-admins", "CORP\\docs-users", "CORP\\docs.readers"]
    _gitlab_env(monkeypatch, tmp_path, TEAM_TOOLS_GROUP_ID=group, GITLAB_GATEWAY_APPROVED_ROLES=",".join(approved),
                **sign_in)
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    values = load_values(out)
    assert values["teamTools"]["gitlab"]["approvedRoles"] == approved
    assert values["openwebui"]["oidc"]["allowedRoles"] == sign_in["OPENWEBUI_OIDC_ALLOWED_ROLES"]

    def render(path):
        return subprocess.run(["helm", "template", "app", str(CHART), "-f", str(path), "--namespace", "ns"],
                              capture_output=True, text=True, cwd=REPO, check=False)

    assert render(out).returncode == 0, render(out).stderr
    values["teamTools"]["gitlab"]["approvedRoles"] = ["CORP/docs-admins", *approved[1:]]
    near_miss = tmp_path / "near-miss-values.yaml"
    near_miss.write_text(yaml.safe_dump(values))
    refused = render(near_miss)
    assert refused.returncode != 0
    assert "unless teamTools.groupId names the team group (ADR-0014 D4 guard (b))" in refused.stderr
    assert "CORP" not in refused.stderr
    monkeypatch.setenv("GITLAB_GATEWAY_APPROVED_ROLES", ",".join(["CORP/docs-admins", *approved[1:]]))
    r, out = mapper_env()
    assert r.returncode != 0 and not out.exists()
    assert _GL_GUARD_B in r.stderr and "CORP" not in r.stderr


def test_gitlab_oidc_mode_is_accepted_without_approved_roles_or_a_group(monkeypatch, mapper_env, tmp_path):
    """Guard (b) belongs to bearer mode: in oidc mode the gateway verifies each user itself."""
    _gitlab_env(monkeypatch, tmp_path, config=_gitlab_doc(auth={"allowed_groups": ["gitlab-users"]}),
                GITLAB_GATEWAY_AUTH_MODE="oidc", GITLAB_GATEWAY_IDP_EGRESS_CIDRS="203.0.113.0/28",
                **_GL_NO_GROUP, **_GL_WIDER_SIGN_IN)
    team = mapped(mapper_env)["teamTools"]
    assert team["groupId"] == "" and team["gitlab"]["authMode"] == "oidc"
    assert "approvedRoles" not in team["gitlab"]


def test_gitlab_bearer_mode_with_no_sign_in_role_at_all_is_refused():
    """No role list establishes neither form: an empty list is not 'every role approved'."""
    from scripts.airgap import model_config

    values = {"GITLAB_GATEWAY_ENABLED": "true", "GITLAB_GATEWAY_AUTH_MODE": "bearer",
              "GITLAB_GATEWAY_APPROVED_ROLES": _GL_TEAM_ROLES}
    with pytest.raises(ValueError) as refused:
        model_config.team_tools_config(values)
    assert str(refused.value) == _GL_GUARD_B
    with pytest.raises(ValueError) as other:
        model_config.team_tools_config({**values, "TEAM_TOOLS_GROUP_ID": TEAM_GROUP})
    assert "required inputs are missing" in str(other.value)


# The Splunk gateway's bearer-mode guard (ADR-0015 D7: the deployment guards of ADR-0014 D4 applied
# to this gateway). The rule and the message family are the GitLab gateway's above; the approved
# list is this gateway's own (SPLUNK_GATEWAY_APPROVED_ROLES), because it records another premise
# (ADR-0015 E1: the holders can search the same indexes).
_SP_GUARD_B = ("SPLUNK_GATEWAY_ENABLED=true (bearer mode) refused: every role in OPENWEBUI_OIDC_ADMIN_ROLES "
               "must be listed in SPLUNK_GATEWAY_APPROVED_ROLES, and every role in "
               "OPENWEBUI_OIDC_ALLOWED_ROLES too unless TEAM_TOOLS_GROUP_ID names the team group "
               "(ADR-0015 D7, ADR-0014 D4 guard (b)); role names are not shown. Approve the roles after the premise "
               "review, or keep SPLUNK_GATEWAY_ENABLED=false")
_SP_APPROVED = "SPLUNK_GATEWAY_APPROVED_ROLES"
_SP_GUARD_B_REFUSED = [
    ("nothing-approved", {_SP_APPROVED: None}),
    ("empty-list", {_SP_APPROVED: ""}),
    ("wider-sign-in", _GL_WIDER_SIGN_IN),
    ("wider-sign-in-nothing-approved", {**_GL_WIDER_SIGN_IN, _SP_APPROVED: None}),
    ("only-sign-in-roles-approved", {_SP_APPROVED: OWUI_ON["OPENWEBUI_OIDC_ALLOWED_ROLES"]}),
    ("only-admin-roles-approved", {_SP_APPROVED: OWUI_ON["OPENWEBUI_OIDC_ADMIN_ROLES"]}),
    ("extra-sign-in-role", {"OPENWEBUI_OIDC_ALLOWED_ROLES": OWUI_ON["OPENWEBUI_OIDC_ALLOWED_ROLES"] + ",zq-contractors"}),
    ("extra-admin-role", {"OPENWEBUI_OIDC_ADMIN_ROLES": OWUI_ON["OPENWEBUI_OIDC_ADMIN_ROLES"] + ",zq-site-admins"}),
    # Approval for the GitLab gateway or for z/OS reads rests on another premise (ADR-0014 E4,
    # ADR-0012 E3) and does not count here.
    ("approved-for-the-gitlab-gateway-only", {_SP_APPROVED: None, _GL_APPROVED: SPLUNK_TEAM_ROLES}),
    ("approved-for-zos-reads-only", {_SP_APPROVED: None, "ZOS_READ_APPROVED_ROLES": SPLUNK_TEAM_ROLES}),
]


@pytest.mark.parametrize("env", [e for _, e in _SP_GUARD_B_REFUSED], ids=[i for i, _ in _SP_GUARD_B_REFUSED])
def test_splunk_bearer_mode_without_approved_roles_or_the_team_group_is_refused(monkeypatch, mapper_env, tmp_path, env):
    _splunk_env(monkeypatch, tmp_path, **env)
    r, out = mapper_env()
    assert r.returncode != 0 and not out.exists()
    assert _SP_GUARD_B in r.stderr
    for role in ("staff", "docs-admins", "zq-"):
        assert role not in r.stderr


# The team group is set: an Open WebUI admin still reaches the tool server and the Team model
# without a grant, so an admin role that is not an approved team role is refused. The match is
# the exact name, as Open WebUI compares role names.
_SP_GROUP_REFUSED = [
    ("wider-sign-in-and-admin-nothing-approved", {**_GL_WIDER_SIGN_IN, _SP_APPROVED: None}),
    ("stock-roles-nothing-approved", {_SP_APPROVED: None}),
    ("empty-list", {**_GL_TEAM_ADMINS, _SP_APPROVED: ""}),
    ("sign-in-role-approved-admin-role-not", {**_GL_WIDER_SIGN_IN, _SP_APPROVED: "zq-all-employees"}),
    ("approved-in-another-case", {**_GL_TEAM_ADMINS, _SP_APPROVED: "ZQ-TEAM-LEADS"}),
    ("admin-role-in-another-case", {**_GL_TEAM_ADMINS, "OPENWEBUI_OIDC_ADMIN_ROLES": "ZQ-TEAM-LEADS",
                                    _SP_APPROVED: "zq-team-leads"}),
    ("admin-role-is-a-prefix-of-the-approved", {**_GL_TEAM_ADMINS, "OPENWEBUI_OIDC_ADMIN_ROLES": "zq-team",
                                                _SP_APPROVED: "zq-team-leads"}),
    ("approved-is-a-prefix-of-the-admin-role", {**_GL_TEAM_ADMINS, _SP_APPROVED: "zq-team"}),
    ("second-admin-role-not-approved", {**_GL_TEAM_ADMINS, "OPENWEBUI_OIDC_ADMIN_ROLES": "zq-team-leads,zq-it-admins",
                                        _SP_APPROVED: "zq-team-leads"}),
    ("first-admin-role-not-approved", {**_GL_TEAM_ADMINS, "OPENWEBUI_OIDC_ADMIN_ROLES": "zq-it-admins,zq-team-leads",
                                       _SP_APPROVED: "zq-team-leads"}),
    ("approved-for-the-gitlab-gateway-only", {**_GL_TEAM_ADMINS, _SP_APPROVED: None, _GL_APPROVED: "zq-team-leads"}),
    ("approved-for-zos-reads-only", {**_GL_TEAM_ADMINS, _SP_APPROVED: None,
                                     "ZOS_READ_APPROVED_ROLES": "zq-all-employees,zq-team-leads"}),
]


@pytest.mark.parametrize("env", [e for _, e in _SP_GROUP_REFUSED], ids=[i for i, _ in _SP_GROUP_REFUSED])
def test_splunk_bearer_mode_with_the_team_group_is_refused_while_an_admin_role_is_not_approved(
        monkeypatch, mapper_env, tmp_path, env):
    """Second form: nothing is written, and neither a role nor the group id is shown."""
    _splunk_env(monkeypatch, tmp_path, TEAM_TOOLS_GROUP_ID=TEAM_GROUP, **env)
    r, out = mapper_env()
    assert r.returncode != 0 and not out.exists()
    assert _SP_GUARD_B in r.stderr
    for shown in ("staff", "docs-admins", "zq-", "ZQ-", TEAM_GROUP, TEAM_GROUP[:8]):
        assert shown not in r.stderr


@pytest.mark.parametrize("approved", ["zq-team-leads, zq-team", " zq-team-leads", "zq-team-leads,,zq-team", ","],
                         ids=["space-after-comma", "leading-space", "empty-item", "lone-comma"])
@pytest.mark.parametrize("enabled", ["true", "false"])
def test_splunk_approved_roles_refuse_a_malformed_list_whether_the_gateway_is_on_or_off(
        monkeypatch, mapper_env, tmp_path, approved, enabled):
    _splunk_env(monkeypatch, tmp_path, TEAM_TOOLS_GROUP_ID=TEAM_GROUP, **_GL_TEAM_ADMINS,
                SPLUNK_GATEWAY_ENABLED=enabled, SPLUNK_GATEWAY_APPROVED_ROLES=approved)
    r, out = mapper_env()
    assert r.returncode != 0 and not out.exists()
    assert "SPLUNK_GATEWAY_APPROVED_ROLES must be a comma-separated list of role names" in r.stderr
    assert "zq-" not in r.stderr


def _splunk_tool_server(values_file: Path) -> tuple[dict, str]:
    rendered = subprocess.run(["helm", "template", "app", str(CHART), "-f", str(values_file), "--namespace", "ns"],
                              capture_output=True, text=True, cwd=REPO, check=False)
    assert rendered.returncode == 0, rendered.stderr
    docs = {(d["kind"], d["metadata"]["name"]): d for d in yaml.safe_load_all(rendered.stdout) if d}
    owui = docs["Deployment", "rag-openwebui"]["spec"]["template"]["spec"]["containers"]
    owui_env = {e["name"]: e for c in owui if c["name"] == "openwebui" for e in c["env"]}
    (conn,) = json.loads(owui_env["TOOL_SERVER_CONNECTIONS"]["value"])
    assert conn["info"]["id"] == "splunk"
    return conn, rendered.stdout


def test_splunk_bearer_mode_with_the_team_group_and_every_admin_role_approved_is_accepted_whoever_signs_in(
        monkeypatch, mapper_env, tmp_path):
    """Second form: the sign-in roles may be wider than the team and unapproved; the tool-server
    grant is the team group, never everyone. A duplicate in the list is written once."""
    _splunk_env(monkeypatch, tmp_path, TEAM_TOOLS_GROUP_ID=TEAM_GROUP,
                **{**_GL_TEAM_ADMINS, "OPENWEBUI_OIDC_ADMIN_ROLES": "zq-team-leads,zq-team-owners"},
                SPLUNK_GATEWAY_APPROVED_ROLES="zq-team-owners,zq-team-leads,zq-team-owners")
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    values = load_values(out)
    team = values["teamTools"]
    assert team["groupId"] == TEAM_GROUP
    assert team["splunk"]["approvedRoles"] == ["zq-team-owners", "zq-team-leads"]
    assert values["openwebui"]["oidc"]["allowedRoles"] == "zq-all-employees"
    conn, _ = _splunk_tool_server(out)
    assert conn["config"]["access_grants"] == [
        {"principal_type": "group", "principal_id": TEAM_GROUP, "permission": "read"}]


def test_splunk_bearer_mode_with_every_role_approved_is_accepted_without_a_group(monkeypatch, mapper_env, tmp_path):
    """First form: only team roles sign in. The list is written in first-seen order, once each,
    and the chart accepts it with an empty (admin-only) tool-server grant; the list itself
    renders nowhere."""
    _splunk_env(monkeypatch, tmp_path, SPLUNK_GATEWAY_APPROVED_ROLES="docs-admins,zq-also-approved,staff,docs-admins")
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    team = load_values(out)["teamTools"]
    assert team["groupId"] == ""
    assert team["splunk"]["approvedRoles"] == ["docs-admins", "zq-also-approved", "staff"]
    conn, rendered = _splunk_tool_server(out)
    assert conn["config"]["access_grants"] == []
    assert "zq-also-approved" not in rendered


@pytest.mark.parametrize("group", [None, TEAM_GROUP], ids=["no-group", "team-group"])
def test_splunk_approved_roles_reach_the_chart_exactly_with_domain_qualified_names(
        monkeypatch, mapper_env, tmp_path, group):
    """Role names travel unchanged from airgap.env to the chart's comparison (AD FS names carry a
    backslash); an admin role whose approval differs only in its separator is approved at
    neither layer, with the team group and without it."""
    sign_in = {"OPENWEBUI_OIDC_ALLOWED_ROLES": "CORP\\docs-users,CORP\\docs.readers",
               "OPENWEBUI_OIDC_ADMIN_ROLES": "CORP\\docs-admins"}
    approved = ["CORP\\docs-admins", "CORP\\docs-users", "CORP\\docs.readers"]
    _splunk_env(monkeypatch, tmp_path, TEAM_TOOLS_GROUP_ID=group, SPLUNK_GATEWAY_APPROVED_ROLES=",".join(approved),
                **sign_in)
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    values = load_values(out)
    assert values["teamTools"]["splunk"]["approvedRoles"] == approved
    assert values["openwebui"]["oidc"]["adminRoles"] == sign_in["OPENWEBUI_OIDC_ADMIN_ROLES"]

    def render(path):
        return subprocess.run(["helm", "template", "app", str(CHART), "-f", str(path), "--namespace", "ns"],
                              capture_output=True, text=True, cwd=REPO, check=False)

    assert render(out).returncode == 0, render(out).stderr
    values["teamTools"]["splunk"]["approvedRoles"] = ["CORP/docs-admins", *approved[1:]]
    near_miss = tmp_path / "near-miss-values.yaml"
    near_miss.write_text(yaml.safe_dump(values))
    refused = render(near_miss)
    assert refused.returncode != 0
    assert "unless teamTools.groupId names the team group (ADR-0015 D7, ADR-0014 D4 guard (b))" in refused.stderr
    assert "CORP" not in refused.stderr
    monkeypatch.setenv("SPLUNK_GATEWAY_APPROVED_ROLES", ",".join(["CORP/docs-admins", *approved[1:]]))
    r, out = mapper_env()
    assert r.returncode != 0 and not out.exists()
    assert _SP_GUARD_B in r.stderr and "CORP" not in r.stderr


def test_splunk_oidc_mode_is_accepted_without_approved_roles_or_a_group(monkeypatch, mapper_env, tmp_path):
    """The guard belongs to bearer mode: in oidc mode the gateway verifies each user itself, and
    an unset list writes no approvedRoles."""
    _splunk_env(monkeypatch, tmp_path, config=_gateway_doc(auth={"allowed_groups": ["splunk-users"]}),
                SPLUNK_GATEWAY_AUTH_MODE="oidc", SPLUNK_GATEWAY_IDP_EGRESS_CIDRS="203.0.113.0/28",
                SPLUNK_GATEWAY_APPROVED_ROLES=None, **_GL_WIDER_SIGN_IN)
    team = mapped(mapper_env)["teamTools"]
    assert team["groupId"] == "" and team["splunk"]["authMode"] == "oidc"
    assert "approvedRoles" not in team["splunk"]


def test_splunk_bearer_mode_with_no_sign_in_role_at_all_is_refused():
    """No role list establishes neither form: an empty list is not 'every role approved'. The
    guard answers before the missing-inputs check, as the GitLab gateway's does."""
    from scripts.airgap import model_config

    values = {"SPLUNK_GATEWAY_ENABLED": "true", "SPLUNK_GATEWAY_AUTH_MODE": "bearer",
              "SPLUNK_GATEWAY_APPROVED_ROLES": SPLUNK_TEAM_ROLES}
    with pytest.raises(ValueError) as refused:
        model_config.team_tools_config(values)
    assert str(refused.value) == _SP_GUARD_B
    with pytest.raises(ValueError) as other:
        model_config.team_tools_config({**values, "TEAM_TOOLS_GROUP_ID": TEAM_GROUP})
    assert "required inputs are missing" in str(other.value)


@pytest.mark.parametrize("group", [None, TEAM_GROUP], ids=["no-group", "team-group"])
def test_each_bearer_mode_gateway_needs_its_own_approved_list(monkeypatch, mapper_env, tmp_path, group):
    """Both gateways on in bearer mode: a role approved for one is not approved for the other.
    The Splunk gateway's refusal answers first when both would refuse, as its other checks do."""
    roles = "zq-all-employees,zq-team-leads" if group is None else "zq-team-leads"
    for splunk, gitlab, message in (
        (None, None, _SP_GUARD_B),
        (None, roles, _SP_GUARD_B),
        (roles, None, _GL_GUARD_B),
        (roles, roles, None),
    ):
        _gitlab_env(monkeypatch, tmp_path, splunk=True, TEAM_TOOLS_GROUP_ID=group, **_GL_TEAM_ADMINS,
                    SPLUNK_GATEWAY_APPROVED_ROLES=splunk, GITLAB_GATEWAY_APPROVED_ROLES=gitlab)
        r, out = mapper_env()
        if message is None:
            assert r.returncode == 0, r.stderr
            team = load_values(out)["teamTools"]
            assert team["splunk"]["approvedRoles"] == team["gitlab"]["approvedRoles"] == roles.split(",")
            continue
        assert r.returncode != 0 and not out.exists(), (splunk, gitlab)
        assert message in r.stderr
        other = _GL_GUARD_B if message is _SP_GUARD_B else _SP_GUARD_B
        assert other not in r.stderr and "zq-" not in r.stderr


def test_gitlab_gateway_private_key_as_ca_is_refused_without_echo(monkeypatch, mapper_env, tmp_path):
    good, key = _real_ca(tmp_path, "gitlab-ca")
    _gitlab_env(monkeypatch, tmp_path, ca=good + key)
    r, out = mapper_env()
    assert r.returncode != 0 and not out.exists()
    assert ("GITLAB_GATEWAY_CA_FILE must hold only PEM certificates that load "
            "(-----BEGIN CERTIFICATE----- blocks, no key or other text)") in r.stderr
    assert "PRIVATE" not in r.stderr and key.splitlines()[1] not in r.stderr


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm is required for the round-trip")
def test_gitlab_gateway_mapper_to_helm_round_trip(monkeypatch, mapper_env, tmp_path):
    """Both gateways from airgap.env: each site file reaches its own ConfigMap byte-exact, each
    Deployment references its own Secret, and Open WebUI lists both tool servers."""
    ca_text = _real_ca(tmp_path, "gitlab-root")[0]
    config_file, _ = _gitlab_env(monkeypatch, tmp_path, ca=ca_text, splunk=True, TEAM_TOOLS_GROUP_ID=TEAM_GROUP)
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    rendered = subprocess.run(["helm", "template", "app", str(CHART), "-f", str(out), "--namespace", "ns"],
                              capture_output=True, text=True, cwd=REPO, check=False)
    assert rendered.returncode == 0, rendered.stderr
    docs = {(d["kind"], d["metadata"]["name"]): d for d in yaml.safe_load_all(rendered.stdout) if d}
    data = docs["ConfigMap", "rag-gitlab-gateway"]["data"]
    assert data["config.json"] == config_file.read_text() and data["ca-bundle.crt"] == ca_text
    pod = docs["Deployment", "rag-gitlab-gateway"]["spec"]["template"]["spec"]
    env = {e["name"]: e for e in pod["containers"][0]["env"]}
    assert env["GITLAB_TOKEN"]["valueFrom"]["secretKeyRef"] == {"name": "gitlab-gw", "key": "gitlab-token"}
    assert env["GITLAB_GATEWAY_BEARER_SECRET"]["valueFrom"]["secretKeyRef"] == {
        "name": "gitlab-gw", "key": "bearer-secret"}
    assert ("Deployment", "rag-splunk-gateway") in docs
    owui = docs["Deployment", "rag-openwebui"]["spec"]["template"]["spec"]["containers"]
    owui_env = {e["name"]: e for c in owui if c["name"] == "openwebui" for e in c["env"]}
    conns = json.loads(owui_env["TOOL_SERVER_CONNECTIONS"]["value"])
    assert [c["info"]["id"] for c in conns] == ["splunk", "gitlab"]


def test_gitlab_gateway_sizing_and_read_defaults_mirror_their_owners():
    from scripts.airgap import model_config
    from scripts.airgap.model_config import SIZING_DEFAULTS

    from mainframe_rag.gateways import common, gitlab

    assert SIZING_DEFAULTS["GITLAB_GATEWAY"] == CHART_VALUES["teamTools"]["gitlab"]["resources"]
    fields = gitlab.GitLabBackend.__dataclass_fields__
    assert fields["max_job_log_read_s"].default == model_config.GITLAB_JOB_LOG_READ_DEFAULT
    assert common.Limits.__dataclass_fields__["tool_timeout_s"].default == model_config.GITLAB_TOOL_TIMEOUT_DEFAULT
    assert "tool_timeout_s" not in gitlab.LONG_TEXT_LIMIT_DEFAULTS
    assert "tool_timeout_s" not in gitlab.BEARER_LIMIT_DEFAULTS


# --- z/OS dataset-read pilot (ADR-0012): default off ---

ZOS_TRICKY_ALLOWLIST = "SYS1.PARMLIB(IEASYS00), team.a$b.jcl(#run@1),TEAM.NOTES,X.$(MCP)"
_ZOS_LIBRARY_SHAPE = ("ZOS_READ_LIBRARY_ALLOWLIST must hold exact library names, comma-separated (no member, "
                      "wildcard, quote, relative generation or blank inside a name); names are not shown")
ZOS_CANONICAL_ALLOWLIST = ["SYS1.PARMLIB(IEASYS00)", "TEAM.A$B.JCL(#RUN@1)", "TEAM.NOTES", "X.$(MCP)"]
_ZOS_GUARD_C = "z/OS reads are limited to signed-in team members (ADR-0012 D3 guard (c))"
_ZOS_NODES_SHAPE = ("ZOS_BRIDGE_NODES must hold node names, comma-separated, each the node's kubernetes.io/hostname "
                    "label value (1 to 63 letters, digits, '-', '_' or '.', beginning and ending with a letter or "
                    "digit); names are not shown")
_ZOS_ROLES = ("ZOS_READ_ENABLED=true refused: every role in OPENWEBUI_OIDC_ALLOWED_ROLES and "
              "OPENWEBUI_OIDC_ADMIN_ROLES must be listed in ZOS_READ_APPROVED_ROLES (ADR-0012 D3 guard (b)); "
              "role names are not shown")


def _zos_env(monkeypatch, tmp_path, **env) -> None:
    """Open WebUI on plus accepted z/OS reads (plain FTP, owner-accepted); env overrides (None unsets)."""
    for key in ZOS_KEYS:
        monkeypatch.delenv(key, raising=False)
    _owui_env(monkeypatch, tmp_path)
    roles = ",".join([OWUI_ON["OPENWEBUI_OIDC_ALLOWED_ROLES"], OWUI_ON["OPENWEBUI_OIDC_ADMIN_ROLES"]])
    selected = {
        "ZOS_READ_ENABLED": "true", "ZOS_READ_SECRET": "zos-read", "ZOS_READ_AUDIT_SECRET": "zos-audit",
        "ZOS_BRIDGE_TOKEN_SECRET": "zos-bridge", "ZOS_READ_PIPE_SECRET": "zos-pipe", "ZOS_READ_APPROVED_ROLES": roles,
        "ZOS_READ_DATASET_ALLOWLIST": ZOS_TRICKY_ALLOWLIST, "ZOS_FTP_HOST": "192.0.2.44",
        "ZOS_FTP_PASSIVE_PORTS": "50000-50100", "ZOS_FTP_TRANSPORT_MODE": "plain", "ZOS_FTP_PLAIN_ACCEPTED": "true",
        **env,
    }
    for key, value in selected.items():
        if value is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, value)


def test_zos_reads_off_emit_nothing_and_write_byte_identical_values(monkeypatch, mapper_env, tmp_path):
    """An explicit false with every other key set (missing CA file, unapproved roles) writes the same bytes."""
    for key in ZOS_KEYS:
        monkeypatch.delenv(key, raising=False)
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    unset = out.read_bytes()
    assert b"zosRead" not in unset
    for key, value in {
        "ZOS_READ_ENABLED": "false", "ZOS_READ_DRY_RUN": "true", "ZOS_READ_SECRET": "zos-read",
        "ZOS_READ_PIPE_SECRET": "zos-pipe", "ZOS_READ_APPROVED_ROLES": "nobody", "ZOS_READ_DATASET_ALLOWLIST": ZOS_TRICKY_ALLOWLIST,
        "ZOS_READ_LIBRARY_ALLOWLIST": "SYS1.PROCLIB",
        "ZOS_READ_ENABLED_TOOLS": "dataset_read,job_status", "ZOS_READ_JES_JOBNAME_PREFIXES": "TEAM",
        "ZOS_FTP_HOST": "zos.example.invalid", "ZOS_FTP_HOST_IP": "192.0.2.44", "ZOS_FTP_PORT": "2121",
        "ZOS_FTP_PASSIVE_PORTS": "50000-50100", "ZOS_FTP_TRANSPORT_MODE": "ftps",
        "ZOS_FTP_CA_FILE": str(tmp_path / "absent.pem"), "ZOS_FTP_ENCODING": "utf-8", "ZOS_BRIDGE_CPU_LIMIT": "1",
    }.items():
        monkeypatch.setenv(key, value)
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    assert out.read_bytes() == unset


def test_zos_reads_plain_selection_emits_the_exact_block(monkeypatch, mapper_env, tmp_path):
    _zos_env(monkeypatch, tmp_path)
    values = mapped(mapper_env)
    assert values["zosRead"] == {
        "enabled": True, "dryRun": False, "secretName": "zos-read",
        "auditKey": {"secretName": "zos-audit", "key": "audit-key"},
        "bridgeToken": {"secretName": "zos-bridge"},
        "pipeSecret": {"secretName": "zos-pipe"},
        "approvedRoles": [*OWUI_ON["OPENWEBUI_OIDC_ALLOWED_ROLES"].split(","),
                          *OWUI_ON["OPENWEBUI_OIDC_ADMIN_ROLES"].split(",")],
        "datasetAllowlist": ZOS_CANONICAL_ALLOWLIST, "libraryAllowlist": [],
        "enabledTools": ["dataset_read"], "jesJobnamePrefixes": [], "jesOwnerPrefixes": [],
        "ftp": {"host": "192.0.2.44", "port": 21, "hostIp": "192.0.2.44",
                "passivePorts": {"first": 50000, "last": 50100},
                "transportMode": "plain", "plainAccepted": True, "caBundle": "", "encoding": "latin-1"},
        "resources": {"requests": {"cpu": "50m", "memory": "128Mi"}, "limits": {"cpu": "500m", "memory": "512Mi"}},
    }


def test_zos_reads_ftps_dry_run_jes_and_sizing_selection(monkeypatch, mapper_env, tmp_path):
    ca_text = _real_ca(tmp_path, "zos-ca")[0]
    ca_file = tmp_path / "zos-ca-site.pem"
    ca_file.write_text(ca_text)
    _zos_env(monkeypatch, tmp_path, ZOS_FTP_TRANSPORT_MODE="ftps", ZOS_FTP_PLAIN_ACCEPTED=None,
             ZOS_FTP_CA_FILE=str(ca_file), ZOS_FTP_HOST="zos.example.invalid", ZOS_FTP_HOST_IP="192.0.2.44",
             ZOS_FTP_PORT="2121", ZOS_FTP_ENCODING="utf-8", ZOS_READ_DRY_RUN="true",
             ZOS_READ_ENABLED_TOOLS="dataset_read, job_status,jes_spool_read",
             ZOS_READ_JES_JOBNAME_PREFIXES="team,$ops", ZOS_READ_JES_OWNER_PREFIXES="opsusr",
             ZOS_BRIDGE_CPU_LIMIT="1", ZOS_BRIDGE_MEMORY_REQUEST="256Mi")
    zos = mapped(mapper_env)["zosRead"]
    assert zos["dryRun"] is True
    assert zos["enabledTools"] == ["dataset_read", "job_status", "jes_spool_read"]
    assert zos["jesJobnamePrefixes"] == ["TEAM", "$OPS"] and zos["jesOwnerPrefixes"] == ["OPSUSR"]
    assert zos["ftp"] == {"host": "zos.example.invalid", "port": 2121, "hostIp": "192.0.2.44",
                          "passivePorts": {"first": 50000, "last": 50100},
                          "transportMode": "ftps", "plainAccepted": False, "caBundle": ca_text, "encoding": "utf-8"}
    assert zos["resources"] == {"requests": {"cpu": "50m", "memory": "256Mi"},
                                "limits": {"cpu": "1", "memory": "512Mi"}}


def test_zos_reads_accept_feedback_on(monkeypatch, mapper_env, tmp_path):
    """ADR-0012 D6 (Option 7A): FEEDBACK_ENABLED=true is not a refusal."""
    _zos_env(monkeypatch, tmp_path, FEEDBACK_ENABLED="true", FEEDBACK_SECRET="fb-secret")
    values = mapped(mapper_env)
    assert values["zosRead"]["enabled"] is True and values["feedback"]["enabled"] is True


ZOS_TOKEN_SECRET_SHARED = "ZOS_BRIDGE_TOKEN_SECRET must differ from ZOS_READ_SECRET and ZOS_READ_AUDIT_SECRET"
ZOS_PIPE_SECRET_MISSING = ("ZOS_READ_ENABLED=true refused without ZOS_READ_PIPE_SECRET: the agent reads z/OS only for "
                           "requests that carry the docs Pipe's secret (ADR-0012 D3(e), #1400). Create the Secret (key "
                           "pipe-secret) and set it, or keep ZOS_READ_ENABLED=false")
ZOS_PIPE_SECRET_SHARED = ("ZOS_READ_PIPE_SECRET must differ from ZOS_READ_SECRET, ZOS_BRIDGE_TOKEN_SECRET and "
                          "ZOS_READ_AUDIT_SECRET: the Pipe secret has its own Secret, rotation and readers")
_ZOS_REFUSALS = [
    ({"ZOS_READ_APPROVED_ROLES": None}, _ZOS_ROLES),
    ({"ZOS_READ_APPROVED_ROLES": OWUI_ON["OPENWEBUI_OIDC_ALLOWED_ROLES"]}, _ZOS_ROLES),
    ({"ZOS_READ_APPROVED_ROLES": OWUI_ON["OPENWEBUI_OIDC_ADMIN_ROLES"]}, _ZOS_ROLES),
    ({"OPENWEBUI_OIDC_ALLOWED_ROLES": OWUI_ON["OPENWEBUI_OIDC_ALLOWED_ROLES"] + ",zq-contractors"}, _ZOS_ROLES),
    ({"OPENWEBUI_OIDC_ADMIN_ROLES": OWUI_ON["OPENWEBUI_OIDC_ADMIN_ROLES"] + ",zq-site-admins"}, _ZOS_ROLES),
    # ADR-0018: the retired-key refusal replaces the console Route guard, any value.
    ({"AGENT_ROUTE": "true"}, "AGENT_ROUTE (retired in "),
    ({"AGENT_ROUTE": "false"}, "AGENT_ROUTE (retired in "),
    ({"AGENT_NETWORK_POLICY": "false"}, "ZOS_READ_ENABLED=true refused with AGENT_NETWORK_POLICY=false: " + _ZOS_GUARD_C),
    ({"AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES": "zq-tools"},
     "ZOS_READ_ENABLED=true refused with AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES set: " + _ZOS_GUARD_C),
    ({"ZOS_READ_SECRET": None, "ZOS_READ_DATASET_ALLOWLIST": None, "ZOS_FTP_HOST": None, "ZOS_FTP_PASSIVE_PORTS": None},
     ("ZOS_READ_ENABLED=true but required inputs are missing: ZOS_READ_SECRET, ZOS_READ_DATASET_ALLOWLIST, "
     "ZOS_FTP_HOST, ZOS_FTP_HOST_IP, ZOS_FTP_PASSIVE_PORTS. Set them, or keep ZOS_READ_ENABLED=false")),
    ({"ZOS_FTP_HOST": "zos.example.invalid"}, "required inputs are missing: ZOS_FTP_HOST_IP."),
    ({"ZOS_FTP_TRANSPORT_MODE": None},
     "ZOS_FTP_TRANSPORT_MODE must be ftps or plain: the operator pins the transport, with no fallback (ADR-0012 D5)"),
    ({"ZOS_FTP_TRANSPORT_MODE": "auto"}, "ZOS_FTP_TRANSPORT_MODE must be ftps or plain"),
    ({"ZOS_FTP_PLAIN_ACCEPTED": None},
     ("ZOS_FTP_TRANSPORT_MODE=plain requires ZOS_FTP_PLAIN_ACCEPTED=true: the site security owner's written "
     "acceptance of plain FTP (ADR-0012 D5)")),
    ({"ZOS_FTP_TRANSPORT_MODE": "ftps"}, "required inputs are missing: ZOS_FTP_CA_FILE."),
    ({"ZOS_FTP_HOST_IP": "192.0.2.45"},
     "ZOS_FTP_HOST is an IPv4 address that differs from ZOS_FTP_HOST_IP: the bridge reaches one z/OS host"),
    ({"ZOS_FTP_HOST_IP": "192.0.2.0/24"}, "ZOS_FTP_HOST_IP must be one IPv4 address (no prefix length)"),
    ({"ZOS_FTP_HOST_IP": "192.0.2.300"}, "ZOS_FTP_HOST_IP must be one IPv4 address (no prefix length)"),
    ({"ZOS_FTP_HOST": "ftp://192.0.2.44"}, "ZOS_FTP_HOST must be a host name or an IPv4 address (no scheme, port or path)"),
    ({"ZOS_FTP_PORT": "0"}, "ZOS_FTP_PORT must be a TCP port from 1 to 65535"),
    ({"ZOS_FTP_PASSIVE_PORTS": "50100-50000"}, "ZOS_FTP_PASSIVE_PORTS must be FIRST-LAST, two TCP ports with FIRST not above LAST"),
    ({"ZOS_FTP_PASSIVE_PORTS": "50000"}, "ZOS_FTP_PASSIVE_PORTS must be FIRST-LAST"),
    ({"ZOS_FTP_PASSIVE_PORTS": "0-70000"}, "ZOS_FTP_PASSIVE_PORTS must be FIRST-LAST"),
    ({"ZOS_FTP_ENCODING": "zq-no-such-codec"}, "ZOS_FTP_ENCODING must be a Python text codec name such as latin-1 or utf-8"),
    ({"ZOS_READ_SECRET": "Bad_Name"}, "ZOS_READ_SECRET must be a DNS-subdomain Secret name"),
    ({"ZOS_READ_DATASET_ALLOWLIST": "ZQ1.*"}, "ZOS_READ_DATASET_ALLOWLIST must hold exact dataset or PDS(MEMBER) names"),
    ({"ZOS_READ_DATASET_ALLOWLIST": "ZQ1.GDG(-1)"}, "ZOS_READ_DATASET_ALLOWLIST must hold exact dataset or PDS(MEMBER) names"),
    ({"ZOS_READ_DATASET_ALLOWLIST": "'ZQ1.PARMLIB'"}, "ZOS_READ_DATASET_ALLOWLIST must hold exact dataset or PDS(MEMBER) names"),
    ({"ZOS_READ_LIBRARY_ALLOWLIST": "ZQ1.PARMLIB(IEASYS00)"}, _ZOS_LIBRARY_SHAPE),
    ({"ZOS_BRIDGE_NODES": "worker-a,zq_node!"}, _ZOS_NODES_SHAPE),
    ({"ZOS_BRIDGE_NODES": "zq" + "a" * 62}, _ZOS_NODES_SHAPE),
    # Both lists empty: the message is the one the exact list always had.
    ({"ZOS_READ_DATASET_ALLOWLIST": None, "ZOS_READ_LIBRARY_ALLOWLIST": None},
     ("ZOS_READ_ENABLED=true but required inputs are missing: ZOS_READ_DATASET_ALLOWLIST. Set them, or keep "
      "ZOS_READ_ENABLED=false")),
    ({"ZOS_READ_ENABLED_TOOLS": "dataset_read,uss_read"},
     "ZOS_READ_ENABLED_TOOLS must be a subset of dataset_read, job_status, jes_spool_read (ADR-0012 D7)"),
    ({"ZOS_READ_ENABLED_TOOLS": "zq_write"},
     "ZOS_READ_ENABLED_TOOLS must be a subset of dataset_read, job_status, jes_spool_read (ADR-0012 D7)"),
    ({"ZOS_READ_ENABLED_TOOLS": "dataset_read,job_status"},
     ("ZOS_READ_ENABLED_TOOLS names a JES tool but ZOS_READ_JES_JOBNAME_PREFIXES and ZOS_READ_JES_OWNER_PREFIXES "
     "are both empty: the bridge would deny every job")),
    ({"ZOS_READ_JES_JOBNAME_PREFIXES": "ZQPAY*"}, "ZOS_READ_JES_JOBNAME_PREFIXES must hold exact prefixes"),
    ({"ZOS_READ_DRY_RUN": "maybe"}, "ZOS_READ_DRY_RUN"),
    ({"ZOS_BRIDGE_CPU_REQUEST": "2", "ZOS_BRIDGE_CPU_LIMIT": "1"}, "ZOS_BRIDGE_CPU_LIMIT"),
    ({"ZOS_READ_AUDIT_SECRET": None},
     ("ZOS_READ_ENABLED=true refused without ZOS_READ_AUDIT_SECRET: the docs Pipe tags every agent call with a "
      "keyed audit tag (ADR-0012 D3(d)) and answers nothing without its key")),
    ({"ZOS_READ_AUDIT_SECRET": "zos-read"},
     ("ZOS_READ_AUDIT_SECRET must not be ZOS_READ_SECRET: the Open WebUI pod must not reference the Secret that "
      "holds the z/OS ID")),
    ({"ZOS_READ_AUDIT_SECRET": "Bad_Name"}, "ZOS_READ_AUDIT_SECRET must be a DNS-subdomain Secret name"),
    ({"ZOS_READ_AUDIT_SECRET_KEY": "zq key"}, "ZOS_READ_AUDIT_SECRET_KEY must be a Secret data key"),
    ({"ZOS_BRIDGE_TOKEN_SECRET": None},
     ("ZOS_READ_ENABLED=true refused without ZOS_BRIDGE_TOKEN_SECRET: the bridge admits only callers with its "
      "bearer (ADR-0012 D4)")),
    ({"ZOS_BRIDGE_TOKEN_SECRET": "zos-read"}, ZOS_TOKEN_SECRET_SHARED),
    ({"ZOS_BRIDGE_TOKEN_SECRET": "zos-audit"}, ZOS_TOKEN_SECRET_SHARED),
    ({"ZOS_BRIDGE_TOKEN_SECRET": "Bad_Name"}, "ZOS_BRIDGE_TOKEN_SECRET must be a DNS-subdomain Secret name"),
    ({"ZOS_READ_PIPE_SECRET": None}, ZOS_PIPE_SECRET_MISSING),
    ({"ZOS_READ_PIPE_SECRET": ""}, ZOS_PIPE_SECRET_MISSING),
    ({"ZOS_READ_PIPE_SECRET": None, "OPENWEBUI_ENABLED": "false", "ZOS_READ_AUDIT_SECRET": None,
      "ZOS_READ_DRY_RUN": "true"}, ZOS_PIPE_SECRET_MISSING),
    ({"ZOS_READ_PIPE_SECRET": "zos-read"}, ZOS_PIPE_SECRET_SHARED),
    ({"ZOS_READ_PIPE_SECRET": "zos-bridge"}, ZOS_PIPE_SECRET_SHARED),
    ({"ZOS_READ_PIPE_SECRET": "zos-audit"}, ZOS_PIPE_SECRET_SHARED),
    ({"ZOS_READ_PIPE_SECRET": "Bad_Name"}, "ZOS_READ_PIPE_SECRET must be a DNS-subdomain Secret name"),
    ({"OPENWEBUI_ENABLED": "false", "ZOS_READ_AUDIT_SECRET": None},
     "ZOS_READ_ENABLED=true with OPENWEBUI_ENABLED=false is accepted only with ZOS_READ_DRY_RUN=true"),
]


@pytest.mark.parametrize("env,message", _ZOS_REFUSALS, ids=[str(i) for i in range(len(_ZOS_REFUSALS))])
def test_zos_reads_refusals_are_fixed_and_write_nothing(monkeypatch, mapper_env, tmp_path, env, message):
    _zos_env(monkeypatch, tmp_path, **env)
    r, out = mapper_env()
    assert r.returncode != 0 and not out.exists()
    assert message in r.stderr
    # Fixed text: never a supplied role, name, address or path.
    for value in ("zq-contractors", "zq-site-admins", "zq-tools", "ZQ1", "ZQPAY", "zq_write", "zq-no-such-codec", "zq key",
                  "192.0.2.300", "Bad_Name", OWUI_ON["OPENWEBUI_OIDC_ALLOWED_ROLES"]):
        assert value not in r.stderr, value


def test_zos_reads_ca_refusals_never_echo_the_file(monkeypatch, mapper_env, tmp_path):
    good, key = _real_ca(tmp_path, "zos-ca")
    ca_file = tmp_path / "zos-site.pem"
    for content, message in ((good + key, "ZOS_FTP_CA_FILE must hold only PEM certificates that load"),
                             ("  \n", "ZOS_FTP_CA_FILE is blank")):
        ca_file.write_text(content)
        _zos_env(monkeypatch, tmp_path, ZOS_FTP_TRANSPORT_MODE="ftps", ZOS_FTP_CA_FILE=str(ca_file))
        r, out = mapper_env()
        assert r.returncode != 0 and not out.exists()
        assert message in r.stderr
        assert "PRIVATE" not in r.stderr and str(ca_file) not in r.stderr


def test_zos_reads_shapes_are_checked_while_off(monkeypatch, mapper_env, tmp_path):
    _zos_env(monkeypatch, tmp_path, ZOS_READ_ENABLED="false", ZOS_READ_DATASET_ALLOWLIST="ZQ1.*")
    r, out = mapper_env()
    assert r.returncode != 0 and not out.exists()
    assert "ZOS_READ_DATASET_ALLOWLIST must hold exact dataset or PDS(MEMBER) names" in r.stderr
    _zos_env(monkeypatch, tmp_path, ZOS_READ_ENABLED="false", ZOS_READ_LIBRARY_ALLOWLIST="ZQ1.PARMLIB(IEASYS00)")
    r, out = mapper_env()
    assert r.returncode != 0 and not out.exists()
    assert _ZOS_LIBRARY_SHAPE in r.stderr
    _zos_env(monkeypatch, tmp_path, ZOS_READ_ENABLED="false", ZOS_BRIDGE_NODES="-zq-node")
    r, out = mapper_env()
    assert r.returncode != 0 and not out.exists()
    assert _ZOS_NODES_SHAPE in r.stderr


def test_zos_bridge_nodes_reach_the_values_only_when_set(monkeypatch, mapper_env, tmp_path):
    """Unset (or blank) writes no nodeNames, so an existing deployment's values are unchanged; set,
    the names keep their case and order, blanks around a name are dropped and a repeat is kept once."""
    _zos_env(monkeypatch, tmp_path, ZOS_BRIDGE_NODES="")
    assert "nodeNames" not in mapped(mapper_env)["zosRead"]
    _zos_env(monkeypatch, tmp_path, ZOS_BRIDGE_NODES=" worker-a , Worker-B.example,worker-a")
    assert mapped(mapper_env)["zosRead"]["nodeNames"] == ["worker-a", "Worker-B.example"]


def test_zos_reads_library_list_alone_or_beside_the_exact_list(monkeypatch, mapper_env, tmp_path):
    """Either list satisfies the required input; names are canonical, first spelling once."""
    _zos_env(monkeypatch, tmp_path, ZOS_READ_DATASET_ALLOWLIST=None,
             ZOS_READ_LIBRARY_ALLOWLIST=" sys1.parmlib , Team.Proc.Lib\nSYS1.PARMLIB,")
    zos = mapped(mapper_env)["zosRead"]
    assert zos["datasetAllowlist"] == [] and zos["libraryAllowlist"] == ["SYS1.PARMLIB", "TEAM.PROC.LIB"]
    _zos_env(monkeypatch, tmp_path, ZOS_READ_LIBRARY_ALLOWLIST="SITE.PROCLIB")
    zos = mapped(mapper_env)["zosRead"]
    assert zos["datasetAllowlist"] == ZOS_CANONICAL_ALLOWLIST and zos["libraryAllowlist"] == ["SITE.PROCLIB"]


@pytest.mark.parametrize("monitor", [None, "true"], ids=["monitor-follows-metrics", "monitor-explicit"])
def test_zos_reads_keep_metrics_but_deploy_no_agent_servicemonitor(monkeypatch, mapper_env, tmp_path, monitor):
    """ADR-0012 D3(c) amendment: SERVICEMONITOR_DEPLOY and the release values agree."""
    _zos_env(monkeypatch, tmp_path, METRICS_ENABLED="true", SERVICEMONITOR_ENABLED=monitor)
    values = mapped(mapper_env)
    assert values["metrics"]["enabled"] is True
    assert values["metrics"]["serviceMonitor"]["enabled"] is False
    r = subprocess.run(["python3", str(MAPPER), "--bundle-decisions"], capture_output=True,
                       text=True, cwd=REPO, check=False)
    assert r.returncode == 0, r.stderr
    assert "SERVICEMONITOR_DEPLOY=0" in r.stdout.splitlines()
    monkeypatch.setenv("ZOS_READ_ENABLED", "false")
    r = subprocess.run(["python3", str(MAPPER), "--bundle-decisions"], capture_output=True,
                       text=True, cwd=REPO, check=False)
    assert "SERVICEMONITOR_DEPLOY=1" in r.stdout.splitlines()


def test_zos_reads_without_open_webui_have_no_role_list_to_check(monkeypatch, mapper_env, tmp_path):
    """Mirrors the chart: the guard reads the sign-in lists the front end renders."""
    _zos_env(monkeypatch, tmp_path, OPENWEBUI_ENABLED="false", ZOS_READ_APPROVED_ROLES=None,
             ZOS_READ_AUDIT_SECRET=None, ZOS_READ_DRY_RUN="true")  # accepted only as a dry run
    zos = mapped(mapper_env)["zosRead"]
    assert zos["approvedRoles"] == [] and zos["dryRun"] is True
    # No docs Pipe, no audit tag: the key is not required without Open WebUI.
    assert zos["auditKey"] == {"secretName": "", "key": "audit-key"}


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm is required for the round-trip")
def test_zos_reads_mapper_to_helm_to_bridge_round_trip(monkeypatch, mapper_env, tmp_path):
    """The allowlist reaches the bridge's parser exactly (after kubelet $$ unescaping);
    the selection reaches the Secret references, agent wiring and egress rule."""
    from mainframe_rag.mcp.bridge import parse_dataset_allowlist, parse_enabled_tools

    _zos_env(monkeypatch, tmp_path, ZOS_BRIDGE_NODES="worker-a,worker-b.example")
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    # A chart copy whose docs Pipe carries the audit-tag marker (ADR-0012 D3(d)).
    chart = tmp_path / "chart" / "mainframe-rag"
    shutil.copytree(CHART, chart)
    pipe = chart / "files" / "openwebui" / "docs_pipe.py"
    pipe.write_text(pipe.read_text(encoding="utf-8") + '\nZOS_AUDIT_ENV = "RAG_ZOS_AUDIT_TAG"\n', encoding="utf-8")
    rendered = subprocess.run(["helm", "template", "app", str(chart), "-f", str(out), "--namespace", "ns"],
                              capture_output=True, text=True, cwd=REPO, check=False)
    assert rendered.returncode == 0, rendered.stderr
    docs = {(d["kind"], d["metadata"]["name"]): d for d in yaml.safe_load_all(rendered.stdout) if d}
    env = {e["name"]: e for e in docs["Deployment", "rag-mcp-ftp"]["spec"]["template"]["spec"]["containers"][0]["env"]}
    raw = env["MCP_DATASET_ALLOWLIST"]["value"]
    kubelet = re.sub(r"\$\$|\$\(([A-Za-z_][A-Za-z0-9_]*)\)",
                     lambda m: "$" if m.group(0) == "$$" else {"MCP": "EXPANDED"}.get(m.group(1), m.group(0)), raw)
    assert list(parse_dataset_allowlist(kubelet)) == ZOS_CANONICAL_ALLOWLIST
    assert parse_enabled_tools(env["MCP_ENABLED_TOOLS"]["value"]) == ("dataset_read",)
    assert env["MCP_FTP_PASSWORD"]["valueFrom"]["secretKeyRef"] == {"name": "zos-read", "key": "ftp-password"}
    agent = {e["name"]: e for e in docs["Deployment", "rag-agent"]["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert agent["ZOWE_MCP_AUTH_TOKEN"]["valueFrom"] == env["MCP_BRIDGE_AUTH_TOKEN"]["valueFrom"] == {
        "secretKeyRef": {"name": "zos-bridge", "key": "bridge-token"}}
    owui = {e["name"]: e for e in docs["Deployment", "rag-openwebui"]["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert agent["ZOWE_MCP_PIPE_SECRET"]["valueFrom"] == owui["RAG_ZOS_PIPE_SECRET"]["valueFrom"] == {
        "secretKeyRef": {"name": "zos-pipe", "key": "pipe-secret"}}
    egress = docs["NetworkPolicy", "rag-mcp-ftp"]["spec"]["egress"][1]
    assert egress["to"] == [{"ipBlock": {"cidr": "192.0.2.44/32"}}]
    affinity = docs["Deployment", "rag-mcp-ftp"]["spec"]["template"]["spec"]["affinity"]["nodeAffinity"]
    assert affinity["requiredDuringSchedulingIgnoredDuringExecution"]["nodeSelectorTerms"] == [
        {"matchExpressions": [{"key": "kubernetes.io/hostname", "operator": "In",
                               "values": ["worker-a", "worker-b.example"]}]}]


def test_zos_reads_sizing_defaults_mirror_the_chart_values():
    from scripts.airgap.model_config import SIZING_DEFAULTS

    assert SIZING_DEFAULTS["ZOS_BRIDGE"] == CHART_VALUES["zosRead"]["resources"]
    assert CHART_VALUES["zosRead"]["enabled"] is False and CHART_VALUES["zosRead"]["enabledTools"] == ["dataset_read"]
    assert CHART_VALUES["zosRead"]["datasetAllowlist"] == [] and CHART_VALUES["zosRead"]["libraryAllowlist"] == []


_ZOS_NAME_CASES = [
    "SYS1.PARMLIB", "sys1.parmlib(ieasys00)", "A$.B(C)", "X.$(MCP)", "#A.@B($C)", " TEAM.NOTES ", "A-B.C",
    "A." + ".".join(["B"] * 21), "A2345678.B2345678.C2345678.D2345678.E2345678",
    "SYS1.*", "SYS1.GDG(-1)", "SYS1.GDG(0)", "SYS1.GDG(+1)", "'SYS1.PARMLIB'", "SYS1..PARMLIB", ".SYS1", "SYS1.",
    "SYS1.PARMLIB(A)(B)", "SYS1.PARMLIB()", "SYS1.PARM LIB", "1SYS.PARMLIB", "SYS1.PARMLIB(1A)", "SYS1/PARMLIB",
    "SYS1.PARMLIB(TOOLONGXX)", "A23456789.B", "A." + ".".join(["B"] * 22), "SYS1.PARM%", "SYS1.PÄRMLIB", "SYS1.A?",
    "A2345678.B2345678.C2345678.D2345678.E2345678.F", "SYS1.PARMLIB(A-B)", "SYS1\tPARMLIB", "A\\B", 'A"B',
]


@pytest.mark.parametrize("name", _ZOS_NAME_CASES)
def test_zos_allowlist_rule_is_the_bridges_own(name):
    """The bastion cannot import the bridge, so model_config repeats its name rule."""
    from scripts.airgap import model_config

    from mainframe_rag.mcp import bridge

    try:
        want = list(bridge.parse_dataset_allowlist(name))
    except ValueError:
        want = None
    try:
        got = model_config.zos_dataset_allowlist("ZOS_READ_DATASET_ALLOWLIST", name)
    except ValueError:
        got = None
    assert got == want


def test_zos_library_rule_is_the_bridges_own():
    """The dataset name rule (pinned above) plus no member: each outcome agrees on both sides."""
    from scripts.airgap import model_config

    from mainframe_rag.mcp import bridge

    for raw, want in ((" sys1.proc, A$#@.B-1\nSYS1.PROC,", ["SYS1.PROC", "A$#@.B-1"]),
                      ("SYS1.PARMLIB(IEASYS00)", None), ("SYS1.PARMLIB(*)", None), ("SYS1.*", None)):
        try:
            got_bridge = list(bridge.parse_library_allowlist(raw))
        except ValueError:
            got_bridge = None
        try:
            got_config = model_config.zos_library_allowlist("ZOS_READ_LIBRARY_ALLOWLIST", raw)
        except ValueError:
            got_config = None
        assert got_bridge == got_config == want, raw


def test_zos_tool_and_prefix_rules_are_the_bridges_own():
    from scripts.airgap import model_config

    from mainframe_rag.mcp import bridge

    assert model_config.ZOS_APPROVED_TOOLS == bridge.PILOT_APPROVED_TOOLS
    assert model_config.ZOS_DEFAULT_TOOLS == bridge.DEFAULT_ENABLED_TOOLS
    for raw in ("TEAM", "team,$ops", "PAY*", "TOOLONGXX", "1A", "A B", ""):
        try:
            want = list(bridge.parse_jes_prefixes(raw))
        except ValueError:
            want = None
        try:
            got = model_config.zos_jes_prefixes("ZOS_READ_JES_JOBNAME_PREFIXES", raw)
        except ValueError:
            got = None
        assert got == want, raw


# --- Tool-directed research (ADR-0017 D10): default off ---

TOOLS_NEEDS_MODE = ("TOOL_RESEARCH_TOOLS is set while TOOL_RESEARCH_ENABLED=false: a tool switch needs the mode "
                    "switch (ADR-0017 D10). Set TOOL_RESEARCH_ENABLED=true, or clear TOOL_RESEARCH_TOOLS")
TOOLS_CATALOGUE = ("TOOL_RESEARCH_TOOLS must be a subset of dataset_read, manuals_search, splunk_search, read_file, "
                   "read_job_log (ADR-0017 D3); "
                   "tool names are not shown")
TOOLS_NEEDS_ZOS = ("TOOL_RESEARCH_TOOLS names dataset_read without ZOS_READ_ENABLED=true: the tool's render guards "
                   "are the z/OS read's (ADR-0017 D4, D10; ADR-0012 D3). Set ZOS_READ_ENABLED=true, or remove "
                   "dataset_read from TOOL_RESEARCH_TOOLS")
TOOLS_NEED_SECRET = (
    "TOOL_RESEARCH_TOOLS lists a tool without TOOL_RESEARCH_PIPE_SECRET: the agent answers a tool-research request "
    "only with the entry's own Pipe-held secret (ADR-0017 D4). Create the Secret (key pipe-secret) and set it, or "
    "clear TOOL_RESEARCH_TOOLS")
TOOLS_SECRET_REUSED = (
    "TOOL_RESEARCH_PIPE_SECRET must differ from ZOS_READ_SECRET, ZOS_BRIDGE_TOKEN_SECRET, ZOS_READ_PIPE_SECRET, "
    "ZOS_READ_AUDIT_SECRET and TOOL_RESEARCH_AUDIT_SECRET: the entry's secret has its own Secret, rotation and "
    "readers")
TOOLS_NEED_AUDIT = (
    "TOOL_RESEARCH_TOOLS lists a tool without TOOL_RESEARCH_AUDIT_SECRET while ZOS_READ_ENABLED=false: the docs "
    "Pipe tags every tool-research call with a keyed audit tag (ADR-0017 D4) and makes no such call without its "
    "key. Create the Secret and set it, or clear TOOL_RESEARCH_TOOLS")
TOOLS_ONE_AUDIT_KEY = (
    "TOOL_RESEARCH_AUDIT_SECRET must be empty or name ZOS_READ_AUDIT_SECRET, with the same data key, while "
    "ZOS_READ_ENABLED=true: a user has one audit tag on every audit line (ADR-0017 D4). Clear "
    "TOOL_RESEARCH_AUDIT_SECRET, or set it and TOOL_RESEARCH_AUDIT_SECRET_KEY to the z/OS read's")
TOOLS_PIPE_REF = {"secretKeyRef": {"name": "tools-pipe", "key": "pipe-secret"}}


def _rendered_container_env(output, template, container):
    rendered = subprocess.run(
        [str(REPO / ".tools/bin/helm"), "template", "app", str(CHART), "-f", str(output),
         "--namespace", "ns", "--show-only", f"templates/{template}"],
        capture_output=True, text=True, check=False,
    )
    assert rendered.returncode == 0, rendered.stderr
    containers = yaml.safe_load(rendered.stdout)["spec"]["template"]["spec"]["containers"]
    return next(c for c in containers if c["name"] == container)["env"]


def _rendered_deployment_env(output, template, container):
    return {entry["name"]: entry.get("value") for entry in _rendered_container_env(output, template, container)}


def _rendered_secret_refs(output, template, container):
    """The container's variables that come from a Secret: name -> its `valueFrom`."""
    return {entry["name"]: entry["valueFrom"]
            for entry in _rendered_container_env(output, template, container) if "valueFrom" in entry}


def test_tool_research_off_emits_nothing_and_writes_byte_identical_values(monkeypatch, mapper_env, tmp_path):
    """Unset, an explicit false and an empty tool list write the same bytes, with z/OS reads
    off and on."""
    for zos in (False, True):
        if zos:
            _zos_env(monkeypatch, tmp_path)
        for key in TOOL_RESEARCH_KEYS:
            monkeypatch.delenv(key, raising=False)
        r, out = mapper_env()
        assert r.returncode == 0, r.stderr
        unset = out.read_bytes()
        assert b"toolResearch" not in unset
        for selected in ({"TOOL_RESEARCH_ENABLED": "false"}, {"TOOL_RESEARCH_ENABLED": "", "TOOL_RESEARCH_TOOLS": ""},
                         {"TOOL_RESEARCH_ENABLED": "false", "TOOL_RESEARCH_TOOLS": " , "},
                         # The entry's Secret references, kept in airgap.env while the mode is off.
                         {"TOOL_RESEARCH_PIPE_SECRET": "tools-pipe", "TOOL_RESEARCH_AUDIT_SECRET": "tools-audit",
                          "TOOL_RESEARCH_AUDIT_SECRET_KEY": "tag-key"}):
            for key in TOOL_RESEARCH_KEYS:
                monkeypatch.delenv(key, raising=False)
            for key, value in selected.items():
                monkeypatch.setenv(key, value)
            r, out = mapper_env()
            assert r.returncode == 0, r.stderr
            assert out.read_bytes() == unset, selected


@pytest.mark.parametrize("raw,listed", [
    ("dataset_read", ["dataset_read"]),
    (" dataset_read ,dataset_read, ", ["dataset_read"]),
    ("dataset_read\n", ["dataset_read"]),
    # The manuals search, alone and beside the read, at the chart's request deadline.
    ("manuals_search", ["manuals_search"]),
    (" manuals_search , manuals_search,", ["manuals_search"]),
    ("dataset_read,manuals_search", ["dataset_read", "manuals_search"]),
    ("manuals_search, dataset_read", ["manuals_search", "dataset_read"]),
])
def test_tool_research_selection_round_trips_to_both_pods(monkeypatch, mapper_env, tmp_path, raw, listed):
    """Operator text -> values -> chart -> the agent's Settings and the docs Pipe's switch:
    one list, across whitespace, a trailing comma and a repeated name; nothing else in the
    release values changes, and the agent starts with what it is given. Both pods read the
    entry's own secret from its own Secret; with z/OS reads on the audit key stays the read's."""
    from mainframe_rag.config import Settings

    _zos_env(monkeypatch, tmp_path)
    off = mapped(mapper_env)
    monkeypatch.setenv("TOOL_RESEARCH_ENABLED", "true")
    monkeypatch.setenv("TOOL_RESEARCH_TOOLS", raw)
    monkeypatch.setenv("TOOL_RESEARCH_PIPE_SECRET", "tools-pipe")
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    values = load_values(out)
    assert values.pop("toolResearch") == {
        "enabled": True, "tools": listed, "pipeSecret": {"secretName": "tools-pipe"}}
    assert values == off
    agent = _rendered_deployment_env(out, "agent-deployment.yaml", "agent")
    assert (agent["TOOL_RESEARCH_ENABLED"], agent["TOOL_RESEARCH_TOOLS"]) == ("true", ",".join(listed))
    assert agent["REQUEST_DEADLINE_S"] == "270"
    assert _rendered_secret_refs(out, "agent-deployment.yaml", "agent")["TOOL_RESEARCH_ENTRY_SECRET"] == TOOLS_PIPE_REF
    owui = _rendered_deployment_env(out, "openwebui-deployment.yaml", "openwebui")
    assert owui["RAG_TOOL_RESEARCH"] == "true" and owui["RAG_ZOS_AUDIT_TAG"] == "true"
    refs = _rendered_secret_refs(out, "openwebui-deployment.yaml", "openwebui")
    assert refs["RAG_TOOL_RESEARCH_ENTRY_SECRET"] == TOOLS_PIPE_REF
    assert refs["RAG_ZOS_AUDIT_KEY"] == {"secretKeyRef": {"name": "zos-audit", "key": "audit-key"}}
    assert "RAG_TOOL_RESEARCH_AUDIT_KEY" not in owui
    # The read's audit key named again for the entry is the same selection and the same pods.
    monkeypatch.setenv("TOOL_RESEARCH_AUDIT_SECRET", "zos-audit")
    r, again = mapper_env()
    assert r.returncode == 0, r.stderr
    assert load_values(again)["toolResearch"]["auditKey"] == {"secretName": "zos-audit", "key": "audit-key"}
    assert _rendered_container_env(again, "openwebui-deployment.yaml", "openwebui") == _rendered_container_env(
        out, "openwebui-deployment.yaml", "openwebui")
    monkeypatch.delenv("TOOL_RESEARCH_AUDIT_SECRET")
    for name in ("TOOL_RESEARCH_ENABLED", "TOOL_RESEARCH_TOOLS", "ZOWE_MCP_ENABLED", "ZOWE_MCP_BASE_URL",
                 "REQUEST_DEADLINE_S"):
        monkeypatch.setenv(name, agent[name])
    settings = Settings(_env_file=None)
    assert settings.tool_research_enabled is True
    assert settings.tool_research_tool_names() == tuple(listed)


@pytest.mark.parametrize("deadline", [None, "299"])
def test_the_manuals_search_alone_maps_with_zos_reads_off(monkeypatch, mapper_env, tmp_path, deadline):
    """ADR-0017 D4: the manuals search needs nothing of the z/OS read. With z/OS reads off the
    selection is accepted with the entry's own Secret and its own audit-tag key; the release
    gains nothing but `toolResearch`, no bridge and no z/OS variable in either pod, and the
    agent starts with the catalogue it is given."""
    from mainframe_rag.config import Settings

    _owui_env(monkeypatch, tmp_path)
    if deadline:
        monkeypatch.setenv("REQUEST_DEADLINE_S", deadline)
    off = mapped(mapper_env)
    assert "zosRead" not in off and "toolResearch" not in off
    for key, value in {"TOOL_RESEARCH_ENABLED": "true", "TOOL_RESEARCH_TOOLS": "manuals_search",
                       "TOOL_RESEARCH_PIPE_SECRET": "tools-pipe", "TOOL_RESEARCH_AUDIT_SECRET": "tools-audit"}.items():
        monkeypatch.setenv(key, value)
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    values = load_values(out)
    assert values.pop("toolResearch") == {
        "enabled": True, "tools": ["manuals_search"], "pipeSecret": {"secretName": "tools-pipe"},
        "auditKey": {"secretName": "tools-audit", "key": "audit-key"}}
    assert values == off
    rendered = subprocess.run(
        [str(REPO / ".tools/bin/helm"), "template", "app", str(CHART), "-f", str(out), "--namespace", "ns"],
        capture_output=True, text=True, check=False)
    assert rendered.returncode == 0, rendered.stderr
    assert "rag-mcp-ftp" not in rendered.stdout and "ZOWE_MCP" not in rendered.stdout
    agent = _rendered_deployment_env(out, "agent-deployment.yaml", "agent")
    assert _rendered_secret_refs(out, "agent-deployment.yaml", "agent")["TOOL_RESEARCH_ENTRY_SECRET"] == TOOLS_PIPE_REF
    assert (agent["TOOL_RESEARCH_ENABLED"], agent["TOOL_RESEARCH_TOOLS"]) == ("true", "manuals_search")
    owui = _rendered_deployment_env(out, "openwebui-deployment.yaml", "openwebui")
    assert owui["RAG_TOOL_RESEARCH"] == "true" and not [name for name in owui if name.startswith("RAG_ZOS")]
    refs = _rendered_secret_refs(out, "openwebui-deployment.yaml", "openwebui")
    assert refs["RAG_TOOL_RESEARCH_ENTRY_SECRET"] == TOOLS_PIPE_REF
    assert refs["RAG_TOOL_RESEARCH_AUDIT_KEY"] == {"secretKeyRef": {"name": "tools-audit", "key": "audit-key"}}
    for name in ("TOOL_RESEARCH_ENABLED", "TOOL_RESEARCH_TOOLS", "REQUEST_DEADLINE_S"):
        monkeypatch.setenv(name, agent[name])
    settings = Settings(_env_file=None)
    assert settings.zowe_mcp_enabled is False and settings.tool_research_tool_names() == ("manuals_search",)
    # The audit-tag key under another data key, as the operator names it.
    monkeypatch.setenv("TOOL_RESEARCH_AUDIT_SECRET_KEY", "tag.key_2")
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    refs = _rendered_secret_refs(out, "openwebui-deployment.yaml", "openwebui")
    assert refs["RAG_TOOL_RESEARCH_AUDIT_KEY"] == {"secretKeyRef": {"name": "tools-audit", "key": "tag.key_2"}}


def test_the_manuals_search_alone_without_open_webui_needs_no_audit_key(monkeypatch, mapper_env):
    """No Open WebUI, no Pipe and so no tag to key: the agent still holds the entry's secret,
    so a caller on its network path enters nothing without it."""
    for key, value in {"TOOL_RESEARCH_ENABLED": "true", "TOOL_RESEARCH_TOOLS": "manuals_search",
                       "REQUEST_DEADLINE_S": "270"}.items():
        monkeypatch.setenv(key, value)
    r, out = mapper_env()
    assert r.returncode != 0 and TOOLS_NEED_SECRET in r.stderr and not out.exists()
    monkeypatch.setenv("TOOL_RESEARCH_PIPE_SECRET", "tools-pipe")
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    assert load_values(out)["toolResearch"] == {
        "enabled": True, "tools": ["manuals_search"], "pipeSecret": {"secretName": "tools-pipe"}}
    assert _rendered_secret_refs(out, "agent-deployment.yaml", "agent")["TOOL_RESEARCH_ENTRY_SECRET"] == TOOLS_PIPE_REF


def test_tool_research_mode_alone_sets_the_agent_and_lists_no_entry(monkeypatch, mapper_env, tmp_path):
    """The mode switch with no tool is accepted, with or without z/OS reads: the agent's
    catalogue is empty, so the docs Pipe's switch is not rendered."""
    _owui_env(monkeypatch, tmp_path)
    monkeypatch.setenv("TOOL_RESEARCH_ENABLED", "true")
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    assert load_values(out)["toolResearch"] == {"enabled": True, "tools": []}
    agent = _rendered_deployment_env(out, "agent-deployment.yaml", "agent")
    assert agent["TOOL_RESEARCH_ENABLED"] == "true" and "TOOL_RESEARCH_TOOLS" not in agent
    assert "RAG_TOOL_RESEARCH" not in _rendered_deployment_env(out, "openwebui-deployment.yaml", "openwebui")
    # A listed tool the bridge does not register: accepted, and still no entry.
    _zos_env(monkeypatch, tmp_path, ZOS_READ_ENABLED_TOOLS="job_status", ZOS_READ_JES_JOBNAME_PREFIXES="TEAM",
             TOOL_RESEARCH_ENABLED="true", TOOL_RESEARCH_TOOLS="dataset_read", TOOL_RESEARCH_PIPE_SECRET="tools-pipe")
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    assert _rendered_deployment_env(out, "agent-deployment.yaml", "agent")["TOOL_RESEARCH_TOOLS"] == "dataset_read"
    assert "RAG_TOOL_RESEARCH" not in _rendered_deployment_env(out, "openwebui-deployment.yaml", "openwebui")


_TOOLS_REFUSALS = [
    ({"TOOL_RESEARCH_ENABLED": None}, TOOLS_NEEDS_MODE),
    ({"TOOL_RESEARCH_ENABLED": "false"}, TOOLS_NEEDS_MODE),
    ({"TOOL_RESEARCH_TOOLS": "dataset_read,job_status"}, TOOLS_CATALOGUE),
    ({"TOOL_RESEARCH_TOOLS": "zq_write"}, TOOLS_CATALOGUE),
    ({"TOOL_RESEARCH_TOOLS": "Dataset Read"}, TOOLS_CATALOGUE),
    ({"TOOL_RESEARCH_ENABLED": "false", "TOOL_RESEARCH_TOOLS": "zq_write"}, TOOLS_CATALOGUE),
    ({"ZOS_READ_ENABLED": "false"}, TOOLS_NEEDS_ZOS),
    ({"ZOS_READ_ENABLED": None}, TOOLS_NEEDS_ZOS),
    ({"ZOS_READ_ENABLED": "false", "TOOL_RESEARCH_TOOLS": "manuals_search,dataset_read"}, TOOLS_NEEDS_ZOS),
    # Any listed tool needs the entry's own Secret, with z/OS reads on or off, in a Secret of
    # its own; the audit-tag key is the read's while reads are on and the entry's own otherwise.
    ({"TOOL_RESEARCH_PIPE_SECRET": None}, TOOLS_NEED_SECRET),
    ({"TOOL_RESEARCH_PIPE_SECRET": ""}, TOOLS_NEED_SECRET),
    ({"TOOL_RESEARCH_PIPE_SECRET": None, "TOOL_RESEARCH_TOOLS": "manuals_search"}, TOOLS_NEED_SECRET),
    ({"ZOS_READ_ENABLED": "false", "TOOL_RESEARCH_TOOLS": "manuals_search", "TOOL_RESEARCH_PIPE_SECRET": None,
      "TOOL_RESEARCH_AUDIT_SECRET": "tools-audit"}, TOOLS_NEED_SECRET),
    ({"TOOL_RESEARCH_PIPE_SECRET": "zos-pipe"}, TOOLS_SECRET_REUSED),
    ({"TOOL_RESEARCH_PIPE_SECRET": "zos-read"}, TOOLS_SECRET_REUSED),
    ({"TOOL_RESEARCH_PIPE_SECRET": "zos-bridge"}, TOOLS_SECRET_REUSED),
    ({"TOOL_RESEARCH_PIPE_SECRET": "zos-audit"}, TOOLS_SECRET_REUSED),
    ({"ZOS_READ_ENABLED": "false", "TOOL_RESEARCH_TOOLS": "manuals_search", "TOOL_RESEARCH_PIPE_SECRET": "zos-pipe",
      "TOOL_RESEARCH_AUDIT_SECRET": "tools-audit"}, TOOLS_SECRET_REUSED),
    ({"ZOS_READ_ENABLED": "false", "TOOL_RESEARCH_TOOLS": "manuals_search",
      "TOOL_RESEARCH_AUDIT_SECRET": "tools-pipe"}, TOOLS_SECRET_REUSED),
    ({"ZOS_READ_ENABLED": "false", "TOOL_RESEARCH_TOOLS": "manuals_search"}, TOOLS_NEED_AUDIT),
    ({"ZOS_READ_ENABLED": None, "TOOL_RESEARCH_TOOLS": "manuals_search", "REQUEST_DEADLINE_S": "299"},
     TOOLS_NEED_AUDIT),
    ({"TOOL_RESEARCH_AUDIT_SECRET": "tools-audit"}, TOOLS_ONE_AUDIT_KEY),
    ({"TOOL_RESEARCH_AUDIT_SECRET": "zos-audit", "TOOL_RESEARCH_AUDIT_SECRET_KEY": "other-key"}, TOOLS_ONE_AUDIT_KEY),
    ({"TOOL_RESEARCH_AUDIT_SECRET": "zos-audit", "ZOS_READ_AUDIT_SECRET_KEY": "other-key"}, TOOLS_ONE_AUDIT_KEY),
    ({"TOOL_RESEARCH_PIPE_SECRET": "Tools_Pipe"}, "TOOL_RESEARCH_PIPE_SECRET must be a DNS-subdomain Secret name"),
    ({"TOOL_RESEARCH_AUDIT_SECRET": "Tools Audit"}, "TOOL_RESEARCH_AUDIT_SECRET must be a DNS-subdomain Secret name"),
    ({"TOOL_RESEARCH_AUDIT_SECRET": "zos-audit", "TOOL_RESEARCH_AUDIT_SECRET_KEY": "a b"},
     "TOOL_RESEARCH_AUDIT_SECRET_KEY must be a Secret data key (letters, digits, '-', '_', '.')"),
    # The z/OS read's own guards, from their one owner (ADR-0017 D4): roles and caller paths.
    ({"ZOS_READ_APPROVED_ROLES": OWUI_ON["OPENWEBUI_OIDC_ALLOWED_ROLES"]}, _ZOS_ROLES),
    ({"AGENT_ROUTE": "true"}, "AGENT_ROUTE (retired in "),
    ({"AGENT_NETWORK_POLICY": "false"}, "ZOS_READ_ENABLED=true refused with AGENT_NETWORK_POLICY=false: " + _ZOS_GUARD_C),
    ({"AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES": "zq-tools"},
     "ZOS_READ_ENABLED=true refused with AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES set: " + _ZOS_GUARD_C),
    ({"ZOS_READ_PIPE_SECRET": None}, ZOS_PIPE_SECRET_MISSING),
    # The audit key (ADR-0012 D3(d)): with the mode's Secret set it is still required of the read.
    ({"ZOS_READ_AUDIT_SECRET": None},
     ("ZOS_READ_ENABLED=true refused without ZOS_READ_AUDIT_SECRET: the docs Pipe tags every agent call with a "
      "keyed audit tag (ADR-0012 D3(d)) and answers nothing without its key")),
]


@pytest.mark.parametrize("env,message", _TOOLS_REFUSALS, ids=[str(i) for i in range(len(_TOOLS_REFUSALS))])
def test_tool_research_refusals_are_fixed_and_write_nothing(monkeypatch, mapper_env, tmp_path, env, message):
    """ADR-0017 D10: a tool switch without the mode switch or without its render guards (D4)
    is refused, as is a name outside the closed catalogue (D3)."""
    _zos_env(monkeypatch, tmp_path, **{"TOOL_RESEARCH_ENABLED": "true", "TOOL_RESEARCH_TOOLS": "dataset_read",
                                       "TOOL_RESEARCH_PIPE_SECRET": "tools-pipe", **env})
    r, out = mapper_env()
    assert r.returncode != 0 and not out.exists()
    assert message in r.stderr
    for value in ("zq_write", "zq-tools", "job_status", "Dataset Read", "zos-pipe", "tools-pipe", "tools-audit",
                  "Tools_Pipe", "Tools Audit", "other-key"):
        assert value not in r.stderr, value


def test_tool_research_mapper_catalogue_is_the_agents():
    """The mapper's table, tools and their sources, is the agent's closed tool table."""
    from scripts.airgap import model_config

    from mainframe_rag.config import TOOL_RESEARCH_TOOL_NAMES, TOOL_RESEARCH_TOOL_SOURCES

    assert dict(TOOL_RESEARCH_TOOL_SOURCES) == model_config.TOOL_RESEARCH_TOOL_SOURCES
    assert model_config.TOOL_RESEARCH_TOOLS == TOOL_RESEARCH_TOOL_NAMES
    assert TOOLS_CATALOGUE.startswith(f"TOOL_RESEARCH_TOOLS must be a subset of {', '.join(TOOL_RESEARCH_TOOL_NAMES)} ")


def test_tool_research_mapper_qualified_list_is_the_agents():
    """The mapper's qualified list is the agent's (config.TOOL_RESEARCH_QUALIFIED_TOOLS)."""
    from scripts.airgap import model_config

    from mainframe_rag.config import TOOL_RESEARCH_QUALIFIED_TOOLS

    assert model_config.TOOL_RESEARCH_QUALIFIED_TOOLS == TOOL_RESEARCH_QUALIFIED_TOOLS


def test_tool_research_refuses_a_tool_without_qualification_scenarios(monkeypatch, tmp_path):
    """ADR-0017 D8, D10: a catalogue tool with no scenarios in the site qualification command
    cannot be listed, whatever its other guards say; the refusal names no tool."""
    from scripts.airgap import model_config

    monkeypatch.setattr(model_config, "TOOL_RESEARCH_QUALIFIED_TOOLS", ("dataset_read",))
    with pytest.raises(ValueError) as refused:
        _splunk_tool_config(tmp_path, TOOL_RESEARCH_TOOLS="manuals_search")
    assert str(refused.value) == (
        "TOOL_RESEARCH_TOOLS names a tool with no scenarios in the site qualification command (ADR-0017 D8, D10): "
        "it cannot be listed until its scenarios exist; tool names are not shown. Remove it from TOOL_RESEARCH_TOOLS")


# --- splunk_search: the agent as the Splunk gateway's second caller (ADR-0017 D3, D4) ---

# Synthetic site names, with blanks and a trailing comma as an operator may write them.
SMF30_RAW = (" index=idx_a, sourcetype=st:a ,retention_days=30,job=F1,step=F2,procstep=F3,program=F4,"
             "completion=F5,abend=F6,subtype=F7,")
SMF30_MAPPED = {"index": "idx_a", "sourcetype": "st:a", "retention_days": 30, "job": "F1", "step": "F2",
                "procstep": "F3", "program": "F4", "completion": "F5", "abend": "F6", "subtype": "F7"}
SMF14_15_RAW = "index=idx_b,sourcetype=st:b,retention_days=366,job=G1,dataset=G2,record_type=G3"
_SPLUNK_TOOL = {
    "TOOL_RESEARCH_ENABLED": "true", "TOOL_RESEARCH_TOOLS": "manuals_search,splunk_search",
    "TOOL_RESEARCH_PIPE_SECRET": "tools-pipe", "TOOL_RESEARCH_AUDIT_SECRET": "tools-audit",
    "TOOL_RESEARCH_SPLUNK_SECRET": "tools-splunk", "TOOL_RESEARCH_SPLUNK_SMF30": SMF30_RAW,
    "TOOL_RESEARCH_SPLUNK_PACED_CHECK": "true",
}
SPLUNK_TOOL_D6 = (
    "TOOL_RESEARCH_TOOLS names splunk_search before ADR-0017 D6's precondition holds: no Splunk tool is offered "
    "before the paced check and an approved operation deadline (D10 step 5). It needs "
    "TOOL_RESEARCH_SPLUNK_PACED_CHECK=true (the operator's record that the paced check passed) and an operation "
    "deadline above 300 s and below ROUTE_TIMEOUT_S: set ROUTE_TIMEOUT_S to 302 or more and "
    "TOOL_RESEARCH_DEADLINE_S above 300 and below it, or remove splunk_search from TOOL_RESEARCH_TOOLS")
# The values no refusal may show.
_SPLUNK_TOOL_SHOWN_NEVER = ("tools-splunk", "splunk-gw", "idx_a", "idx_z", "st:a", "F2", "F9", "Host", "400", "1st", "staff")


def _smf_gateway_doc() -> dict:
    """The gateway configuration with the synthetic SMF indexes allowed."""
    doc = _gateway_doc()
    doc["backend"]["allowed_indexes"] += ["idx_a", "idx_b"]
    return doc


def _splunk_tool_config(tmp_path, **env):
    """tool_research_config on the gateway's and Open WebUI's keys with the Splunk search listed;
    a None value unsets the key."""
    from scripts.airgap import model_config

    config = tmp_path / "splunk-gateway.json"
    config.write_text(json.dumps(_smf_gateway_doc()))
    values = {**OWUI_ON, "SPLUNK_GATEWAY_ENABLED": "true", "SPLUNK_GATEWAY_SECRET": "splunk-gw",
              "SPLUNK_GATEWAY_CONFIG_FILE": str(config), "SPLUNK_GATEWAY_APPROVED_ROLES": SPLUNK_TEAM_ROLES,
              **_SPLUNK_TOOL, **env}
    return model_config.tool_research_config({k: v for k, v in values.items() if v is not None})


def test_splunk_search_keeps_metrics_but_deploys_no_agent_servicemonitor(monkeypatch, mapper_env, tmp_path):
    """ADR-0017 D4 closes the caller paths of ADR-0012 D3(c) for splunk_search: the deploy
    decision deploys no agent ServiceMonitor while it is listed, and unlisting the tool restores
    the monitor."""
    _splunk_env(monkeypatch, tmp_path, config=_smf_gateway_doc())
    for key, value in {**_SPLUNK_TOOL, "METRICS_ENABLED": "true"}.items():
        monkeypatch.setenv(key, value)
    decisions = ["python3", str(MAPPER), "--bundle-decisions"]
    r = subprocess.run(decisions, capture_output=True, text=True, cwd=REPO, check=False)
    assert r.returncode == 0, r.stderr
    assert "SERVICEMONITOR_DEPLOY=0" in r.stdout.splitlines()
    monkeypatch.setenv("TOOL_RESEARCH_TOOLS", "manuals_search")
    r = subprocess.run(decisions, capture_output=True, text=True, cwd=REPO, check=False)
    assert "SERVICEMONITOR_DEPLOY=1" in r.stdout.splitlines()


def test_splunk_search_site_names_round_trip_to_the_agent_and_the_gateway(monkeypatch, mapper_env, tmp_path):
    """Operator text -> values -> chart -> agent. With the paced check recorded, a route timeout
    above 301 s and the mode's own deadline above 300 s below it (ADR-0017 D6), the tool is
    listed; the agent and the gateway reference the agent's own Secret, the gateway's smf.json
    holds the site names as written, retention as an integer, and the agent starts with it."""
    _splunk_env(monkeypatch, tmp_path, config=_smf_gateway_doc())
    for key, value in {**_SPLUNK_TOOL, "ROUTE_TIMEOUT_S": "600", "TOOL_RESEARCH_DEADLINE_S": "301"}.items():
        monkeypatch.setenv(key, value)
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    values = load_values(out)
    assert values["toolResearch"]["splunk"] == {"secretName": "tools-splunk", "smf": {"smf30": SMF30_MAPPED},
                                                "pacedCheck": True}
    assert values["toolResearch"]["tools"] == ["manuals_search", "splunk_search"]
    agent = _rendered_deployment_env(out, "agent-deployment.yaml", "agent")
    for key in os.environ.keys() & agent.keys():
        monkeypatch.delenv(key)
    started = _agent_settings(monkeypatch, agent, TOOL_RESEARCH_SPLUNK_SECRET="k" * 32, TOOL_RESEARCH_ENTRY_SECRET="e" * 32)
    assert (started.tool_research_tool_names(), started.tool_research_deadline_s) == (
        ("manuals_search", "splunk_search"), 301.0)
    ref = {"secretKeyRef": {"name": "tools-splunk", "key": "agent-secret"}}
    assert _rendered_secret_refs(out, "agent-deployment.yaml", "agent")["TOOL_RESEARCH_SPLUNK_SECRET"] == ref
    rendered = subprocess.run(
        [str(REPO / ".tools/bin/helm"), "template", "app", str(CHART), "-f", str(out), "--namespace", "ns",
         "--show-only", "templates/team-gateways.yaml"], capture_output=True, text=True, check=False)
    assert rendered.returncode == 0, rendered.stderr
    docs = {(d["kind"], d["metadata"]["name"]): d for d in yaml.safe_load_all(rendered.stdout) if d}
    assert json.loads(docs["ConfigMap", "rag-splunk-gateway"]["data"]["smf.json"]) == {"smf30": SMF30_MAPPED}
    gateway = docs["Deployment", "rag-splunk-gateway"]["spec"]["template"]["spec"]["containers"][0]["env"]
    assert {"name": "SPLUNK_GATEWAY_AGENT_SECRET", "valueFrom": ref} in gateway


# The layer table of ADR-0017 D6 as decided 2026-12-10, one row per boundary: the paced-check
# record, ROUTE_TIMEOUT_S, REQUEST_DEADLINE_S (None: the chart's 270), TOOL_RESEARCH_DEADLINE_S and
# splunk_search listed -> accepted by the mapper (validate, deploy), the chart, the agent. With
# the record the operation deadline lies below the route (the agent, which never sees the route,
# below its 3600 s ceiling); splunk_search also needs it above 300 s.
_LAYER_TABLE = [
    pytest.param(True, "600", None, "599", False, (True, True, True), id="paced, mode deadline below the route"),
    pytest.param(True, "600", None, "600", False, (False, False, True), id="paced, mode deadline at the route"),
    pytest.param(True, "3600", None, "3600", False, (False, False, False), id="paced, mode deadline at 3600"),
    pytest.param(False, "600", None, "300", False, (False, False, False), id="unpaced, mode deadline at 300"),
    pytest.param(True, "600", None, "301", True, (True, True, True), id="paced, splunk at 301"),
    pytest.param(True, "600", None, "300", True, (False, False, False), id="paced, splunk at 300"),
    pytest.param(False, "600", "599", None, True, (False, False, False), id="unpaced, splunk at a 599 request deadline"),
    pytest.param(True, "600", "599", None, True, (True, True, True), id="paced, splunk at a 599 request deadline"),
    pytest.param(True, "600", "600", None, True, (False, False, True), id="paced, splunk at a request deadline at the route"),
]


@pytest.mark.parametrize(("paced", "route", "deadline", "own", "splunk", "accepted"), _LAYER_TABLE)
def test_the_layer_table_holds_at_the_mapper_the_chart_and_the_agent(monkeypatch, mapper_env, tmp_path, paced, route,
                                                                      deadline, own, splunk, accepted):
    from pydantic import ValidationError

    from mainframe_rag.config import Settings

    tools = ["manuals_search", *(["splunk_search"] if splunk else [])]
    try:
        _splunk_tool_config(tmp_path, TOOL_RESEARCH_SPLUNK_PACED_CHECK=str(paced).lower(), ROUTE_TIMEOUT_S=route,
                            REQUEST_DEADLINE_S=deadline, TOOL_RESEARCH_DEADLINE_S=own,
                            TOOL_RESEARCH_TOOLS=",".join(tools))
        mapper = True
    except ValueError:
        mapper = False
    # The chart's verdict on the same numbers, written straight into values the mapper produced
    # for the tool unlisted (a helm-direct install).
    _splunk_env(monkeypatch, tmp_path, config=_smf_gateway_doc())
    for key, value in {**_SPLUNK_TOOL, "TOOL_RESEARCH_TOOLS": "manuals_search"}.items():
        monkeypatch.setenv(key, value)
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    values = load_values(out)
    values["route"]["timeoutSeconds"] = int(route)
    values["toolResearch"]["tools"] = tools
    values["toolResearch"]["splunk"]["pacedCheck"] = paced
    if own:
        values.setdefault("tunables", {}).setdefault("agent", {})["TOOL_RESEARCH_DEADLINE_S"] = float(own)
    if deadline:
        values["requestDeadlineSeconds"] = int(deadline)
    path = tmp_path / "values.yaml"
    path.write_text(yaml.safe_dump(values), encoding="utf-8")
    rendered = subprocess.run([str(REPO / ".tools/bin/helm"), "template", "app", str(CHART), "-f", str(path),
                               "--namespace", "ns"], capture_output=True, text=True, check=False)
    try:
        Settings(_env_file=None, tool_research_enabled=True, tool_research_tools=",".join(tools),
                 request_deadline_s=float(deadline or 270), tool_research_deadline_s=float(own or 0),
                 tool_research_splunk_paced_check=paced, tool_research_splunk_url="http://gw:8080",
                 tool_research_splunk_secret="k" * 32, zowe_mcp_enabled=False)
        agent = True
    except ValidationError:
        agent = False
    assert (mapper, rendered.returncode == 0, agent) == accepted, rendered.stderr[-400:]


# Every spelling of the paced-check record that validate accepts for a boolean key (true/1/yes or
# false/0/no, any case) gives one verdict on the documented path (ROUTE_TIMEOUT_S 302, the mode's
# own deadline 301, splunk_search listed) at validate, deploy, the chart that renders deploy's
# values and the agent; a spelling validate refuses is refused everywhere. Written by hand, not
# read from the key's parser.
_PACED_SPELLINGS = [
    pytest.param("true", True, id="true"),
    pytest.param("TRUE", True, id="TRUE"),
    pytest.param("Yes", True, id="Yes"),
    pytest.param("1", True, id="1"),
    pytest.param("false", False, id="false"),
    pytest.param("NO", False, id="NO"),
    pytest.param("0", False, id="0"),
    pytest.param("maybe", None, id="not a boolean"),
]


@pytest.mark.parametrize(("spelling", "lifts"), _PACED_SPELLINGS)
def test_every_spelling_of_the_paced_check_record_gives_one_verdict_at_every_layer(monkeypatch, mapper_env, tmp_path,
                                                                                    capsys, spelling, lifts):
    from pydantic import ValidationError
    from scripts.airgap import model_config

    _splunk_env(monkeypatch, tmp_path, config=_smf_gateway_doc())
    for key, value in {**_SPLUNK_TOOL, "TOOL_RESEARCH_SPLUNK_PACED_CHECK": spelling, "ROUTE_TIMEOUT_S": "302",
                       "TOOL_RESEARCH_DEADLINE_S": "301"}.items():
        monkeypatch.setenv(key, value)
    validated = model_config.main([])
    refusal = capsys.readouterr().err
    r, out = mapper_env()
    try:
        _agent_settings(monkeypatch, {}, REQUEST_DEADLINE_S="270", TOOL_RESEARCH_ENABLED="true", TOOL_RESEARCH_TOOLS="manuals_search,splunk_search",
                        TOOL_RESEARCH_DEADLINE_S="301", TOOL_RESEARCH_SPLUNK_PACED_CHECK=spelling,
                        TOOL_RESEARCH_SPLUNK_URL="http://gw:8080", TOOL_RESEARCH_SPLUNK_SECRET="k" * 32,
                        ZOWE_MCP_ENABLED="false")
        env_only = True
    except ValidationError:
        env_only = False
    if lifts is None:
        assert (validated, r.returncode, env_only) == (1, 1, False)
        assert "TOOL_RESEARCH_SPLUNK_PACED_CHECK must be true/false" in refusal
        assert "TOOL_RESEARCH_SPLUNK_PACED_CHECK must be true/false" in r.stderr
        return
    assert (validated == 0, r.returncode == 0, env_only) == (lifts, lifts, lifts), refusal + r.stderr
    if not lifts:
        # Refused as the record unset is: the interim range at validate and at deploy alike.
        assert refusal.startswith("FAIL: TOOL_RESEARCH_DEADLINE_S must be a number from 1 to 299 without")
        assert "TOOL_RESEARCH_DEADLINE_S must be a number from 1 to 299 without" in r.stderr
        return
    values = load_values(out)
    assert (values["toolResearch"]["splunk"]["pacedCheck"], values["route"]["timeoutSeconds"]) == (True, 302)
    agent = _rendered_deployment_env(out, "agent-deployment.yaml", "agent")
    for key in os.environ.keys() & agent.keys():
        monkeypatch.delenv(key)
    started = _agent_settings(monkeypatch, agent, TOOL_RESEARCH_SPLUNK_SECRET="k" * 32,
                              TOOL_RESEARCH_ENTRY_SECRET="e" * 32)
    assert (started.tool_research_tool_names(), started.tool_research_deadline_s) == (
        ("manuals_search", "splunk_search"), 301.0)


def test_a_lifting_spelling_of_the_record_still_holds_the_deadline_below_the_unset_route(monkeypatch, mapper_env,
                                                                                         tmp_path, capsys):
    """With ROUTE_TIMEOUT_S unset the route is 300 s: a mode deadline of 301 is refused at validate
    and deploy whichever spelling lifts the range (the agent, which never sees the route, starts)."""
    from scripts.airgap import model_config

    _splunk_env(monkeypatch, tmp_path, config=_smf_gateway_doc())
    for key, value in {**_SPLUNK_TOOL, "TOOL_RESEARCH_SPLUNK_PACED_CHECK": "Yes",
                       "TOOL_RESEARCH_DEADLINE_S": "301"}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("ROUTE_TIMEOUT_S", raising=False)
    refused = "TOOL_RESEARCH_DEADLINE_S must be below ROUTE_TIMEOUT_S: a tool-research turn's own deadline"
    assert model_config.main([]) == 1 and refused in capsys.readouterr().err
    r, _ = mapper_env()
    assert r.returncode != 0 and refused in r.stderr
    started = _agent_settings(monkeypatch, {}, REQUEST_DEADLINE_S="270", TOOL_RESEARCH_ENABLED="true",
                              TOOL_RESEARCH_TOOLS="manuals_search,splunk_search", TOOL_RESEARCH_DEADLINE_S="301",
                              TOOL_RESEARCH_SPLUNK_PACED_CHECK="Yes", TOOL_RESEARCH_SPLUNK_URL="http://gw:8080",
                              TOOL_RESEARCH_SPLUNK_SECRET="k" * 32, ZOWE_MCP_ENABLED="false")
    assert started.tool_research_deadline_s == 301.0


# The layer table's cross product: every combination the mapper (validate, deploy) accepts the
# agent starts with, and every one the mapper refuses the agent refuses too, but for the rules
# named here, which only the mapper holds. (The chart is held
# by the table above; a render per combination does not fit a unit suite.)
_SWEEP_AXES = {
    "ROUTE_TIMEOUT_S": [None, "300", "302", "600", "3600"],
    "REQUEST_DEADLINE_S": [None, "0", "120", "299", "300", "301", "599", "3599"],
    "TOOL_RESEARCH_DEADLINE_S": [None, "120", "299", "300", "301", "599", "600", "3599", "3600"],
    "TOOL_RESEARCH_SPLUNK_PACED_CHECK": [None, "false", "true"],
    "TOOL_RESEARCH_TOOLS": ["manuals_search", "manuals_search,splunk_search"],
}
_HELD_BY_THE_MAPPER_ONLY = (
    # The route bounds: the agent never sees the route timeout.
    "TOOL_RESEARCH_DEADLINE_S must be below ROUTE_TIMEOUT_S:",
    "REQUEST_DEADLINE_S must be 0 or below the ",
    # Without the paced check and with its own deadline unset, a mode turn runs under the request
    # deadline, which the mapper holds below 300; the agent holds the interim bound on its own
    # deadline only, as the request deadline is every request's (as on main).
    "TOOL_RESEARCH_ENABLED=true needs an operation deadline below 300:",
)


def test_no_deadline_combination_is_accepted_by_one_layer_and_refused_by_the_other(tmp_path):
    import itertools

    from pydantic import ValidationError
    from scripts.airgap import model_config, tunables

    from mainframe_rag.config import Settings

    config = tmp_path / "splunk-gateway.json"
    config.write_text(json.dumps(_smf_gateway_doc()))
    base = {**OWUI_ON, "SPLUNK_GATEWAY_ENABLED": "true", "SPLUNK_GATEWAY_SECRET": "splunk-gw",
            "SPLUNK_GATEWAY_CONFIG_FILE": str(config), "SPLUNK_GATEWAY_APPROVED_ROLES": SPLUNK_TEAM_ROLES,
            **_SPLUNK_TOOL}
    one_sided = []
    started_by = {}  # the agent never sees the route: one start per other keys
    for combo in itertools.product(*_SWEEP_AXES.values()):
        keys = dict(zip(_SWEEP_AXES, combo, strict=True))
        values = {k: v for k, v in {**base, **keys}.items() if v is not None}
        try:
            # The mapper's own order (map_values.py): the mode's owner, the tunables, research
            # mode, the route, the request bounds.
            model_config.tool_research_config(values)
            tunables.overrides(values)
            model_config.require_research_mode_starts(values)
            model_config.route_timeout(values)
            model_config.request_overrides(values)
            refused = ""
        except ValueError as exc:
            refused = str(exc)
        own, deadline = keys["TOOL_RESEARCH_DEADLINE_S"], keys["REQUEST_DEADLINE_S"]
        agent_keys = combo[1:]
        if agent_keys not in started_by:
            try:
                Settings(_env_file=None, tool_research_enabled=True, tool_research_tools=keys["TOOL_RESEARCH_TOOLS"],
                         request_deadline_s=float(deadline or 270) if deadline != "0" else 0.0,
                         tool_research_deadline_s=float(own or 0),
                         tool_research_splunk_paced_check=keys["TOOL_RESEARCH_SPLUNK_PACED_CHECK"] == "true",
                         tool_research_splunk_url="http://gw:8080", tool_research_splunk_secret="k" * 32,
                         zowe_mcp_enabled=False)
                started_by[agent_keys] = True
            except ValidationError:
                started_by[agent_keys] = False
        started = started_by[agent_keys]
        if not refused and not started:
            one_sided.append((keys, "the mapper accepts what the agent refuses"))
        elif refused and started and not refused.startswith(_HELD_BY_THE_MAPPER_ONLY):
            one_sided.append((keys, refused))
    assert one_sided == []


def test_splunk_search_takes_each_smf_source_that_is_set(tmp_path):
    """Each set key is one source of the gateway's templates; an unset key is none."""
    got = _splunk_tool_config(tmp_path, TOOL_RESEARCH_SPLUNK_SMF30=None, TOOL_RESEARCH_SPLUNK_SMF14_15=SMF14_15_RAW,
                              TOOL_RESEARCH_TOOLS="manuals_search")
    assert got["splunk"]["smf"] == {"smf14_15": {"index": "idx_b", "sourcetype": "st:b", "retention_days": 366,
                                                 "job": "G1", "dataset": "G2", "record_type": "G3"}}


@pytest.mark.parametrize(("raw", "want"), [
    pytest.param(SMF30_RAW + "host=F9", "TOOL_RESEARCH_SPLUNK_SMF30 may name only index, sourcetype, retention_days, "
                 "job, step, procstep, program, completion, abend, subtype; the other name is not shown",
                 id="a name outside the source's"),
    pytest.param(SMF30_RAW.replace("abend=F6,", ""), "TOOL_RESEARCH_SPLUNK_SMF30 must name each of index, sourcetype, "
                 "retention_days, job, step, procstep, program, completion, abend, subtype; missing: abend",
                 id="a name missing"),
    pytest.param(SMF30_RAW.replace("job=F1", "job=Host"), "TOOL_RESEARCH_SPLUNK_SMF30 job must be a field name: a "
                 "letter, then up to 63 of A-Z, a-z, 0-9 or '_', and none of the names the Splunk gateway refuses "
                 "(site_field_names in src/mainframe_rag/gateways/smf_templates.json: search keywords, index and "
                 "time modifiers, and the templates' own names); the value is not shown", id="a name the gateway refuses"),
    pytest.param(SMF30_RAW.replace("retention_days=30", "retention_days=400"),
                 "TOOL_RESEARCH_SPLUNK_SMF30 retention_days must be an integer from 1 to 366; the value is not shown",
                 id="retention out of range"),
])
def test_splunk_search_site_names_are_refused_by_key_and_rule(tmp_path, raw, want):
    """A malformed SMF key is refused whenever it is set, naming the key and the rule, never
    a supplied name or value (they are site facts)."""
    with pytest.raises(ValueError) as refused:
        _splunk_tool_config(tmp_path, TOOL_RESEARCH_SPLUNK_SMF30=raw, TOOL_RESEARCH_TOOLS="manuals_search")
    assert want in str(refused.value)
    for value in _SPLUNK_TOOL_SHOWN_NEVER:
        assert value not in str(refused.value), value


@pytest.mark.parametrize(("env", "want"), [
    pytest.param({"SPLUNK_GATEWAY_ENABLED": None},
                 "TOOL_RESEARCH_TOOLS names splunk_search without SPLUNK_GATEWAY_ENABLED=true: the tool reads through "
                 "the Splunk gateway, as its second caller (ADR-0017 D4; ADR-0015). Set SPLUNK_GATEWAY_ENABLED=true, "
                 "or remove splunk_search from TOOL_RESEARCH_TOOLS", id="the gateway off"),
    pytest.param({"TOOL_RESEARCH_SPLUNK_SECRET": None},
                 "TOOL_RESEARCH_TOOLS names splunk_search without TOOL_RESEARCH_SPLUNK_SECRET: the agent calls the "
                 "Splunk gateway with a bearer secret of its own, never Open WebUI's (ADR-0017 D4). Create the Secret "
                 "(key agent-secret) and set it, or remove splunk_search from TOOL_RESEARCH_TOOLS", id="no agent Secret"),
    pytest.param({"TOOL_RESEARCH_SPLUNK_SECRET": "splunk-gw"},
                 "TOOL_RESEARCH_SPLUNK_SECRET must differ from SPLUNK_GATEWAY_SECRET, TOOL_RESEARCH_PIPE_SECRET, "
                 "TOOL_RESEARCH_AUDIT_SECRET and every z/OS read Secret: the agent's gateway secret has its own "
                 "Secret, rotation and readers", id="the agent Secret is Open WebUI's"),
    pytest.param({"TOOL_RESEARCH_SPLUNK_SMF30": None},
                 "TOOL_RESEARCH_TOOLS names splunk_search without TOOL_RESEARCH_SPLUNK_SMF30, "
                 "TOOL_RESEARCH_SPLUNK_SMF14_15 or TOOL_RESEARCH_SPLUNK_SMF62_64: the gateway's SMF templates have no "
                 "default site names (ADR-0017 D3). Set at least one, or remove splunk_search from TOOL_RESEARCH_TOOLS",
                 id="no SMF key"),
    pytest.param({"SPLUNK_GATEWAY_AUTH_MODE": "oidc", "SPLUNK_GATEWAY_APPROVED_ROLES": "docs-admins"},
                 "TOOL_RESEARCH_TOOLS names splunk_search: every role in OPENWEBUI_OIDC_ALLOWED_ROLES and "
                 "OPENWEBUI_OIDC_ADMIN_ROLES must be listed in SPLUNK_GATEWAY_APPROVED_ROLES, in either gateway auth "
                 "mode (ADR-0017 D4); role names are not shown. Approve the role after the premise review, or remove "
                 "splunk_search from TOOL_RESEARCH_TOOLS", id="a sign-in role outside the approved roles in oidc mode"),
    pytest.param({"TOOL_RESEARCH_SPLUNK_SMF30": SMF30_RAW.replace("idx_a", "idx_z")},
                 "TOOL_RESEARCH_SPLUNK_SMF30 index must be listed in backend.allowed_indexes of "
                 "SPLUNK_GATEWAY_CONFIG_FILE: the gateway refuses to start otherwise (ADR-0015 D2); the value is not "
                 "shown", id="an index the gateway may not search"),
    pytest.param({"AGENT_NETWORK_POLICY": "false"},
                 "TOOL_RESEARCH_TOOLS names splunk_search with AGENT_NETWORK_POLICY=false: the agent's callers are "
                 "limited to this namespace while it can search Splunk (ADR-0017 D4; ADR-0012 D3 guard (c)); change "
                 "it, or remove splunk_search from TOOL_RESEARCH_TOOLS", id="the agent NetworkPolicy off"),
    pytest.param({"AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES": "staff"},
                 "TOOL_RESEARCH_TOOLS names splunk_search with AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES set: the "
                 "agent's callers are limited to this namespace while it can search Splunk (ADR-0017 D4; ADR-0012 D3 "
                 "guard (c)); change it, or remove splunk_search from TOOL_RESEARCH_TOOLS",
                 id="another namespace admitted to the agent"),
    # ADR-0017 D6: every other guard holds, and no deadline above the route timeout can be set.
    pytest.param({}, SPLUNK_TOOL_D6, id="the paced check recorded, the deadline below the route timeout"),
    pytest.param({"TOOL_RESEARCH_SPLUNK_PACED_CHECK": "false"}, SPLUNK_TOOL_D6, id="the paced check not recorded"),
    pytest.param({"ROUTE_TIMEOUT_S": "600", "TOOL_RESEARCH_DEADLINE_S": "300"}, SPLUNK_TOOL_D6,
                 id="the operation deadline at 300 under a raised route"),
    pytest.param({"REQUEST_DEADLINE_S": "301"}, "REQUEST_DEADLINE_S must be 0 or below the 300 s route timeout",
                 id="a request deadline above the route timeout"),
])
def test_splunk_search_deploy_refusals_mirror_the_charts(tmp_path, env, want):
    """ADR-0017 D4, before any change: the chart's splunk_search render guards, by airgap.env key."""
    with pytest.raises(ValueError) as refused:
        _splunk_tool_config(tmp_path, **env)
    assert str(refused.value) == want
    for value in _SPLUNK_TOOL_SHOWN_NEVER:
        assert value not in str(refused.value), value


# --- read_file and read_job_log: the agent as the GitLab gateway's second caller (ADR-0017 D4) ---

_GITLAB_TOOL = {
    "TOOL_RESEARCH_ENABLED": "true", "TOOL_RESEARCH_TOOLS": "manuals_search,read_file,read_job_log",
    "TOOL_RESEARCH_PIPE_SECRET": "tools-pipe", "TOOL_RESEARCH_AUDIT_SECRET": "tools-audit",
    "TOOL_RESEARCH_GITLAB_SECRET": "tools-gitlab",
}
_GITLAB_REMOVE = "or remove read_file and read_job_log from TOOL_RESEARCH_TOOLS"
_GITLAB_PATHS = ("the agent's callers are limited to this namespace while it can read GitLab (ADR-0017 D4; ADR-0012 D3 "
                 f"guard (c)); change it, {_GITLAB_REMOVE}")
GITLAB_TOOL_ROLES = (
    "TOOL_RESEARCH_TOOLS names read_file or read_job_log: every role in OPENWEBUI_OIDC_ALLOWED_ROLES and "
    "OPENWEBUI_OIDC_ADMIN_ROLES must be listed in GITLAB_GATEWAY_APPROVED_ROLES, in either gateway auth mode "
    "(ADR-0017 D4; ADR-0014 D4 guard (b), E4); role names are not shown. Approve the role after the premise review, "
    + _GITLAB_REMOVE)
_GITLAB_TOOL_SHOWN_NEVER = ("tools-gitlab", "gitlab-gw", "staff", "docs-admins", "Tools_GitLab")


def _gitlab_tool_env() -> dict:
    """The GitLab gateway on (bearer mode, the team group named) with every sign-in and admin role
    approved, and the mode on with the manuals search and both GitLab reads listed."""
    return {**OWUI_ON, "GITLAB_GATEWAY_ENABLED": "true", "GITLAB_GATEWAY_AUTH_MODE": "bearer",
            "GITLAB_GATEWAY_SECRET": "gitlab-gw", "TEAM_TOOLS_GROUP_ID": TEAM_GROUP,
            "GITLAB_GATEWAY_APPROVED_ROLES": SPLUNK_TEAM_ROLES, **_GITLAB_TOOL}


def _gitlab_tool_config(**env):
    """tool_research_config on _gitlab_tool_env; a None value unsets the key."""
    from scripts.airgap import model_config

    values = {**_gitlab_tool_env(), **env}
    return model_config.tool_research_config({k: v for k, v in values.items() if v is not None})


# Each source's deploy decisions (ADR-0017 D4, D6, D10): the refusals its tools get with a need
# taken away, and whether listing one closes the agent's caller paths here (no agent
# ServiceMonitor). A source added to the table needs an entry here, which is its decision. A z/OS
# tool is refused without ZOS_READ_ENABLED, whose own rule closes the paths (ADR-0012 D3(c)); the
# manuals search is the agent's own retrieval.
def _source_deploy_decisions(tmp_path) -> dict:
    from scripts.airgap import model_config

    def zos(tool):
        return model_config.tool_research_config({"TOOL_RESEARCH_ENABLED": "true", "TOOL_RESEARCH_TOOLS": tool})

    def splunk_off(tool):
        return _splunk_tool_config(tmp_path, TOOL_RESEARCH_TOOLS=tool, SPLUNK_GATEWAY_ENABLED="false")

    def splunk_unpaced(tool):
        return _splunk_tool_config(tmp_path, TOOL_RESEARCH_TOOLS=tool, TOOL_RESEARCH_SPLUNK_PACED_CHECK="false")

    def gitlab_off(tool):
        return _gitlab_tool_config(TOOL_RESEARCH_TOOLS=tool, GITLAB_GATEWAY_ENABLED="false")

    return {
        "zos": (((zos, TOOLS_NEEDS_ZOS),), False),
        "manuals": ((), False),
        "splunk": (((splunk_off, "TOOL_RESEARCH_TOOLS names splunk_search without SPLUNK_GATEWAY_ENABLED=true"),
                    (splunk_unpaced, SPLUNK_TOOL_D6)), True),
        "gitlab": (((gitlab_off, ("TOOL_RESEARCH_TOOLS names read_file or read_job_log without "
                                  "GITLAB_GATEWAY_ENABLED=true")),), True),
    }


def _deploy_misses(monkeypatch, tmp_path, table: dict[str, str]) -> list[str]:
    """The mapper with `table` as the declared tool table: each tool listed alone gets its source's
    refusals, and the deploy decision keeps or drops the agent ServiceMonitor as its source
    decides. Returns what did not hold."""
    from scripts.airgap import map_values, model_config

    decisions = _source_deploy_decisions(tmp_path)
    misses: list[str] = []
    with monkeypatch.context() as patch:
        for module in (model_config, map_values):
            patch.setattr(module, "TOOL_RESEARCH_TOOL_SOURCES", dict(table), raising=False)
        patch.setattr(model_config, "TOOL_RESEARCH_TOOLS", tuple(table))
        patch.setattr(model_config, "TOOL_RESEARCH_QUALIFIED_TOOLS", tuple(table))
        for key, value in {"METRICS_ENABLED": "true", "TOOL_RESEARCH_ENABLED": "true", "ZOS_READ_ENABLED": "false",
                           "SERVICEMONITOR_ENABLED": "", "OTEL_EXPORTER_OTLP_ENDPOINT": ""}.items():
            patch.setenv(key, value)
        for tool, source in table.items():
            if source not in decisions:
                misses.append(f"mapper: no deploy decision for source {source} ({tool})")
                continue
            refusals, closes = decisions[source]
            for mapped, refusal in refusals:
                try:
                    mapped(tool)
                except ValueError as refused:
                    if not str(refused).startswith(refusal):
                        misses.append(f"model_config: {tool} is refused otherwise ({refusal[:40]})")
                else:
                    misses.append(f"model_config: {tool} is not refused ({refusal[:40]})")
            patch.setenv("TOOL_RESEARCH_TOOLS", tool)
            if map_values.observability()[2] is closes:
                misses.append(f"map_values: {tool} {'keeps' if closes else 'drops'} the agent ServiceMonitor")
    return misses


def test_every_declared_tool_gets_its_sources_deploy_refusals_and_caller_paths(monkeypatch, tmp_path):
    """The mapper's source guards, its paced-check rule and the gateway-caller set behind the
    ServiceMonitor decision follow the source table, not a tool name: a second tool of a source
    (a stub per source here) is covered with no further edit, and a source without a decision
    fails, naming it."""
    from mainframe_rag.agent.answer_tools import SOURCE_TOOLS

    declared = dict(SOURCE_TOOLS)
    assert _deploy_misses(monkeypatch, tmp_path, declared) == []
    stubs = {"zos_stub": "zos", "splunk_stub": "splunk", "gitlab_stub": "gitlab"}
    assert _deploy_misses(monkeypatch, tmp_path, {**declared, **stubs}) == []
    assert _deploy_misses(monkeypatch, tmp_path, {**declared, "read_memo": "memo"}) == [
        "mapper: no deploy decision for source memo (read_memo)"]


def test_gitlab_reads_write_the_agents_own_secret_whenever_set():
    """Listed, the reads pass every guard and the agent's Secret is written; unlisted, a set Secret
    is still written (the chart renders it only while a read is listed); unset, nothing is."""
    listed = _gitlab_tool_config()
    assert listed["tools"] == ["manuals_search", "read_file", "read_job_log"]
    assert listed["gitlab"] == {"secretName": "tools-gitlab"}
    assert _gitlab_tool_config(TOOL_RESEARCH_TOOLS="manuals_search")["gitlab"] == {"secretName": "tools-gitlab"}
    assert "gitlab" not in _gitlab_tool_config(TOOL_RESEARCH_TOOLS="manuals_search", TOOL_RESEARCH_GITLAB_SECRET=None)


@pytest.mark.parametrize(("env", "want"), [
    pytest.param({"GITLAB_GATEWAY_ENABLED": None, "TOOL_RESEARCH_TOOLS": "manuals_search,read_job_log"},
                 "TOOL_RESEARCH_TOOLS names read_file or read_job_log without GITLAB_GATEWAY_ENABLED=true: the tools "
                 "read through the GitLab gateway, as its second caller (ADR-0017 D4; ADR-0014). Set "
                 f"GITLAB_GATEWAY_ENABLED=true, {_GITLAB_REMOVE}", id="the gateway off, one read listed"),
    pytest.param({"AGENT_NETWORK_POLICY": "false"},
                 f"TOOL_RESEARCH_TOOLS names read_file or read_job_log with AGENT_NETWORK_POLICY=false: {_GITLAB_PATHS}",
                 id="the agent NetworkPolicy off"),
    pytest.param({"AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES": "staff"},
                 "TOOL_RESEARCH_TOOLS names read_file or read_job_log with AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES "
                 f"set: {_GITLAB_PATHS}", id="another namespace admitted to the agent"),
    pytest.param({"TOOL_RESEARCH_GITLAB_SECRET": None},
                 "TOOL_RESEARCH_TOOLS names read_file or read_job_log without TOOL_RESEARCH_GITLAB_SECRET: the agent "
                 "calls the GitLab gateway with a bearer secret of its own, never Open WebUI's (ADR-0017 D4). Create "
                 f"the Secret (key agent-secret) and set it, {_GITLAB_REMOVE}", id="no agent Secret"),
    pytest.param({"TOOL_RESEARCH_GITLAB_SECRET": "gitlab-gw"},
                 "TOOL_RESEARCH_GITLAB_SECRET must differ from GITLAB_GATEWAY_SECRET, TOOL_RESEARCH_SPLUNK_SECRET, "
                 "TOOL_RESEARCH_PIPE_SECRET, TOOL_RESEARCH_AUDIT_SECRET and every z/OS read Secret: the agent's "
                 "gateway secret has its own Secret, rotation and readers", id="the agent Secret is Open WebUI's"),
    pytest.param({"OPENWEBUI_OIDC_ALLOWED_ROLES": " , "},
                 "TOOL_RESEARCH_TOOLS names read_file or read_job_log without OPENWEBUI_OIDC_ALLOWED_ROLES: no listed "
                 "sign-in role establishes who reaches the tools (ADR-0017 D4; ADR-0014 D4 guard (b)). Set the sign-in "
                 f"roles, {_GITLAB_REMOVE}", id="no sign-in role"),
    # The gateway's own bearer guard passes (the team group named, the admin role approved): the
    # agent sees no group on the Docs path, so the sign-in role must be approved too.
    pytest.param({"GITLAB_GATEWAY_APPROVED_ROLES": OWUI_ON["OPENWEBUI_OIDC_ADMIN_ROLES"]}, GITLAB_TOOL_ROLES,
                 id="a sign-in role outside the approved roles despite the team group"),
    pytest.param({"GITLAB_GATEWAY_AUTH_MODE": "oidc", "GITLAB_GATEWAY_APPROVED_ROLES": None}, GITLAB_TOOL_ROLES,
                 id="no approved role in oidc mode"),
    pytest.param({"TOOL_RESEARCH_GITLAB_SECRET": "Tools_GitLab", "TOOL_RESEARCH_TOOLS": "manuals_search"},
                 "TOOL_RESEARCH_GITLAB_SECRET must be a DNS-subdomain Secret name", id="a Secret name of another shape"),
])
def test_gitlab_reads_deploy_refusals_mirror_the_charts(env, want):
    """ADR-0017 D4, before any change: the chart's GitLab-read render guards, by airgap.env key."""
    with pytest.raises(ValueError) as refused:
        _gitlab_tool_config(**env)
    assert str(refused.value) == want
    for value in _GITLAB_TOOL_SHOWN_NEVER:
        assert value not in str(refused.value), value


def test_gitlab_reads_round_trip_to_the_agent_and_the_gateway(monkeypatch, mapper_env, tmp_path):
    """Operator text -> values -> chart: listed, the agent and the GitLab gateway reference the
    agent's own Secret and the gateway admits agent pods; with metrics on, the deploy decision
    deploys no agent ServiceMonitor (the caller paths are closed, ADR-0017 D4)."""
    _gitlab_env(monkeypatch, tmp_path, GITLAB_GATEWAY_APPROVED_ROLES=SPLUNK_TEAM_ROLES)
    for key, value in {**_GITLAB_TOOL, "METRICS_ENABLED": "true"}.items():
        monkeypatch.setenv(key, value)
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    assert load_values(out)["toolResearch"]["gitlab"] == {"secretName": "tools-gitlab"}
    ref = {"secretKeyRef": {"name": "tools-gitlab", "key": "agent-secret"}}
    assert _rendered_secret_refs(out, "agent-deployment.yaml", "agent")["TOOL_RESEARCH_GITLAB_SECRET"] == ref
    rendered = subprocess.run(
        [str(REPO / ".tools/bin/helm"), "template", "app", str(CHART), "-f", str(out), "--namespace", "ns",
         "--show-only", "templates/team-gateways.yaml"], capture_output=True, text=True, check=False)
    assert rendered.returncode == 0, rendered.stderr
    docs = {(d["kind"], d["metadata"]["name"]): d for d in yaml.safe_load_all(rendered.stdout) if d}
    gateway = docs["Deployment", "rag-gitlab-gateway"]["spec"]["template"]["spec"]["containers"][0]["env"]
    assert {"name": "GITLAB_GATEWAY_AGENT_SECRET", "valueFrom": ref} in gateway
    sources = [rule["from"] for rule in docs["NetworkPolicy", "rag-gitlab-gateway"]["spec"]["ingress"]]
    assert [{"podSelector": {"matchLabels": {"app": "rag-agent"}}}] in sources
    decisions = subprocess.run(["python3", str(MAPPER), "--bundle-decisions"], capture_output=True, text=True,
                               cwd=REPO, check=False)
    assert decisions.returncode == 0, decisions.stderr
    assert "SERVICEMONITOR_DEPLOY=0" in decisions.stdout.splitlines()


# --- The agent's start-up bound, checked before anything is deployed (ADR-0017 D2, D6) ---

def _tools_start_up(needed: int, stage: int, reserve: int) -> str:
    return (f"TOOL_RESEARCH_ENABLED=true needs REQUEST_DEADLINE_S above {needed}: the agent refuses to start unless "
            f"its stage budget ({stage} s) plus its answer reserve ({reserve} s) is strictly below the request "
            "deadline (ADR-0017 D2, D6), and REQUEST_DEADLINE_S stays below 300. Set REQUEST_DEADLINE_S, or set "
            "TOOL_RESEARCH_ENABLED=false")


# The Settings a tool's own timeout is made of. None of them is in the start-up rule: no wait
# of the stage outlasts the answer reserve at run time, whatever a tool's timeout is.
_TOOL_TIMEOUT_SETTINGS = {"zowe_mcp_timeout_s", "embed_timeout_s", "qdrant_timeout_s", "rerank_timeout_s",
                          "rerank_enabled"}

# Tools listed; the agent's Settings that differ from their defaults (by Setting name); the
# request deadline; whether the agent starts. The sums are written out, not computed.
_START_UP_TABLE = [
    # At the defaults the sum is 20 + 232 = 252 for every tool list, so 252 is refused and
    # anything above it starts.
    (("dataset_read",), {}, 240.0, False),
    (("dataset_read",), {}, 252.0, False),
    (("dataset_read",), {}, 252.5, True),
    (("dataset_read",), {}, 253.0, True),
    (("dataset_read",), {}, 267.0, True),
    (("dataset_read",), {}, 268.0, True),
    (("dataset_read",), {}, 270.0, True),
    (("dataset_read",), {}, 299.0, True),
    (("dataset_read",), {}, 0.0, False),
    ((), {}, 252.0, False),
    ((), {}, 253.0, True),
    ((), {}, 0.0, False),
    (("manuals_search",), {}, 240.0, False),
    (("manuals_search",), {}, 252.0, False),
    (("manuals_search",), {}, 253.0, True),
    (("manuals_search",), {}, 267.0, True),
    (("manuals_search",), {}, 268.0, True),
    (("manuals_search",), {}, 270.0, True),
    (("manuals_search",), {}, 299.0, True),
    (("manuals_search",), {}, 342.0, True),
    (("manuals_search",), {}, 343.0, True),
    (("manuals_search",), {}, 0.0, False),
    (("dataset_read", "manuals_search"), {}, 240.0, False),
    (("dataset_read", "manuals_search"), {}, 252.0, False),
    (("dataset_read", "manuals_search"), {}, 253.0, True),
    (("dataset_read", "manuals_search"), {}, 270.0, True),
    (("dataset_read", "manuals_search"), {}, 299.0, True),
    (("manuals_search", "dataset_read"), {}, 343.0, True),
    (("manuals_search", "dataset_read"), {}, 0.0, False),
    # No tool timeout is in the sum: a longer or shorter read or search leg, or rerank, moves
    # no verdict in either direction.
    (("dataset_read",), {"rerank_enabled": True}, 268.0, True),
    (("dataset_read",), {"zowe_mcp_timeout_s": 47.0}, 299.0, True),
    (("dataset_read",), {"zowe_mcp_timeout_s": 46.0}, 299.0, True),
    (("dataset_read",), {"zowe_mcp_timeout_s": 120.0}, 253.0, True),
    (("dataset_read",), {"zowe_mcp_timeout_s": 1.0}, 252.0, False),
    (("manuals_search",), {"rerank_enabled": True}, 253.0, True),
    (("manuals_search",), {"rerank_enabled": True}, 347.0, True),
    (("manuals_search",), {"rerank_enabled": True}, 348.0, True),
    (("manuals_search",), {"rerank_enabled": True, "rerank_timeout_s": 30.0}, 372.0, True),
    (("manuals_search",), {"rerank_enabled": True, "rerank_timeout_s": 30.0}, 252.0, False),
    (("manuals_search",), {"embed_timeout_s": 600.0, "qdrant_timeout_s": 600}, 253.0, True),
    (("manuals_search",), {"embed_timeout_s": 30.0, "qdrant_timeout_s": 10}, 299.0, True),
    (("manuals_search",), {"embed_timeout_s": 30.0, "qdrant_timeout_s": 10}, 292.0, True),
    (("manuals_search",), {"embed_timeout_s": 1.0, "qdrant_timeout_s": 1}, 252.0, False),
    # The stage budget and the answer reserve are the sum.
    (("manuals_search",), {"tool_research_stage_budget_s": 5.0, "embed_timeout_s": 20.0, "qdrant_timeout_s": 10},
     270.0, True),  # 5 + 232 = 237
    (("manuals_search",), {"tool_research_stage_budget_s": 5.0}, 237.0, False),
    (("manuals_search",), {"tool_research_stage_budget_s": 5.0}, 238.0, True),
    (("manuals_search",), {"tool_research_stage_budget_s": 120.0}, 299.0, False),  # 120 + 232 = 352
    (("manuals_search",), {"tool_research_stage_budget_s": 120.0}, 353.0, True),
    (("manuals_search",), {"tool_research_stage_budget_s": 120.0, "tool_research_answer_reserve_s": 178.0},
     299.0, True),  # 120 + 178 = 298
    (("manuals_search",), {"tool_research_stage_budget_s": 120.0, "tool_research_answer_reserve_s": 179.0},
     299.0, False),  # 299
    (("manuals_search",), {"tool_research_answer_reserve_s": 150.0}, 270.0, True),  # 20 + 150 = 170
    (("manuals_search",), {"tool_research_answer_reserve_s": 180.0}, 270.0, True),  # 200
    (("manuals_search",), {"tool_research_answer_reserve_s": 250.0}, 270.0, False),  # 270
    (("dataset_read",), {"tool_research_answer_reserve_s": 249.5}, 270.0, True),  # 269.5
    (("dataset_read",), {"tool_research_answer_reserve_s": 250.0}, 270.0, False),
    # The mode's own deadline, when set, is the one compared; the request deadline must still be set.
    (("manuals_search",), {"tool_research_answer_reserve_s": 180.0, "tool_research_deadline_s": 299.9}, 270.0, True),
    (("manuals_search",), {"tool_research_deadline_s": 252.0}, 299.0, False),
    (("manuals_search",), {"tool_research_deadline_s": 253.0}, 100.0, True),
    (("manuals_search",), {"tool_research_deadline_s": 253.0}, 0.0, False),
    (("dataset_read",), {"tool_research_deadline_s": 252.0}, 299.0, False),
    (("dataset_read",), {"tool_research_deadline_s": 267.0}, 299.0, True),
    (("dataset_read",), {"tool_research_deadline_s": 268.0}, 100.0, True),
    (("dataset_read",), {"tool_research_deadline_s": 268.0}, 0.0, False),
    (("dataset_read",), {"tool_research_deadline_s": 299.9, "tool_research_answer_reserve_s": 279.0}, 270.0, True),
    (("dataset_read",), {"tool_research_deadline_s": 299.9, "tool_research_answer_reserve_s": 279.9}, 270.0, False),
]


@pytest.mark.parametrize("tools,overrides,deadline,starts", _START_UP_TABLE,
                         ids=[str(i) for i in range(len(_START_UP_TABLE))])
def test_the_mappers_start_up_rule_is_the_agents(tools, overrides, deadline, starts):
    """The operator scripts run without the agent package, so they restate the agent's
    start-up rule for the mode. One table drives the agent's own Settings and the mapper's
    function: a configuration the agent refuses to start with is one the mapper refuses, and
    one the agent starts with is one the mapper accepts. The agent gets every Setting of a
    row; the mapper's rule takes the ones it reads, and the others are tool timeouts only."""
    from pydantic import ValidationError
    from scripts.airgap import model_config

    from mainframe_rag.config import Settings

    try:
        Settings(_env_file=None, tool_research_enabled=True, tool_research_tools=",".join(tools),
                 zowe_mcp_enabled=True, request_deadline_s=deadline, **overrides)
        agent_starts = True
    except ValidationError as exc:
        agent_starts = False
        assert "REQUEST_DEADLINE_S" in str(exc) or "TOOL_RESEARCH_DEADLINE_S" in str(exc)
    assert agent_starts is starts
    rule = {name: value for name, value in overrides.items() if name in model_config.TOOL_RESEARCH_RULE_SETTINGS}
    assert set(overrides) - set(rule) <= _TOOL_TIMEOUT_SETTINGS
    assert model_config.tool_research_starts(deadline, **rule) is starts


def test_the_mappers_start_up_numbers_are_the_agents_defaults():
    """The mapper's numbers are site tunables, read by Setting name with the agent's Settings
    defaults while no key is set, and the request deadline it assumes for an unset key is the
    chart's. It holds no tool timeout: the rule has none, and no copy of a default."""
    from scripts.airgap import model_config, tunables

    from mainframe_rag.config import Settings

    assert set(model_config.TOOL_RESEARCH_RULE_SETTINGS) == {
        "tool_research_stage_budget_s", "tool_research_answer_reserve_s", "tool_research_deadline_s"}
    assert not set(model_config.TOOL_RESEARCH_RULE_SETTINGS) & _TOOL_TIMEOUT_SETTINGS
    for name in model_config.TOOL_RESEARCH_RULE_SETTINGS:
        assert name.upper() in tunables.BY_NAME, name
        assert tunables.effective({})[name] == Settings.model_fields[name].default, name
    assert not hasattr(model_config, "TOOL_RESEARCH_AGENT_DEFAULTS")
    assert CHART_VALUES["requestDeadlineSeconds"] == model_config.REQUEST_DEADLINE_DEFAULT_S
    assert model_config.tool_research_needed_s() == 252
    assert model_config.tool_research_needed_s(tool_research_stage_budget_s=5.0) == 237
    with pytest.raises(TypeError):
        model_config.tool_research_needed_s(zowe_mcp_timeout_s=47.0)  # not a number of the rule


def _agent_settings(monkeypatch, agent_env, **override):
    """Settings as the agent pod builds them: every literal variable of the rendered container."""
    from mainframe_rag.config import Settings

    with monkeypatch.context() as scoped:
        for name, value in {**agent_env, **override}.items():
            if value is not None:
                scoped.setenv(name, value)
        return Settings(_env_file=None)


# TOOL_RESEARCH_TOOLS, REQUEST_DEADLINE_S, RERANK_ENABLED (None leaves a key unset: the chart
# default 270, rerank off); the seconds the agent needs below its deadline (the sum, the stage
# budget, the answer reserve); whether it starts. The tool list and rerank move no verdict.
_OPERATOR_START_UP = [
    ("dataset_read", None, None, (252, 20, 232), True),
    ("dataset_read", "299", None, (252, 20, 232), True),
    ("dataset_read", "268", None, (252, 20, 232), True),
    ("dataset_read", "267", None, (252, 20, 232), True),
    ("dataset_read", "253", None, (252, 20, 232), True),
    ("dataset_read", "252", None, (252, 20, 232), False),
    ("dataset_read", "240", None, (252, 20, 232), False),
    ("dataset_read", "120", None, (252, 20, 232), False),
    ("dataset_read", "0", None, (252, 20, 232), False),
    ("dataset_read", "268", "true", (252, 20, 232), True),
    ("", None, None, (252, 20, 232), True),
    ("", "253", None, (252, 20, 232), True),
    ("", "252", None, (252, 20, 232), False),
    ("", "0", None, (252, 20, 232), False),
    # The manuals search starts at the same deadlines as a read, alone or beside it, with
    # rerank on or off: one search may take 60 + 30 s (95 s with rerank), and that is cut at
    # the answer's reserved time at run time instead of being counted here.
    ("manuals_search", None, None, (252, 20, 232), True),
    ("manuals_search", "299", None, (252, 20, 232), True),
    ("manuals_search", "268", None, (252, 20, 232), True),
    ("manuals_search", "267", None, (252, 20, 232), True),
    ("manuals_search", "253", None, (252, 20, 232), True),
    ("manuals_search", "252", None, (252, 20, 232), False),
    ("manuals_search", "240", None, (252, 20, 232), False),
    ("manuals_search", "0", None, (252, 20, 232), False),
    ("dataset_read,manuals_search", None, None, (252, 20, 232), True),
    ("dataset_read,manuals_search", "299", None, (252, 20, 232), True),
    ("dataset_read,manuals_search", "252", None, (252, 20, 232), False),
    ("manuals_search", "299", "true", (252, 20, 232), True),
    ("manuals_search", "299", "yes", (252, 20, 232), True),
    ("manuals_search", "299", "on", (252, 20, 232), True),
    ("manuals_search", "252", "true", (252, 20, 232), False),
]


@pytest.mark.parametrize("tools,deadline,rerank,sums,starts", _OPERATOR_START_UP,
                         ids=[str(i) for i in range(len(_OPERATOR_START_UP))])
def test_a_selection_the_agent_would_not_start_with_is_refused_and_writes_nothing(
        monkeypatch, mapper_env, tmp_path, tools, deadline, rerank, sums, starts):
    """Operator keys -> release values -> chart -> the agent pod's own variables -> Settings:
    the mapper accepts a tool-research selection exactly when the agent would start with it,
    with the same number of seconds, and a refusal names the keys and writes no values."""
    from pydantic import ValidationError

    _zos_env(monkeypatch, tmp_path, REQUEST_DEADLINE_S=deadline, RERANK_ENABLED=rerank,
             TOOL_RESEARCH_PIPE_SECRET="tools-pipe")
    # What the agent pod would get: the release values of the same keys with the mode off,
    # plus the mode's block (the chart has no start-up rule of its own).
    wanted = {**mapped(mapper_env), "toolResearch": {
        "enabled": True, "tools": [name for name in tools.split(",") if name],
        "pipeSecret": {"secretName": "tools-pipe"}}}
    rendered = tmp_path / "wanted-values.yaml"
    rendered.write_text(yaml.safe_dump(wanted), encoding="utf-8")
    agent = _rendered_deployment_env(rendered, "agent-deployment.yaml", "agent")
    # None of the other numbers of the rule is set here, so none reaches the pod and the agent
    # uses its defaults.
    for name in ("TOOL_RESEARCH_STAGE_BUDGET_S", "TOOL_RESEARCH_ANSWER_RESERVE_S", "TOOL_RESEARCH_DEADLINE_S",
                 "ZOWE_MCP_TIMEOUT_S", "EMBED_TIMEOUT_S", "QDRANT_TIMEOUT_S", "RERANK_TIMEOUT_S"):
        assert name not in agent, name
    try:
        _agent_settings(monkeypatch, agent)
        agent_starts = True
    except ValidationError as exc:
        agent_starts = False
        assert "REQUEST_DEADLINE_S" in str(exc)
    assert agent_starts is starts
    relaxed = _agent_settings(monkeypatch, agent, REQUEST_DEADLINE_S="3600")
    assert (relaxed.tool_research_stage_budget_s, relaxed.tool_research_answer_reserve_s) == sums[1:]
    assert relaxed.tool_research_stage_budget_s + relaxed.tool_research_answer_reserve_s == sums[0]

    monkeypatch.setenv("TOOL_RESEARCH_ENABLED", "true")
    monkeypatch.setenv("TOOL_RESEARCH_TOOLS", tools)
    r, out = mapper_env()
    if starts:
        assert r.returncode == 0, r.stderr
        assert load_values(out) == wanted
    else:
        assert r.returncode != 0 and not out.exists()
        assert _tools_start_up(*sums) in r.stderr
        for value in ("zos-pipe", "zos-audit", "zos-read", "zos-bridge"):
            assert value not in r.stderr


def _mode_deadline_start_up(needed, stage, reserve) -> str:
    return (f"TOOL_RESEARCH_ENABLED=true needs TOOL_RESEARCH_DEADLINE_S above {needed}: the agent refuses to start "
            f"unless its stage budget ({stage} s) plus its answer reserve ({reserve} s) is strictly below the "
            "mode's own deadline (ADR-0017 D2, D6). Set TOOL_RESEARCH_DEADLINE_S, or set "
            "TOOL_RESEARCH_ENABLED=false")


def _sum_fits_no_deadline(needed, stage, reserve) -> str:
    """A sum of 299 or more: no deadline that can be set is above it, so the refusal names
    the two keys of the sum and never advises a deadline."""
    assert needed >= 299
    return ("TOOL_RESEARCH_ENABLED=true needs TOOL_RESEARCH_STAGE_BUDGET_S plus TOOL_RESEARCH_ANSWER_RESERVE_S below "
            f"299: the agent refuses to start unless its stage budget ({stage} s) plus its answer reserve "
            f"({reserve} s) is strictly below the operation deadline (ADR-0017 D2, D6), and no deadline above 299 "
            "can be set. Lower TOOL_RESEARCH_STAGE_BUDGET_S or TOOL_RESEARCH_ANSWER_RESERVE_S, or set "
            "TOOL_RESEARCH_ENABLED=false")


def test_with_the_paced_check_a_sum_no_deadline_clears_is_named_at_the_route():
    """With the paced-check record the highest deadline either key takes is the second below
    ROUTE_TIMEOUT_S, not 299, and the refusal of a sum that reaches it says so."""
    from scripts.airgap import model_config

    with pytest.raises(ValueError) as refused:
        model_config.tool_research_config({
            "TOOL_RESEARCH_ENABLED": "true", "TOOL_RESEARCH_TOOLS": "manuals_search", "OPENWEBUI_ENABLED": "false",
            "TOOL_RESEARCH_PIPE_SECRET": "tools-pipe", "TOOL_RESEARCH_AUDIT_SECRET": "tools-audit",
            "TOOL_RESEARCH_SPLUNK_PACED_CHECK": "true", "ROUTE_TIMEOUT_S": "600",
            "TOOL_RESEARCH_STAGE_BUDGET_S": "900"})
    assert str(refused.value) == _sum_fits_no_deadline(1132, 900, 232).replace("299", "599")


def test_no_deadline_key_takes_more_than_the_second_below_the_route_timeout():
    """The refusal of a sum no deadline can clear rests on this: 299 is the highest value of
    either deadline key, the request deadline's by its check and the mode's by its range."""
    from scripts.airgap import model_config, tunables

    highest = model_config.ROUTE_TIMEOUT_SECONDS - 1
    assert highest == 299 == tunables.BY_NAME["TOOL_RESEARCH_DEADLINE_S"].maximum
    assert model_config.request_overrides({"REQUEST_DEADLINE_S": str(highest)}) == {"requestDeadlineSeconds": highest}
    with pytest.raises(ValueError, match="REQUEST_DEADLINE_S must be 0 or below the 300 s route timeout"):
        model_config.request_overrides({"REQUEST_DEADLINE_S": str(highest + 1)})


def test_a_raised_route_timeout_carries_the_deadline_and_the_900_s_research_budget(monkeypatch, mapper_env):
    """ROUTE_TIMEOUT_S is the Route's timeout and the request deadline's bound: the second
    below it is accepted, with research mode's stage budget at its 900 s ceiling under it."""
    for key, value in {"ROUTE_TIMEOUT_S": "1000", "REQUEST_DEADLINE_S": "999",
                       "RESEARCH_MODE_ENABLED": "true", "RESEARCH_STAGE_BUDGET_S": "900"}.items():
        monkeypatch.setenv(key, value)
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    values = load_values(out)
    assert values["route"]["timeoutSeconds"] == 1000
    assert values["requestDeadlineSeconds"] == 999
    assert values["tunables"]["agent"]["RESEARCH_STAGE_BUDGET_S"] == 900
    # The agent starts with what the pod gets: the 900 s budget plus one search under 999 s.
    agent = _rendered_deployment_env(out, "agent-deployment.yaml", "agent")
    for key in ("ROUTE_TIMEOUT_S", "REQUEST_DEADLINE_S", "RESEARCH_MODE_ENABLED", "RESEARCH_STAGE_BUDGET_S"):
        monkeypatch.delenv(key)
    started = _agent_settings(monkeypatch, agent)
    assert (started.research_mode_enabled, started.request_deadline_s, started.research_stage_budget_s) == (
        True, 999.0, 900.0)
    # One second above the chart's deadline is the lowest route timeout with the deadline unset.
    from scripts.airgap import model_config

    assert model_config.request_overrides({"ROUTE_TIMEOUT_S": "271"}) == {}


_ROUTE_UNDER_CHART_DEADLINE = (
    "ROUTE_TIMEOUT_S must be above 270 while REQUEST_DEADLINE_S is unset: the agent gets the chart's 270 s "
    "request deadline, which must end before the route cut. Raise ROUTE_TIMEOUT_S, or set REQUEST_DEADLINE_S "
    "below it")
_MODE_DEADLINE_AT_ROUTE = (
    "TOOL_RESEARCH_DEADLINE_S must be below ROUTE_TIMEOUT_S: a tool-research turn's own deadline must end "
    "before the route cut (ADR-0017 D6). Lower TOOL_RESEARCH_DEADLINE_S, or raise ROUTE_TIMEOUT_S")


# One row per refusal of the chain, each at its boundary; the message names keys, never the text given.
@pytest.mark.parametrize(("env", "message"), [
    ({"ROUTE_TIMEOUT_S": "1000", "REQUEST_DEADLINE_S": "1000"},
     "REQUEST_DEADLINE_S must be 0 or below the 1000 s route timeout"),
    ({"ROUTE_TIMEOUT_S": "270"}, _ROUTE_UNDER_CHART_DEADLINE),
    ({"ROUTE_TIMEOUT_S": "250", "REQUEST_DEADLINE_S": "200", "TOOL_RESEARCH_DEADLINE_S": "250"},
     _MODE_DEADLINE_AT_ROUTE),
    ({"ROUTE_TIMEOUT_S": "100", "REQUEST_DEADLINE_S": "90", "REQUEST_QUEUE_WAIT_S": "100.5"},
     ("REQUEST_QUEUE_WAIT_S must not be above ROUTE_TIMEOUT_S: a request waiting for body bytes waits that long "
      "before its 503, which must come before the route cut. Lower REQUEST_QUEUE_WAIT_S, or raise ROUTE_TIMEOUT_S")),
    ({"ROUTE_TIMEOUT_S": "3601"}, "ROUTE_TIMEOUT_S must be an integer from 1 to 3600"),
], ids=["deadline-at-route", "route-at-chart-deadline", "mode-deadline-at-route", "queue-wait-above-route",
        "above-range"])
def test_a_wait_that_reaches_the_route_timeout_is_refused(env, message):
    from scripts.airgap import model_config

    with pytest.raises(ValueError) as exc:
        model_config.request_overrides(env)
    assert str(exc.value) == message


def test_a_research_budget_no_deadline_below_the_set_route_can_clear_names_the_route():
    """900 s plus one search with rerank (995 s) needs a 996 s deadline, which a 992 s route
    cannot hold: the refusal names ROUTE_TIMEOUT_S, not a deadline no key can take."""
    from scripts.airgap import model_config

    with pytest.raises(ValueError) as exc:
        model_config.require_research_mode_starts({
            "RESEARCH_MODE_ENABLED": "true", "RESEARCH_STAGE_BUDGET_S": "900", "RERANK_ENABLED": "true",
            "ROUTE_TIMEOUT_S": "992", "REQUEST_DEADLINE_S": "991"})
    assert str(exc.value) == (
        "RESEARCH_MODE_ENABLED=true needs ROUTE_TIMEOUT_S of at least 997: the agent refuses to start unless its "
        "research stage budget (900 s) plus the timeouts of one search (95 s) is strictly below the request "
        "deadline (ADR-0013 D4), and the request deadline stays below the route timeout. Raise ROUTE_TIMEOUT_S "
        "and REQUEST_DEADLINE_S, lower RESEARCH_STAGE_BUDGET_S, or set RESEARCH_MODE_ENABLED=false")


def test_tool_research_keeps_its_operation_deadline_below_300_under_a_raised_route():
    """ADR-0017 D6's interim rule outlives a raised route: with its own deadline unset a
    tool-research turn runs under the request deadline, which is refused from 300 s; its own
    deadline below 300 is the way to run it beside a longer request deadline."""
    from scripts.airgap import model_config

    raised = {"TOOL_RESEARCH_ENABLED": "true", "ROUTE_TIMEOUT_S": "1000", "REQUEST_DEADLINE_S": "300"}
    with pytest.raises(ValueError) as exc:
        model_config.tool_research_config(raised)
    assert str(exc.value) == (
        "TOOL_RESEARCH_ENABLED=true needs an operation deadline below 300: with TOOL_RESEARCH_DEADLINE_S unset a "
        "tool-research turn runs under REQUEST_DEADLINE_S, and an operation deadline of 300 s or more waits for the "
        "paced slow-model check and its own approval (ADR-0017 D6). Set TOOL_RESEARCH_DEADLINE_S, lower "
        "REQUEST_DEADLINE_S, or set TOOL_RESEARCH_ENABLED=false")
    assert model_config.tool_research_config({**raised, "TOOL_RESEARCH_DEADLINE_S": "299"}) == {
        "enabled": True, "tools": []}


_PACED = {"TOOL_RESEARCH_ENABLED": "true", "TOOL_RESEARCH_SPLUNK_PACED_CHECK": "true"}
_PACED_RANGE = "TOOL_RESEARCH_DEADLINE_S must be a number from 1 to 3599 with TOOL_RESEARCH_SPLUNK_PACED_CHECK=true"


# ADR-0017 D6 as decided 2026-12-10: with the paced check recorded the interim 300 s bound is
# lifted and the route timeout's own bound is the operation deadline's. One row per boundary.
@pytest.mark.parametrize(("env", "message"), [
    pytest.param({**_PACED, "ROUTE_TIMEOUT_S": "600", "REQUEST_DEADLINE_S": "599"}, None,
                 id="request deadline the second below the route"),
    pytest.param({**_PACED, "ROUTE_TIMEOUT_S": "600", "TOOL_RESEARCH_DEADLINE_S": "599.5"}, None,
                 id="mode deadline below the route"),
    pytest.param({**_PACED, "ROUTE_TIMEOUT_S": "600", "TOOL_RESEARCH_DEADLINE_S": "600"}, _MODE_DEADLINE_AT_ROUTE,
                 id="mode deadline at the route"),
    pytest.param({**_PACED, "TOOL_RESEARCH_DEADLINE_S": "300"}, _MODE_DEADLINE_AT_ROUTE,
                 id="mode deadline at the unset route"),
    pytest.param({**_PACED, "ROUTE_TIMEOUT_S": "3600", "TOOL_RESEARCH_DEADLINE_S": "3599.5"}, _PACED_RANGE,
                 id="mode deadline above its lifted range"),
    pytest.param({**_PACED, "TOOL_RESEARCH_SPLUNK_PACED_CHECK": "false", "ROUTE_TIMEOUT_S": "600",
                  "TOOL_RESEARCH_DEADLINE_S": "300"},
                 "TOOL_RESEARCH_DEADLINE_S must be a number from 1 to 299 without TOOL_RESEARCH_SPLUNK_PACED_CHECK=true "
                 "(1 to 3599 with it)",
                 id="without the paced check"),
])
def test_the_paced_check_lifts_the_interim_bound_to_the_route_timeout(env, message):
    from scripts.airgap import model_config

    def mapped_tool_research():
        model_config.request_overrides(env)
        return model_config.tool_research_config(env)

    if message is None:
        assert mapped_tool_research() == {"enabled": True, "tools": [], "splunk": {"pacedCheck": True}}
        return
    with pytest.raises(ValueError) as exc:
        mapped_tool_research()
    assert str(exc.value) == message


def test_the_paced_check_reaches_the_chart_with_the_mode_off(monkeypatch, mapper_env):
    """The ingest and generations renders switch tool research off but keep the operator's
    deadline keys: the paced-check record is written with the mode off, so the chart and the
    agent hold the same lifted range as the mapper."""
    for key, value in {"TOOL_RESEARCH_SPLUNK_PACED_CHECK": "true", "ROUTE_TIMEOUT_S": "600",
                       "TOOL_RESEARCH_DEADLINE_S": "450"}.items():
        monkeypatch.setenv(key, value)
    r, out = mapper_env()
    assert r.returncode == 0, r.stderr
    values = load_values(out)
    assert values["toolResearch"] == {"splunk": {"pacedCheck": True}}
    agent = _rendered_deployment_env(out, "agent-deployment.yaml", "agent")
    assert (agent["TOOL_RESEARCH_DEADLINE_S"], agent["TOOL_RESEARCH_SPLUNK_PACED_CHECK"]) == ("450", "true")
    for key in ("TOOL_RESEARCH_SPLUNK_PACED_CHECK", "ROUTE_TIMEOUT_S", "TOOL_RESEARCH_DEADLINE_S"):
        monkeypatch.delenv(key)
    assert _agent_settings(monkeypatch, agent).tool_research_deadline_s == 450.0


def _no_request_deadline(needed, stage, reserve) -> str:
    """REQUEST_DEADLINE_S=0 (no request deadline) beside a mode deadline the sum fits under:
    any request deadline above 0 starts, so the refusal does not ask for one above the sum."""
    return ("TOOL_RESEARCH_ENABLED=true needs REQUEST_DEADLINE_S above 0: the agent refuses to start with the mode "
            "on and no request deadline, whatever TOOL_RESEARCH_DEADLINE_S is (ADR-0017 D2, D6). Set "
            "REQUEST_DEADLINE_S, or set TOOL_RESEARCH_ENABLED=false")


# The rule's numbers as site tunables in the operator's environment; REQUEST_DEADLINE_S (None
# leaves the chart default 270); the seconds the agent then needs (the sum, the stage budget,
# the answer reserve); whether it starts; the refusal's sentence when it does not.
_KEYED_START_UP = [
    ({"TOOL_RESEARCH_ANSWER_RESERVE_S": "249"}, None, (269, 20, 249), True, None),
    ({"TOOL_RESEARCH_ANSWER_RESERVE_S": "250"}, None, (270, 20, 250), False, _tools_start_up),
    ({"TOOL_RESEARCH_STAGE_BUDGET_S": "37.5"}, None, (269.5, 37.5, 232), True, None),
    ({"TOOL_RESEARCH_STAGE_BUDGET_S": "38"}, None, (270, 38, 232), False, _tools_start_up),
    # Lower numbers start at a deadline the defaults refuse (252 needs more than 240).
    ({"TOOL_RESEARCH_ANSWER_RESERVE_S": "200"}, "240", (220, 20, 200), True, None),
    ({"TOOL_RESEARCH_STAGE_BUDGET_S": "5", "TOOL_RESEARCH_ANSWER_RESERVE_S": "100"}, "106", (105, 5, 100), True, None),
    ({"TOOL_RESEARCH_STAGE_BUDGET_S": "5", "TOOL_RESEARCH_ANSWER_RESERVE_S": "100"}, "105", (105, 5, 100), False,
     _tools_start_up),
    ({"TOOL_RESEARCH_STAGE_BUDGET_S": "120", "TOOL_RESEARCH_ANSWER_RESERVE_S": "178"}, "299", (298, 120, 178), True,
     None),
    ({"TOOL_RESEARCH_STAGE_BUDGET_S": "120", "TOOL_RESEARCH_ANSWER_RESERVE_S": "179"}, "299", (299, 120, 179), False,
     _sum_fits_no_deadline),
    # A sum a deadline can still clear names the deadline (299 clears 298.5); one no deadline
    # can clear names the sum's keys, at any deadline and with the mode's own deadline set.
    ({"TOOL_RESEARCH_STAGE_BUDGET_S": "120", "TOOL_RESEARCH_ANSWER_RESERVE_S": "178.5"}, None, (298.5, 120, 178.5),
     False, _tools_start_up),
    ({"TOOL_RESEARCH_STAGE_BUDGET_S": "120", "TOOL_RESEARCH_ANSWER_RESERVE_S": "178.5"}, "299", (298.5, 120, 178.5),
     True, None),
    ({"TOOL_RESEARCH_STAGE_BUDGET_S": "120", "TOOL_RESEARCH_ANSWER_RESERVE_S": "179"}, None, (299, 120, 179), False,
     _sum_fits_no_deadline),
    ({"TOOL_RESEARCH_STAGE_BUDGET_S": "120", "TOOL_RESEARCH_ANSWER_RESERVE_S": "299"}, None, (419, 120, 299), False,
     _sum_fits_no_deadline),
    ({"TOOL_RESEARCH_ANSWER_RESERVE_S": "279"}, "0", (299, 20, 279), False, _sum_fits_no_deadline),
    # The mode's own deadline, when set, is the one compared; the request deadline must still be set.
    ({"TOOL_RESEARCH_DEADLINE_S": "253"}, "100", (252, 20, 232), True, None),
    ({"TOOL_RESEARCH_DEADLINE_S": "252"}, "299", (252, 20, 232), False, _mode_deadline_start_up),
    ({"TOOL_RESEARCH_DEADLINE_S": "299", "TOOL_RESEARCH_ANSWER_RESERVE_S": "278"}, None, (298, 20, 278), True, None),
    ({"TOOL_RESEARCH_DEADLINE_S": "299", "TOOL_RESEARCH_ANSWER_RESERVE_S": "279"}, None, (299, 20, 279), False,
     _sum_fits_no_deadline),
    ({"TOOL_RESEARCH_DEADLINE_S": "299", "TOOL_RESEARCH_ANSWER_RESERVE_S": "278.5"}, None, (298.5, 20, 278.5), True,
     None),
    ({"TOOL_RESEARCH_DEADLINE_S": "298", "TOOL_RESEARCH_ANSWER_RESERVE_S": "278.5"}, None, (298.5, 20, 278.5), False,
     _mode_deadline_start_up),
    # No request deadline: with the mode's own deadline set, any request deadline above 0
    # starts; without it the request deadline is the one compared, so it must clear the sum.
    ({"TOOL_RESEARCH_DEADLINE_S": "253"}, "0", (252, 20, 232), False, _no_request_deadline),
    ({"TOOL_RESEARCH_DEADLINE_S": "253"}, "1", (252, 20, 232), True, None),
    ({"TOOL_RESEARCH_DEADLINE_S": "252"}, "0", (252, 20, 232), False, _no_request_deadline),
    ({}, "0", (252, 20, 232), False, _tools_start_up),
]


@pytest.mark.parametrize("keys,deadline,sums,starts,sentence", _KEYED_START_UP,
                         ids=[str(i) for i in range(len(_KEYED_START_UP))])
def test_the_start_up_rule_reads_the_keyed_numbers_the_agent_pod_will_hold(
        monkeypatch, mapper_env, tmp_path, keys, deadline, sums, starts, sentence):
    """Operator keys -> release values -> chart -> the agent pod's own variables -> Settings,
    with the rule's numbers set as site tunables: the mapper reads the values the pod will
    hold, accepts exactly when the agent would start with them, and its refusal shows the
    seconds in effect and writes no values."""
    from pydantic import ValidationError

    _zos_env(monkeypatch, tmp_path, REQUEST_DEADLINE_S=deadline, TOOL_RESEARCH_PIPE_SECRET="tools-pipe", **keys)
    wanted = {**mapped(mapper_env), "toolResearch": {
        "enabled": True, "tools": ["manuals_search"], "pipeSecret": {"secretName": "tools-pipe"}}}
    rendered = tmp_path / "wanted-values.yaml"
    rendered.write_text(yaml.safe_dump(wanted), encoding="utf-8")
    agent = _rendered_deployment_env(rendered, "agent-deployment.yaml", "agent")
    assert {name: agent[name] for name in keys} == keys  # the pod holds the operator's numbers

    def pod_settings(pod_env, **override):
        """Settings from the pod's variables alone: the operator's own environment is not the pod's."""
        with monkeypatch.context() as scoped:
            for name in (*keys, "REQUEST_DEADLINE_S"):
                scoped.delenv(name, raising=False)
            return _agent_settings(scoped, pod_env, **override)

    try:
        pod_settings(agent)
        agent_starts = True
    except ValidationError as exc:
        agent_starts = False
        assert "REQUEST_DEADLINE_S" in str(exc) or "TOOL_RESEARCH_DEADLINE_S" in str(exc)
    assert agent_starts is starts
    relaxed = pod_settings({name: value for name, value in agent.items() if name != "TOOL_RESEARCH_DEADLINE_S"},
                           REQUEST_DEADLINE_S="3600")
    assert (relaxed.tool_research_stage_budget_s, relaxed.tool_research_answer_reserve_s) == sums[1:]
    assert relaxed.tool_research_stage_budget_s + relaxed.tool_research_answer_reserve_s == sums[0]

    monkeypatch.setenv("TOOL_RESEARCH_ENABLED", "true")
    monkeypatch.setenv("TOOL_RESEARCH_TOOLS", "manuals_search")
    r, out = mapper_env()
    if starts:
        assert r.returncode == 0, r.stderr
        assert load_values(out) == wanted
    else:
        assert r.returncode != 0 and not out.exists()
        assert r.stderr == f"FAIL: {sentence(*sums)}\n"


# --- Research mode's start-up bound, checked before anything is deployed (ADR-0013 D4) ---

def _research_start_up(needed, stage, overrun) -> str:
    return (f"RESEARCH_MODE_ENABLED=true needs REQUEST_DEADLINE_S above {needed}: the agent refuses to start unless "
            f"its research stage budget ({stage} s) plus the timeouts of one search ({overrun} s) is strictly below "
            "the request deadline (ADR-0013 D4), and REQUEST_DEADLINE_S stays below 300. Set REQUEST_DEADLINE_S, or "
            "set RESEARCH_MODE_ENABLED=false")


# The operator's keys beside RESEARCH_MODE_ENABLED=true; REQUEST_DEADLINE_S (None leaves the
# chart default 270); the seconds the agent then needs below the deadline (the sum, the stage
# budget, one search's timeouts: 60 + 30, and 5 more with rerank on); whether it starts.
_RESEARCH_START_UP = [
    # The defaults: 30 + 90 = 120, so 120 is refused and 121 starts; the chart's 270 starts.
    ({}, None, (120, 30, 90), True),
    ({}, "299", (120, 30, 90), True),
    ({}, "121", (120, 30, 90), True),
    ({}, "120", (120, 30, 90), False),
    ({}, "90", (120, 30, 90), False),
    ({}, "0", (120, 30, 90), False),
    ({"RERANK_ENABLED": "true"}, "126", (125, 30, 95), True),
    ({"RERANK_ENABLED": "true"}, "125", (125, 30, 95), False),
    # The stage budget as a site tunable: the highest budget needs a deadline above 210, and
    # above 215 with rerank on. Every budget starts at the chart's 270.
    ({"RESEARCH_STAGE_BUDGET_S": "120"}, None, (210, 120, 90), True),
    ({"RESEARCH_STAGE_BUDGET_S": "120"}, "211", (210, 120, 90), True),
    ({"RESEARCH_STAGE_BUDGET_S": "120"}, "210", (210, 120, 90), False),
    ({"RESEARCH_STAGE_BUDGET_S": "120"}, "200", (210, 120, 90), False),
    ({"RESEARCH_STAGE_BUDGET_S": "120"}, "151", (210, 120, 90), False),
    ({"RESEARCH_STAGE_BUDGET_S": "120"}, "150", (210, 120, 90), False),
    ({"RESEARCH_STAGE_BUDGET_S": "120"}, "0", (210, 120, 90), False),
    ({"RESEARCH_STAGE_BUDGET_S": "120", "RERANK_ENABLED": "true"}, None, (215, 120, 95), True),
    ({"RESEARCH_STAGE_BUDGET_S": "120", "RERANK_ENABLED": "true"}, "216", (215, 120, 95), True),
    ({"RESEARCH_STAGE_BUDGET_S": "120", "RERANK_ENABLED": "true"}, "215", (215, 120, 95), False),
    ({"RESEARCH_STAGE_BUDGET_S": "120", "RERANK_ENABLED": "true"}, "211", (215, 120, 95), False),
    # Rerank counts as the mapper renders it into the pod: yes is on, any other word is off.
    ({"RESEARCH_STAGE_BUDGET_S": "120", "RERANK_ENABLED": "yes"}, "215", (215, 120, 95), False),
    ({"RESEARCH_STAGE_BUDGET_S": "120", "RERANK_ENABLED": "on"}, "211", (210, 120, 90), True),
    ({"RESEARCH_STAGE_BUDGET_S": "120", "RERANK_ENABLED": "false"}, "211", (210, 120, 90), True),
    # A lower or a fractional budget starts at a deadline the default refuses.
    ({"RESEARCH_STAGE_BUDGET_S": "1"}, "92", (91, 1, 90), True),
    ({"RESEARCH_STAGE_BUDGET_S": "1"}, "91", (91, 1, 90), False),
    ({"RESEARCH_STAGE_BUDGET_S": "1.5"}, "92", (91.5, 1.5, 90), True),
    ({"RESEARCH_STAGE_BUDGET_S": "1.5"}, "91", (91.5, 1.5, 90), False),
    ({"RESEARCH_STAGE_BUDGET_S": "29.5", "RERANK_ENABLED": "true"}, "125", (124.5, 29.5, 95), True),
    ({"RESEARCH_STAGE_BUDGET_S": "29.5", "RERANK_ENABLED": "true"}, "124", (124.5, 29.5, 95), False),
    # EMBED_TIMEOUT_S is the ingest Job's key: the agent pod keeps its own 60 s, so it moves
    # no verdict in either direction.
    ({"RESEARCH_STAGE_BUDGET_S": "120", "EMBED_TIMEOUT_S": "600"}, "211", (210, 120, 90), True),
    ({"RESEARCH_STAGE_BUDGET_S": "120", "EMBED_TIMEOUT_S": "10"}, "210", (210, 120, 90), False),
]


@pytest.mark.parametrize("keys,deadline,sums,starts", _RESEARCH_START_UP,
                         ids=[str(i) for i in range(len(_RESEARCH_START_UP))])
def test_a_research_mode_selection_is_refused_exactly_when_the_agent_would_not_start_with_it(
        monkeypatch, mapper_env, tmp_path, keys, deadline, sums, starts):
    """Operator keys -> release values -> chart -> the agent pod's own variables -> Settings:
    validate's check and the mapper accept a research-mode selection exactly when the agent
    would start with it, read the stage budget and rerank as the pod will hold them, and a
    refusal shows the seconds in effect and writes no values."""
    from pydantic import ValidationError
    from scripts.airgap import model_config

    for name, value in {**keys, "REQUEST_DEADLINE_S": deadline}.items():
        if value is not None:
            monkeypatch.setenv(name, value)
    # What the agent pod would get: the release values of the same keys with the mode off,
    # plus the mode's switch (the chart has no start-up rule of its own).
    wanted = mapped(mapper_env)
    wanted["models"]["reasoning"]["researchModeEnabled"] = True
    rendered = tmp_path / "wanted-values.yaml"
    rendered.write_text(yaml.safe_dump(wanted), encoding="utf-8")
    agent = _rendered_deployment_env(rendered, "agent-deployment.yaml", "agent")
    assert agent["RESEARCH_MODE_ENABLED"] == "true"
    # The pod holds the operator's stage budget when the key is set, and none of one search's
    # timeouts: the agent uses its defaults for those, whatever EMBED_TIMEOUT_S says.
    assert agent.get("RESEARCH_STAGE_BUDGET_S") == keys.get("RESEARCH_STAGE_BUDGET_S")
    for name in ("EMBED_TIMEOUT_S", "QDRANT_TIMEOUT_S", "RERANK_TIMEOUT_S"):
        assert name not in agent, name

    def pod_settings(**override):
        """Settings from the pod's variables alone: the operator's own environment is not the pod's."""
        with monkeypatch.context() as scoped:
            for name in (*keys, "REQUEST_DEADLINE_S"):
                scoped.delenv(name, raising=False)
            return _agent_settings(scoped, agent, **override)

    try:
        pod_settings()
        agent_starts = True
    except ValidationError as exc:
        agent_starts = False
        assert "REQUEST_DEADLINE_S" in str(exc)
    assert agent_starts is starts
    relaxed = pod_settings(REQUEST_DEADLINE_S="3600")
    assert (relaxed.research_stage_budget_s, relaxed.research_search_overrun_s()) == sums[1:]
    assert relaxed.research_stage_budget_s + relaxed.research_search_overrun_s() == sums[0]

    monkeypatch.setenv("RESEARCH_MODE_ENABLED", "true")
    r, out = mapper_env()
    if starts:
        model_config.require_research_mode_starts(os.environ)  # validate's check, same environment
        assert r.returncode == 0, r.stderr
        assert load_values(out) == wanted
    else:
        with pytest.raises(ValueError) as refused:
            model_config.require_research_mode_starts(os.environ)
        assert str(refused.value) == _research_start_up(*sums)
        assert r.returncode != 0 and not out.exists()
        assert r.stderr == f"FAIL: {_research_start_up(*sums)}\n"


@pytest.mark.parametrize("mode", [None, "", "false", "0", "no"])
def test_research_mode_off_checks_no_start_up_bound(monkeypatch, mapper_env, mode):
    """With the mode off the agent starts whatever the stage budget and the deadline are, so
    numbers that would break the rule are accepted and the budget still reaches the pod."""
    from scripts.airgap import model_config

    for name, value in {"RESEARCH_MODE_ENABLED": mode, "RESEARCH_STAGE_BUDGET_S": "120", "REQUEST_DEADLINE_S": "100",
                        "RERANK_ENABLED": "true"}.items():
        if value is not None:
            monkeypatch.setenv(name, value)
    model_config.require_research_mode_starts(os.environ)
    values = mapped(mapper_env)
    assert values["tunables"] == {"agent": {"RESEARCH_STAGE_BUDGET_S": 120}}
    assert values["requestDeadlineSeconds"] == 100
    assert values["models"]["reasoning"].get("researchModeEnabled") in (None, False)


def test_the_research_start_up_rule_is_the_agents_over_every_budget_deadline_and_rerank():
    """The restated rule against the agent's own Settings over a grid: every budget of the
    operator range's ends and middle, each deadline around its bound with rerank off and on,
    and no deadline. The timeouts of one search are the agent's defaults by Setting name."""
    from pydantic import ValidationError
    from scripts.airgap import model_config, tunables

    from mainframe_rag.config import Settings

    assert set(model_config.RESEARCH_SEARCH_TIMEOUTS_S) == {"embed_timeout_s", "qdrant_timeout_s", "rerank_timeout_s"}
    for name, seconds in model_config.RESEARCH_SEARCH_TIMEOUTS_S.items():
        assert seconds == Settings.model_fields[name].default, name
        assert name.upper() not in tunables.BY_NAME, name
    plain = Settings(_env_file=None)
    assert model_config.research_search_overrun_s(False) == plain.research_search_overrun_s() == 90
    assert model_config.research_search_overrun_s(True) == Settings(
        _env_file=None, rerank_enabled=True).research_search_overrun_s() == 95
    entry = tunables.BY_NAME["RESEARCH_STAGE_BUDGET_S"]
    budgets = (entry.minimum, 1.5, 29.5, entry.default, 30.5, 60, 119.5, entry.maximum)
    rows = mismatches = accepted = 0
    for budget in budgets:
        for rerank in (False, True):
            bound = budget + (95 if rerank else 90)
            for deadline in (0, 1, bound - 1, bound - 0.5, bound, bound + 0.5, bound + 1, 270, 299, 3600):
                try:
                    Settings(_env_file=None, research_mode_enabled=True, research_stage_budget_s=budget,
                             rerank_enabled=rerank, request_deadline_s=deadline)
                    agent_starts = True
                except ValidationError:
                    agent_starts = False
                assert agent_starts is (deadline > bound), (budget, rerank, deadline)
                rows += 1
                accepted += agent_starts
                mismatches += model_config.research_mode_starts(deadline, budget, rerank) is not agent_starts
    assert (rows, mismatches) == (160, 0) and 0 < accepted < rows
