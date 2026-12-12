"""First-party Helm render contracts: independent expected behavior for the agent,
OAuth/Route, OpenObserve, collector, ServiceMonitor and explicit ingest profiles.
Operator-to-render round trips live in test_map_values and the airgap suites.
"""
import hashlib
import json
import os
import re
from pathlib import Path

import pytest
import yaml

from tests.helpers_helm import (
    CHART,
    FAKE_CA,
    IMAGE_SHA,
    REPO,
    _helm_template_with_values,
    base_values,
    container_map,
    env_map,
    ingest_env_map,
    merge_values,
    run,
    run_new_job_only,
    run_new_template,
    set_path,
)

FEEDBACK_ON = {"feedback": {"enabled": True, "secretName": "fb-secret"}}


def test_base_contract_with_independent_controls():
    """Agent defaults, types, probes and read-only credentials."""
    new = run_new_template({})
    new_dep = new["Deployment", "rag-agent"]
    new_svc = new["Service", "rag-agent"]
    assert new_dep["spec"]["replicas"] == 3
    assert new_dep["metadata"]["namespace"] == "ns"
    assert new_svc["metadata"]["namespace"] == "ns"
    agent = container_map(new_dep)["agent"]
    assert agent["image"] == f"reg.internal/qdrant-pdf-rag-agent:{IMAGE_SHA}"
    assert agent["imagePullPolicy"] == "IfNotPresent"
    assert new_svc["spec"]["type"] == "ClusterIP"
    assert new_svc["spec"]["selector"] == {"app": "rag-agent"}
    assert new_svc["spec"]["ports"] == [{"name": "http", "port": 8080, "targetPort": "http"}]
    assert agent["readinessProbe"]["httpGet"] == {"path": "/healthz", "port": "http"}
    assert agent["livenessProbe"] == {
        "httpGet": {"path": "/livez", "port": "http"},
        "initialDelaySeconds": 5, "periodSeconds": 20, "timeoutSeconds": 3, "failureThreshold": 3}
    assert agent["readinessProbe"] == {
        "httpGet": {"path": "/healthz", "port": "http"}, "initialDelaySeconds": 5, "periodSeconds": 10}
    assert "startupProbe" not in agent
    assert agent["resources"]["requests"] == {"cpu": "250m", "memory": "512Mi"}
    assert agent["resources"]["limits"] == {"cpu": "2", "memory": "2Gi"}
    new_env = env_map(new_dep)
    expected_scalars = {
        "QDRANT_URL": "http://qdrant:6333",
        "EMBED_BASE_URL": "http://vllm:8000/v1",
        "EMBED_MODEL": "embed-model",
        "DENSE_DIM": "768",
        "EMBED_MODEL_REVISION": "rev-1",
        "LLM_BASE_URL": "",
        "LLM_MODEL_REASONING": "",
        "OTEL_EXPORTER_OTLP_ENDPOINT": "http://openobserve:5080/api/default",
        "IMAGE_SHA": IMAGE_SHA,
        "OTEL_DEPLOYMENT_ENVIRONMENT": "",
        "METRICS_ENABLED": "false",
        "CHAT_CONDENSE_ENABLED": "false",
        "RERANK_ENABLED": "false",
        "RERANK_BASE_URL": "",
        "RERANK_MODEL": "BAAI/bge-reranker-v2-m3",
        "RERANK_ENDPOINT_ORDER": "score_first",
        "LLM_REASONING_EFFORT_SIMPLE": "medium",  # chart default
        "LLM_REASONING_EFFORT_COMPLEX": "medium",
        "REQUEST_DEADLINE_S": "270",  # chart default
        "REQUEST_MAX_CONCURRENT": "4",
        "REQUEST_QUEUE_MAX": "4",
        "REQUEST_QUEUE_WAIT_S": "30",
        "REQUEST_MAX_BODY_BYTES": "25165824",  # chart default
        "REQUEST_BODY_BUDGET_BYTES": "134217728",
        "MALLOC_ARENA_MAX": "2",
        "MALLOC_TRIM_THRESHOLD_": "131072",
        "MALLOC_MMAP_THRESHOLD_": "131072",
    }
    assert {key: env["value"] for key, env in new_env.items() if "value" in env} == expected_scalars
    assert set(new_env) == set(expected_scalars) | {"QDRANT_API_KEY", "OTEL_EXPORTER_OTLP_HEADERS"}
    assert new_env["QDRANT_URL"]["value"] == "http://qdrant:6333"
    assert new_env["QDRANT_API_KEY"]["valueFrom"]["secretKeyRef"] == {
        "key": "read-only-api-key",
        "name": "qdrant-apikey",
    }
    assert new_env["DENSE_DIM"]["value"] == "768" and isinstance(new_env["DENSE_DIM"]["value"], str)
    assert new_env["METRICS_ENABLED"]["value"] == "false"
    assert "UI_ENABLED" not in new_env  # the console switch is retired (ADR-0018)
    assert new_env["RERANK_ENABLED"]["value"] == "false"
    assert new_env["RERANK_ENDPOINT_ORDER"]["value"] == "score_first"
    assert "OTEL_SERVICE_NAME" not in new_env
    assert "LLM_API_KEY" not in new_env
    assert new_dep["spec"]["template"]["spec"]["imagePullSecrets"] == []
    assert "serviceAccountName" not in new_dep["spec"]["template"]["spec"]
    raw = _helm_template_with_values(base_values())
    assert raw.returncode == 0, raw.stderr
    assert "helm.sh/hook" not in raw.stdout
    assert "kind: StatefulSet" not in raw.stdout
    # Ingest is operator-owned: the default release renders no Job.
    assert ("Job", "ingest") not in new
    assert "kind: Job" not in raw.stdout

def test_gateway_keys_contract():
    new = run_new_template({"gateway": {"apiKeySecretName": "gw-keys"}})
    new_env = env_map(new["Deployment", "rag-agent"])
    for name, key in (
        ("LLM_API_KEY", "llm-api-key"),
        ("EMBED_API_KEY", "embed-api-key"),
        ("RERANK_API_KEY", "rerank-api-key"),
    ):
        assert new_env[name]["valueFrom"]["secretKeyRef"] == {"key": key, "name": "gw-keys"}

def test_pull_secret_and_service_name_and_tracing_off():
    new = run_new_template(
        {
            "pullSecret": {"name": "ghcr-pull"},
            "tracing": {"enabled": False, "endpoint": "", "serviceName": "my-rag-prod"},
        }
    )
    new_dep = new["Deployment", "rag-agent"]
    assert new_dep["spec"]["template"]["spec"]["imagePullSecrets"] == [{"name": "ghcr-pull"}]
    assert env_map(new_dep)["OTEL_SERVICE_NAME"]["value"] == "my-rag-prod"
    assert env_map(new_dep)["OTEL_EXPORTER_OTLP_ENDPOINT"].get("value") in (None, "")
    assert not [k for k in new if "openobserve" in k[1] or "otelcol" in k[1]]

def test_nondefault_namespace_registry_and_rerank():
    sha = "b" * 40
    new = run_new_template(
        {
            "_namespace": "custom-ns",
            "images": {
                "agent": {"repository": "other.example/rr/qdrant-pdf-rag-agent", "tag": sha}
            },
            "models": {
                "rerank": {
                    "enabled": True,
                    "baseUrl": "http://rerank:8002/v1",
                    "model": "my-reranker",
                    "endpointOrder": "rerank_first",
                }
            },
        }
    )
    assert new["Deployment", "rag-agent"]["metadata"]["namespace"] == "custom-ns"
    new_agent = container_map(new["Deployment", "rag-agent"])["agent"]
    assert new_agent["image"] == f"other.example/rr/qdrant-pdf-rag-agent:{sha}"
    expected = {
        "RERANK_ENABLED": "true",
        "RERANK_BASE_URL": "http://rerank:8002/v1",
        "RERANK_MODEL": "my-reranker",
        "RERANK_ENDPOINT_ORDER": "rerank_first",
    }
    for key, value in expected.items():
        assert env_map(new["Deployment", "rag-agent"])[key]["value"] == value

def test_servicemonitor_contract():
    new = run_new_template({"metrics": {"enabled": True}})
    key = ("ServiceMonitor", "rag-agent")
    assert key in new
    assert new[key]["spec"]["selector"] == {"matchLabels": {"app": "rag-agent"}}
    assert new[key]["spec"]["endpoints"] == [
        {"port": "http", "path": "/metrics", "interval": "30s", "scrapeTimeout": "10s"}
    ]
    assert env_map(new["Deployment", "rag-agent"])["METRICS_ENABLED"]["value"] == "true"
    off = run_new_template({})
    assert ("ServiceMonitor", "rag-agent") not in off

def test_ingest_job_contract_normal():
    new = run_new_job_only({"ingest": {"corpusPVC": "corpus-pvc"}})
    new_job = new["Job", "ingest"]
    new_c = next(c for c in new_job['spec']['template']['spec']['containers'] if c['name'] == 'ingest')
    assert new_c["image"] == f"reg.internal/qdrant-pdf-rag-ingest:{IMAGE_SHA}"
    assert new_c["args"] == ["--src", "/corpus", "--progress", "/work/inventory.jsonl"]
    assert new_c["resources"] == {
        "requests": {"cpu": "4", "memory": "8Gi"},
        "limits": {"cpu": "16", "memory": "32Gi"},
    }
    assert new_c["volumeMounts"] == [
        {"name": "tmp", "mountPath": "/tmp"},
        {"name": "corpus", "mountPath": "/corpus", "readOnly": True},
        {"name": "work", "mountPath": "/work"},
    ]
    new_env = ingest_env_map(new_job)
    expected_scalars = {
        "QDRANT_URL": "http://qdrant:6333",
        "QDRANT_COLLECTION": "mainframe_manuals",
        "QDRANT_SHARD_NUMBER": "6",
        "QDRANT_REPLICATION_FACTOR": "3",
        "QDRANT_WRITE_CONSISTENCY_FACTOR": "2",
        "EMBED_BASE_URL": "http://vllm:8000/v1",
        "EMBED_MODEL": "embed-model",
        "DENSE_DIM": "768",
        "EMBED_MODEL_REVISION": "rev-1",
        "IMAGE_SHA": IMAGE_SHA,
        "OTEL_EXPORTER_OTLP_ENDPOINT": "http://openobserve:5080/api/default",
        "OTEL_SERVICE_NAME": "mainframe-rag-ingest",
        "OTEL_DEPLOYMENT_ENVIRONMENT": "",
        "INGEST_WORKERS": "4",
        "INGEST_PARSE_TMP_DIR": "/work/parse-tmp",
        "CONTEXTUAL_EMBED_ENABLED": "false",
        "CONTEXT_LLM_BASE_URL": "",
        "CONTEXT_LLM_MODEL": "",
    }
    assert {key: env["value"] for key, env in new_env.items() if "value" in env} == expected_scalars
    assert set(new_env) == set(expected_scalars) | {"QDRANT_API_KEY", "OTEL_EXPORTER_OTLP_HEADERS"}
    assert new_env["QDRANT_API_KEY"]["valueFrom"]["secretKeyRef"] == {
        "name": "qdrant-apikey",
        "key": "api-key",
    }
    assert new_env["QDRANT_COLLECTION"]["value"] == "mainframe_manuals"
    assert new_env["QDRANT_SHARD_NUMBER"]["value"] == "6"
    # The Job never renders the retired in-place publish switch.
    assert "INGEST_ALIAS_PUBLISH" not in new_env
    assert new_env["INGEST_WORKERS"]["value"] == "4"
    assert new_env["OTEL_SERVICE_NAME"]["value"] == "mainframe-rag-ingest"
    assert "EMBED_API_KEY" not in new_env
    vols = {v["name"]: v for v in new_job["spec"]["template"]["spec"]["volumes"]}
    assert vols["corpus"] == {
        "name": "corpus",
        "persistentVolumeClaim": {"claimName": "corpus-pvc", "readOnly": True},
    }
    assert vols["work"] == {"name": "work", "persistentVolumeClaim": {"claimName": "ingest-work"}}


def test_ingest_job_private_parse_copies_resolve_under_the_work_mount():
    """The sized `ingest-work` PVC, never the node-ephemeral `/tmp` emptyDir or the
    read-only corpus mount."""
    from pathlib import PurePosixPath

    job = run_new_job_only({"ingest": {"corpusPVC": "corpus-pvc"}})["Job", "ingest"]
    pod = job["spec"]["template"]["spec"]
    container = next(c for c in pod["containers"] if c["name"] == "ingest")
    target = PurePosixPath(ingest_env_map(job)["INGEST_PARSE_TMP_DIR"]["value"])
    mounts = {m["mountPath"]: m for m in container["volumeMounts"]}
    owner = max(
        (PurePosixPath(p) for p in mounts if target.is_relative_to(PurePosixPath(p))),
        key=lambda p: len(p.parts),
    )
    mount = mounts[str(owner)]
    assert target.is_absolute() and target != owner  # a subdirectory, not the mount root
    assert mount["name"] == "work" and not mount.get("readOnly")
    volume = next(v for v in pod["volumes"] if v["name"] == "work")
    assert volume["persistentVolumeClaim"]["claimName"] == "ingest-work"


def test_ingest_job_contract_maintenance_with_tricky_revision():
    tricky = "SA22-7777-01@vendor|product with spaces|v1|abc123 & more"
    new = run_new_job_only(
        {
            "ingest": {
                "corpusPVC": "corpus-pvc",
                "reingest": True,
                "retireDocs": ["SA22-0000-00", tricky],
            },
            "gateway": {"apiKeySecretName": "gw-keys", "caConfigMapName": "gw-ca"},
            "pullSecret": {"name": "ghcr-pull"},
        }
    )
    new_args = next(
        c
        for c in new["Job", "ingest"]["spec"]["template"]["spec"]["containers"]
        if c["name"] == "ingest"
    )["args"]
    expected = [
        "--src",
        "/corpus",
        "--progress",
        "/work/inventory.jsonl",
        "--reingest",
        "--retire-doc",
        "SA22-0000-00",
        "--retire-doc",
        tricky,
    ]
    assert new_args == expected
    for docs in (new,):
        env = ingest_env_map(docs["Job", "ingest"])
        assert "INGEST_ALIAS_PUBLISH" not in env
        assert env["EMBED_API_KEY"]["valueFrom"]["secretKeyRef"] == {
            "name": "gw-keys",
            "key": "embed-api-key",
        }
        assert env["CONTEXT_LLM_API_KEY"]["valueFrom"]["secretKeyRef"] == {
            "name": "gw-keys",
            "key": "context-llm-api-key",
        }
        assert "LLM_API_KEY" not in env and "RERANK_API_KEY" not in env
        assert env["SSL_CERT_FILE"]["value"] == "/etc/gateway-ca/ca-bundle.crt"

def test_rerank_enabled_without_base_url_falls_back():
    """HttpReranker falls back to the embedding URL (retrieve/rerank.py), so the chart
    must render an empty RERANK_BASE_URL, not reject it."""
    new = run_new_template({'models': {'rerank': {'enabled': True, 'baseUrl': '', 'model': 'my-reranker'}}})
    for docs in (new,):
        env = env_map(docs["Deployment", "rag-agent"])
        assert env["RERANK_ENABLED"]["value"] == "true"
        assert env["RERANK_BASE_URL"].get("value") in (None, "")

@pytest.mark.parametrize("authorize", [False, True])
def test_ingest_job_renders_authorize_from_catalog_only_when_set(authorize):
    """`--authorize-from-catalog` renders after the retirements."""
    ingest = {"corpusPVC": "corpus-pvc", "retireDocs": ["SA22-0000-00@ibm|zos|2.5|abc"]}
    if authorize:
        ingest["authorizeFromCatalog"] = True
    new = run_new_job_only(
        {
            "ingest": ingest,
            "gateway": {"apiKeySecretName": "gw-keys", "caConfigMapName": "gw-ca"},
            "pullSecret": {"name": "ghcr-pull"},
        }
    )
    args = next(
        c
        for c in new["Job", "ingest"]["spec"]["template"]["spec"]["containers"]
        if c["name"] == "ingest"
    )["args"]
    tail = ["--retire-doc", "SA22-0000-00@ibm|zos|2.5|abc"]
    assert args[-3:] == [*tail, "--authorize-from-catalog"] if authorize else args[-2:] == tail
    assert ("--authorize-from-catalog" in args) is authorize


def test_authorize_from_catalog_without_retire_docs_is_refused_at_render():
    """Refused by both schema and template, so a hand-written values file cannot render it."""
    values = base_values()
    values["ingest"].update({"enabled": True, "corpusPVC": "c", "authorizeFromCatalog": True})
    r = _helm_template_with_values(values)
    assert r.returncode != 0
    assert "authorizeFromCatalog" in r.stderr or "retireDocs" in r.stderr


def test_schema_rejects_invalid_selected_configuration():
    cases = [
        ({"models": {"embedding": {"dimension": 0}}}, "dimension"),
        ({"models": {"embedding": {"revision": "   "}}}, "revision"),
        ({"images": {"agent": {"tag": "HEAD"}}}, "tag"),
        ({"images": {"ingest": {"tag": "latest"}}}, "ingest"),
        ({"images": {"agent": {"digest": "sha256:abc"}}}, "digest"),
        ({"images": {"openobserve": {"digest": "v1.1.2"}}}, "digest"),
        ({"gateway": {"apiKeySecretName": "Bad_Name!"}}, "apiKeySecretName"),
        ({"models": {"rerank": {"endpointOrder": "nope"}}}, "endpointOrder"),
        ({"metrics": {"enabled": "false"}}, "metrics"),
        ({"models": {"reasoning": {"model": "foo", "baseUrl": ""}}}, "reasoning"),
        ({"route": {"enabled": True, "destinationCA": ""}}, "destinationCA"),
        ({"route": {"enabled": True, "timeoutSeconds": 0}}, "timeoutSeconds"),
        ({"storage": {"className": "nfs-client"}}, "storage"),
        ({"ingest": {"enabled": True, "corpusPVC": ""}}, "corpusPVC"),
        # The retired in-place switch is refused, not silently ignored.
        ({"ingest": {"aliasPublish": False}}, "aliasPublish"),
        ({"ingest": {"retireDocs": ['bad"quote']}}, "retireDocs"),
        ({"ingest": {"workers": 0}}, "workers"),
        ({"ingest": {"collectionPolicy": {"shardNumber": 0}}}, "shardNumber"),
        ({"tracing": {"endpoint": "oo:4318"}}, "endpoint"),
        ({"tracing": {"backend": "jaeger"}}, "backend"),
        ({"tracing": {"jaeger": {"enabled": False}}}, "jaeger"),
        ({"images": {"jaeger": {"repository": "x", "tag": "v1"}}}, "jaeger"),
        ({"metrics": {"collector": {"enabled": "false"}}}, "enabled"),
        # The retired console Route and its sidecar (ADR-0018) are refused, not ignored.
        ({"route": {"enabled": True}}, "enabled"),
        ({"route": {"enabled": False}}, "enabled"),
        ({"images": {"oauthProxy": {"repository": "x", "tag": "v1"}}}, "oauthProxy"),
    ]
    for mutate, needle in cases:
        values = base_values()
        values["ingest"]["corpusPVC"] = "c"  # a valid default; the case may override it
        r = _helm_template_with_values(merge_values(values, mutate))
        assert r.returncode != 0, f"schema accepted invalid {needle}"
        assert needle.split(".")[-1] in r.stderr or "schema" in r.stderr.lower()

def test_chart_shape_no_qdrant_no_hook_no_secret_values():
    names = sorted(p.name for p in (CHART / "templates").glob("*.yaml"))
    text = "".join((CHART / "templates" / n).read_text() for n in names)
    # The only StatefulSet the chart owns is the feedback service;
    # Qdrant's is the vendored chart's.
    stateful = [n for n in names if "kind: StatefulSet" in (CHART / "templates" / n).read_text()]
    assert stateful == ["feedback-statefulset.yaml"]
    assert "helm.sh/hook" not in text
    assert "qdrant" in text.lower()
    schema_text = (CHART / "values.schema.json").read_text()
    assert "read-only-api-key" not in schema_text
    values_text = (CHART / "values.yaml").read_text()
    assert "sk-" not in values_text
    assert (
        "registry.example" not in text
        or "registry.example.internal" in (CHART / "values.yaml").read_text()
    )
    assert "ghcr.io" not in text

def test_numeric_looking_release_sha_remains_an_exact_env_string():
    sha = "0" * 40
    images = {"agent": {"tag": sha}, "ingest": {"tag": sha}}
    agent = run_new_template({"images": images})["Deployment", "rag-agent"]
    job = run_new_job_only({"images": images, "ingest": {"corpusPVC": "corpus"}})["Job", "ingest"]
    assert env_map(agent)["IMAGE_SHA"]["value"] == sha
    assert env_map(job, "ingest")["IMAGE_SHA"]["value"] == sha

def test_chart_preserves_positive_operator_dimension_and_worker_range():
    rendered = run_new_template(
        {
            "models": {"embedding": {"dimension": 8192}},
            "ingest": {"enabled": True, "corpusPVC": "corpus", "workers": 64},
        }
    )
    agent_env = env_map(rendered["Deployment", "rag-agent"])
    assert agent_env["DENSE_DIM"]["value"] == "8192"
    assert ingest_env_map(rendered["Job", "ingest"])["INGEST_WORKERS"]["value"] == "64"


@pytest.mark.parametrize("field,value,environment", [
    ("maxModelLen", 131072, "LLM_MAX_MODEL_LEN"),
    ("maxModelLen", 1048576, "LLM_MAX_MODEL_LEN"),  # the ceiling
    ("thinkingReserveTokensSimple", 0, "LLM_THINKING_RESERVE_TOKENS_SIMPLE"),
    ("reasoningEfforts", "low,medium,xhigh", "LLM_REASONING_EFFORTS"),
    ("stream", False, "LLM_STREAM"),
    ("effortTransport", "chat_template", "LLM_EFFORT_TRANSPORT"),
    ("effortTransport", "none", "LLM_EFFORT_TRANSPORT"),
    ("chatMaxPriorTurnChars", 4000, "CHAT_MAX_PRIOR_TURN_CHARS"),
    ("chatMaxTurns", 200, "CHAT_MAX_TURNS"),
    ("followupAnchorEnabled", True, "CHAT_FOLLOWUP_ANCHOR_ENABLED"),
    ("followupAnchorEnabled", False, "CHAT_FOLLOWUP_ANCHOR_ENABLED"),
    ("answerHitLimit", 16, "ANSWER_HIT_LIMIT"),
    ("retrieveMaxChunksPerDoc", 5, "RETRIEVE_MAX_CHUNKS_PER_DOC"),
    ("codingModeEnabled", True, "ANSWER_CODING_MODE_ENABLED"),
    ("codingModeEnabled", False, "ANSWER_CODING_MODE_ENABLED"),
    ("chatImagesEnabled", True, "CHAT_IMAGES_ENABLED"),
    ("chatImagesEnabled", False, "CHAT_IMAGES_ENABLED"),
    ("researchModeEnabled", True, "RESEARCH_MODE_ENABLED"),
    ("researchModeEnabled", False, "RESEARCH_MODE_ENABLED"),
    ("imageTokenReserve", 8192, "LLM_IMAGE_TOKEN_RESERVE"),
    ("answerSelectEnabled", False, "ANSWER_SELECT_ENABLED"),
    ("answerSelectEnabled", True, "ANSWER_SELECT_ENABLED"),
    ("answerExpandEnabled", False, "ANSWER_EXPAND_ENABLED"),
    ("answerExpandEnabled", True, "ANSWER_EXPAND_ENABLED"),
    ("chatImageMaxBytes", 2097152, "CHAT_IMAGE_MAX_BYTES"),
    ("chatImageMaxCount", 2, "CHAT_IMAGE_MAX_COUNT"),
    ("chatImageMaxPixels", 1048576, "CHAT_IMAGE_MAX_PIXELS"),
])
def test_direct_chart_optional_budget_limits_reach_pod(field, value, environment):
    rendered = run_new_template({"models": {"reasoning": {field: value}}})
    pod = env_map(rendered["Deployment", "rag-agent"])
    expected = str(value).lower() if isinstance(value, bool) else str(value)
    assert pod[environment]["value"] == expected


def test_coding_mode_off_reaches_the_pod_settings_and_unset_renders_nothing(monkeypatch):
    from mainframe_rag.config import Settings

    default = env_map(run_new_template({})["Deployment", "rag-agent"])
    assert "ANSWER_CODING_MODE_ENABLED" not in default
    pod = env_map(run_new_template({"models": {"reasoning": {"codingModeEnabled": False}}})[
        "Deployment", "rag-agent"])
    monkeypatch.setenv("ANSWER_CODING_MODE_ENABLED", pod["ANSWER_CODING_MODE_ENABLED"]["value"])
    assert Settings(_env_file=None).answer_coding_mode_enabled is False


def test_spl_mode_on_reaches_the_pod_settings_and_unset_renders_nothing(monkeypatch):
    from mainframe_rag.config import Settings

    default = env_map(run_new_template({})["Deployment", "rag-agent"])
    assert "ANSWER_SPL_MODE_ENABLED" not in default
    assert Settings(_env_file=None).answer_spl_mode_enabled is False
    pod = env_map(run_new_template({"models": {"reasoning": {"splModeEnabled": True}}})[
        "Deployment", "rag-agent"])
    monkeypatch.setenv("ANSWER_SPL_MODE_ENABLED", pod["ANSWER_SPL_MODE_ENABLED"]["value"])
    assert Settings(_env_file=None).answer_spl_mode_enabled is True


def test_chat_images_on_reaches_the_pod_settings_and_unset_renders_nothing(monkeypatch):
    """With Open WebUI off only the agent variable renders."""
    from mainframe_rag.config import Settings

    default = env_map(run_new_template({})["Deployment", "rag-agent"])
    assert "CHAT_IMAGES_ENABLED" not in default
    assert Settings(_env_file=None).chat_images_enabled is False
    rendered = run_new_template({"models": {"reasoning": {"chatImagesEnabled": True}}})
    pod = env_map(rendered["Deployment", "rag-agent"])
    assert not {key for key in rendered if key[1].startswith("rag-openwebui")}
    monkeypatch.setenv("CHAT_IMAGES_ENABLED", pod["CHAT_IMAGES_ENABLED"]["value"])
    assert Settings(_env_file=None).chat_images_enabled is True


def test_research_mode_on_reaches_the_pod_settings_and_unset_renders_nothing(monkeypatch):
    """ADR-0013 D5: default off renders no variable (unset manifests are unchanged); true
    crosses the chart into Settings and passes its startup refusal with the chart's own
    request deadline. With Open WebUI off only the agent variable renders."""
    from mainframe_rag.config import Settings

    default = env_map(run_new_template({})["Deployment", "rag-agent"])
    assert "RESEARCH_MODE_ENABLED" not in default
    assert Settings(_env_file=None).research_mode_enabled is False
    rendered = run_new_template({"models": {"reasoning": {"researchModeEnabled": True}}})
    pod = env_map(rendered["Deployment", "rag-agent"])
    assert not {key for key in rendered if key[1].startswith("rag-openwebui")}
    assert pod["RESEARCH_MODE_ENABLED"]["value"] == "true"
    for name in ("RESEARCH_MODE_ENABLED", "REQUEST_DEADLINE_S", "EMBED_TIMEOUT_S", "RERANK_ENABLED"):
        if name in pod:
            monkeypatch.setenv(name, pod[name]["value"])
    settings = Settings(_env_file=None)
    assert settings.research_mode_enabled is True
    assert settings.request_deadline_s == 270


@pytest.mark.parametrize("field,environment,setting", [
    ("answerSelectEnabled", "ANSWER_SELECT_ENABLED", "answer_select_enabled"),
    ("answerExpandEnabled", "ANSWER_EXPAND_ENABLED", "answer_expand_enabled"),
])
def test_selection_and_expansion_off_reach_the_pod_settings_and_unset_renders_nothing(
    monkeypatch, field, environment, setting
):
    from mainframe_rag.config import Settings

    default = env_map(run_new_template({})["Deployment", "rag-agent"])
    assert environment not in default
    assert getattr(Settings(_env_file=None), setting) is True
    pod = env_map(run_new_template({"models": {"reasoning": {field: False}}})["Deployment", "rag-agent"])
    monkeypatch.setenv(environment, pod[environment]["value"])
    assert getattr(Settings(_env_file=None), setting) is False


def test_chat_history_limits_are_optional_pod_inputs_bounded_like_settings():
    from mainframe_rag.config import Settings

    default = env_map(run_new_template({})["Deployment", "rag-agent"])
    assert not {"CHAT_MAX_PRIOR_TURN_CHARS", "CHAT_MAX_TURNS", "CHAT_FOLLOWUP_ANCHOR_ENABLED",
                "ANSWER_HIT_LIMIT", "RETRIEVE_MAX_CHUNKS_PER_DOC", "LLM_IMAGE_TOKEN_RESERVE",
                "CHAT_IMAGE_MAX_BYTES", "CHAT_IMAGE_MAX_COUNT", "CHAT_IMAGE_MAX_PIXELS"} & set(default)
    schema = json.loads((CHART / "values.schema.json").read_text())
    reasoning = schema["properties"]["models"]["properties"]["reasoning"]["properties"]
    # The retrieval depth inputs follow the same rule.
    for field, setting in (("chatMaxPriorTurnChars", "chat_max_prior_turn_chars"),
                           ("chatMaxTurns", "chat_max_turns"),
                           ("answerHitLimit", "answer_hit_limit"),
                           ("retrieveMaxChunksPerDoc", "retrieve_max_chunks_per_doc"),
                           ("imageTokenReserve", "llm_image_token_reserve"),
                           ("chatImageMaxBytes", "chat_image_max_bytes"),
                           ("chatImageMaxCount", "chat_image_max_count"),
                           ("chatImageMaxPixels", "chat_image_max_pixels")):
        bounds = {type(m).__name__: m for m in Settings.model_fields[setting].metadata}
        assert (reasoning[field]["minimum"], reasoning[field]["maximum"]) == (bounds["Ge"].ge, bounds["Le"].le)


def test_window_bounds_are_the_settings_bounds_everywhere():
    """The window default is 262144 (it assumes a served window at least that large) and its
    ceiling 1048576; the chart schema and the air-gap mapper accept exactly the Settings range."""
    from scripts.airgap import model_config

    from mainframe_rag.config import Settings

    field = Settings.model_fields["llm_max_model_len"]
    bounds = {type(m).__name__: m for m in field.metadata}
    assert (field.default, bounds["Ge"].ge, bounds["Le"].le) == (262144, 512, 1048576)
    schema = json.loads((CHART / "values.schema.json").read_text())
    window = schema["properties"]["models"]["properties"]["reasoning"]["properties"]["maxModelLen"]
    assert (window["minimum"], window["maximum"]) == (512, 1048576)
    assert model_config.REASONING_INTEGER_FIELDS["LLM_MAX_MODEL_LEN"] == ("maxModelLen", 512, 1048576)
    # Unset renders no variable: the pod keeps the Settings default.
    assert "LLM_MAX_MODEL_LEN" not in env_map(run_new_template({})["Deployment", "rag-agent"])


def test_direct_chart_refuses_condense_and_anchor_together():
    """Either mode alone, or anchoring with condensation explicitly off, renders."""
    result = _helm_template_with_values(set_path(set_path(
        base_values(), "models.reasoning.condenseEnabled", True), "models.reasoning.followupAnchorEnabled", True))
    assert result.returncode != 0
    for one in ({"condenseEnabled": True, "followupAnchorEnabled": False},
                {"condenseEnabled": False, "followupAnchorEnabled": True}):
        pod = env_map(run_new_template({"models": {"reasoning": one}})["Deployment", "rag-agent"])
        assert pod["CHAT_CONDENSE_ENABLED"]["value"] == str(one["condenseEnabled"]).lower()


@pytest.mark.parametrize("reasoning,want", [
    ({}, (False, True)),
    ({"condenseEnabled": True}, (True, False)),
    ({"condenseEnabled": True, "followupAnchorEnabled": False}, (True, False)),
    ({"followupAnchorEnabled": False}, (False, False)),
], ids=["default", "condense-only", "condense-anchor-off", "anchor-off"])
def test_condense_only_render_starts_a_condensing_pod(monkeypatch, reasoning, want):
    """Anchoring is on by default; a release that sets only condenseEnabled=true still
    renders, and Settings resolve it to condensation with anchoring off, not a startup refusal."""
    from mainframe_rag.config import Settings

    pod = env_map(run_new_template({"models": {"reasoning": reasoning}})["Deployment", "rag-agent"])
    for name in ("CHAT_CONDENSE_ENABLED", "CHAT_FOLLOWUP_ANCHOR_ENABLED"):
        monkeypatch.delenv(name, raising=False)
        if name in pod:
            monkeypatch.setenv(name, pod[name]["value"])
    settings = Settings(_env_file=None)
    assert (settings.chat_condense_enabled, settings.chat_followup_anchor_enabled) == want


def test_model_request_arguments_reach_the_pod_as_settings_accept_them():
    """The chart's extraBody object arrives as the JSON text the application
    validates, nested object intact; unset renders neither variable."""
    from mainframe_rag.config import Settings

    default = env_map(run_new_template({})["Deployment", "rag-agent"])
    assert not {"LLM_EXTRA_BODY", "LLM_EFFORT_TRANSPORT"} & set(default)
    extra = {"top_k": 20, "stop": ["</done>", "a\"b"], "chat_template_kwargs": {
        "enable_thinking": False, "nested": {"budget": 256, "ratio": 0.5, "none": None}}}
    pod = env_map(run_new_template({"models": {"reasoning": {
        "extraBody": extra, "effortTransport": "chat_template"}}})["Deployment", "rag-agent"])
    settings = Settings(_env_file=None, llm_extra_body=pod["LLM_EXTRA_BODY"]["value"],
                        llm_effort_transport=pod["LLM_EFFORT_TRANSPORT"]["value"])
    args = settings.model_request_args()
    assert args.extra_body == extra and args.effort_transport == "chat_template"
    # A fixed template effort is accepted only when no effort is sent.
    fixed = {"extraBody": {"chat_template_kwargs": {"reasoning_effort": "minimal"}}, "effortTransport": "none"}
    pod = env_map(run_new_template({"models": {"reasoning": fixed}})["Deployment", "rag-agent"])
    assert Settings(_env_file=None, llm_extra_body=pod["LLM_EXTRA_BODY"]["value"],
                    llm_effort_transport="none").model_request_args().extra_body == fixed["extraBody"]


@pytest.mark.parametrize("extra,transport", [
    *[({key: 1}, None) for key in ("model", "messages", "stream", "stream_options", "max_tokens",
                                   "max_completion_tokens", "temperature", "reasoning_effort")],
    ({"chat_template_kwargs": "text"}, None),
    ({"chat_template_kwargs": {"reasoning_effort": "low"}}, None),
    ({"chat_template_kwargs": {"reasoning_effort": "low"}}, "top_level"),
    ({"chat_template_kwargs": {"reasoning_effort": "low"}}, "chat_template"),
    ("{}", None),
    ({}, "template"),
], ids=str)
def test_direct_chart_refuses_model_request_arguments_the_application_refuses(extra, transport):
    from pydantic import ValidationError

    from mainframe_rag.config import Settings

    reasoning = {"extraBody": extra, **({"effortTransport": transport} if transport else {})}
    result = _helm_template_with_values(set_path(base_values(), "models.reasoning", {
        **base_values()["models"]["reasoning"], **reasoning}))
    assert result.returncode != 0
    # Helm names the refused key for a property-name rule, the field otherwise.
    named = [*extra] if isinstance(extra, dict) and len(extra) == 1 and transport is None else []
    assert any(f"'{name}'" in result.stderr for name in named) or (
        "extraBody" in result.stderr or "effortTransport" in result.stderr)
    if isinstance(extra, dict):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, llm_extra_body=json.dumps(extra), llm_effort_transport=transport or "top_level")


def test_token_count_source_reaches_the_pod_as_settings_accept_it():
    """Unset renders nothing (the Settings default applies); each schema value round-trips
    through Settings, and the schema enum is exactly the application's."""
    from pydantic import ValidationError

    from mainframe_rag.config import TOKEN_COUNT_SOURCES, Settings

    assert "LLM_TOKEN_COUNT_SOURCE" not in env_map(run_new_template({})["Deployment", "rag-agent"])
    assert Settings(_env_file=None).llm_token_count_source == "auto"
    schema = json.loads((CHART / "values.schema.json").read_text())
    enum = schema["properties"]["models"]["properties"]["reasoning"]["properties"]["tokenCountSource"]["enum"]
    assert tuple(enum) == TOKEN_COUNT_SOURCES
    for source in TOKEN_COUNT_SOURCES:
        pod = env_map(run_new_template({"models": {"reasoning": {"tokenCountSource": source}}})[
            "Deployment", "rag-agent"])
        value = pod["LLM_TOKEN_COUNT_SOURCE"]["value"]
        assert value == source
        assert Settings(_env_file=None, llm_token_count_source=value).llm_token_count_source == source
    # What the schema refuses (test_direct_chart_refuses_invalid_values), Settings refuses too.
    for bad in ("usage", "", "Tokenize"):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, llm_token_count_source=bad)


@pytest.mark.parametrize("path,bad", [
    ("models.reasoning.maxModelLen", 511), ("models.reasoning.maxModelLen", "16384"),
    ("models.reasoning.maxModelLen", 1048577),
    ("models.reasoning.reservedOutputTokens", 127),
    ("models.reasoning.thinkingReserveTokensComplex", 65537),
    ("models.reasoning.reasoningEffortSimple", "unsupported"),
    ("models.reasoning.reasoningEfforts", "low,maximal"),
    ("models.reasoning.reasoningEfforts", "low, medium"),
    ("models.reasoning.reasoningEfforts", ""),
    ("models.reasoning.stream", "true"),
    ("models.reasoning.chatMaxPriorTurnChars", 199), ("models.reasoning.chatMaxPriorTurnChars", 200001),
    ("models.reasoning.chatMaxPriorTurnChars", "4000"),
    ("models.reasoning.chatMaxTurns", 0), ("models.reasoning.chatMaxTurns", 201),
    ("models.reasoning.answerHitLimit", 0), ("models.reasoning.answerHitLimit", 101),
    ("models.reasoning.answerHitLimit", "16"),
    ("models.reasoning.retrieveMaxChunksPerDoc", 0), ("models.reasoning.retrieveMaxChunksPerDoc", 11),
    ("models.reasoning.imageTokenReserve", 255), ("models.reasoning.imageTokenReserve", 65537),
    ("models.reasoning.imageTokenReserve", "6144"),
    ("models.reasoning.answerSelectEnabled", "false"), ("models.reasoning.answerExpandEnabled", "true"),
    ("models.reasoning.chatImageMaxBytes", 1023), ("models.reasoning.chatImageMaxBytes", 20971521),
    ("models.reasoning.chatImageMaxCount", 0), ("models.reasoning.chatImageMaxCount", 9),
    ("models.reasoning.chatImageMaxPixels", 4095), ("models.reasoning.chatImageMaxPixels", "4194304"),
    ("models.reasoning.followupAnchorEnabled", "true"),
    ("models.reasoning.tokenCountSource", "usage"), ("models.reasoning.tokenCountSource", ""),
    ("models.reasoning.tokenCountSource", "Tokenize"),
    ("requestDeadlineSeconds", -1), ("requestDeadlineSeconds", 3601),
    ("requestDeadlineSeconds", "300"), ("requestDeadlineSeconds", 1.5),
    ("requestMaxConcurrent", -1), ("requestMaxConcurrent", 1001), ("requestMaxConcurrent", "2"),
    ("requestQueueMax", 1.5), ("requestQueueWaitSeconds", 301), ("requestQueueWaitSeconds", -1),
    ("requestMaxBodyBytes", 1048575), ("requestMaxBodyBytes", 268435457), ("requestMaxBodyBytes", "25165824"),
    ("requestMaxBodyBytes", 25165824.5), ("requestBodyBudgetBytes", 1048575), ("requestBodyBudgetBytes", 4294967297),
    ("requestBodyBudgetBytes", "134217728"),
], ids=lambda v: v if isinstance(v, str) else str(v))
def test_direct_chart_refuses_invalid_values(path, bad):
    result = _helm_template_with_values(set_path(base_values(), path, bad))
    assert result.returncode != 0
    assert path.rsplit(".", 1)[-1] in result.stderr


@pytest.mark.parametrize("enabled", [True, False])
def test_schema_refuses_the_retired_ui_value(enabled):
    """ADR-0018: the chart value ui.enabled is retired. A values file that still sets it is
    refused by the schema, whatever its value, and the default render's agent container
    carries no UI_ENABLED."""
    r = _helm_template_with_values(merge_values(base_values(), {"ui": {"enabled": enabled}}))
    assert r.returncode != 0
    assert "additional properties 'ui' not allowed" in r.stderr
    new = run_new_template({})
    agent = container_map(new["Deployment", "rag-agent"])["agent"]
    assert "UI_ENABLED" not in {entry["name"] for entry in agent["env"]}
    # The agent renders alone: no Route reaches it and no sidecar runs beside it.
    assert ("Route", "rag-agent") not in new and ("ServiceAccount", "rag-agent") not in new
    assert list(container_map(new["Deployment", "rag-agent"])) == ["agent"]


def test_direct_peers_are_typed_and_ingest_only():
    peers = " http://peer-0:6333,\n\thttp://peer-1:6333 "
    values = base_values()
    values["ingest"].update(enabled=True, corpusPVC="manuals", peerUrls=peers)
    rendered = _helm_template_with_values(values)
    assert rendered.returncode == 0, rendered.stderr
    objects = {
        (obj["kind"], obj["metadata"]["name"]): obj
        for obj in yaml.safe_load_all(rendered.stdout) if obj
    }
    assert ingest_env_map(objects["Job", "ingest"])["QDRANT_PEER_URLS"]["value"] == peers
    assert "QDRANT_PEER_URLS" not in env_map(objects["Deployment", "rag-agent"])
    values["ingest"]["peerUrls"] = ["http://peer-0:6333"]
    rejected = _helm_template_with_values(values)
    assert rejected.returncode != 0
    assert "peerUrls" in rejected.stderr


def _hardening_violations(pod_spec: dict) -> list[str]:
    """Pod/container hardening that must not depend on restricted-v2 alone; fixed
    identities stay forbidden (OpenShift assigns UID/GID/fsGroup)."""
    problems = []
    pod_sc = pod_spec.get("securityContext") or {}
    if pod_sc.get("runAsNonRoot") is not True:
        problems.append("pod runAsNonRoot")
    if (pod_sc.get("seccompProfile") or {}).get("type") != "RuntimeDefault":
        problems.append("pod seccompProfile")
    for key in ("runAsUser", "runAsGroup", "fsGroup"):
        if key in pod_sc:
            problems.append(f"pod {key} set")
    for c in pod_spec.get("initContainers", []) + pod_spec["containers"]:
        sc = c.get("securityContext") or {}
        if sc.get("allowPrivilegeEscalation") is not False:
            problems.append(f"{c['name']} allowPrivilegeEscalation")
        if (sc.get("capabilities") or {}).get("drop") != ["ALL"]:
            problems.append(f"{c['name']} capabilities.drop")
        for key in ("runAsUser", "runAsGroup"):
            if key in sc:
                problems.append(f"{c['name']} {key} set")
    return problems


def test_every_rendered_pod_is_hardened_without_fixed_identities():
    docs = run_new_template(
        {
            "ingest": {"enabled": True, "corpusPVC": "corpus-pvc"},
            "siteEval": {"enabled": True},
            **FEEDBACK_ON,
        }
    )
    # Every workload kind that carries a PodSpec, so a new kind cannot escape.
    pods = {
        key: _pod_spec(doc)
        for key, doc in docs.items()
        if key[0] in ("Deployment", "StatefulSet", "Job", "DaemonSet", "CronJob")
    }
    assert set(pods) == {
        ("Deployment", "rag-agent"),
        ("Deployment", "openobserve"),
        ("StatefulSet", "rag-feedback"),
        ("Job", "ingest"),
        ("CronJob", "rag-site-eval"),
    }
    assert pods["StatefulSet", "rag-feedback"]["automountServiceAccountToken"] is False
    assert {c['name'] for c in pods['Deployment', 'rag-agent']['containers']} == {'agent'}
    for key, pod in pods.items():
        assert _hardening_violations(pod) == [], key


def test_no_workload_automounts_a_service_account_token():
    """Pods with no Kubernetes API use mount no token; no sidecar needs one (ADR-0018)."""
    extra = {
        "ingest": {"enabled": True, "corpusPVC": "corpus-pvc"},
        "metrics": {"enabled": True},
        "siteEval": {"enabled": True},
        **FEEDBACK_ON,
    }
    docs = run_new_template(extra)
    pods = {
        key: _pod_spec(doc)
        for key, doc in docs.items()
        if key[0] in ("Deployment", "StatefulSet", "Job", "DaemonSet", "CronJob")
    }
    assert {k[1] for k in pods} >= {"rag-agent", "openobserve", "otelcol", "ingest", "rag-feedback",
                                    "rag-site-eval"}
    for key, pod in pods.items():
        assert pod.get("automountServiceAccountToken") is False, key
    sa_path = "/var/run/secrets/kubernetes.io/serviceaccount"
    mounting = {
        c["name"]
        for pod in pods.values()
        for c in pod["containers"] + pod.get("initContainers", [])
        for m in c.get("volumeMounts", [])
        if m["mountPath"] == sa_path
    }
    assert mounting == set()
    assert "serviceAccountName" not in pods["Deployment", "rag-agent"]


def _assert_app_read_only_paths(pod, container_name, writable_paths):
    container = next(c for c in pod["containers"] if c["name"] == container_name)
    assert container["securityContext"].get("readOnlyRootFilesystem") is True, (
        f"{container_name} readOnlyRootFilesystem"
    )
    mounts = {mount["mountPath"]: mount for mount in container.get("volumeMounts", [])}
    actual_writable = {path for path, mount in mounts.items() if not mount.get("readOnly", False)}
    assert actual_writable == writable_paths, f"{container_name} writable paths"
    volumes = {volume["name"]: volume for volume in pod["volumes"]}
    assert volumes[mounts["/tmp"]["name"]] == {"name": mounts["/tmp"]["name"], "emptyDir": {}}
    if container_name == "feedback":
        assert volumes[mounts['/data']['name']]['persistentVolumeClaim'] == {'claimName': 'rag-feedback-data'}
    if container_name == "site-eval":
        assert volumes[mounts["/lab"]["name"]]["persistentVolumeClaim"] == {"claimName": "rag-site-eval"}
    if container_name == "ingest":
        assert mounts["/corpus"]["readOnly"] is True
        assert volumes[mounts["/work"]["name"]]["persistentVolumeClaim"] == {"claimName": "ingest-work"}


def test_app_read_only_roots_keep_only_declared_writable_paths():
    """Baked source/weights stay read-only; temporary/work writes have mounts. Chart
    boundary only: whether the paths cover runtime writes is image evidence."""
    extras = {"gateway": {"caConfigMapName": "model-ca"}, **FEEDBACK_ON}
    docs = run_new_template({**extras, "ingest": {"enabled": True, "corpusPVC": "corpus-pvc"},
                             "siteEval": {"enabled": True}})
    for key, container_name, writable_paths in (
        (("Deployment", "rag-agent"), "agent", {"/tmp"}),
        (("Job", "ingest"), "ingest", {"/tmp", "/work"}),
        (("StatefulSet", "rag-feedback"), "feedback", {"/tmp", "/data"}),
        (("CronJob", "rag-site-eval"), "site-eval", {"/tmp", "/lab"}),
    ):
        pod = _pod_spec(docs[key])
        _assert_app_read_only_paths(pod, container_name, writable_paths)


def test_verified_digest_renders_images_by_digest_keeping_tag_env():
    """A digest makes the pod image repository@digest; the SHA tag
    stays only the informational release identity (GIT_SHA-style env)."""
    digests = {k: "sha256:" + c * 64 for k, c in (("agent", "a"), ("openobserve", "b"))}
    extra = {"images": {k: {"digest": v} for k, v in digests.items()}}
    docs = run_new_template(extra)
    text = json.dumps(list(docs.values()), default=str)
    assert f"reg.internal/qdrant-pdf-rag-agent@{digests['agent']}" in text
    assert f"reg.internal/openobserve/openobserve@{digests['openobserve']}" in text
    assert f"qdrant-pdf-rag-agent:{IMAGE_SHA}" not in text
    assert env_map(docs[("Deployment", "rag-agent")])["IMAGE_SHA"]["value"] == IMAGE_SHA  # informational tag stays


# ------------------------------------------------- agent NetworkPolicy

POLICY_KEY = ("NetworkPolicy", "rag-agent-ingress")
ROUTER_LABEL = {"network.openshift.io/policy-group": "ingress"}
MONITORING_LABEL = {"network.openshift.io/policy-group": "monitoring"}
UWM_NAME = {"kubernetes.io/metadata.name": "openshift-user-workload-monitoring"}


def _policy_values(**extra):
    return dict(extra)


def policy_allows(policy, source_ns, ns_labels, port, pod_labels=None, release_ns="ns"):
    """Independent model of NetworkPolicy ingress: may a pod of `source_ns` reach a pod of
    `release_ns` on TCP `port`? Peers in a rule are OR-ed and its ports must match; this
    checks the rendered meaning, not CNI enforcement."""
    pod_labels = pod_labels or {}
    for rule in policy["spec"]["ingress"]:
        if port not in {p["port"] for p in rule["ports"] if p["protocol"] == "TCP"}:
            continue
        for peer in rule["from"]:
            if set(peer) == {"podSelector"}:
                want = peer["podSelector"].get("matchLabels", {})
                if source_ns == release_ns and all(pod_labels.get(k) == v for k, v in want.items()):
                    return True
            elif set(peer) == {"namespaceSelector"}:
                want = peer["namespaceSelector"]["matchLabels"]
                if all(ns_labels.get(k) == v for k, v in want.items()):
                    return True
            else:
                raise AssertionError(f"unexpected peer shape: {peer}")
    return False


def _ns(name, **labels):
    return name, {"kubernetes.io/metadata.name": name, **labels}


def test_networkpolicy_default_on_is_agent_only_ingress_only():
    docs = run_new_template({"_namespace": "rag-ns"})
    policy = docs[POLICY_KEY]
    assert policy["apiVersion"] == "networking.k8s.io/v1"
    assert policy["metadata"]["namespace"] == "rag-ns"
    assert policy["spec"]["podSelector"] == {"matchLabels": {"app": "rag-agent"}}
    assert policy["spec"]["policyTypes"] == ["Ingress"]
    # Route off, metrics off: only same-namespace traffic to the HTTP port.
    assert policy["spec"]["ingress"] == [
        {"from": [{"podSelector": {}}], "ports": [{"protocol": "TCP", "port": 8080}]}
    ]
    assert [k for k in docs if k[0] == "NetworkPolicy"] == [POLICY_KEY, ("NetworkPolicy", "openobserve-egress-deny")]
    # The selector is the Deployment's pod label, so Qdrant/OpenObserve/ingest are not selected.
    labels = docs["Deployment", "rag-agent"]["spec"]["template"]["metadata"]["labels"]
    assert labels == policy["spec"]["podSelector"]["matchLabels"]
    oo = docs["Deployment", "openobserve"]["spec"]["template"]["metadata"]["labels"]
    assert not set(policy["spec"]["podSelector"]["matchLabels"].items()) <= set(oo.items())


def test_networkpolicy_metrics_admits_monitoring_by_label_or_uwm_name():
    """The collector scrape is the same-namespace rule; monitoring is admitted on
    the HTTP port by label or by UWM name, keyed on exposition, not the monitor."""
    policy = run_new_template({"metrics": {"enabled": True}})[POLICY_KEY]
    assert policy["spec"]["ingress"] == [
        {"from": [{"podSelector": {}}],
         "ports": [{"protocol": "TCP", "port": 8080}]},
        {"from": [{"namespaceSelector": {"matchLabels": MONITORING_LABEL}},
                  {"namespaceSelector": {"matchLabels": UWM_NAME}}],
         "ports": [{"protocol": "TCP", "port": 8080}]},
    ]
    Scraped = run_new_template({"metrics": {"enabled": True, "serviceMonitor": {"enabled": False}}})
    assert ("ServiceMonitor", "rag-agent") not in Scraped
    assert env_map(Scraped["Deployment", "rag-agent"])["METRICS_ENABLED"]["value"] == "true"
    assert Scraped[POLICY_KEY]["spec"]["ingress"] == policy["spec"]["ingress"]
    assert len(run_new_template({})[POLICY_KEY]["spec"]["ingress"]) == 1


def test_networkpolicy_allowed_namespaces_reach_http_only():
    names = ["mcp", "tools-1"]
    policy = run_new_template(_policy_values(networkPolicy={'allowedNamespaces': names}))[POLICY_KEY]
    assert policy["spec"]["ingress"][-1] == {
        "from": [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": n}}}
                 for n in names],
        "ports": [{"protocol": "TCP", "port": 8080}],
    }


def test_networkpolicy_semantics_for_the_documented_counterexamples():
    policy = run_new_template(_policy_values(
        metrics={"enabled": True}, networkPolicy={"allowedNamespaces": ["mcp"]}))[POLICY_KEY]
    router = _ns("openshift-ingress", **ROUTER_LABEL)
    monitoring = _ns("openshift-monitoring", **MONITORING_LABEL)
    uwm = _ns("openshift-user-workload-monitoring")  # admitted by name, no label needed
    mcp = _ns("mcp")
    stranger = _ns("someone-else")
    here = ("ns", {"kubernetes.io/metadata.name": "ns"})
    # No Route reaches the agent (ADR-0018): the router is denied on every port.
    assert not policy_allows(policy, *router, 8080)
    assert not policy_allows(policy, *router, 8443)
    # Monitoring scrapes /metrics on 8080 only.
    for source in (monitoring, uwm):
        assert policy_allows(policy, *source, 8080)
        assert not policy_allows(policy, *source, 8443)
    # Same-namespace consumers reach the HTTP port; the retired OAuth port is closed.
    assert policy_allows(policy, *here, 8080)
    assert not policy_allows(policy, *here, 8443)
    # An allowed namespace reaches the HTTP port only.
    assert policy_allows(policy, *mcp, 8080)
    assert not policy_allows(policy, *mcp, 8443)
    # Any other namespace is denied on both ports.
    assert not policy_allows(policy, *stranger, 8080)
    assert not policy_allows(policy, *stranger, 8443)


def test_networkpolicy_disabled_renders_nothing_and_leaves_the_rest_unchanged():
    on = run_new_template(_policy_values(metrics={"enabled": True}))
    off = run_new_template(_policy_values(metrics={'enabled': True}, networkPolicy={'enabled': False}))
    assert POLICY_KEY in on and POLICY_KEY not in off
    assert {k: v for k, v in on.items() if k != POLICY_KEY} == off


@pytest.mark.parametrize("mutate", [
    {"networkPolicy": {"enabled": "false"}},
    {"networkPolicy": {"allowedNamespaces": ["Bad_Name"]}},
    {"networkPolicy": {"allowedNamespaces": ["mcp", "mcp"]}},
    {"networkPolicy": {"allowedNamespaces": ["a" * 64]}},
    {"networkPolicy": {"allowedNamespaces": [""]}},
    {"networkPolicy": {"allowedNamespaces": "mcp"}},
    {"networkPolicy": {"enabled": False, "allowedNamespaces": ["mcp"]}},
    {"networkPolicy": {"extra": True}},
])
def test_networkpolicy_schema_refuses_invalid_selection(mutate):
    values = base_values()
    values["networkPolicy"].update(mutate["networkPolicy"])
    r = _helm_template_with_values(values)
    assert r.returncode != 0
    assert "networkPolicy" in r.stderr


@pytest.mark.parametrize(("mutate", "needle"), [
    pytest.param({"enabled": True, "corpusPVC": "pvc", "generations": {"args": ["list"]}}, "exclusive",
                 id="ingest-and-generations"),
    pytest.param({"generations": {"args": ["list", "a b"]}}, "generations", id="whitespace-arg"),
    pytest.param({"generations": {"args": ["list", "$(id)"]}}, "generations", id="shell-arg"),
    pytest.param({"generations": {"args": "list"}}, "generations", id="not-a-list"),
    pytest.param({"generations": {"args": ["list"], "extra": 1}}, "generations", id="extra-key"),
    pytest.param({"generations": {"args": ["purge", "--progress", "/work/inventory.jsonl"]}},
                 "must start with list, dispose-snapshots or dispose", id="another-word"),
    pytest.param({"generations": {"args": ["--execute", "dispose"]}},
                 "must start with list, dispose-snapshots or dispose", id="flag-first"),
])
def test_generations_mode_refuses_invalid_selection(mutate, needle):
    """Job "generations" renders only alone and from checked args."""
    values = base_values()
    values["ingest"].update(mutate)
    r = _helm_template_with_values(values)
    assert r.returncode != 0
    assert needle in r.stderr


def test_generations_mode_renders_data_disposal_arguments_one_per_item():
    args = ["dispose", "--progress", "/work/inventory.jsonl", "--build-id", "aaaaaaaa-0000-4000-8000-000000000001",
            "--execute", "--plan-digest", "ab" * 32, "--recovery-ref", "CHG-1373", "--operator", "site-op",
            "--readers-stopped", "2026-12-02T10:00:00Z"]
    values = base_values()
    values["ingest"].update({"generations": {"args": args}})
    r = _helm_template_with_values(values)
    assert r.returncode == 0, r.stderr
    job = next(d for d in yaml.safe_load_all(r.stdout) if d and d.get("kind") == "Job")
    assert job["metadata"]["name"] == "generations" and job["spec"]["backoffLimit"] == 0
    container = job["spec"]["template"]["spec"]["containers"][0]
    assert container["command"] == ["python3", "-m", "mainframe_rag.ingest.generations"]
    assert container["args"] == args


# ------------------------------------------------ feedback service

FEEDBACK_KEYS = [
    ("StatefulSet", "rag-feedback"), ("PersistentVolumeClaim", "rag-feedback-data"),
    ("Service", "rag-feedback"), ("NetworkPolicy", "rag-feedback-ingress"),
]
FEEDBACK_POLICY = ("NetworkPolicy", "rag-feedback-ingress")


def test_feedback_off_by_default_renders_nothing_and_changes_nothing():
    """Default off: no feedback object, no FEEDBACK_* on the agent, and an
    explicit enabled=false renders exactly the default (byte-identical)."""
    default = run_new_template({})
    assert not [k for k in default if "feedback" in k[1]]
    # Helm prunes workload, Service, policy and monitor; the claim's keep policy
    # is what retains it across the disable.
    assert not [n for n in env_map(default["Deployment", "rag-agent"]) if n.startswith("FEEDBACK")]
    assert run_new_template({"feedback": {"enabled": False}}) == default
    # Settings made while disabled do not leak a thing into the render.
    assert run_new_template({"feedback": {"enabled": False, "secretName": "x", "storageSize": "1Ti"}}) == default
    # Metrics on must not pull a feedback object in: the guard is feedback.enabled,
    # never metrics.enabled.
    assert not [k for k in run_new_template({"metrics": {"enabled": True}}) if "feedback" in k[1]]
    raw = _helm_template_with_values(base_values())
    assert "rag-feedback" not in raw.stdout and "FEEDBACK" not in raw.stdout


def test_feedback_enabled_workload_contract():
    docs = run_new_template({**FEEDBACK_ON, "_namespace": "rag-ns"})
    assert {k for k in docs if "feedback" in k[1]} == set(FEEDBACK_KEYS)
    sts = docs["StatefulSet", "rag-feedback"]
    assert sts["metadata"]["namespace"] == "rag-ns"
    spec = sts["spec"]
    # Single writer: one replica, ordered, selector = pod label = Service/policy selector.
    assert spec["replicas"] == 1 and spec["podManagementPolicy"] == "OrderedReady"
    assert spec["serviceName"] == "rag-feedback"
    assert spec["selector"]["matchLabels"] == {"app": "rag-feedback"}
    assert spec["template"]["metadata"]["labels"] == {"app": "rag-feedback"}
    assert "volumeClaimTemplates" not in spec  # standalone, kept claim
    container = container_map(sts)["feedback"]
    assert list(container_map(sts)) == ["feedback"]
    # The existing agent image, started through the service entry point with
    # exactly one uvicorn worker (no --workers).
    assert container["image"] == f"reg.internal/qdrant-pdf-rag-agent:{IMAGE_SHA}"
    assert container["command"] == ["python3", "-m", "uvicorn"]
    assert container["args"] == ["--factory", "mainframe_rag.feedback.service:app_from_env",
                                 "--host", "0.0.0.0", "--port", "8080"]
    env = env_map(sts, "feedback")
    # Exactly this env set (no Qdrant, model, gateway or OTLP settings, and no
    # FEEDBACK_ENABLED, which is the agent's client switch).
    assert set(env) == {"FEEDBACK_STORE_PATH", "FEEDBACK_RETENTION_DAYS", "METRICS_ENABLED",
                        "FEEDBACK_SERVICE_TOKEN"}
    assert {k: v["value"] for k, v in env.items() if "value" in v} == {
        "FEEDBACK_STORE_PATH": "/data/feedback.sqlite3", "FEEDBACK_RETENTION_DAYS": "180",
        "METRICS_ENABLED": "false"}
    assert env["FEEDBACK_SERVICE_TOKEN"]["valueFrom"]["secretKeyRef"] == {
        "key": "service-token", "name": "fb-secret"}
    assert container["readinessProbe"]["httpGet"] == {"path": "/healthz", "port": "http"}
    assert container["livenessProbe"]["httpGet"] == {"path": "/healthz", "port": "http"}
    assert container["livenessProbe"]["failureThreshold"] == 6
    assert container["resources"] == {"requests": {"cpu": "50m", "memory": "64Mi"},
                                      "limits": {"cpu": "250m", "memory": "256Mi"}}
    assert spec["template"]["spec"]["imagePullSecrets"] == []
    assert "serviceAccountName" not in spec["template"]["spec"]


def test_feedback_claim_service_and_agent_wiring():
    docs = run_new_template({"feedback": {**FEEDBACK_ON["feedback"], "storageSize": "20Gi",
                                          "retentionDays": 30},
                             "storage": {"className": "fast-block"}, "metrics": {"enabled": True}})
    pvc = docs["PersistentVolumeClaim", "rag-feedback-data"]
    assert pvc["metadata"]["annotations"]["helm.sh/resource-policy"] == "keep"
    assert pvc["spec"] == {"accessModes": ["ReadWriteOnce"], "storageClassName": "fast-block",
                           "resources": {"requests": {"storage": "20Gi"}}}
    env = env_map(docs["StatefulSet", "rag-feedback"], "feedback")
    assert env["FEEDBACK_RETENTION_DAYS"]["value"] == "30" and env["METRICS_ENABLED"]["value"] == "true"
    svc = docs["Service", "rag-feedback"]
    assert svc["spec"]["type"] == "ClusterIP" and svc["spec"]["selector"] == {"app": "rag-feedback"}
    assert svc["spec"]["ports"] == [{"name": "http", "port": 8080, "targetPort": "http"}]
    assert not [k for k in docs if k[0] in ("Route", "Ingress")]
    # The agent reaches the Service by short name with the same Secret key.
    agent = env_map(docs["Deployment", "rag-agent"])
    assert agent["FEEDBACK_ENABLED"]["value"] == "true"
    assert agent["FEEDBACK_URL"]["value"] == "http://rag-feedback:8080"
    assert agent["FEEDBACK_API_KEY"]["valueFrom"]["secretKeyRef"] == {
        "key": "service-token", "name": "fb-secret"}
    claim = docs["StatefulSet", "rag-feedback"]["spec"]["template"]["spec"]["volumes"]
    assert {"name": "data", "persistentVolumeClaim": {"claimName": "rag-feedback-data"}} in claim


def test_feedback_pod_holds_no_credential_other_than_its_own_token():
    docs = run_new_template({**FEEDBACK_ON, "gateway": {"apiKeySecretName": "gw-keys"},
                             "tracing": {"deploymentEnvironment": "prod"}})
    text = json.dumps(docs["StatefulSet", "rag-feedback"])
    for forbidden in ("QDRANT", "gw-keys", "LLM_", "EMBED_", "RERANK", "OTEL", "apikey"):
        assert forbidden not in text, forbidden
    assert text.count("secretKeyRef") == 1


def test_feedback_policy_admits_agent_pods_only_and_monitoring_only_with_metrics():
    docs = run_new_template({**FEEDBACK_ON, "networkPolicy": {"allowedNamespaces": ["mcp"]}})
    policy = docs[FEEDBACK_POLICY]
    assert policy["spec"]["podSelector"] == {"matchLabels": {"app": "rag-feedback"}}
    assert policy["spec"]["policyTypes"] == ["Ingress"]
    assert policy["spec"]["ingress"] == [
        {"from": [{"podSelector": {"matchLabels": {"app": "rag-agent"}}}],
         "ports": [{"protocol": "TCP", "port": 8080}]}]
    # The agent policy is unchanged by the feedback service and does not select it.
    assert docs[POLICY_KEY]["spec"]["podSelector"] == {"matchLabels": {"app": "rag-agent"}}
    with_metrics = run_new_template({**FEEDBACK_ON, "metrics": {"enabled": True}})[FEEDBACK_POLICY]
    assert with_metrics["spec"]["ingress"][1:] == [
        {"from": [{"namespaceSelector": {"matchLabels": MONITORING_LABEL}},
                  {"namespaceSelector": {"matchLabels": UWM_NAME}}],
         "ports": [{"protocol": "TCP", "port": 8080}]}]


def test_feedback_policy_semantics_for_the_documented_counterexamples():
    policy = run_new_template({**FEEDBACK_ON, "metrics": {"enabled": True},
                               "networkPolicy": {"allowedNamespaces": ["mcp"]}})[FEEDBACK_POLICY]
    agent = {"app": "rag-agent"}
    here = {"kubernetes.io/metadata.name": "ns"}
    # Agent pod of the release namespace: allowed on 8080 only.
    assert policy_allows(policy, "ns", here, 8080, agent)
    assert not policy_allows(policy, "ns", here, 9090, agent)
    # The ingest Job, a debug pod and any other pod of the same namespace: denied
    # (unlike rag-agent-ingress, which admits podSelector {}).
    for labels in ({"app": "rag-ingest"}, {"job-name": "ingest"}, {}):
        assert not policy_allows(policy, "ns", here, 8080, labels)
    # An agent-labelled pod in another namespace, and an allowedNamespaces
    # namespace (admitted to the agent, not to feedback): denied.
    assert not policy_allows(policy, "elsewhere", {"kubernetes.io/metadata.name": "elsewhere"}, 8080, agent)
    assert not policy_allows(policy, "mcp", {"kubernetes.io/metadata.name": "mcp"}, 8080, {})
    # Monitoring namespaces (metrics on): admitted by label or by UWM name, 8080 only.
    for name, labels in (("openshift-monitoring", MONITORING_LABEL),
                         ("openshift-user-workload-monitoring", UWM_NAME)):
        assert policy_allows(policy, name, labels, 8080, {})
        assert not policy_allows(policy, name, labels, 8443, {})
    assert not policy_allows(policy, "other", {"kubernetes.io/metadata.name": "other"}, 8080, {})
    # Metrics off: monitoring is not admitted.
    off = run_new_template({**FEEDBACK_ON})[FEEDBACK_POLICY]
    assert not policy_allows(off, "openshift-monitoring", MONITORING_LABEL, 8080, {})


def test_feedback_servicemonitor_follows_the_agent_decision_and_authenticates():
    key = ("ServiceMonitor", "rag-feedback")
    docs = run_new_template({**FEEDBACK_ON, "metrics": {"enabled": True}})
    # With metrics on, the front end is exactly its own objects plus the monitor.
    assert {k for k in docs if "feedback" in k[1]} == {*FEEDBACK_KEYS, key}
    assert docs[key]["spec"]["selector"] == {"matchLabels": {"app": "rag-feedback"}}
    assert docs[key]["spec"]["endpoints"] == [{
        "port": "http", "path": "/metrics", "interval": "30s", "scrapeTimeout": "10s",
        "authorization": {"credentials": {"name": "fb-secret", "key": "service-token"}}}]
    # Metrics off, monitor explicitly off, or feedback off: no monitor.
    assert key not in run_new_template({**FEEDBACK_ON})
    assert key not in run_new_template({**FEEDBACK_ON, "metrics": {"enabled": True, "serviceMonitor": {"enabled": False}}})
    assert key not in run_new_template({"metrics": {"enabled": True}})
    # The agent's own contract is untouched by the feedback monitor.
    assert ("ServiceMonitor", "rag-agent") in docs


@pytest.mark.parametrize("mutate", [
    {"feedback": {"enabled": "true", "secretName": "s"}},
    {"feedback": {"enabled": True, "secretName": ""}},
    {"feedback": {"enabled": True, "secretName": "Bad_Name"}},
    {"feedback": {"enabled": True, "secretName": "s", "storageSize": "ten"}},
    {"feedback": {"enabled": True, "secretName": "s", "storageSize": "0Gi"}},
    {"feedback": {"enabled": True, "secretName": "s", "retentionDays": 0}},
    {"feedback": {"enabled": True, "secretName": "s", "retentionDays": 3651}},
    {"feedback": {"enabled": True, "secretName": "s", "retentionDays": "180"}},
    {"feedback": {"enabled": True, "secretName": "s", "extra": 1}},
])
def test_feedback_schema_refuses_invalid_selection(mutate):
    values = base_values()
    values.update(mutate)
    r = _helm_template_with_values(values)
    assert r.returncode != 0 and "feedback" in r.stderr


def test_feedback_requires_the_networkpolicy_and_a_secret():
    values = base_values()
    values["feedback"] = {"enabled": True, "secretName": "s"}
    values["networkPolicy"] = {"enabled": False, "allowedNamespaces": []}
    r = _helm_template_with_values(values)
    assert r.returncode != 0 and "requires networkPolicy.enabled=true" in r.stderr
    # Not enabled: the policy switch stays independent.
    values["feedback"] = {"enabled": False}
    assert _helm_template_with_values(values).returncode == 0


# ------------------------------------------- Open WebUI front end

OWUI_KEYS = {
    ("Deployment", "rag-openwebui"), ("Service", "rag-openwebui"),
    ("PersistentVolumeClaim", "rag-openwebui-data"), ("NetworkPolicy", "rag-openwebui"),
    ("Route", "rag-openwebui"), ("ConfigMap", "rag-openwebui-pipe"),
    ("ConfigMap", "rag-openwebui-proxy"),
}
# The complete environment of the Open WebUI container: every toggle is pinned.
OWUI_ENV_NAMES = {
    "ANONYMIZED_TELEMETRY", "API_KEYS_ALLOWED_ENDPOINTS", "AUDIT_LOG_LEVEL",
    "BYPASS_EMBEDDING_AND_RETRIEVAL", "BYPASS_MODEL_ACCESS_CONTROL", "CORS_ALLOW_ORIGIN", "DATA_DIR",
    "DEFAULT_MODEL_METADATA", "DEFAULT_MODELS", "DO_NOT_TRACK", "ENABLE_ADMIN_CHAT_ACCESS", "ENABLE_ADMIN_EXPORT", "ENABLE_API_KEYS",
    "ENABLE_API_KEYS_ENDPOINT_RESTRICTIONS", "ENABLE_AUTOCOMPLETE_GENERATION", "ENABLE_CHANNELS",
    "ENABLE_CODE_EXECUTION", "ENABLE_CODE_INTERPRETER", "ENABLE_COMMUNITY_SHARING",
    "ENABLE_COMMENTS", "ENABLE_EVALUATION_ARENA_MODELS",
    "ENABLE_FOLDERS", "ENABLE_FOLLOW_UP_GENERATION", "ENABLE_IMAGE_GENERATION",
    "ENABLE_INITIAL_ADMIN_SIGNUP", "ENABLE_LOGIN_FORM", "ENABLE_MEMORIES", "ENABLE_MESSAGE_RATING",
    "ENABLE_NOTES", "ENABLE_NOTIFICATIONS", "ENABLE_OAUTH_GROUP_CREATION", "ENABLE_OAUTH_GROUP_MANAGEMENT",
    "ENABLE_OAUTH_ID_TOKEN_COOKIE", "ENABLE_OAUTH_PERSISTENT_CONFIG", "ENABLE_OAUTH_ROLE_MANAGEMENT",
    "ENABLE_OAUTH_SIGNUP",
    "ENABLE_OAUTH_TOKEN_EXCHANGE", "ENABLE_OLLAMA_API", "ENABLE_OPENAI_API", "ENABLE_OTEL",
    "ENABLE_PASSWORD_AUTH", "ENABLE_PERSISTENT_CONFIG", "ENABLE_PIP_INSTALL_FRONTMATTER_REQUIREMENTS",
    "ENABLE_RETRIEVAL_QUERY_GENERATION", "ENABLE_SEARCH_QUERY_GENERATION", "ENABLE_SIGNUP",
    "ENABLE_TAGS_GENERATION", "ENABLE_TITLE_GENERATION", "ENABLE_TOOLS", "ENABLE_TOOL_PERMISSIONS_AUTO",
    "ENABLE_TOOL_SEARCH",
    "ENABLE_TOOL_SERVERS", "ENABLE_VERSION_UPDATE_CHECK", "ENABLE_VIDEO_GENERATION", "ENABLE_WEB_SEARCH", "GLOBAL_LOG_LEVEL", "HF_HUB_OFFLINE", "HOME",
    "JWT_EXPIRES_IN", "OAUTH_ADMIN_ROLES", "OAUTH_ALLOWED_ROLES", "OAUTH_CLIENT_ID", "OAUTH_CLIENT_SECRET",
    "OAUTH_EMAIL_CLAIM", "OAUTH_GROUP_CLAIM", "OAUTH_MERGE_ACCOUNTS_BY_EMAIL", "OAUTH_ROLES_CLAIM",
    "OAUTH_SCOPES", "OAUTH_USERNAME_CLAIM", "OFFLINE_MODE", "OLLAMA_BASE_URL", "OPENID_PROVIDER_URL",
    "OPENID_REDIRECT_URI", "ORT_DISABLE_TELEMETRY", "RAG_EMBEDDING_MODEL_AUTO_UPDATE", "RAG_EMBEDDING_MODEL_TRUST_REMOTE_CODE",
    "RAG_RERANKING_MODEL_AUTO_UPDATE", "RAG_RERANKING_MODEL_TRUST_REMOTE_CODE", "SCARF_NO_ANALYTICS",
    "SESSION_EXPIRES_IN",
    "TASK_MODEL", "USER_PERMISSIONS_CHAT_CALL", "USER_PERMISSIONS_CHAT_FILE_UPLOAD",
    "USER_PERMISSIONS_CHAT_ALLOW_OPEN_SHARING", "USER_PERMISSIONS_CHAT_ALLOW_PUBLIC_SHARING",
    "USER_PERMISSIONS_CHAT_SHARE", "USER_PERMISSIONS_CHAT_STT", "USER_PERMISSIONS_CHAT_TEMPORARY",
    "USER_PERMISSIONS_CHAT_TEMPORARY_ENFORCED", "USER_PERMISSIONS_CHAT_TTS",
    "USER_PERMISSIONS_FEATURES_API_KEYS",
    "USER_PERMISSIONS_FEATURES_CODE_INTERPRETER",
    "USER_PERMISSIONS_FEATURES_FOLDERS", "USER_PERMISSIONS_FEATURES_IMAGE_GENERATION",
    "USER_PERMISSIONS_FEATURES_MEMORIES", "USER_PERMISSIONS_FEATURES_NOTES",
    "USER_PERMISSIONS_FEATURES_WEB_SEARCH", "USER_PERMISSIONS_FOLDERS_ALLOW_SHARING",
    "USER_PERMISSIONS_WORKSPACE_KNOWLEDGE_ACCESS", "USER_PERMISSIONS_WORKSPACE_MODELS_ACCESS",
    "USER_PERMISSIONS_WORKSPACE_PROMPTS_ACCESS", "USER_PERMISSIONS_WORKSPACE_PROMPTS_IMPORT",
    "USER_PERMISSIONS_WORKSPACE_TOOLS_ACCESS", "UVICORN_WORKERS", "VECTOR_DB", "WEBUI_AUTH",
    "WEBUI_SECRET_KEY", "WEBUI_URL", "WHISPER_MODEL_AUTO_UPDATE",
}
OWUI_PIPE = "class Pipe:\n    \"\"\"Synthetic stand-in for the docs Pipe.\"\"\"\n"
OWUI_ON = {
    "route": {"destinationCA": FAKE_CA},
    "openwebui": {
        "enabled": True,
        "secretName": "owui-secrets",
        "host": "docs.apps.example.internal",
        "retentionDays": 45,
        "oidc": {
            "providerUrl": "https://idp.example.internal/realms/x/.well-known/openid-configuration",
            "clientId": "docs-frontend",
            "allowedRoles": "staff",
            "adminRoles": "docs-admins,docs-owners",
        },
        "idpEgress": {"cidrs": ["10.20.0.0/24", "10.21.0.8/32"], "port": 8443},
    },
}


@pytest.fixture(scope="module")
def owui_chart(tmp_path_factory):
    """The chart with its docs Pipe file replaced by a synthetic stand-in, so renders
    do not depend on the shipped Pipe's content."""
    import shutil

    root = tmp_path_factory.mktemp("owui") / "mainframe-rag"
    shutil.copytree(CHART, root)
    (root / "files" / "openwebui" / "docs_pipe.py").write_text(OWUI_PIPE, encoding="utf-8")
    return root


def _owui(chart, extra=None, **kw):
    values = json.loads(json.dumps(OWUI_ON))
    for key, val in (extra or {}).items():
        if isinstance(val, dict) and isinstance(values.get(key), dict):
            values[key] = {**values[key], **val}
        else:
            values[key] = val
    return run_new_template(values, chart=chart, **kw)


def _bare_default_values() -> dict:
    """The base values with the Open WebUI block removed: the chart default applies."""
    values = base_values()
    del values["openwebui"]
    return values


def _owui_values(patch: dict | None = None) -> dict:
    """The base values with the explicit front-end selection (and a shallow patch)."""
    values = merge_values(base_values(), json.loads(json.dumps(OWUI_ON)))
    if patch:
        values["openwebui"].update(patch)
    return values


OWUI_FAIL_CLOSED_KEYS = [
    "openwebui.secretName", "openwebui.host", "openwebui.oidc.providerUrl",
    "openwebui.oidc.clientId", "openwebui.oidc.allowedRoles", "openwebui.oidc.adminRoles",
    "openwebui.idpEgress.cidrs", "route.destinationCA",
]


def test_openwebui_is_on_by_default_and_the_bare_render_fails_closed_with_a_fixed_message():
    """ADR-0008: the shipped default is enabled; with no site inputs the render
    is refused (never half-configured) and the message names every missing
    value and the opt-out, and nothing else."""
    with open(CHART / "values.yaml", encoding="utf-8") as f:
        assert yaml.safe_load(f)["openwebui"]["enabled"] is True
    r = _helm_template_with_values(_bare_default_values())
    assert r.returncode != 0
    expected = (
        "Open WebUI is enabled by default (ADR-0008) but required site inputs are missing: "
        + ", ".join(OWUI_FAIL_CLOSED_KEYS)
        + ". Set them, or opt out with --set openwebui.enabled=false "
        "(OPENWEBUI_ENABLED=false in airgap.env)."
    )
    assert expected in r.stderr
    assert "rag-openwebui" not in r.stdout


@pytest.mark.parametrize("key", OWUI_FAIL_CLOSED_KEYS)
def test_openwebui_fail_closed_names_exactly_the_one_missing_input(owui_chart, key):
    values = _bare_default_values()
    values.update(json.loads(json.dumps(OWUI_ON)))
    section, _, rest = key.partition(".")
    node = values[section]
    path = rest.split(".")
    for part in path[:-1]:
        node = node[part]
    node[path[-1]] = [] if path[-1] == "cidrs" else ""
    r = _helm_template_with_values(values, chart=owui_chart)
    assert r.returncode != 0
    assert f"inputs are missing: {key}. Set them, or opt out with --set openwebui.enabled=false" in r.stderr
    # Values (host, client id, CA) never reach the diagnostic.
    for leaked in ("docs.apps.example.internal", "docs-frontend", "FAKE-CA-BUNDLE"):
        assert leaked not in r.stderr


def test_openwebui_opt_out_is_byte_identical_to_a_chart_without_the_component(tmp_path):
    """ADR-0007 K1: enabled=false renders byte-for-byte what a chart that does not contain
    the front end renders, even with every site input present."""
    import shutil
    stripped = tmp_path / "chart"
    shutil.copytree(CHART, stripped)
    for tpl in (stripped / "templates").glob("openwebui-*.yaml"):
        tpl.unlink()
    off = base_values()
    off["openwebui"] = {**OWUI_ON["openwebui"], "enabled": False}
    with_component = _helm_template_with_values(off)
    without = _helm_template_with_values(base_values(), chart=stripped)
    assert with_component.returncode == 0 and without.returncode == 0
    assert "openwebui" not in with_component.stdout and "OPENID" not in with_component.stdout
    assert with_component.stdout == without.stdout
    # Opting out needs no other front-end input at all.
    assert _helm_template_with_values(base_values()).stdout == with_component.stdout


def test_openwebui_ci_site_inputs_render_the_front_end_and_stay_fake():
    """The checked-in test inputs (for helm lint/template in CI) satisfy the
    fail-closed check, and are non-routable so they cannot become site values."""
    path = CHART / "ci" / "openwebui-site-values.yaml"
    inputs = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert inputs["openwebui"]["host"].endswith(".invalid")
    assert inputs["openwebui"]["oidc"]["providerUrl"].startswith("https://idp.example.invalid/")
    assert inputs["openwebui"]["idpEgress"]["cidrs"] == ["192.0.2.0/24"]
    r = run(["helm", "template", "test", str(CHART), "--namespace", "ns", "-f", str(path)], cwd=REPO)
    assert r.returncode == 0, r.stderr
    assert "name: rag-openwebui" in r.stdout


def test_openwebui_enabled_adds_its_objects_and_leaves_the_rest_unchanged(owui_chart):
    on = _owui(owui_chart)
    default = run_new_template({}, chart=owui_chart)
    assert set(on) - set(default) == OWUI_KEYS
    for key, doc in default.items():
        assert on[key] == doc, key
    # No Route reaches the agent (ADR-0018): Open WebUI adds no agent Route or sidecar.
    assert ("Route", "rag-agent") not in on
    assert list(container_map(on["Deployment", "rag-agent"])) == ["agent"]


def test_openwebui_workload_is_single_replica_restricted_and_holds_no_model_key(owui_chart):
    docs = _owui(owui_chart, {"_namespace": "rag-ns"})
    dep = docs["Deployment", "rag-openwebui"]
    assert dep["metadata"]["namespace"] == "rag-ns"
    spec = dep["spec"]
    assert spec["replicas"] == 1 and spec["strategy"] == {"type": "Recreate"}
    assert spec["selector"]["matchLabels"] == {"app": "rag-openwebui"}
    pod = spec["template"]["spec"]
    assert spec["template"]["metadata"]["labels"] == {"app": "rag-openwebui"}
    # restricted-v2 with a platform-assigned (random) UID: no fixed identity,
    # no anyuid request, no service-account token, no privileged knobs.
    assert _hardening_violations(pod) == []
    assert pod["automountServiceAccountToken"] is False and "serviceAccountName" not in pod
    for forbidden in ("hostNetwork", "hostPID", "hostIPC", "initContainers"):
        assert forbidden not in pod
    assert not [k for k in docs if k[0] in ("Role", "RoleBinding", "SecurityContextConstraints")]
    assert "anyuid" not in json.dumps(dep)
    assert [c["name"] for c in pod["containers"]] == ["openwebui", "proxy", "chat-purge"]
    container, proxy, purge = pod["containers"]
    assert container["image"] == "qdrant-pdf-rag-openwebui:v0.13.4-slim"
    assert container["securityContext"].get("privileged") is not True
    # One worker, plain HTTP on loopback ONLY: the allow-list proxy sidecar is
    # the single listener the Service and Route reach (nothing bypasses it).
    assert container["args"][:2] == ["open_webui.main:app", "--host"]
    args = container["args"]
    assert args[args.index("--host") + 1] == "127.0.0.1"
    assert args[args.index("--workers") + 1] == "1" and args[args.index("--port") + 1] == "8080"
    assert "--ssl-certfile" not in args and "--ssl-keyfile" not in args
    assert "ports" not in container
    assert container["securityContext"]["readOnlyRootFilesystem"] is True
    for probe in ("readinessProbe", "livenessProbe", "startupProbe"):
        assert "httpGet" not in container[probe] and "exec" in container[probe], probe
        assert "127.0.0.1:8080" in " ".join(container[probe]["exec"]["command"]), probe
    # The proxy: pinned nginx-unprivileged class, TLS from the serving certificate
    # on the only declared port, a read-only root, the allow-list from the ConfigMap.
    assert proxy["image"] == "nginxinc/nginx-unprivileged:1.30.6-alpine"
    assert proxy["ports"] == [{"containerPort": 8443, "name": "https"}]
    assert proxy["args"] == ["nginx", "-c", "/etc/nginx/proxy/nginx.conf", "-g", "daemon off;"]
    assert proxy["securityContext"]["readOnlyRootFilesystem"] is True
    assert proxy["securityContext"]["allowPrivilegeEscalation"] is False
    assert "env" not in proxy
    assert proxy["readinessProbe"]["httpGet"] == {"path": "/health/db", "port": "https", "scheme": "HTTPS"}
    assert proxy["livenessProbe"]["tcpSocket"] == {"port": "https"}
    assert proxy["startupProbe"]["tcpSocket"] == {"port": "https"}
    assert {m["mountPath"]: m.get("readOnly", False) for m in proxy["volumeMounts"]} == {
        "/etc/nginx/proxy": True, "/etc/tls/private": True, "/tmp": False}
    proxy_vols = {m["mountPath"]: m["name"] for m in proxy["volumeMounts"]}
    pod_vols = {v["name"]: v for v in pod["volumes"]}
    assert pod_vols[proxy_vols["/etc/nginx/proxy"]]["configMap"] == {"name": "rag-openwebui-proxy"}
    assert pod_vols[proxy_vols["/tmp"]] == {"name": proxy_vols["/tmp"], "emptyDir": {}}
    assert proxy_vols["/tmp"] != next(m["name"] for m in container["volumeMounts"] if m["mountPath"] == "/tmp")
    assert dep["spec"]["template"]["metadata"]["annotations"]["checksum/proxy-config"] == hashlib.sha256(
        _proxy_conf_rendered(ratings=False, images=False).encode()).hexdigest()
    env = env_map(dep, "openwebui")
    plain = {k: v["value"] for k, v in env.items() if "value" in v}
    for key, value in {
        "OFFLINE_MODE": "true", "ENABLE_PERSISTENT_CONFIG": "false", "UVICORN_WORKERS": "1",
        # onnxruntime's usage-telemetry opt-out, whether or not the image's copy loads.
        "ORT_DISABLE_TELEMETRY": "1",
        "ENABLE_OPENAI_API": "false", "ENABLE_OLLAMA_API": "false",
        # Without an explicit loopback base URL v0.13.4 probes
        # host.docker.internal:11434/12434 on first start.
        "OLLAMA_BASE_URL": "http://127.0.0.1:9",
        "ENABLE_COMMUNITY_SHARING": "false",
        "ENABLE_VERSION_UPDATE_CHECK": "false", "BYPASS_EMBEDDING_AND_RETRIEVAL": "true",
        "ENABLE_WEB_SEARCH": "false", "ENABLE_MEMORIES": "false",
        "USER_PERMISSIONS_CHAT_FILE_UPLOAD": "false", "ENABLE_CODE_EXECUTION": "false",
        "ENABLE_CODE_INTERPRETER": "false", "ENABLE_PIP_INSTALL_FRONTMATTER_REQUIREMENTS": "false",
        "ENABLE_TITLE_GENERATION": "false", "ENABLE_ADMIN_CHAT_ACCESS": "false",
        "ENABLE_ADMIN_EXPORT": "false", "ENABLE_SIGNUP": "false", "ENABLE_LOGIN_FORM": "false",
        "ENABLE_PASSWORD_AUTH": "false", "ENABLE_INITIAL_ADMIN_SIGNUP": "false",
        "ENABLE_OAUTH_TOKEN_EXCHANGE": "false", "ENABLE_OAUTH_GROUP_MANAGEMENT": "true",
        "ENABLE_OAUTH_ROLE_MANAGEMENT": "true", "JWT_EXPIRES_IN": "8h",
        # v0.13.x refresh-token sessions keep the browser session's 8 h idle
        # limit (the proxy also refuses their API).
        "SESSION_EXPIRES_IN": "8h",
        "DATA_DIR": "/app/backend/data", "AUDIT_LOG_LEVEL": "METADATA",
        "OPENID_PROVIDER_URL": OWUI_ON["openwebui"]["oidc"]["providerUrl"],
        "OPENID_REDIRECT_URI": "https://docs.apps.example.internal/oauth/oidc/callback",
        "WEBUI_URL": "https://docs.apps.example.internal", "OAUTH_CLIENT_ID": "docs-frontend",
        "OAUTH_GROUP_CLAIM": "groups", "OAUTH_ROLES_CLAIM": "roles",
        # Open WebUI v0.13.4's own defaults, pinned explicitly (config.py).
        "OAUTH_EMAIL_CLAIM": "email", "OAUTH_USERNAME_CLAIM": "name",
        "OAUTH_ALLOWED_ROLES": "staff", "OAUTH_ADMIN_ROLES": "docs-admins,docs-owners",
        # Tools, per-feature permissions, task model, audio, scopes, CORS and the
        # narrow admin-only API key (v0.13.4 has no direct-connection or
        # direct-integration settings).
        "ENABLE_TOOLS": "false",
        # v0.13.x features pinned off (auto tool permissions and tool search
        # call an external endpoint by default; inbox and comment rows sit outside
        # the purge).
        "ENABLE_TOOL_PERMISSIONS_AUTO": "false", "ENABLE_TOOL_SEARCH": "false",
        "ENABLE_VIDEO_GENERATION": "false",
        "ENABLE_NOTIFICATIONS": "false", "ENABLE_COMMENTS": "false",
        "BYPASS_MODEL_ACCESS_CONTROL": "false", "TASK_MODEL": "",
        # The docs Pipe's default answer depth: the model new chats and
        # chats whose stored model id is gone fall back to.
        "DEFAULT_MODELS": "mainframe_rag_docs.standard",
        "USER_PERMISSIONS_FEATURES_NOTES": "false",
        "USER_PERMISSIONS_FEATURES_IMAGE_GENERATION": "false",
        "USER_PERMISSIONS_CHAT_STT": "false", "USER_PERMISSIONS_CHAT_TTS": "false",
        "USER_PERMISSIONS_CHAT_CALL": "false",
        # ADR-0007 S2: sharing is off. v0.13.4 defaults it to True, and its
        # snapshots sit outside the 30-day purge.
        "USER_PERMISSIONS_CHAT_SHARE": "false",
        # Chat folders on, folder sharing off; a folder's knowledge
        # entries stay inert while uploads, knowledge, notes and query
        # generation stay off (ADR-0007 V1).
        "ENABLE_FOLDERS": "true", "USER_PERMISSIONS_FEATURES_FOLDERS": "true",
        "USER_PERMISSIONS_FOLDERS_ALLOW_SHARING": "false", "ENABLE_NOTES": "false",
        "USER_PERMISSIONS_WORKSPACE_KNOWLEDGE_ACCESS": "false",
        "ENABLE_RETRIEVAL_QUERY_GENERATION": "false",
        "OAUTH_SCOPES": "openid email profile groups offline_access",
        "CORS_ALLOW_ORIGIN": "https://docs.apps.example.internal",
        "ENABLE_API_KEYS": "true", "USER_PERMISSIONS_FEATURES_API_KEYS": "false",
        "ENABLE_API_KEYS_ENDPOINT_RESTRICTIONS": "true",
        # The installers' APIs only: the docs Pipe and the shared prompts.
        "API_KEYS_ALLOWED_ENDPOINTS": "/api/v1/functions,/api/v1/prompts",
        # Shared prompts are repository-owned: users cannot create or
        # import one (v0.13.4 create accepts either permission; CVE-2025-64495).
        "USER_PERMISSIONS_WORKSPACE_PROMPTS_ACCESS": "false",
        "USER_PERMISSIONS_WORKSPACE_PROMPTS_IMPORT": "false",
    }.items():
        assert plain.get(key) == value, key
    assert "PGVECTOR_DB_URL" not in env and "OPENAI_API_KEY" not in env
    # No Ollama setting but the pinned loopback base URL.
    assert {k for k in env if k.startswith("OLLAMA_")} == {"OLLAMA_BASE_URL"}
    # Every toggle the pod sets is pinned above or below; a new env name is a
    # deliberate edit of this table, never an accident.
    assert set(env) == OWUI_ENV_NAMES
    # v0.13.4 reads none of these; setting them would suggest a control that is gone.
    assert not {"ENABLE_DIRECT_CONNECTIONS", "ENABLE_DIRECT_INTEGRATIONS",
                "USER_PERMISSIONS_FEATURES_DIRECT_TOOL_SERVERS"} & set(env)
    # Exactly the two operator Secret references; nothing else is a credential.
    refs = {k: v["valueFrom"]["secretKeyRef"] for k, v in env.items() if "valueFrom" in v}
    assert refs == {
        "WEBUI_SECRET_KEY": {"name": "owui-secrets", "key": "webui-secret-key"},
        "OAUTH_CLIENT_SECRET": {"name": "owui-secrets", "key": "oidc-client-secret"},
    }
    # No agent, gateway, Qdrant or model connection setting reaches the pod.
    for name in env:
        assert not name.startswith(("QDRANT", "LLM_", "EMBED_", "RERANK_", "GATEWAY", "OTEL_",
                                    "OPENAI_API_", "FEEDBACK")), name
    text = json.dumps(dep)
    for forbidden in ("api-key", "apikey", "qdrant:6333", "openobserve-credentials"):
        assert forbidden not in text, forbidden
    assert dep["metadata"]["annotations"]["mainframe-rag/chat-retention-days"] == "45"
    mounts = {m["mountPath"]: m for m in container["volumeMounts"]}
    assert set(mounts) == {"/app/backend/data", "/tmp", "/etc/tls/private",
                           "/opt/mainframe-rag/openwebui", "/app/backend/open_webui/static", "/root"}
    # The root filesystem is read-only: every writable path is the claim or an emptyDir.
    pod_volumes = {v["name"]: v for v in pod["volumes"]}
    for writable in ("/tmp", "/app/backend/open_webui/static", "/root"):
        assert pod_volumes[mounts[writable]["name"]]["emptyDir"] == {}, writable
    assert mounts["/etc/tls/private"]["readOnly"] and mounts["/opt/mainframe-rag/openwebui"]["readOnly"]
    volumes = {v["name"]: v for v in pod["volumes"]}
    assert volumes[mounts["/app/backend/data"]["name"]]["persistentVolumeClaim"] == {
        "claimName": "rag-openwebui-data"}
    assert volumes[mounts["/tmp"]["name"]] == {"name": mounts["/tmp"]["name"], "emptyDir": {}}
    assert volumes[mounts["/etc/tls/private"]["name"]]["secret"] == {"secretName": "rag-openwebui-tls"}
    assert volumes[mounts["/opt/mainframe-rag/openwebui"]["name"]]["configMap"] == {
        "name": "rag-openwebui-pipe"}
    # The retention purge (ADR-0007 S2): same image and claim, the configured
    # window, a read-only root and no credential of any kind.
    assert purge["image"] == container["image"]
    assert purge["command"] == ["python3", "/opt/mainframe-rag/openwebui/purge_chats.py"]
    assert purge["args"] == ["--days", "45", "--data-dir", "/app/backend/data"]
    assert purge["securityContext"]["readOnlyRootFilesystem"] is True
    assert "env" not in purge and "ports" not in purge
    assert {m["mountPath"]: m.get("readOnly", False) for m in purge["volumeMounts"]} == {
        "/app/backend/data": False, "/tmp": False, "/opt/mainframe-rag/openwebui": True}


IDP_CA_PEM = ("-----BEGIN CERTIFICATE-----\nSURQLUNBLTE=\n-----END CERTIFICATE-----\n"
              "-----BEGIN CERTIFICATE-----\nSURQLUNBLTI=\n-----END CERTIFICATE-----\n")
CA_TRUST_FILE = "/etc/mainframe-rag/ca-trust/ca-bundle.crt"
# Open WebUI v0.13.4 (pinned image): the sign-in calls (discovery, token, JWKS,
# userinfo) use authlib's httpx client with trust_env on, which reads
# SSL_CERT_FILE and otherwise certifi (httpx/_config.py create_ssl_context);
# aiohttp (token refresh, utils/oauth.py) uses ssl.create_default_context(),
# whose OpenSSL default file is also SSL_CERT_FILE; requests reads
# REQUESTS_CA_BUNDLE. SSL_CERT_DIR or AIOHTTP_CLIENT_SESSION_SSL=<file> would
# only add a second, partial owner of the same trust.
CA_TRUST_ENV = {"SSL_CERT_FILE", "REQUESTS_CA_BUNDLE"}


def test_openwebui_idp_ca_bundle_is_optional_and_adds_only_its_trust(owui_chart):
    """With a bundle, a hardened init step writes the image's public stores (OpenSSL system
    bundle, certifi) plus the IdP CA into an emptyDir the app mounts read-only and every
    HTTP client points at; without one, no CA object, variable or init step renders."""
    plain = _owui(owui_chart)
    pod = plain["Deployment", "rag-openwebui"]["spec"]["template"]["spec"]
    assert "initContainers" not in pod
    assert not CA_TRUST_ENV & set(env_map(plain["Deployment", "rag-openwebui"], "openwebui"))
    assert ("ConfigMap", "rag-openwebui-idp-ca") not in plain
    assert "ca-trust" not in json.dumps(plain["Deployment", "rag-openwebui"])

    with_ca = _owui(owui_chart, {"openwebui": {
        **OWUI_ON["openwebui"], "oidc": {**OWUI_ON["openwebui"]["oidc"], "caBundle": IDP_CA_PEM}}})
    # Only the CA ConfigMap is added; every other object but the pod is unchanged.
    assert set(with_ca) - set(plain) == {("ConfigMap", "rag-openwebui-idp-ca")}
    for key, doc in plain.items():
        if key != ("Deployment", "rag-openwebui"):
            assert with_ca[key] == doc, key
    cm = with_ca["ConfigMap", "rag-openwebui-idp-ca"]
    script = (CHART / "files" / "openwebui" / "ca_trust.py").read_text(encoding="utf-8")
    assert cm["data"] == {"ca.crt": IDP_CA_PEM, "ca_trust.py": script}
    dep = with_ca["Deployment", "rag-openwebui"]
    pod = dep["spec"]["template"]["spec"]
    assert _hardening_violations(pod) == []
    # A changed bundle or script rolls the pod.
    assert dep["spec"]["template"]["metadata"]["annotations"]["checksum/idp-ca"] == hashlib.sha256(
        (IDP_CA_PEM + script).encode()).hexdigest()
    (init,) = pod["initContainers"]
    app = next(c for c in pod["containers"] if c["name"] == "openwebui")
    assert init["image"] == app["image"]
    assert init["securityContext"]["readOnlyRootFilesystem"] is True
    assert "env" not in init and "ports" not in init and "args" not in init
    # The shipped, tested script (test_openwebui_frontend_scripts.py): it loads
    # every IdP certificate and fails the init step on anything else.
    assert init["command"] == ["python3", "-I", "/etc/mainframe-rag/idp-ca/ca_trust.py"]
    # The public stores stay trusted: both defaults are read, then the IdP CA.
    for needle in ("certifi.where()", "openssl_cafile", '"/etc/mainframe-rag/idp-ca/ca.crt"',
                   f'"{CA_TRUST_FILE}"'):
        assert needle in script, needle
    volumes = {v["name"]: v for v in pod["volumes"]}
    init_mounts = {m["mountPath"]: m for m in init["volumeMounts"]}
    assert set(init_mounts) == {"/etc/mainframe-rag/idp-ca", "/etc/mainframe-rag/ca-trust"}
    assert init_mounts["/etc/mainframe-rag/idp-ca"]["readOnly"] is True
    assert volumes[init_mounts["/etc/mainframe-rag/idp-ca"]["name"]]["configMap"] == {
        "name": "rag-openwebui-idp-ca"}
    trust = init_mounts["/etc/mainframe-rag/ca-trust"]
    assert volumes[trust["name"]]["emptyDir"] == {}
    app_mounts = {m["mountPath"]: m for m in app["volumeMounts"]}
    assert app_mounts["/etc/mainframe-rag/ca-trust"] == {**trust, "readOnly": True}
    assert "/etc/mainframe-rag/idp-ca" not in app_mounts
    # The complete CA variable set, all on the combined file; nothing else changes.
    env = env_map(dep, "openwebui")
    assert {k: v["value"] for k, v in env.items() if k in CA_TRUST_ENV} == dict.fromkeys(
        CA_TRUST_ENV, CA_TRUST_FILE)
    assert set(env) == OWUI_ENV_NAMES | CA_TRUST_ENV
    assert not {"SSL_CERT_DIR", "AIOHTTP_CLIENT_SSL_CERT_FILE", "AIOHTTP_CLIENT_SESSION_SSL",
                "CURL_CA_BUNDLE"} & set(env)
    for name in ("proxy", "chat-purge"):
        container = next(c for c in pod["containers"] if c["name"] == name)
        assert "ca-trust" not in json.dumps(container), name


IDP_CA_REFUSAL = ("openwebui.oidc.caBundle must hold only PEM certificates (-----BEGIN CERTIFICATE----- "
                  "blocks, no key or other text); the value is not shown")
SECRET_KEY_BODY = "TUlJRXZRSUJBREFOQmdrcWhraUc5dzBCQVFFRkFBU0NCS2N3Z2dTakFnRUFBb0lCQVFDN0tFWV9TRUNSRVQ="


@pytest.mark.parametrize("bad", [
    "  \n", "not a certificate",
    "-----BEGIN CERTIFICATE-----\n%%%\n-----END CERTIFICATE-----\n",
    IDP_CA_PEM + "trailing junk\n",
    f"-----BEGIN PRIVATE KEY-----\n{SECRET_KEY_BODY}\n-----END PRIVATE KEY-----\n",
    IDP_CA_PEM + f"-----BEGIN RSA PRIVATE KEY-----\n{SECRET_KEY_BODY}\n-----END RSA PRIVATE KEY-----\n",
])
def test_openwebui_idp_ca_bundle_refuses_blank_or_garbage_without_echoing_it(owui_chart, bad):
    """Fixed text only: a schema pattern would make Helm print the rejected value (a
    pasted private key). A PEM-shaped corrupt body passes the chart (no X.509
    parse); the ca-trust init step refuses it and the pod is not Ready."""
    values = _owui_values()
    values["openwebui"]["oidc"]["caBundle"] = bad
    r = _helm_template_with_values(values, chart=owui_chart)
    assert r.returncode != 0 and IDP_CA_REFUSAL in r.stderr
    assert "rag-openwebui" not in r.stdout
    for leaked in (SECRET_KEY_BODY, "PRIVATE KEY", "junk", "not a certificate", "SURQLUNB", "%%%"):
        assert leaked not in r.stderr, leaked


def test_openwebui_idp_ca_bundle_schema_checks_the_type_only():
    """The schema keeps a type check (a string cannot be echoed by it) and no
    pattern, so the content check is the template's fixed-text refusal."""
    schema = json.loads((CHART / "values.schema.json").read_text(encoding="utf-8"))
    ca = schema["properties"]["openwebui"]["properties"]["oidc"]["properties"]["caBundle"]
    assert ca["type"] == "string" and "pattern" not in ca


def test_openwebui_claim_is_kept_rwo_on_the_block_class(owui_chart):
    docs = _owui(owui_chart, {"storage": {"className": "fast-block"},
                              "openwebui": {**OWUI_ON["openwebui"], "storageSize": "25Gi"}})
    pvc = docs["PersistentVolumeClaim", "rag-openwebui-data"]
    assert pvc["metadata"]["annotations"] == {"helm.sh/resource-policy": "keep"}
    assert pvc["spec"] == {"accessModes": ["ReadWriteOnce"], "storageClassName": "fast-block",
                           "resources": {"requests": {"storage": "25Gi"}}}
    values = _owui_values()
    values["storage"] = {"className": "nfs-client"}
    r = _helm_template_with_values(values, chart=owui_chart)
    assert r.returncode != 0 and "storage" in r.stderr


def test_openwebui_service_and_route_are_tls_reencrypt_with_the_namespace_ca(owui_chart):
    docs = _owui(owui_chart)
    svc = docs["Service", "rag-openwebui"]
    assert svc["metadata"]["annotations"] == {
        "service.beta.openshift.io/serving-cert-secret-name": "rag-openwebui-tls"}
    assert svc["spec"] == {"type": "ClusterIP", "selector": {"app": "rag-openwebui"},
                           "ports": [{"name": "https", "port": 8443, "targetPort": "https"}]}
    route = docs["Route", "rag-openwebui"]
    assert route["spec"]["host"] == "docs.apps.example.internal"
    assert route["spec"]["to"] == {"kind": "Service", "name": "rag-openwebui"}
    assert "alternateBackends" not in route["spec"]
    assert route["spec"]["port"] == {"targetPort": "https"}
    tls = route["spec"]["tls"]
    assert tls["termination"] == "reencrypt" and tls["insecureEdgeTerminationPolicy"] == "Redirect"
    assert tls["destinationCACertificate"].strip() == FAKE_CA
    assert set(tls) == {"termination", "insecureEdgeTerminationPolicy", "destinationCACertificate"}


def _owui_egress_allows(policy, peer_ns, peer_pod_labels, ip, proto, port, release_ns="ns"):
    """Independent egress semantics: a podSelector peer is a pod of the release
    namespace, a namespaceSelector peer a pod of a matching namespace (by
    name expression), an ipBlock peer an address inside the CIDR."""
    import ipaddress

    for rule in policy["spec"]["egress"]:
        if (proto, port) not in {(p["protocol"], p["port"]) for p in rule["ports"]}:
            continue
        for peer in rule["to"]:
            if set(peer) == {"podSelector"}:
                want = peer["podSelector"]["matchLabels"]
                if peer_ns == release_ns and all(peer_pod_labels.get(k) == v for k, v in want.items()):
                    return True
            elif set(peer) == {"namespaceSelector"}:
                (expr,) = peer["namespaceSelector"]["matchExpressions"]
                assert expr["key"] == "kubernetes.io/metadata.name" and expr["operator"] == "In"
                if peer_ns in expr["values"]:
                    return True
            elif set(peer) == {"ipBlock"}:
                assert set(peer["ipBlock"]) == {"cidr"}
                if ip and ipaddress.ip_address(ip) in ipaddress.ip_network(peer["ipBlock"]["cidr"]):
                    return True
            else:
                raise AssertionError(f"unexpected peer shape: {peer}")
    return False


def test_openwebui_policy_admits_the_router_only_and_egresses_to_agent_dns_and_idp(owui_chart):
    docs = _owui(owui_chart, {"networkPolicy": {"enabled": False, "allowedNamespaces": []}})
    # Rendered even with the agent policy off: it is the front end's egress control.
    policy = docs["NetworkPolicy", "rag-openwebui"]
    assert POLICY_KEY not in docs
    spec = policy["spec"]
    assert spec["podSelector"] == {"matchLabels": {"app": "rag-openwebui"}}
    assert spec["policyTypes"] == ["Ingress", "Egress"]
    assert spec["ingress"] == [{"from": [{"namespaceSelector": {"matchLabels": ROUTER_LABEL}}],
                                "ports": [{"protocol": "TCP", "port": 8443}]}]
    # Only the proxy port is exposed; the app itself listens on 127.0.0.1:8080.
    svc = docs["Service", "rag-openwebui"]["spec"]
    assert [p["port"] for p in svc["ports"]] == [8443] and svc["ports"][0]["targetPort"] == "https"
    owui = next(c for c in docs["Deployment", "rag-openwebui"]["spec"]["template"]["spec"]["containers"]
                if c["name"] == "openwebui")
    assert "ports" not in owui
    # Every egress rule carries an explicit port: no rule opens all ports.
    assert all(rule.get("ports") and all("port" in p for p in rule["ports"]) for rule in spec["egress"])
    agent = {"app": "rag-agent"}
    assert _owui_egress_allows(policy, "ns", agent, None, "TCP", 8080)
    # Counterexamples: other pods or ports of the namespace, Qdrant, OpenObserve,
    # the feedback store, the agent of another namespace, the model gateway.
    for labels, port in (({"app": "rag-agent"}, 8443), ({"app": "qdrant"}, 6333),
                         ({"app": "openobserve"}, 5080), ({"app": "rag-feedback"}, 8080), ({}, 8080)):
        assert not _owui_egress_allows(policy, "ns", labels, None, "TCP", port), (labels, port)
    assert not _owui_egress_allows(policy, "other", agent, None, "TCP", 8080)
    for dns_ns in ("openshift-dns", "kube-system"):
        assert _owui_egress_allows(policy, dns_ns, {}, None, "UDP", 53)
    assert not _owui_egress_allows(policy, "openshift-ingress", {}, None, "UDP", 53)
    # IdP back channel: only the listed CIDRs, only the listed port.
    assert _owui_egress_allows(policy, None, {}, "10.20.0.77", "TCP", 8443)
    assert _owui_egress_allows(policy, None, {}, "10.21.0.8", "TCP", 8443)
    for ip, port in (("10.21.0.9", 8443), ("10.20.0.77", 443), ("8.8.8.8", 443), ("1.1.1.1", 53)):
        assert not _owui_egress_allows(policy, None, {}, ip, "TCP", port), (ip, port)
    # No empty (everything) peer and no 0.0.0.0/0.
    rules = spec["egress"]
    assert all(peer for r in rules for peer in r["to"])
    assert "0.0.0.0/0" not in json.dumps(rules)


def test_openwebui_pipe_configmap_carries_the_repository_files_and_their_hashes(owui_chart):
    import hashlib

    cm = _owui(owui_chart)["ConfigMap", "rag-openwebui-pipe"]
    installer = (CHART / "files" / "openwebui" / "provision_pipe.py").read_text(encoding="utf-8")
    purge = (CHART / "files" / "openwebui" / "purge_chats.py").read_text(encoding="utf-8")
    shared = (CHART / "files" / "openwebui" / "prompts.json").read_text(encoding="utf-8")
    prompts_installer = (CHART / "files" / "openwebui" / "provision_prompts.py").read_text(encoding="utf-8")
    assert cm['data'] == {'docs_pipe.py': OWUI_PIPE, 'provision_pipe.py': installer, 'purge_chats.py': purge,
                          'prompts.json': shared, 'provision_prompts.py': prompts_installer}
    assert cm["metadata"]["annotations"] == {
        "mainframe-rag/docs-pipe-sha256": hashlib.sha256(OWUI_PIPE.encode()).hexdigest(),
        "mainframe-rag/provision-pipe-sha256": hashlib.sha256(installer.encode()).hexdigest(),
        "mainframe-rag/purge-chats-sha256": hashlib.sha256(purge.encode()).hexdigest(),
        "mainframe-rag/shared-prompts-sha256": hashlib.sha256(shared.encode()).hexdigest(),
        "mainframe-rag/provision-prompts-sha256": hashlib.sha256(prompts_installer.encode()).hexdigest(),
    }


RATINGS_ON = {**FEEDBACK_ON, "openwebui": {"ratings": {"enabled": True}}}


def _ratings_shipped(docs) -> bool:
    """Whether a render carries ratings on every surface the switch drives: the Pipe
    ConfigMap Action, the pod's answer reference and the proxy allow-list."""
    surfaces = (
        "rating_action.py" in docs["ConfigMap", "rag-openwebui-pipe"]["data"],
        "RAG_ANSWER_REFERENCE" in env_map(docs["Deployment", "rag-openwebui"], "openwebui"),
        "/api/chat/actions" in docs["ConfigMap", "rag-openwebui-proxy"]["data"]["nginx.conf"],
    )
    assert len(set(surfaces)) == 1, surfaces
    return surfaces[0]


@pytest.mark.parametrize(("extra", "shipped"), [
    (None, False),  # feedback store off (its default): no ratings
    (FEEDBACK_ON, True),  # unset follows the feedback store
    ({**FEEDBACK_ON, "openwebui": {"ratings": {"enabled": False}}}, False),  # explicit off
    (RATINGS_ON, True),  # explicit on, with the store
], ids=["default", "feedback-on", "feedback-on-ratings-off", "explicit-on"])
def test_openwebui_ratings_follow_the_feedback_store_unless_set(owui_chart, extra, shipped):
    """Ratings are on wherever the feedback store is on, unless
    openwebui.ratings.enabled is set; an explicit false (Helm's `default`
    would read it as unset) keeps them off beside the store."""
    with open(CHART / "values.yaml", encoding="utf-8") as f:
        assert yaml.safe_load(f)["openwebui"]["ratings"] == {}
    docs = _owui(owui_chart, extra)
    assert _ratings_shipped(docs) is shipped
    if extra is FEEDBACK_ON:
        assert docs == _owui(owui_chart, RATINGS_ON)
    if extra is not None and not shipped:
        # Explicit false beside the store renders the Open WebUI objects
        # exactly as the docs-only front end does.
        docs_only = _owui(owui_chart)
        for key in (("ConfigMap", "rag-openwebui-pipe"), ("ConfigMap", "rag-openwebui-proxy"),
                    ("Deployment", "rag-openwebui")):
            assert docs[key] == docs_only[key], key


def test_openwebui_ratings_are_off_without_the_feedback_store_and_change_nothing(owui_chart):
    """With ratings off (the default without the feedback store) the
    Pipe ConfigMap and the pod environment are exactly the docs-only ones."""
    docs = _owui(owui_chart)
    # The shared prompt files ride the same ConfigMap unconditionally.
    assert set(docs["ConfigMap", "rag-openwebui-pipe"]["data"]) == {
        "docs_pipe.py", "provision_pipe.py", "purge_chats.py",
        "prompts.json", "provision_prompts.py"}
    env = env_map(docs["Deployment", "rag-openwebui"], "openwebui")
    assert "RAG_ANSWER_REFERENCE" not in env
    assert docs == _owui(owui_chart, {"openwebui": {"ratings": {"enabled": False}}})


def test_openwebui_ratings_ship_the_repository_action_and_the_reference_switch(owui_chart):
    import hashlib

    docs = _owui(owui_chart, RATINGS_ON)
    cm = docs["ConfigMap", "rag-openwebui-pipe"]
    action = (CHART / "files" / "openwebui" / "rating_action.py").read_text(encoding="utf-8")
    assert cm["data"]["rating_action.py"] == action
    assert cm["metadata"]["annotations"]["mainframe-rag/rating-action-sha256"] == (
        hashlib.sha256(action.encode()).hexdigest())
    env = env_map(docs["Deployment", "rag-openwebui"], "openwebui")
    assert env["RAG_ANSWER_REFERENCE"] == {"name": "RAG_ANSWER_REFERENCE", "value": "true"}
    # Open WebUI's own ratings and evaluations stay off: ratings live in the
    # agent's feedback store only (ADR-0005).
    assert env["ENABLE_MESSAGE_RATING"]["value"] == "false"
    assert set(env) == OWUI_ENV_NAMES | {"RAG_ANSWER_REFERENCE"}


def test_openwebui_ratings_require_the_feedback_store():
    values = _owui_values({"ratings": {"enabled": True}})
    r = _helm_template_with_values(values)
    assert r.returncode != 0
    assert ("openwebui.ratings.enabled=true requires feedback.enabled=true: Open WebUI ratings "
            "are stored only by the agent's feedback store (ADR-0005)") in r.stderr


# Open WebUI v0.13.4 folder ids are str(uuid.uuid4()) (models/folders.py).
FOLDER_ID = "0b9d6f3e-6c1a-4f43-9a51-2d3c8e7f1a00"
ALLOWED_PATHS = [
    "/", "/c/3f2a", "/auth", "/admin/users", "/_app/immutable/chunks/a.js", "/static/loader.js",
    "/favicon.png", "/manifest.json", "/health", "/health/db", "/oauth/oidc/login",
    "/oauth/oidc/callback", "/ws/socket.io/", "/api/config", "/api/version", "/api/models",
    "/api/chat/completions", "/api/chat/completed", "/api/tasks/stop/x",
    "/api/v1/auths/", "/api/v1/auths/api_key", "/api/v1/chats/list", "/api/v1/chats/abc",
    "/api/v1/users/user/settings", "/api/v1/models/list", "/api/v1/groups/",
    "/api/v1/functions/id/mainframe_rag_docs", "/api/v1/functions/create",
    "/api/v1/configs/banners",
    # Share-link view: the SPA shell only; its data is /api/v1/chats/share/<id>.
    "/s", "/s/3f2a", "/api/v1/chats/share/3f2a", "/api/v1/chats/3f2a/share",
    "/api/chat/actions/mainframe_rag_rating.up", "/api/chat/actions/mainframe_rag_rating.down",
    # Chat folders: the folder page, list/create, read/delete one,
    # rename/settings, move, expand, mark read, and the owner's folder chat list.
    f"/folders/{FOLDER_ID}", "/api/v1/folders/", "/api/v1/folders", f"/api/v1/folders/{FOLDER_ID}",
    f"/api/v1/folders/{FOLDER_ID}/update", f"/api/v1/folders/{FOLDER_ID}/update/parent",
    f"/api/v1/folders/{FOLDER_ID}/update/expanded", f"/api/v1/folders/{FOLDER_ID}/read",
    f"/api/v1/folders/{FOLDER_ID}/shared/chats",
    # v0.13.x folder page: its filters (the folder's chat tags and chat
    # authors) and a chat's status on the folder board, behind the folder read check.
    f"/api/v1/folders/{FOLDER_ID}/tags", f"/api/v1/folders/{FOLDER_ID}/users",
    f"/api/v1/folders/{FOLDER_ID}/chats/{FOLDER_ID}/status",
]
DENIED_PATHS = [
    "/api/v1/files/", "/api/v1/files", "/api/v1/files/abc/content", "/api/v1/retrieval/process/text",
    "/api/v1/retrieval/config", "/api/v1/knowledge/", "/api/v1/knowledge/create", "/api/v1/audio/transcriptions",
    "/api/v1/images/generations", "/api/v1/memories/add", "/api/v1/notes/", "/api/v1/channels/",
    "/api/v1/utils/code/execute", "/api/v1/utils/db/download", "/api/v1/pipelines/",
    "/api/v1/scim/v2/Users", "/api/v1/terminals/", "/api/v1/search", "/api/v1/skills/",
    "/api/v1/evaluations/feedbacks", "/api/v1/automations/", "/openai/chat/completions",
    "/ollama/api/chat", "/docs", "/openapi.json", "/api/version/updates", "/api/changelog",
    "/api/chat", "/api/v1", "/api/v1/", "/api/", "/api", "/api/v1/chatsX", "/api/v1/auths_x",
    "/API/v1/files/", "/api/v1/files/../files/", "/ws", "/oauthx", "/health/x",
    "/sx", "/s3f2a", "/share", "/S/3f2a",
    # Only the repository rating Action's two buttons.
    "/api/chat/actions/", "/api/chat/actions/community_x", "/api/chat/actions/community_x.up",
    "/api/chat/actions/mainframe_rag_rating", "/api/chat/actions/mainframe_rag_rating.sideways",
    "/api/chat/actions/mainframe_rag_rating.up/x", "/api/chat/actions/mainframe_rag_ratingXup",
    # Folder sharing stays off (ADR-0007 S2): the grant route (its only
    # writer in v0.13.4), the shared-folder list, and any other folder route.
    f"/api/v1/folders/{FOLDER_ID}/access/update", "/api/v1/folders/shared",
    "/api/v1/folders/shared/chats", f"/api/v1/folders/{FOLDER_ID}/update/x",
    f"/api/v1/folders/{FOLDER_ID}/shared", f"/api/v1/folders/{FOLDER_ID}/chats",
    "/api/v1/foldersX", "/api/v1/folders/ABC", "/api/v1/folders/a/b",
    # v0.13.x: the refresh-token session API under the allowed auths
    # prefix, Tether (no admin switch), comments, videos, the notifications
    # inbox and a folder's automations stay refused.
    "/api/v1/auths/sessions", "/api/v1/auths/sessions/", "/api/v1/auths/sessions/refresh",
    "/api/v1/auths/sessions/requests", "/api/v1/auths/sessions/exchange",
    "/api/v1/auths/sessions/3f2a/authorize", "/api/v1/tether/connect", "/api/v1/tether/",
    "/api/v1/comments/", "/api/v1/videos/generations", "/api/v1/notifications/inbox/count",
    f"/api/v1/folders/{FOLDER_ID}/automations", f"/api/v1/folders/{FOLDER_ID}/chats/x/status",
    f"/api/v1/folders/{FOLDER_ID}/chats/{FOLDER_ID}/status/x",
]


def _proxy_conf():
    return (CHART / "files" / "openwebui" / "proxy.nginx.conf").read_text(encoding="utf-8")


def _allow_regexes():
    import re
    conf = _proxy_conf()
    block = re.search(r"map \$uri \$owui_allowed \{(.*?)\n    \}", conf, re.DOTALL).group(1)
    # nginx tries a map's regexes in order and the first match decides (a "0"
    # entry carves a denied path out of a broader allowed prefix).
    entries = re.findall(r"^\s*~(\S+)\s+([01]);\s*$", block, re.MULTILINE)
    # Anything the Route list does not admit falls to the installer map, whose
    # own default is deny: deny stays the default for every client.
    assert re.search(r"^\s*default\s+\$owui_installer_allowed;\s*$", block, re.MULTILINE), \
        "unlisted paths must fall to the loopback installer map"
    assert entries, "no allow-list entries"
    return [(re.compile(e), value == "1") for e, value in entries]


def _installer_regexes():
    import re
    conf = _proxy_conf()
    block = re.search(r'map "\$remote_addr \$uri" \$owui_installer_allowed \{(.*?)\n    \}',
                      conf, re.DOTALL).group(1)
    lines = [line.strip() for line in block.strip().splitlines() if line.strip() and
             not line.strip().startswith("#")]
    assert lines[0] == "default 0;", "deny must be the installer map's default"
    entries = [re.fullmatch(r'"~(\^127\\\.0\\\.0\\\.1 /\S+)" 1;', line) for line in lines[1:]]
    assert entries and all(entries), "every installer entry is anchored on the loopback source"
    return [re.compile(m.group(1)) for m in entries]


def _proxy_admits(remote, uri):
    """nginx's decision: the Route allow-list, else the loopback installer map."""
    decided = next((allowed for r, allowed in _allow_regexes() if r.search(uri)), None)
    if decided is not None:
        return decided
    return any(r.search(f"{remote} {uri}") for r in _installer_regexes())


ROUTE_PEER = "10.128.2.17"  # the OpenShift router; never a loopback source
PROMPT_ID = "0b6f9a52-3c1d-4e8f-9a7b-2d4c6e8f0a1b"
INSTALLER_PROMPT_PATHS = [
    "/api/v1/prompts/list", "/api/v1/prompts/create", f"/api/v1/prompts/id/{PROMPT_ID}/update",
    f"/api/v1/prompts/id/{PROMPT_ID}/toggle", f"/api/v1/prompts/id/{PROMPT_ID}/delete",
    # v0.12.4 and later change a prompt's sharing only through this route.
    f"/api/v1/prompts/id/{PROMPT_ID}/access/update",
]
NEVER_PROMPT_PATHS = [
    "/api/v1/prompts/tags", f"/api/v1/prompts/id/{PROMPT_ID}", f"/api/v1/prompts/id/{PROMPT_ID}/history",
    f"/api/v1/prompts/id/{PROMPT_ID}/access/updatex", f"/api/v1/prompts/id/{PROMPT_ID}/update/meta",
    f"/api/v1/prompts/id/{PROMPT_ID}/update/version", "/api/v1/prompts/id/x/update",
    "/api/v1/prompts/create/x", "/api/v1/prompts/listx", "/api/v1/prompts//create",
]


def test_openwebui_proxy_allow_list_admits_exactly_the_pilot_paths():
    for remote in (ROUTE_PEER, "127.0.0.1"):
        for path in ALLOWED_PATHS:
            assert _proxy_admits(remote, path), (remote, path)
        for path in DENIED_PATHS + NEVER_PROMPT_PATHS:
            assert not _proxy_admits(remote, path), (remote, path)


def test_openwebui_proxy_admits_the_prompt_writes_only_from_the_pod_loopback():
    """The shared-prompt installer runs in the pod and connects from 127.0.0.1; prompt
    writes are admitted for that source only, so no Route client reaches one (the chat
    `/` menu reads only GET /api/v1/prompts/, already listed)."""
    assert _proxy_admits(ROUTE_PEER, "/api/v1/prompts/")
    for path in INSTALLER_PROMPT_PATHS:
        assert _proxy_admits("127.0.0.1", path), path
        for remote in (ROUTE_PEER, "127.0.0.2", "10.0.0.1"):
            assert not _proxy_admits(remote, path), (remote, path)
    # The source is a prefix of the decided string: a path cannot carry it.
    assert not _proxy_admits(ROUTE_PEER, "/x 127.0.0.1 /api/v1/prompts/create")


def test_openwebui_proxy_config_matches_the_decoded_uri_and_forwards_the_original_uri():
    """ADR-0007 E1: nginx decides on its decoded, normalised $uri and forwards the request
    line unchanged, so nginx and uvicorn see the same path; anything else is a fixed 403.
    Checked on the default render's one location."""
    import re
    conf = _proxy_conf_rendered(ratings=True, images=False)
    assert re.search(r"^\s*merge_slashes\s+on;", conf, re.MULTILINE)
    assert re.search(r"^\s*server_tokens\s+off;", conf, re.MULTILINE)
    assert re.search(r"^\s*listen\s+8443\s+ssl;", conf, re.MULTILINE)
    assert "server 127.0.0.1:8080;" in conf
    # The URI the upstream sees is the original one: no URI part on proxy_pass,
    # no rewrite of any kind, and nothing else may change $uri before the check.
    proxy_passes = re.findall(r"^\s*proxy_pass\s+(\S+);", conf, re.MULTILINE)
    assert proxy_passes == ["http://owui_upstream"]
    assert not re.search(r"^\s*(rewrite|set\s+\$uri|try_files|alias|root)\b", _proxy_conf(), re.MULTILINE)
    assert re.search(r'if \(\$owui_allowed = 0\) \{\s*return 403 "denied\\n";\s*\}', conf)
    # The check precedes the proxy_pass inside the one location.
    assert conf.index("$owui_allowed = 0") < conf.index("proxy_pass http://")
    assert len(re.findall(r"^\s*location\b", conf, re.MULTILINE)) == 1
    # No request content in logs (ADR-0007 S4): the access log is off.
    assert re.search(r"^\s*access_log\s+off;", conf, re.MULTILINE)
    # Streaming and socket.io upgrade.
    for needle in ("proxy_http_version 1.1;", "proxy_buffering off;", "$http_upgrade", "ssl_protocols TLSv1.2 TLSv1.3;"):
        assert needle in conf, needle
    assert "client_max_body_size 1m;" in conf
    assert "55m" not in conf


def _locations(conf):
    """Each location's match and its directive lines (comments and blanks dropped)."""
    import re
    found = {}
    for match, body in re.findall(r"^        location ([^{]+?) \{\n(.*?)^        \}\n", conf, re.MULTILINE | re.DOTALL):
        found[match] = [line.strip() for line in body.splitlines()
                        if line.strip() and not line.strip().startswith("#")]
    return found


def test_openwebui_proxy_chat_images_location_repeats_the_allow_list_location():
    """With chat images on, the one exact completions location raises only its body
    cap. It repeats every directive of `location /`, the allow-list check first,
    so ADR-0007 E1 is unchanged; nothing else differs."""
    locations = _locations(_proxy_conf())
    assert set(locations) == {"/", "= /api/chat/completions"}
    images = locations["= /api/chat/completions"]
    assert images[0] == "client_max_body_size 55m;"
    assert images[1:] == locations["/"]
    assert locations["/"][:3] == ["if ($owui_allowed = 0) {", 'return 403 "denied\\n";', "}"]
    # The default render keeps the one allow-list location.
    assert set(_locations(_proxy_conf_rendered(ratings=True, images=False))) == {"/"}


def test_openwebui_proxy_completions_cap_fits_the_conversation_images():
    """The browser resends every earlier image of a
    temporary chat each turn. 55m is the smallest whole MiB that holds the
    1 MiB text cap plus 8 images of the agent's per-image byte cap, base64."""
    import math

    from mainframe_rag.config import Settings

    max_bytes = Settings.model_fields["chat_image_max_bytes"].default
    needed = 1024 * 1024 + 8 * 4 * math.ceil(max_bytes / 3)
    assert math.ceil(needed / (1024 * 1024)) == 55
    assert "client_max_body_size 55m;" in CHAT_IMAGES_LOCATION


RATINGS_ALLOW = (
    "        # The repository rating Action's two buttons only (#1255): the handler\n"
    "        # checks the Function is an active, surfaced Action; its id is fixed.\n"
    "        ~^/api/chat/actions/mainframe_rag_rating\\.(up|down)$ 1;\n"
)
# The chat-images location, removed from the render while images are off.
CHAT_IMAGES_LOCATION = (
    "\n"
    "        # Pasted images (#1287), rendered only while chat images are on. The\n"
    "        # browser resends every earlier image of a temporary chat each turn, so\n"
    "        # the completions body carries the conversation's images: 8 images\n"
    "        # (decision 7) x ceil(5242880 * 4 / 3) base64 bytes = 53.3 MiB, plus\n"
    "        # the 1 MiB text cap above, is 54.3 MiB; rounded up to 55m. Every\n"
    '        # directive of "location /" is repeated, the allow-list check included,\n'
    "        # so the allow-list (E1) is unchanged: only this path's body cap grows.\n"
    "        location = /api/chat/completions {\n"
    "            client_max_body_size 55m;\n"
    "            if ($owui_allowed = 0) {\n"
    '                return 403 "denied\\n";\n'
    "            }\n"
    "            proxy_pass http://owui_upstream;\n"
    "            proxy_http_version 1.1;\n"
    "            proxy_set_header Host $http_host;\n"
    "            proxy_set_header X-Forwarded-For $remote_addr;\n"
    "            proxy_set_header X-Forwarded-Proto https;\n"
    "            proxy_set_header Upgrade $http_upgrade;\n"
    "            proxy_set_header Connection $owui_connection;\n"
    "            proxy_buffering off;\n"
    "            proxy_read_timeout 600s;\n"
    "            proxy_send_timeout 600s;\n"
    "        }\n"
)
# sha256 of proxy.nginx.conf without its chat-images location. The images-off
# render must equal it byte for byte; an allow-list change updates this pin
# deliberately.
PRE_1287_PROXY_SHA256 = "9c0cf47f364fc80ee310317945848b9ac6a09ae213e10be26471f4e8f9104926"


def _proxy_conf_rendered(*, ratings, images):
    """The allow-list as rendered: the file without its rating Action block
    when ratings are off and without its chat-images location when
    images are off. Each block occurs exactly once in the file."""
    conf = _proxy_conf()
    assert conf.count(RATINGS_ALLOW) == 1
    assert conf.count(CHAT_IMAGES_LOCATION) == 1
    if not ratings:
        conf = conf.replace(RATINGS_ALLOW, "")
    if not images:
        conf = conf.replace(CHAT_IMAGES_LOCATION, "")
    return conf


def test_openwebui_proxy_images_off_render_is_the_pinned_file():
    assert hashlib.sha256(_proxy_conf_rendered(ratings=True, images=False).encode()).hexdigest() == (
        PRE_1287_PROXY_SHA256)


IMAGES_ON = {"models": {"reasoning": {"chatImagesEnabled": True}}}


@pytest.mark.parametrize("route", [600, 601])
def test_openwebui_proxy_idle_limits_follow_the_route_timeout_only_above_600(owui_chart, route):
    """ROUTE_TIMEOUT_S's seam in the proxy: up to 600 s (the shipped 300 included) the config
    is the repository file byte for byte; above it the read and send idle limits of both
    locations take the Route's value, so the proxy never cuts a wait the Route allows."""
    docs = _owui(owui_chart, {**RATINGS_ON, **IMAGES_ON, "route": {"timeoutSeconds": route}})
    want = _proxy_conf()
    if route > 600:
        for name in ("proxy_read_timeout", "proxy_send_timeout"):
            assert want.count(f"{name} 600s;") == 2
            want = want.replace(f"{name} 600s;", f"{name} {route}s;")
    assert docs["ConfigMap", "rag-openwebui-proxy"]["data"] == {"nginx.conf": want}
    assert docs["Route", "rag-openwebui"]["metadata"]["annotations"] == {
        "haproxy.router.openshift.io/timeout": f"{route}s"}


@pytest.mark.parametrize("images", [False, True], ids=["images-off", "images-on"])
@pytest.mark.parametrize("ratings", [False, True], ids=["ratings-off", "ratings-on"])
def test_openwebui_proxy_configmap_carries_the_repository_config(owui_chart, ratings, images):
    """Ratings and images on: the repository file verbatim. Ratings off: no rating Action
    block, so no /api/chat/actions path is admitted (ADR-0007 E1); images off: no
    completions location, so every body keeps the 1m cap. The proxy checksum follows."""
    extra = {**(RATINGS_ON if ratings else {}), **(IMAGES_ON if images else {})}
    docs = _owui(owui_chart, extra)
    cm = docs["ConfigMap", "rag-openwebui-proxy"]
    text = _proxy_conf_rendered(ratings=ratings, images=images)
    assert ("/api/chat/actions" in text) is ratings
    assert ("location = /api/chat/completions" in text) is images
    if ratings and images:
        assert text == _proxy_conf()
    assert cm["data"] == {"nginx.conf": text}
    assert cm["metadata"]["annotations"] == {
        "mainframe-rag/proxy-config-sha256": hashlib.sha256(text.encode()).hexdigest()}
    annotations = docs["Deployment", "rag-openwebui"]["spec"]["template"]["metadata"]["annotations"]
    assert annotations["checksum/proxy-config"] == hashlib.sha256(text.encode()).hexdigest()
    # Not rendered (and the default render unchanged) when the front end is off.
    default = run_new_template({}, chart=owui_chart)
    assert ("ConfigMap", "rag-openwebui-proxy") not in default


# Open WebUI variables chat images set when on, in place of the
# not-vision-capable model default they set when off.
CHAT_IMAGES_ENV = {"RAG_CHAT_IMAGES", "RAG_FILE_MAX_SIZE", "RAG_FILE_MAX_COUNT",
                   "FILE_IMAGE_COMPRESSION_WIDTH", "FILE_IMAGE_COMPRESSION_HEIGHT", "WEBUI_BANNERS"}


def test_openwebui_chat_images_off_declares_the_models_not_vision_capable(owui_chart):
    """Off (the default), Open WebUI's model default marks
    every model, the docs Pipe's entries included, not image-capable, so the
    browser refuses a paste up front; no image variable is set."""
    env = env_map(_owui(owui_chart)["Deployment", "rag-openwebui"], "openwebui")
    assert json.loads(env["DEFAULT_MODEL_METADATA"]["value"]) == {"capabilities": {"vision": False}}
    assert not CHAT_IMAGES_ENV & set(env)
    # An explicit false renders the Open WebUI objects exactly as unset does.
    explicit = _owui(owui_chart, {"models": {"reasoning": {"chatImagesEnabled": False}}})
    default = _owui(owui_chart)
    for key in (("ConfigMap", "rag-openwebui-proxy"), ("Deployment", "rag-openwebui")):
        assert explicit[key] == default[key], key


def test_openwebui_chat_images_on_sets_the_caps_banner_and_pipe_switch(owui_chart):
    """The Pipe switch, browser caps and one banner replace the model default and the agent
    gets CHAT_IMAGES_ENABLED. The browser caps equal the agent's Settings defaults, so a
    paste the browser admits is one the agent admits."""
    from mainframe_rag.config import Settings

    docs = _owui(owui_chart, IMAGES_ON)
    env = env_map(docs["Deployment", "rag-openwebui"], "openwebui")
    assert set(env) == (OWUI_ENV_NAMES - {"DEFAULT_MODEL_METADATA"}) | CHAT_IMAGES_ENV
    plain = {k: v["value"] for k, v in env.items() if k in CHAT_IMAGES_ENV}
    assert plain["RAG_CHAT_IMAGES"] == "true"
    fields = Settings.model_fields
    # Open WebUI's RAG_FILE_MAX_SIZE is in MB of 1048576 bytes (MessageInput.svelte).
    assert int(plain["RAG_FILE_MAX_SIZE"]) * 1048576 == fields["chat_image_max_bytes"].default
    assert int(plain["RAG_FILE_MAX_COUNT"]) == fields["chat_image_max_count"].default
    assert (int(plain["FILE_IMAGE_COMPRESSION_WIDTH"]) * int(plain["FILE_IMAGE_COMPRESSION_HEIGHT"])
            == fields["chat_image_max_pixels"].default)
    # v0.13.4 BannerModel: a missing or mistyped field drops every banner.
    banners = json.loads(plain["WEBUI_BANNERS"])
    assert len(banners) == 1
    banner = banners[0]
    assert set(banner) == {"id", "type", "content", "dismissible", "timestamp"}
    assert banner["id"] == "mainframe-rag-chat-images" and banner["type"] == "info"
    assert banner["dismissible"] is True and type(banner["timestamp"]) is int
    assert isinstance(banner["content"], str) and "temporary chat" in banner["content"]
    agent = env_map(docs["Deployment", "rag-agent"])
    assert agent["CHAT_IMAGES_ENABLED"]["value"] == "true"


RESEARCH_ON = {"models": {"reasoning": {"researchModeEnabled": True}}}


def test_openwebui_research_switch_follows_the_agents_switch(owui_chart):
    """ADR-0013 D5 pt 13: one chart value sets the agent's switch and the Pipe's
    RAG_RESEARCH_MODE. Off (unset or false) the Open WebUI objects render exactly as
    before; the default entry stays the standard depth either way."""
    default = _owui(owui_chart)
    env = env_map(default["Deployment", "rag-openwebui"], "openwebui")
    assert "RAG_RESEARCH_MODE" not in env
    assert "RESEARCH_MODE_ENABLED" not in env_map(default["Deployment", "rag-agent"])
    explicit = _owui(owui_chart, {"models": {"reasoning": {"researchModeEnabled": False}}})
    for key in (("ConfigMap", "rag-openwebui-proxy"), ("Deployment", "rag-openwebui")):
        assert explicit[key] == default[key], key
    docs = _owui(owui_chart, RESEARCH_ON)
    on = env_map(docs["Deployment", "rag-openwebui"], "openwebui")
    assert set(on) == set(env) | {"RAG_RESEARCH_MODE"}
    assert on["RAG_RESEARCH_MODE"]["value"] == "true"
    assert on["DEFAULT_MODELS"]["value"] == "mainframe_rag_docs.standard"
    assert env_map(docs["Deployment", "rag-agent"])["RESEARCH_MODE_ENABLED"]["value"] == "true"


def test_openwebui_state_of_play_entry_follows_the_agents_tunable(owui_chart):
    """One site tunable sets the agent's STATE_OF_PLAY_ENABLED and the Pipe's
    RAG_STATE_OF_PLAY; unset or false, the Open WebUI objects render exactly as before."""
    default = _owui(owui_chart)
    plain = env_map(default["Deployment", "rag-openwebui"], "openwebui")
    assert "RAG_STATE_OF_PLAY" not in plain
    off = _owui(owui_chart, {"tunables": {"agent": {"STATE_OF_PLAY_ENABLED": False}}})
    assert off["Deployment", "rag-openwebui"] == default["Deployment", "rag-openwebui"]
    on = _owui(owui_chart, {"tunables": {"agent": {"STATE_OF_PLAY_ENABLED": True}}})
    shown = env_map(on["Deployment", "rag-openwebui"], "openwebui")
    assert set(shown) == set(plain) | {"RAG_STATE_OF_PLAY"}
    assert shown["RAG_STATE_OF_PLAY"]["value"] == "true"
    assert env_map(on["Deployment", "rag-agent"])["STATE_OF_PLAY_ENABLED"]["value"] == "true"


def test_openwebui_retention_defaults_to_30_days_and_cannot_be_unset(owui_chart):
    """A 30-day window, enforced by the purge
    sidecar. Omitting it keeps 30; an explicit null fails the render."""
    with open(CHART / "values.yaml", encoding="utf-8") as f:
        assert yaml.safe_load(f)["openwebui"]["retentionDays"] == 30
    values = base_values()
    values.update(json.loads(json.dumps(OWUI_ON)))
    del values["openwebui"]["retentionDays"]
    docs = run_new_template(values, chart=owui_chart)
    purge = container_map(docs["Deployment", "rag-openwebui"])["chat-purge"]
    assert purge["args"][:2] == ["--days", "30"]
    values["openwebui"]["retentionDays"] = 7
    purge = container_map(run_new_template(values, chart=owui_chart)["Deployment", "rag-openwebui"])["chat-purge"]
    assert purge["args"][:2] == ["--days", "7"]
    values["openwebui"]["retentionDays"] = None
    r = _helm_template_with_values(values, chart=owui_chart)
    assert r.returncode != 0 and "retentionDays" in r.stderr


OWUI_CHAT_ENV = {"share": "USER_PERMISSIONS_CHAT_SHARE",
                 "shareWithAllUsers": "USER_PERMISSIONS_CHAT_ALLOW_PUBLIC_SHARING",
                 "temporaryEnforced": "USER_PERMISSIONS_CHAT_TEMPORARY_ENFORCED"}


@pytest.mark.parametrize("enabled", [None, *OWUI_CHAT_ENV])
def test_openwebui_chat_sharing_and_temporary_chats_are_site_values_off_by_default(owui_chart, enabled):
    """ADR-0007 S2, R3: share links and temporary-chat enforcement are
    site values, off by default, each reaching only its own variable. The
    no-auth "anyone" grant stays pinned off and temporary chats available."""
    with open(CHART / "values.yaml", encoding="utf-8") as f:
        assert yaml.safe_load(f)["openwebui"]["chats"] == {
            "share": False, "shareWithAllUsers": False, "temporaryEnforced": False}
    extra = {"openwebui": {"chats": {enabled: True}}} if enabled else None
    env = env_map(_owui(owui_chart, extra)["Deployment", "rag-openwebui"], "openwebui")
    expected = {"USER_PERMISSIONS_CHAT_SHARE": "false",
                "USER_PERMISSIONS_CHAT_ALLOW_PUBLIC_SHARING": "false",
                "USER_PERMISSIONS_CHAT_TEMPORARY_ENFORCED": "false",
                "USER_PERMISSIONS_CHAT_ALLOW_OPEN_SHARING": "false",
                "USER_PERMISSIONS_CHAT_TEMPORARY": "true"}
    if enabled:
        expected[OWUI_CHAT_ENV[enabled]] = "true"
    assert {k: env[k]["value"] for k in expected} == expected


def test_openwebui_refuses_to_enable_without_the_repository_docs_pipe(tmp_path):
    import shutil
    chart = tmp_path / "chart"
    shutil.copytree(CHART, chart)
    (chart / "files" / "openwebui" / "docs_pipe.py").unlink(missing_ok=True)
    values = _owui_values()
    r = _helm_template_with_values(values, chart=chart)
    assert r.returncode != 0 and "docs Pipe (#1072)" in r.stderr


def test_openwebui_default_model_is_the_pipes_default_answer_depth(owui_chart):
    """DEFAULT_MODELS names the docs Pipe's first entry as Open WebUI v0.13.4
    ids it (`<Function id>.<entry id>`), so a renamed or reordered entry cannot leave
    the default pointing at a model that does not exist."""
    from tests.helpers_openwebui import docs_pipe

    provision = (CHART / "files" / "openwebui" / "provision_pipe.py").read_text(encoding="utf-8")
    (pipe_id,) = re.findall(r'^PIPE_ID = "([a-z_]+)"$', provision, flags=re.MULTILINE)
    dep = _owui(owui_chart)["Deployment", "rag-openwebui"]
    default = env_map(dep, "openwebui")["DEFAULT_MODELS"]["value"]
    assert default == f"{pipe_id}.{docs_pipe.Pipe().pipes()[0]['id']}"


def test_openwebui_chart_ships_the_one_copy_of_the_pipe_and_action_the_installer_binds():
    """The chart's docs Pipe and rating Action are the repository's only copies (tests, the
    dev lane and the evaluator read them there), and the rendered ConfigMap carries their
    bytes under the sha256 annotations the installer checks the mounted files against."""
    import subprocess

    tracked = subprocess.run(["git", "-C", str(CHART.parent.parent), "ls-files", "-z"],
                             capture_output=True, check=True, timeout=60).stdout.decode().split("\0")
    pipe = _owui(CHART, FEEDBACK_ON)["ConfigMap", "rag-openwebui-pipe"]
    for name, annotation in (("docs_pipe.py", "docs-pipe-sha256"), ("rating_action.py", "rating-action-sha256")):
        assert [p for p in tracked if p.rsplit("/", 1)[-1] == name] == [f"charts/mainframe-rag/files/openwebui/{name}"]
        shipped = (CHART / "files" / "openwebui" / name).read_bytes()
        assert pipe["data"][name].encode("utf-8") == shipped
        assert pipe["metadata"]["annotations"][f"mainframe-rag/{annotation}"] == hashlib.sha256(shipped).hexdigest()


@pytest.mark.parametrize("patch,needle", [
    ({"enabled": "true"}, "openwebui"),
    ({"secretName": ""}, "openwebui"),
    ({"secretName": "Bad_Name"}, "openwebui"),
    ({"host": ""}, "openwebui"),
    ({"host": "https://docs.example"}, "openwebui"),
    ({"retentionDays": 0}, "openwebui"),
    ({"retentionDays": 3651}, "openwebui"),
    ({"retentionDays": "30"}, "openwebui"),
    ({"storageSize": "lots"}, "openwebui"),
    ({"oidc": {"providerUrl": "http://idp.example/.well-known/openid-configuration",
               "clientId": "c", "allowedRoles": "r", "adminRoles": "a"}}, "openwebui"),
    ({"oidc": {"providerUrl": "https://idp.example/realms/x", "clientId": "c",
               "allowedRoles": "r", "adminRoles": "a"}}, "openwebui"),
    ({"oidc": {"providerUrl": "https://idp.example/.well-known/openid-configuration",
               "clientId": "", "allowedRoles": "r", "adminRoles": "a"}}, "openwebui"),
    ({"oidc": {"providerUrl": "https://idp.example/.well-known/openid-configuration",
               "clientId": "c", "allowedRoles": "r", "adminRoles": ""}}, "openwebui"),
    ({"idpEgress": {"cidrs": [], "port": 443}}, "openwebui"),
    ({"idpEgress": {"cidrs": ["0.0.0.0/33"], "port": 443}}, "openwebui"),
    ({"idpEgress": {"cidrs": ["idp.example"], "port": 443}}, "openwebui"),
    ({"idpEgress": {"cidrs": ["10.0.0.0/8"], "port": 0}}, "openwebui"),
    ({"replicas": 2}, "openwebui"),
    ({"extra": 1}, "openwebui"),
    ({"chats": {"share": "yes"}}, "openwebui"),
    ({"chats": {"temporaryEnforced": 1}}, "openwebui"),
    # Sign-in-free share links are not a site choice (ADR-0007 R3): no value exists for them.
    ({"chats": {"openSharing": True}}, "openwebui"),
])
def test_openwebui_schema_refuses_invalid_selection(owui_chart, patch, needle):
    r = _helm_template_with_values(_owui_values(patch), chart=owui_chart)
    assert r.returncode != 0 and needle in r.stderr


def test_openwebui_requires_the_namespace_service_ca(owui_chart):
    values = _owui_values()
    values["route"] = {"timeoutSeconds": 300, "destinationCA": "  "}
    r = _helm_template_with_values(values, chart=owui_chart)
    assert r.returncode != 0 and "destinationCA" in r.stderr


def test_default_chart_carries_medium_effort_matching_settings():
    from mainframe_rag.config import Settings

    pod = env_map(run_new_template({})["Deployment", "rag-agent"])
    settings = Settings(_env_file=None)
    assert pod["LLM_REASONING_EFFORT_SIMPLE"]["value"] == settings.llm_reasoning_effort_simple == "medium"
    assert pod["LLM_REASONING_EFFORT_COMPLEX"]["value"] == settings.llm_reasoning_effort_complex == "medium"
    # An operator override still wins over the chart default.
    override = env_map(run_new_template(
        {"models": {"reasoning": {"reasoningEffortComplex": "xhigh"}}})["Deployment", "rag-agent"])
    assert override["LLM_REASONING_EFFORT_COMPLEX"]["value"] == "xhigh"
    assert override["LLM_REASONING_EFFORT_SIMPLE"]["value"] == "medium"


def test_chart_ships_request_deadline_270_and_reaches_settings(monkeypatch):
    """Chart value -> rendered env -> Settings; the Settings default stays 0."""
    from mainframe_rag.config import Settings

    pod = env_map(run_new_template({})["Deployment", "rag-agent"])
    assert pod["REQUEST_DEADLINE_S"]["value"] == "270"
    monkeypatch.setenv("REQUEST_DEADLINE_S", pod["REQUEST_DEADLINE_S"]["value"])
    assert Settings(_env_file=None).request_deadline_s == 270.0
    monkeypatch.delenv("REQUEST_DEADLINE_S")
    assert Settings(_env_file=None).request_deadline_s == 0.0
    # Explicit zero is retained (deadline off).
    off = env_map(run_new_template({"requestDeadlineSeconds": 0})["Deployment", "rag-agent"])
    assert off["REQUEST_DEADLINE_S"]["value"] == "0"


def test_chart_request_deadline_stays_strictly_below_the_route_timeout():
    values = yaml.safe_load((CHART / "values.yaml").read_text())
    # Strict: a deadline equal to the route timeout races the route cut.
    assert 0 < values["requestDeadlineSeconds"] < values["route"]["timeoutSeconds"]


def test_mode_deadline_ceiling_stays_within_the_chart_route_timeout():
    """The mode's operation deadline (ADR-0017 D6) has no chart value; its ceiling in code is
    exclusive and may not pass the shipped route timeout, so every accepted value is strictly
    below the route cut, like the request deadline above."""
    from pydantic import ValidationError

    from mainframe_rag.config import TOOL_RESEARCH_DEADLINE_CEILING_S, Settings

    values = yaml.safe_load((CHART / "values.yaml").read_text())
    route_timeout = values["route"]["timeoutSeconds"]
    assert route_timeout >= TOOL_RESEARCH_DEADLINE_CEILING_S
    with pytest.raises(ValidationError):
        Settings(_env_file=None, tool_research_deadline_s=float(route_timeout))
    assert Settings(_env_file=None, tool_research_deadline_s=route_timeout - 0.5)
    pod = env_map(run_new_template({})["Deployment", "rag-agent"])
    assert "TOOL_RESEARCH_DEADLINE_S" not in pod


def _mode_deadline(seconds: float, route: int, paced: bool) -> dict:
    return {"route": {"timeoutSeconds": route}, "tunables": {"agent": {"TOOL_RESEARCH_DEADLINE_S": seconds}},
            "toolResearch": {"splunk": {"pacedCheck": paced}}}


def test_the_paced_check_lifts_the_mode_deadline_to_the_route_timeout():
    """ADR-0017 D6 as decided 2026-12-10: with toolResearch.splunk.pacedCheck the mode's own
    deadline may pass 299 s up to the second below route.timeoutSeconds, and the agent gets the
    paced-check record beside it; without it the schema's 299 s maximum stands."""
    pod = env_map(run_new_template(_mode_deadline(599.5, 600, True))["Deployment", "rag-agent"])
    assert (pod["TOOL_RESEARCH_DEADLINE_S"]["value"], pod["TOOL_RESEARCH_SPLUNK_PACED_CHECK"]["value"]) == (
        "599.5", "true")
    unpaced = _helm_template_with_values(merge_values(base_values(), _mode_deadline(300, 600, False)))
    assert unpaced.returncode != 0
    assert ("tunables.agent.TOOL_RESEARCH_DEADLINE_S must be a number from 1 to 299 without "
            "toolResearch.splunk.pacedCheck=true") in unpaced.stderr
    assert "allOf" not in unpaced.stderr
    at_route = _helm_template_with_values(merge_values(base_values(), _mode_deadline(600, 600, True)))
    assert at_route.returncode != 0
    assert ("the operation deadline (tunables.agent.TOOL_RESEARCH_DEADLINE_S, else requestDeadlineSeconds) must "
            "be below route.timeoutSeconds while toolResearch.splunk.pacedCheck=true") in at_route.stderr


def test_chart_ships_admission_4_4_30_and_reaches_settings(monkeypatch):
    """The default render carries 4/4/30 into Settings; the library defaults stay 0 (off)."""
    from mainframe_rag.config import Settings

    names = ("REQUEST_MAX_CONCURRENT", "REQUEST_QUEUE_MAX", "REQUEST_QUEUE_WAIT_S")
    pod = env_map(run_new_template({})["Deployment", "rag-agent"])
    assert [pod[n]["value"] for n in names] == ["4", "4", "30"]
    for n in names:
        monkeypatch.setenv(n, pod[n]["value"])
    shipped = Settings(_env_file=None)
    assert (shipped.request_max_concurrent, shipped.request_queue_max, shipped.request_queue_wait_s) == (4, 4, 30.0)
    for n in names:
        monkeypatch.delenv(n)
    bare = Settings(_env_file=None)
    assert (bare.request_max_concurrent, bare.request_queue_max) == (0, 0)


def test_chart_admission_overrides_propagate_and_zero_is_retained():
    chosen = env_map(run_new_template(
        {"requestMaxConcurrent": 8, "requestQueueMax": 3, "requestQueueWaitSeconds": 2.5},
    )["Deployment", "rag-agent"])
    assert chosen["REQUEST_MAX_CONCURRENT"]["value"] == "8"
    assert chosen["REQUEST_QUEUE_MAX"]["value"] == "3"
    assert chosen["REQUEST_QUEUE_WAIT_S"]["value"] == "2.5"
    off = env_map(run_new_template(
        {"requestMaxConcurrent": 0, "requestQueueMax": 0, "requestQueueWaitSeconds": 0},
    )["Deployment", "rag-agent"])
    assert [off[n]["value"] for n in ("REQUEST_MAX_CONCURRENT", "REQUEST_QUEUE_MAX", "REQUEST_QUEUE_WAIT_S")] == ["0"] * 3


def test_direct_chart_refuses_zero_queue_wait_while_admission_is_on():
    values = base_values()
    values["requestMaxConcurrent"] = 4
    values["requestQueueWaitSeconds"] = 0
    result = _helm_template_with_values(values)
    assert result.returncode != 0
    assert "requestQueueWaitSeconds" in result.stderr


def test_direct_chart_requires_queue_wait_when_override_omits_it_while_admission_is_on():
    """A null override drops the key (Helm deletes it from the merge), so the
    schema itself must require it whenever requestMaxConcurrent > 0."""
    values = base_values()
    values["requestMaxConcurrent"] = 4
    values["requestQueueWaitSeconds"] = None
    result = _helm_template_with_values(values)
    assert result.returncode != 0
    assert "requestQueueWaitSeconds" in result.stderr
    values["requestMaxConcurrent"] = 0
    off = _helm_template_with_values(values)
    assert off.returncode == 0, off.stderr


def test_chart_body_bounds_render_exact_integers_and_reach_settings(monkeypatch):
    """The cap and budget render as plain integers (a values-file integer is a
    float64 in Helm; scientific notation would not parse as a Settings int), by
    default and at the upper bounds, and Settings reads them back exactly."""
    from mainframe_rag.config import Settings

    names = ("REQUEST_MAX_BODY_BYTES", "REQUEST_BODY_BUDGET_BYTES")
    for extra, expected in (({}, ("25165824", "134217728")),
                            ({"requestMaxBodyBytes": 268435456, "requestBodyBudgetBytes": 4294967296},
                             ("268435456", "4294967296")),
                            ({"requestMaxBodyBytes": 1048576, "requestBodyBudgetBytes": 1048576},
                             ("1048576", "1048576"))):
        pod = env_map(run_new_template(extra)["Deployment", "rag-agent"])
        assert tuple(pod[n]["value"] for n in names) == expected
        for n in names:
            monkeypatch.setenv(n, pod[n]["value"])
        settings = Settings(_env_file=None)
        assert (settings.request_max_body_bytes, settings.request_body_budget_bytes) == tuple(map(int, expected))


def test_body_bounds_are_the_settings_bounds():
    from mainframe_rag.config import Settings

    schema = json.loads((CHART / "values.schema.json").read_text())["properties"]
    for field, setting, lo, hi in (("requestMaxBodyBytes", "request_max_body_bytes", 1048576, 268435456),
                                   ("requestBodyBudgetBytes", "request_body_budget_bytes", 1048576, 4294967296)):
        bounds = {type(m).__name__: m for m in Settings.model_fields[setting].metadata}
        assert (schema[field]["minimum"], schema[field]["maximum"]) == (lo, hi) == (bounds["Ge"].ge, bounds["Le"].le)


def test_direct_chart_refuses_body_budget_below_cap_without_echo():
    """Budget >= cap. The schema cannot compare two values, so the render fails
    with a fixed message naming the keys, never the values."""
    values = base_values()
    values["requestMaxBodyBytes"] = 268435456
    values["requestBodyBudgetBytes"] = 268435455
    result = _helm_template_with_values(values)
    assert result.returncode != 0
    assert "requestBodyBudgetBytes must be at least requestMaxBodyBytes" in result.stderr
    assert "268435455" not in result.stderr and "268435456" not in result.stderr
    # Raising the cap above the shipped budget alone is refused too.
    values.pop("requestBodyBudgetBytes")
    alone = _helm_template_with_values(values)
    assert alone.returncode != 0
    assert "requestBodyBudgetBytes must be at least requestMaxBodyBytes" in alone.stderr
    values["requestBodyBudgetBytes"] = 268435456
    equal = _helm_template_with_values(values)
    assert equal.returncode == 0, equal.stderr


@pytest.mark.parametrize("field", ["requestMaxBodyBytes", "requestBodyBudgetBytes"])
def test_direct_chart_requires_body_bounds_when_override_nulls_them(field):
    """A null override drops the key; without the schema requirement the
    pod would fall back to a Settings default the budget >= cap check never saw."""
    values = base_values()
    values[field] = None
    result = _helm_template_with_values(values)
    assert result.returncode != 0
    assert field in result.stderr


# OpenObserve is the only trace backend (ADR-0006). Tags in base_values; the
# digest pin is enforced at pack/load.
METRICS_ON = {"metrics": {"enabled": True}}


def test_default_render_is_openobserve_only():
    docs = run_new_template({})
    assert not [k for k in docs if "jaeger" in k[1]]
    job = run_new_job_only({"ingest": {"corpusPVC": "c"}})["Job", "ingest"]
    assert ingest_env_map(job)["OTEL_EXPORTER_OTLP_HEADERS"]["valueFrom"]["secretKeyRef"] == {
        "name": "openobserve-credentials", "key": "otlp-headers",
    }
    assert not [k for k in docs if k[0] in ("Route", "Ingress")]
    assert {k for k in docs if "openobserve" in k[1]} == {
        ("Deployment", "openobserve"),
        ("Service", "openobserve"),
        ("PersistentVolumeClaim", "openobserve-data"),
        ("NetworkPolicy", "openobserve-egress-deny"),
    }
    # Metrics are off by default, so no collector objects.
    assert not [k for k in docs if "otelcol" in k[1]]
    env = env_map(docs["Deployment", "rag-agent"])
    assert env["OTEL_EXPORTER_OTLP_ENDPOINT"]["value"] == "http://openobserve:5080/api/default"
    assert env["OTEL_EXPORTER_OTLP_HEADERS"]["valueFrom"]["secretKeyRef"] == {
        "name": "openobserve-credentials", "key": "otlp-headers",
    }


def test_openobserve_vanilla_kubernetes_identity_is_opt_in():
    """The OpenObserve image runs as root: OpenShift's restricted-v2 assigns a UID, plain
    Kubernetes (Kind) needs a pinned non-root id with fsGroup so /data is writable.
    otelcol's image already runs as 10001 and never pins one."""
    default = run_new_template({})
    pod = default["Deployment", "openobserve"]["spec"]["template"]["spec"]["securityContext"]
    assert not {"runAsUser", "runAsGroup", "fsGroup"} & set(pod)
    pinned = run_new_template({"openobserve": {"runAsId": 10001}})
    pod = pinned["Deployment", "openobserve"]["spec"]["template"]["spec"]
    assert pod["securityContext"] == {
        "runAsNonRoot": True, "runAsUser": 10001, "runAsGroup": 10001, "fsGroup": 10001,
        "seccompProfile": {"type": "RuntimeDefault"}}
    c = pod["containers"][0]["securityContext"]
    assert c == {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                 "capabilities": {"drop": ["ALL"]}}
    col = run_new_template({**METRICS_ON, "openobserve": {"runAsId": 10001}})["Deployment", "otelcol"]["spec"]["template"]["spec"]
    assert not {"runAsUser", "runAsGroup", "fsGroup"} & set(col["securityContext"])
    assert col["securityContext"]["runAsNonRoot"] is True
    for bad in (0, 70000, "x"):
        assert _helm_template_with_values({**base_values(), "openobserve": {"runAsId": bad}}).returncode != 0


def test_openobserve_backend_contract():
    docs = run_new_template({})
    dep = docs["Deployment", "openobserve"]
    assert dep["spec"]["replicas"] == 1
    assert dep["spec"]["strategy"]["type"] == "Recreate"
    pod = dep["spec"]["template"]["spec"]
    assert pod["securityContext"] == {"runAsNonRoot": True, "seccompProfile": {"type": "RuntimeDefault"}}
    c = pod["containers"][0]
    assert c["image"] == "reg.internal/openobserve/openobserve:v1.1.2"
    assert c["securityContext"] == {
        "allowPrivilegeEscalation": False,
        "readOnlyRootFilesystem": True,
        "capabilities": {"drop": ["ALL"]},
    }
    assert "runAsUser" not in c["securityContext"] and "runAsUser" not in pod["securityContext"]
    for probe in ("readinessProbe", "livenessProbe"):
        assert c[probe]["httpGet"] == {"path": "/healthz", "port": "http"}
    assert c["livenessProbe"]["failureThreshold"] >= 3
    env = {e["name"]: e for e in c["env"]}
    assert {n: e["value"] for n, e in env.items() if "value" in e} == {
        "ZO_LOCAL_MODE": "true",
        "ZO_LOCAL_MODE_STORAGE": "disk",
        "ZO_DATA_DIR": "/data",
        "ZO_TELEMETRY": "false",
        "ZO_MODEL_PRICING_ENABLED": "false",
        "ZO_MMDB_DISABLE_DOWNLOAD": "true",
    }
    for name, key in (("ZO_ROOT_USER_EMAIL", "root-user-email"), ("ZO_ROOT_USER_PASSWORD", "root-user-password")):
        assert "value" not in env[name]
        assert env[name]["valueFrom"]["secretKeyRef"] == {"name": "openobserve-credentials", "key": key}
    svc = docs["Service", "openobserve"]
    assert svc["spec"]["type"] == "ClusterIP"
    assert [p["port"] for p in svc["spec"]["ports"]] == [5080]
    pvc = docs["PersistentVolumeClaim", "openobserve-data"]
    assert pvc["spec"]["accessModes"] == ["ReadWriteOnce"]
    assert pvc["spec"]["storageClassName"] == "standard"
    assert pvc["spec"]["resources"]["requests"]["storage"] == "10Gi"
    assert pvc["metadata"]["annotations"]["helm.sh/resource-policy"] == "keep"
    sized = run_new_template({"openobserve": {"storage": {"size": "20Gi"}}})
    assert sized["PersistentVolumeClaim", "openobserve-data"]["spec"]["resources"]["requests"][
        "storage"] == "20Gi"


def test_openobserve_egress_policy_denies_all():
    spec = run_new_template({})["NetworkPolicy", "openobserve-egress-deny"]["spec"]
    assert spec["podSelector"] == {"matchLabels": {"app": "openobserve"}}
    assert spec["policyTypes"] == ["Egress"]
    assert "egress" not in spec and "ingress" not in spec


def test_external_endpoint_is_the_generic_otlp_escape_hatch():
    docs = run_new_template({"tracing": {"endpoint": "http://collector.platform:4318"}, **METRICS_ON})
    assert not [k for k in docs if "openobserve" in k[1] or "otelcol" in k[1] or "jaeger" in k[1]]
    env = env_map(docs["Deployment", "rag-agent"])
    assert env["OTEL_EXPORTER_OTLP_ENDPOINT"]["value"] == "http://collector.platform:4318"
    assert "OTEL_EXPORTER_OTLP_HEADERS" not in env


def test_tracing_off_renders_no_backend_and_needs_no_openobserve_values():
    values = base_values()
    values["tracing"]["enabled"] = False
    del values["openobserve"]
    result = _helm_template_with_values(values)
    assert result.returncode == 0, result.stderr
    kinds = [d["metadata"]["name"] for d in yaml.safe_load_all(result.stdout) if d]
    assert not [n for n in kinds if "openobserve" in n or "otelcol" in n]
    docs = run_new_template({"tracing": {"enabled": False}, **METRICS_ON})
    assert not [k for k in docs if "openobserve" in k[1] or "otelcol" in k[1]]
    assert env_map(docs["Deployment", "rag-agent"])["OTEL_EXPORTER_OTLP_ENDPOINT"].get("value") in (None, "")


def _values_with(**patch):
    values = base_values()
    values["metrics"] = {"enabled": True}
    for path, val in patch.items():
        node = values
        *parents, leaf = path.split(".")
        for p in parents:
            node = node.setdefault(p, {})
        if val is None:
            node.pop(leaf, None)
        else:
            node[leaf] = val
    return values


@pytest.mark.parametrize(("patch", "needle"), [
    ({"images.openobserve.tag": ""}, "tag"),
    ({"images.otelcol.tag": ""}, "tag"),
    ({"openobserve.credentialsSecretName": ""}, "credentialsSecretName is required"),
    ({"metrics.enabled": False, "metrics.collector": {"enabled": True}},
     "metrics.collector.enabled=true requires"),
    ({"tracing.endpoint": "http://collector.platform:4318", "metrics.collector": {"enabled": True}},
     "metrics.collector.enabled=true requires"),
    ({"metrics.enabled": False, "metrics.serviceMonitor": {"enabled": True}},
     "metrics.serviceMonitor.enabled=true requires metrics.enabled=true"),
], ids=["openobserve-tag", "otelcol-tag", "missing-credentials-secret", "collector-needs-metrics",
        "collector-needs-bundled-backend", "monitor-needs-metrics"])
def test_openobserve_and_collector_fail_closed(patch, needle):
    result = _helm_template_with_values(_values_with(**patch))
    assert result.returncode != 0
    assert needle in result.stderr


def test_collector_contract():
    off = run_new_template({"metrics": {"enabled": True, "collector": {"enabled": False}}})
    assert not [k for k in off if "otelcol" in k[1]]
    assert env_map(off["Deployment", "rag-agent"])["METRICS_ENABLED"]["value"] == "true"
    docs = run_new_template(METRICS_ON)
    assert {k for k in docs if "otelcol" in k[1]} == {
        ("Deployment", "otelcol"),
        ("ConfigMap", "otelcol-config"),
        ("NetworkPolicy", "otelcol-egress"),
    }
    # Stateless and unexposed: no Service, no PVC beyond the existing claims.
    assert ("Service", "otelcol") not in docs
    assert "otelcol" not in "".join(k[1] for k in docs if k[0] == "PersistentVolumeClaim")
    dep = docs["Deployment", "otelcol"]
    pod = dep["spec"]["template"]["spec"]
    assert pod["securityContext"] == {"runAsNonRoot": True, "seccompProfile": {"type": "RuntimeDefault"}}
    assert _hardening_violations(pod) == []
    (c,) = pod["containers"]
    assert c["image"] == "reg.internal/otel/opentelemetry-collector-contrib:0.160.0"
    assert c["securityContext"]["readOnlyRootFilesystem"] is True
    assert c["env"] == [
        {"name": "O2_AUTH", "valueFrom": {"secretKeyRef": {"name": "openobserve-credentials", "key": "metrics-auth"}}}
    ]
    assert {v["mountPath"] for v in c["volumeMounts"] if not v.get("readOnly")} == {"/tmp"}
    assert not [v for v in pod["volumes"] if "persistentVolumeClaim" in v]
    cfg_text = docs["ConfigMap", "otelcol-config"]["data"]["config.yaml"]
    cfg = yaml.safe_load(cfg_text)
    (job,) = cfg["receivers"]["prometheus"]["config"]["scrape_configs"]
    assert job["metrics_path"] == "/metrics"
    assert job["static_configs"] == [{"targets": ["rag-agent:8080"]}]
    exp = cfg["exporters"]["otlp_http"]
    assert exp["endpoint"] == "http://openobserve:5080/api/default"
    assert exp["headers"] == {"Authorization": "${env:O2_AUTH}"}
    assert cfg["service"]["pipelines"] == {
        "metrics": {"receivers": ["prometheus"], "exporters": ["otlp_http"]}
    }
    assert "openobserve-credentials" not in cfg_text and "Basic" not in cfg_text


def test_collector_egress_allows_only_openobserve_agent_and_dns():
    spec = run_new_template(METRICS_ON)["NetworkPolicy", "otelcol-egress"]["spec"]
    assert spec["podSelector"] == {"matchLabels": {"app": "otelcol"}}
    assert spec["policyTypes"] == ["Egress"]
    assert "ingress" not in spec
    rules = spec["egress"]
    assert len(rules) == 3
    assert rules[0] == {
        "to": [{"podSelector": {"matchLabels": {"app": "openobserve"}}}],
        "ports": [{"protocol": "TCP", "port": 5080}],
    }
    assert rules[1] == {
        "to": [{"podSelector": {"matchLabels": {"app": "rag-agent"}}}],
        "ports": [{"protocol": "TCP", "port": 8080}],
    }
    (dns_peer,) = rules[2]["to"]
    assert set(dns_peer) == {"namespaceSelector"}
    (expr,) = dns_peer["namespaceSelector"]["matchExpressions"]
    assert expr["values"] == ["openshift-dns", "kube-system"]
    assert {p["port"] for p in rules[2]["ports"]} == {53, 5353}
    # No rule has an ipBlock or an empty (everything) peer.
    assert all("ipBlock" not in peer and peer for r in rules for peer in r["to"])


@pytest.mark.parametrize("path,bad", [
    (("idpEgress", "port"), None), (("idpEgress", "port"), ""), (("idpEgress", "port"), " "),
    (("idpEgress", "port"), 0), (("idpEgress", "port"), "443"),
    (("oidc", "groupClaim"), None), (("oidc", "groupClaim"), ""), (("oidc", "groupClaim"), " "),
    (("oidc", "rolesClaim"), None), (("oidc", "rolesClaim"), ""), (("oidc", "rolesClaim"), " "),
    (("oidc", "emailClaim"), None), (("oidc", "emailClaim"), ""), (("oidc", "emailClaim"), " "),
    (("oidc", "usernameClaim"), None), (("oidc", "usernameClaim"), ""),
    (("oidc", "scopes"), None), (("oidc", "scopes"), ""), (("oidc", "scopes"), " "),
    (("oidc", "scopes"), "email profile"), (("oidc", "scopes"), "openid,email"),
    (("oidc", "scopes"), "openid  email"), (("oidc", "scopes"), "openidx email"),
])
def test_openwebui_refuses_null_empty_or_blank_port_and_claims(owui_chart, path, bad):
    """A null IdP port would render an egress rule open to every TCP port, and
    an empty claim a half-configured sign-in; both must refuse, not render."""
    values = _bare_default_values()
    values.update(json.loads(json.dumps(OWUI_ON)))
    values["openwebui"][path[0]][path[1]] = bad
    r = _helm_template_with_values(values, chart=owui_chart)
    assert r.returncode != 0, r.stdout[:200]
    assert "rag-openwebui" not in r.stdout


def test_openwebui_adfs_scopes_and_identity_claims_reach_the_pod(owui_chart):
    """AD FS (docs/deploy.md): custom claims reach the ID token only with
    allatclaims, and the e-mail is usually upn. Scopes and the e-mail and
    username claims are site inputs that reach Open WebUI verbatim."""
    oidc = {**OWUI_ON["openwebui"]["oidc"], "scopes": "openid profile email allatclaims",
            "emailClaim": "upn", "usernameClaim": "unique_name"}
    docs = _owui(owui_chart, {"openwebui": {**OWUI_ON["openwebui"], "oidc": oidc}})
    env = env_map(docs["Deployment", "rag-openwebui"], "openwebui")
    assert {k: env[k]["value"] for k in ("OAUTH_SCOPES", "OAUTH_EMAIL_CLAIM", "OAUTH_USERNAME_CLAIM")} == {
        "OAUTH_SCOPES": "openid profile email allatclaims", "OAUTH_EMAIL_CLAIM": "upn",
        "OAUTH_USERNAME_CLAIM": "unique_name"}
    assert set(env) == OWUI_ENV_NAMES


ROLE_BASELINE_REFUSAL = (
    "openwebui.oidc.allowedRoles and adminRoles must not contain * or the baseline role signed-in")


@pytest.mark.parametrize("key,bad", [
    ("allowedRoles", "*"), ("allowedRoles", "staff,*"), ("allowedRoles", "signed-in"),
    ("allowedRoles", "staff,signed-in"), ("adminRoles", "signed-in"), ("adminRoles", "docs-admins,*"),
])
def test_openwebui_refuses_role_lists_that_would_admit_every_signed_in_user(owui_chart, key, bad):
    """AD FS issues the baseline role signed-in to every user so IdP revocation works
    (docs/deploy.md); a role list containing it, or *, would admit everyone the IdP
    authenticates and make removal from the role groups revoke nothing."""
    values = _owui_values()
    values["openwebui"]["oidc"][key] = bad
    r = _helm_template_with_values(values, chart=owui_chart)
    assert r.returncode != 0 and ROLE_BASELINE_REFUSAL in r.stderr
    assert "rag-openwebui" not in r.stdout


def test_openwebui_keeps_the_raw_id_token_out_of_browser_cookies(owui_chart):
    """v0.13.4 sets the raw ID token as a cookie unless ENABLE_OAUTH_ID_TOKEN_COOKIE is
    false and never reads it back; on the sign-in callback it counts against the
    proxy's 4 KiB response-header buffer, so a large group claim fails sign-in (502)."""
    env = env_map(_owui(owui_chart)["Deployment", "rag-openwebui"], "openwebui")
    assert env["ENABLE_OAUTH_ID_TOKEN_COOKIE"] == {"name": "ENABLE_OAUTH_ID_TOKEN_COOKIE",
                                                   "value": "false"}


def test_openwebui_group_roles_render_domain_qualified_names_verbatim(owui_chart):
    r"""With LDAP-attribute-only IdP rules the roles claim is tokenGroups and role lists are
    DOMAIN\group names; the schema accepts the backslash and Helm's quote keeps it, so the
    pod gets the exact value Open WebUI compares case-sensitively."""
    oidc = {**OWUI_ON["openwebui"]["oidc"], "groupClaim": "groups", "rolesClaim": "groups",
            "allowedRoles": "CORP\\docs-users,CORP\\docs-readers",
            "adminRoles": "CORP\\docs-admins"}
    docs = _owui(owui_chart, {"openwebui": {**OWUI_ON["openwebui"], "oidc": oidc}})
    env = env_map(docs["Deployment", "rag-openwebui"], "openwebui")
    assert {k: env[k]["value"] for k in ("OAUTH_ALLOWED_ROLES", "OAUTH_ADMIN_ROLES",
                                         "OAUTH_ROLES_CLAIM", "OAUTH_GROUP_CLAIM")} == {
        "OAUTH_ALLOWED_ROLES": "CORP\\docs-users,CORP\\docs-readers",
        "OAUTH_ADMIN_ROLES": "CORP\\docs-admins",
        "OAUTH_ROLES_CLAIM": "groups", "OAUTH_GROUP_CLAIM": "groups"}


@pytest.mark.parametrize("key,bad", [("allowedRoles", "CORP\\docs-users,*"), ("adminRoles", "*")])
def test_openwebui_group_roles_still_refuse_the_wildcard(owui_chart, key, bad):
    """Open WebUI treats an allowed role of exactly * as every user; a group
    literally named * cannot be configured either, in group-roles mode too."""
    values = base_values()
    values.update(json.loads(json.dumps(OWUI_ON)))
    values["openwebui"]["oidc"].update({"groupClaim": "groups", "rolesClaim": "groups", key: bad})
    r = _helm_template_with_values(values, chart=owui_chart)
    assert r.returncode != 0 and ROLE_BASELINE_REFUSAL in r.stderr



# --- Team-tool gateways: the Splunk gateway (ADR-0015) and its Open WebUI
# registration (ADR-0010 TD1/TD3/TD8). Synthetic inputs only.

SPLUNK_KEYS = {
    ("ConfigMap", "rag-splunk-gateway"), ("Deployment", "rag-splunk-gateway"),
    ("Service", "rag-splunk-gateway"), ("NetworkPolicy", "rag-splunk-gateway"),
}
SPLUNK_CA = "-----BEGIN CERTIFICATE-----\nU1BMVU5LLVRFU1QtQ0E=\n-----END CERTIFICATE-----\n"
SPLUNK_GROUP = "0b6f3c1e-1d2a-4c5b-9e8f-112233445566"
SPLUNK_ADMIN_ROLES = ["docs-admins", "docs-owners"]  # OWUI_ON's admin roles
SPLUNK_MOUNT = "/etc/mainframe-rag/splunk-gateway"


def _splunk_config(mode: str = "bearer", **backend) -> str:
    """A gateway configuration in the documented shape (team-tools.md), synthetic names."""
    cfg = {
        "gateway": "splunk",
        "limits": {"tool_timeout_s": 60},
        "backend": {
            "base_url": "https://splunk.example.test:8089",
            "ca_file": f"{SPLUNK_MOUNT}/ca-bundle.crt",
            "allowed_indexes": ["app_test"],
            "templates": [{
                "name": "errors_by_host", "description": "Errors per host.", "indexes": ["app_test"],
                "search": 'host="{host}" | stats count by host',
                "params": {"host": {"type": "identifier"}},
            }],
            **backend,
        },
    }
    if mode == "oidc":
        cfg["auth"] = {
            "issuer": "https://idp.example.test/adfs", "audience": "urn:team-tools:splunk",
            "jwks_url": "https://idp.example.test/adfs/keys", "allowed_groups": ["team-example"],
        }
    return json.dumps(cfg, indent=2)


def _splunk_values(mode: str = "bearer", splunk: dict | None = None, **top) -> dict:
    """The Splunk gateway on and granted to the team group; in bearer mode every admin role is
    approved (the bearer-mode guard's second form), in oidc mode no list is set."""
    values = json.loads(json.dumps(OWUI_ON))
    values["models"] = {"reasoning": {"baseUrl": "https://litellm.example.invalid/v1", "model": "reasoning-test"}}
    values["gateway"] = {"apiKeySecretName": "gw-keys"}
    values["teamTools"] = {
        "groupId": SPLUNK_GROUP,
        "model": {"egress": {"cidrs": ["198.51.100.0/24"], "port": 4443}},
        "splunk": {
            "enabled": True, "authMode": mode, "secretName": "splunk-gw",
            "config": _splunk_config(mode), "caBundle": SPLUNK_CA,
            "splunkEgress": {"cidrs": ["203.0.113.10/32"], "port": 8089},
            "idpEgress": {"cidrs": ["192.0.2.64/26"], "port": 443},
            **({"approvedRoles": list(SPLUNK_ADMIN_ROLES)} if mode == "bearer" else {}),
            **(splunk or {}),
        },
    }
    for key, val in top.items():
        values[key] = val
    return values


def _splunk(chart, mode="bearer", splunk=None, **top):
    return run_new_template(_splunk_values(mode, splunk, **top), chart=chart)


def _splunk_render(chart, values):
    merged = merge_values(base_values(), values)
    return _helm_template_with_values(merged, chart=chart)


def _expand_k8s_env(value: str, env: dict) -> str:
    """Independent model of kubelet dependent-variable expansion: $(NAME) of a
    variable defined earlier becomes its value; $$ escapes; unknown stays."""
    return re.sub(r"\$\$|\$\(([A-Za-z_][A-Za-z0-9_]*)\)",
                  lambda m: "$" if m.group(0) == "$$" else env.get(m.group(1), m.group(0)), value)


def test_team_tools_off_by_default_change_nothing(owui_chart):
    """Default off: an explicit off render equals the default, Open WebUI keeps its
    tool servers and model connections off, and nothing names a gateway."""
    default = _owui(owui_chart)
    off = _owui(owui_chart, {"teamTools": {"splunk": {"enabled": False}}})
    assert off == default
    env = env_map(default["Deployment", "rag-openwebui"], "openwebui")
    assert env["ENABLE_OPENAI_API"]["value"] == "false"
    assert env["ENABLE_TOOL_SERVERS"]["value"] == "false"
    assert env["ENABLE_TOOLS"]["value"] == "false"
    for name in ("TOOL_SERVER_CONNECTIONS", "OPENAI_API_KEYS", "OPENAI_API_BASE_URLS", "OPENAI_API_CONFIGS",
                 "MFR_TEAM_MODEL_KEY"):
        assert name not in env
    assert not any("splunk" in name for _, name in default)
    # The gateway's inputs alone, while it is off, render nothing either.
    inputs = _splunk_values(splunk={"enabled": False})
    assert _splunk_render(owui_chart, inputs).stdout == _splunk_render(owui_chart, json.loads(json.dumps({**OWUI_ON, "models": inputs["models"], "gateway": inputs["gateway"]}))).stdout


def test_splunk_gateway_enabled_adds_its_objects_and_only_touches_open_webui(owui_chart):
    on = _splunk(owui_chart)
    off = run_new_template(merge_values(_splunk_values(splunk={"enabled": False}), {}), chart=owui_chart)
    assert set(on) - set(off) == SPLUNK_KEYS
    changed = {key for key, doc in off.items() if on[key] != doc}
    assert changed == {("Deployment", "rag-openwebui"), ("NetworkPolicy", "rag-openwebui")}


def test_splunk_gateway_workload_contract(owui_chart):
    docs = _splunk(owui_chart)
    dep = docs["Deployment", "rag-splunk-gateway"]
    spec = dep["spec"]
    assert spec["replicas"] == 1 and spec["strategy"] == {"type": "Recreate"}
    pod = spec["template"]["spec"]
    assert _hardening_violations(pod) == []
    assert pod["automountServiceAccountToken"] is False
    (c,) = pod["containers"]
    assert c["image"] == docs["Deployment", "rag-agent"]["spec"]["template"]["spec"]["containers"][0]["image"]
    assert c["command"] == ["python3", "-m", "mainframe_rag.gateways.splunk"]
    assert c["securityContext"]["readOnlyRootFilesystem"] is True
    assert c["resources"] == {"requests": {"cpu": "50m", "memory": "128Mi"},
                              "limits": {"cpu": "500m", "memory": "512Mi"}}
    for probe in ("readinessProbe", "livenessProbe", "startupProbe"):
        assert c[probe]["httpGet"] == {"path": "/healthz", "port": "http"}
    env = env_map(dep, "gateway")
    assert env["GATEWAY_CONFIG_FILE"]["value"] == f"{SPLUNK_MOUNT}/config.json"
    assert env["SPLUNK_AUTH_MODE"]["value"] == "bearer"
    # Secret references only, never values.
    assert env["SPLUNK_MCP_TOKEN"]["valueFrom"] == {"secretKeyRef": {"name": "splunk-gw", "key": "splunk-mcp-token"}}
    assert env["SPLUNK_GATEWAY_BEARER_SECRET"]["valueFrom"] == {"secretKeyRef": {"name": "splunk-gw", "key": "bearer-secret"}}
    assert "SPLUNK_GATEWAY_TOKEN_EXCHANGE_SECRET" not in env
    assert {k for k, v in env.items() if "value" in v} == {"GATEWAY_CONFIG_FILE", "SPLUNK_AUTH_MODE"}
    mounts = {m["name"]: m for m in c["volumeMounts"]}
    assert mounts["config"] == {"name": "config", "mountPath": SPLUNK_MOUNT, "readOnly": True}
    assert mounts["tmp"]["mountPath"] == "/tmp"
    _assert_app_read_only_paths(pod, "gateway", {"/tmp"})
    cm = docs["ConfigMap", "rag-splunk-gateway"]
    # The site's files reach the pod byte for byte.
    assert cm["data"] == {"config.json": _splunk_config(), "ca-bundle.crt": SPLUNK_CA}
    assert json.loads(cm["data"]["config.json"])["backend"]["ca_file"] == f"{SPLUNK_MOUNT}/ca-bundle.crt"
    svc = docs["Service", "rag-splunk-gateway"]["spec"]
    assert svc["type"] == "ClusterIP" and svc["selector"] == {"app": "rag-splunk-gateway"}
    assert [(p["port"], p["targetPort"]) for p in svc["ports"]] == [(8080, "http")]


def test_splunk_gateway_config_change_rolls_the_pod(owui_chart):
    a = _splunk(owui_chart)["Deployment", "rag-splunk-gateway"]
    b = _splunk(owui_chart, splunk={"config": _splunk_config(timeout_s=40)})["Deployment", "rag-splunk-gateway"]
    c = _splunk(owui_chart, splunk={"caBundle": SPLUNK_CA + SPLUNK_CA})["Deployment", "rag-splunk-gateway"]
    sums = {d["spec"]["template"]["metadata"]["annotations"]["checksum/config"] for d in (a, b, c)}
    assert len(sums) == 3


def test_open_webui_registers_the_gateway_for_the_team_model_bearer(owui_chart):
    """ADR-0010 TD1/TD3/TD8: one LiteLLM connection limited to the reasoning model with Open
    WebUI's own key (ADR-0014 D6); the gateway as an MCP tool server, bearer from the Secret
    via kubelet expansion, granted to the team group by id; task model empty, tools off."""
    docs = _splunk(owui_chart)
    dep = docs["Deployment", "rag-openwebui"]
    env = env_map(dep, "openwebui")
    assert env["ENABLE_OPENAI_API"]["value"] == "true"
    assert env["ENABLE_TOOL_SERVERS"]["value"] == "true"
    assert env["ENABLE_TOOLS"]["value"] == "false"
    assert env["ENABLE_OLLAMA_API"]["value"] == "false"
    assert env["OPENAI_API_BASE_URLS"]["value"] == "https://litellm.example.invalid/v1"
    assert env["OPENAI_API_KEYS"]["valueFrom"] == {"secretKeyRef": {"name": "gw-keys", "key": "openwebui-llm-api-key"}}
    assert json.loads(env["OPENAI_API_CONFIGS"]["value"]) == {
        "0": {"enable": True, "model_ids": ["reasoning-test"], "prefix_id": "team"}}
    for name in ("TASK_MODEL", "TASK_MODEL_EXTERNAL"):
        assert env[name]["value"] == ""
    for name in ("ENABLE_TITLE_GENERATION", "ENABLE_TAGS_GENERATION", "ENABLE_FOLLOW_UP_GENERATION",
                 "ENABLE_AUTOCOMPLETE_GENERATION", "ENABLE_SEARCH_QUERY_GENERATION",
                 "ENABLE_RETRIEVAL_QUERY_GENERATION"):
        assert env[name]["value"] == "false", name
    assert env["MFR_SPLUNK_GATEWAY_KEY"]["valueFrom"] == {"secretKeyRef": {"name": "splunk-gw", "key": "bearer-secret"}}
    order = [e["name"] for e in container_map(dep)["openwebui"]["env"]]
    # Kubelet expands $(NAME) only for a variable defined earlier in the list.
    assert order.index("MFR_SPLUNK_GATEWAY_KEY") < order.index("TOOL_SERVER_CONNECTIONS")
    raw = env["TOOL_SERVER_CONNECTIONS"]["value"]
    secret = "0123456789abcdef" * 4
    (conn,) = json.loads(_expand_k8s_env(raw, {"MFR_SPLUNK_GATEWAY_KEY": secret}))
    assert conn == {
        "type": "mcp", "url": "http://rag-splunk-gateway:8080/mcp", "path": "",
        "auth_type": "bearer", "key": secret,
        "config": {"enable": True, "access_grants": [
            {"principal_type": "group", "principal_id": SPLUNK_GROUP, "permission": "read"}]},
        "info": {"id": "splunk", "name": "Splunk",
                 "description": "Read-only Splunk searches from site templates (team gateway)"},
    }
    assert secret not in raw
    # Only the Open WebUI container gets the credentials; the purge sidecar none.
    purge = {e["name"] for e in container_map(dep)["chat-purge"].get("env", [])}
    assert not purge & {"MFR_SPLUNK_GATEWAY_KEY", "OPENAI_API_KEYS", "TOOL_SERVER_CONNECTIONS"}


def test_the_team_model_reads_open_webuis_own_key_even_with_a_shared_key(owui_chart):
    """ADR-0010 TD3: the shared key never reaches Open WebUI."""
    docs = _splunk(owui_chart, gateway={"apiKeySecretName": "gw-keys", "apiKeySecretKey": "api-key"})
    env = env_map(docs["Deployment", "rag-openwebui"], "openwebui")
    assert env["OPENAI_API_KEYS"]["valueFrom"] == {"secretKeyRef": {"name": "gw-keys", "key": "openwebui-llm-api-key"}}
    agent = env_map(docs["Deployment", "rag-agent"], "agent")
    assert agent["LLM_API_KEY"]["valueFrom"]["secretKeyRef"] == {"name": "gw-keys", "key": "api-key"}


@pytest.mark.parametrize(("shared", "own"), [
    ("api-key", "api-key"),
    ("", "llm-api-key"),
    ("", "embed-api-key"),
    ("", "rerank-api-key"),
    ("", "context-llm-api-key"),
])
def test_the_team_model_key_cannot_name_the_shared_or_another_legs_key(owui_chart, shared, own):
    values = _splunk_values(gateway={"apiKeySecretName": "gw-keys", "apiKeySecretKey": shared})
    values["teamTools"]["model"]["apiKeySecretKey"] = own
    r = _splunk_render(owui_chart, values)
    assert r.returncode != 0
    assert ("teamTools.model.apiKeySecretKey must name Open WebUI's own LiteLLM key (ADR-0010 TD3), not the shared "
            "gateway.apiKeySecretKey or another model leg's key") in r.stderr


def test_oidc_mode_forwards_the_user_token_and_reaches_the_idp(owui_chart):
    docs = _splunk(owui_chart, mode="oidc")
    owui = env_map(docs["Deployment", "rag-openwebui"], "openwebui")
    (conn,) = json.loads(owui["TOOL_SERVER_CONNECTIONS"]["value"])
    assert conn["auth_type"] == "system_oauth" and conn["key"] == ""
    assert "MFR_SPLUNK_GATEWAY_KEY" not in owui
    gw = env_map(docs["Deployment", "rag-splunk-gateway"], "gateway")
    assert gw["SPLUNK_AUTH_MODE"]["value"] == "oidc"
    assert "SPLUNK_GATEWAY_BEARER_SECRET" not in gw
    assert gw["SPLUNK_GATEWAY_TOKEN_EXCHANGE_SECRET"]["valueFrom"] == {"secretKeyRef": {
        "name": "splunk-gw", "key": "token-exchange-client-secret", "optional": True}}
    policy = docs["NetworkPolicy", "rag-splunk-gateway"]
    assert _owui_egress_allows(policy, "ns", {}, "192.0.2.70", "TCP", 443)
    bearer = _splunk(owui_chart)["NetworkPolicy", "rag-splunk-gateway"]
    assert not _owui_egress_allows(bearer, "ns", {}, "192.0.2.70", "TCP", 443)


def test_tool_server_without_a_group_is_admin_only(owui_chart):
    values = _splunk_values()
    values["teamTools"]["groupId"] = ""
    # Bearer mode without the team group: every sign-in role is approved too (the guard's first form).
    values["teamTools"]["splunk"]["approvedRoles"] = ["staff", *SPLUNK_ADMIN_ROLES]
    docs = run_new_template(values, chart=owui_chart)
    env = env_map(docs["Deployment", "rag-openwebui"], "openwebui")
    (conn,) = json.loads(env["TOOL_SERVER_CONNECTIONS"]["value"])
    assert conn["config"] == {"enable": True, "access_grants": []}


def test_splunk_gateway_policies_admit_open_webui_only_and_reach_splunk_only(owui_chart):
    docs = _splunk(owui_chart)
    gw = docs["NetworkPolicy", "rag-splunk-gateway"]
    assert gw["spec"]["podSelector"] == {"matchLabels": {"app": "rag-splunk-gateway"}}
    assert set(gw["spec"]["policyTypes"]) == {"Ingress", "Egress"}
    assert policy_allows(gw, "ns", {}, 8080, {"app": "rag-openwebui"})
    for labels in ({"app": "rag-agent"}, {"app": "rag-feedback"}, {}):
        assert not policy_allows(gw, "ns", {}, 8080, labels)
    assert not policy_allows(gw, "other", {"kubernetes.io/metadata.name": "other"}, 8080, {"app": "rag-openwebui"})
    assert _owui_egress_allows(gw, "ns", {}, "203.0.113.10", "TCP", 8089)
    assert not _owui_egress_allows(gw, "ns", {}, "203.0.113.11", "TCP", 8089)
    assert not _owui_egress_allows(gw, "ns", {}, "203.0.113.10", "TCP", 443)
    assert not _owui_egress_allows(gw, "ns", {}, "198.51.100.1", "TCP", 4443)
    owui = docs["NetworkPolicy", "rag-openwebui"]
    assert _owui_egress_allows(owui, "ns", {"app": "rag-splunk-gateway"}, "10.0.0.9", "TCP", 8080)
    assert _owui_egress_allows(owui, "ns", {}, "198.51.100.1", "TCP", 4443)
    assert not _owui_egress_allows(owui, "ns", {}, "203.0.113.10", "TCP", 8089)
    # Rendered whatever networkPolicy.enabled says: it is the gateway's ingress control.
    off = _splunk(owui_chart, networkPolicy={"enabled": False, "allowedNamespaces": []})
    assert ("NetworkPolicy", "rag-splunk-gateway") in off


SPLUNK_REQUIRED = [
    ("teamTools.splunk.secretName", lambda v: v["teamTools"]["splunk"].update(secretName="")),
    ("teamTools.splunk.config", lambda v: v["teamTools"]["splunk"].update(config="")),
    ("teamTools.splunk.caBundle", lambda v: v["teamTools"]["splunk"].update(caBundle="")),
    ("teamTools.splunk.splunkEgress.cidrs", lambda v: v["teamTools"]["splunk"]["splunkEgress"].update(cidrs=[])),
    ("teamTools.model.egress.cidrs", lambda v: v["teamTools"]["model"]["egress"].update(cidrs=[])),
    # The schema requires both reasoning fields or neither, so both go together.
    ("models.reasoning.baseUrl, models.reasoning.model",
     lambda v: v["models"]["reasoning"].update(baseUrl="", model="")),
    ("gateway.apiKeySecretName", lambda v: v["gateway"].update(apiKeySecretName="")),
]


@pytest.mark.parametrize("key,mutate", SPLUNK_REQUIRED, ids=[k for k, _ in SPLUNK_REQUIRED])
def test_splunk_gateway_refuses_missing_inputs_naming_the_key(owui_chart, key, mutate):
    values = _splunk_values()
    mutate(values)
    r = _splunk_render(owui_chart, values)
    assert r.returncode != 0
    assert f"required inputs are missing: {key}. Set them, or leave the gateway off" in r.stderr
    for leaked in ("U1BMVU5LLVRFU1QtQ0E", "splunk.example.test", "app_test", "litellm.example.invalid"):
        assert leaked not in r.stderr


@pytest.mark.parametrize("path,key", [
    ("teamTools.splunk.splunkEgress.port", "teamTools.splunk.splunkEgress.port"),
    ("teamTools.model.egress.port", "teamTools.model.egress.port"),
    ("teamTools.model.apiKeySecretKey", "teamTools.model.apiKeySecretKey"),
])
def test_splunk_gateway_refuses_null_ports_and_key_names(owui_chart, path, key):
    """A null port would open the egress rule to every TCP port."""
    r = _splunk_render(owui_chart, set_path(_splunk_values(), path, None))
    assert r.returncode != 0
    assert "Team-tool settings must not be empty or null" in r.stderr and key in r.stderr


def test_splunk_gateway_dns_egress_reaches_cluster_dns_only(owui_chart):
    gw = _splunk(owui_chart)["NetworkPolicy", "rag-splunk-gateway"]
    for ns in ("openshift-dns", "kube-system"):
        assert _owui_egress_allows(gw, ns, {}, "10.0.0.10", "UDP", 53)
    assert not _owui_egress_allows(gw, "ns", {}, "10.0.0.10", "UDP", 53)
    assert not _owui_egress_allows(gw, "other", {}, "10.0.0.10", "UDP", 53)
    assert not _owui_egress_allows(gw, "openshift-dns", {}, "10.0.0.10", "TCP", 8089)


def test_open_webui_trusts_the_site_ca_bundle_to_reach_litellm(owui_chart):
    values = _splunk_values()
    values["gateway"]["caConfigMapName"] = "site-ca"
    docs = run_new_template(values, chart=owui_chart)
    dep = docs["Deployment", "rag-openwebui"]
    env = env_map(dep, "openwebui")
    assert env["SSL_CERT_FILE"]["value"] == env["REQUESTS_CA_BUNDLE"]["value"] == "/etc/gateway-ca/ca-bundle.crt"
    mounts = {m["name"]: m for m in container_map(dep)["openwebui"]["volumeMounts"]}
    assert mounts["gateway-ca"] == {"name": "gateway-ca", "mountPath": "/etc/gateway-ca", "readOnly": True}
    vols = {v["name"]: v for v in dep["spec"]["template"]["spec"]["volumes"]}
    assert vols["gateway-ca"]["configMap"] == {"name": "site-ca", "items": [{"key": "ca-bundle.crt", "path": "ca-bundle.crt"}]}
    # Off: the docs front end never mounts the gateway CA (unchanged).
    off = _splunk_values(splunk={"enabled": False})
    off["gateway"]["caConfigMapName"] = "site-ca"
    owui = run_new_template(off, chart=owui_chart)["Deployment", "rag-openwebui"]
    assert "SSL_CERT_FILE" not in env_map(owui, "openwebui")
    # With the IdP CA too, the render refuses (one trust file per container).
    values["openwebui"]["oidc"] = {**values["openwebui"]["oidc"], "caBundle": FAKE_CA}
    r = _splunk_render(owui_chart, values)
    assert r.returncode != 0 and "put the IdP CA into it and leave openwebui.oidc.caBundle unset" in r.stderr


def test_splunk_gateway_oidc_needs_the_idp_egress(owui_chart):
    values = _splunk_values("oidc")
    values["teamTools"]["splunk"]["idpEgress"]["cidrs"] = []
    r = _splunk_render(owui_chart, values)
    assert r.returncode != 0 and "missing: teamTools.splunk.idpEgress.cidrs" in r.stderr


def test_splunk_gateway_needs_open_webui(owui_chart):
    values = _splunk_values()
    values["openwebui"] = {"enabled": False}
    r = _splunk_render(owui_chart, values)
    assert r.returncode != 0
    assert "teamTools.splunk.enabled=true requires openwebui.enabled=true" in r.stderr


SPLUNK_REFUSED = [
    ("not-json", {"config": "{not json"}, "teamTools.splunk.config must be one JSON object"),
    ("a-list", {"config": "[]"}, "teamTools.splunk.config must be one JSON object"),
    ("other-gateway", {"config": _splunk_config().replace('"splunk"', '"gitlab"', 1)}, "key gateway must be"),
    ("ca-elsewhere", {"config": _splunk_config(ca_file="/etc/pki/site-ca/ca.pem")}, "backend.ca_file must be /etc/mainframe-rag/splunk-gateway/ca-bundle.crt"),
    ("ca-not-pem", {"caBundle": "-----BEGIN PRIVATE KEY-----\nU1BMVU5L\n-----END PRIVATE KEY-----\n"}, "caBundle must hold only PEM certificates"),
]


@pytest.mark.parametrize("patch,want", [(p, w) for _, p, w in SPLUNK_REFUSED], ids=[i for i, _, _ in SPLUNK_REFUSED])
def test_splunk_gateway_refuses_inputs_that_do_not_fit_the_render(owui_chart, patch, want):
    r = _splunk_render(owui_chart, _splunk_values(splunk=patch))
    assert r.returncode != 0 and want in r.stderr
    assert "U1BMVU5L" not in r.stderr and "app_test" not in r.stderr


def test_the_shipped_example_configuration_fits_the_chart(owui_chart):
    """deploy/gateways/splunk-gateway.example.json (also loaded in test_gateway_splunk.py)
    passes the chart's checks unchanged and reaches the ConfigMap byte for byte."""
    text = (REPO / "deploy" / "gateways" / "splunk-gateway.example.json").read_text(encoding="utf-8")
    docs = _splunk(owui_chart, "oidc", {"config": text})
    assert docs["ConfigMap", "rag-splunk-gateway"]["data"]["config.json"] == text


def test_splunk_gateway_oidc_config_needs_auth_and_the_fixed_exchange_variable(owui_chart):
    r = _splunk_render(owui_chart, _splunk_values("oidc", {"config": _splunk_config("bearer")}))
    assert r.returncode != 0 and "key auth is required in oidc mode" in r.stderr
    cfg = json.loads(_splunk_config("oidc"))
    cfg["token_exchange"] = {"token_endpoint": "https://idp.example.test/token", "client_id": "c",
                             "client_secret_env": "OTHER_ENV", "audience": "urn:team-tools:splunk"}
    r = _splunk_render(owui_chart, _splunk_values("oidc", {"config": json.dumps(cfg)}))
    assert r.returncode != 0 and "client_secret_env must be SPLUNK_GATEWAY_TOKEN_EXCHANGE_SECRET" in r.stderr
    cfg["token_exchange"]["client_secret_env"] = "SPLUNK_GATEWAY_TOKEN_EXCHANGE_SECRET"
    assert _splunk_render(owui_chart, _splunk_values("oidc", {"config": json.dumps(cfg)})).returncode == 0


@pytest.mark.parametrize("path,bad", [
    ("teamTools.splunk.authMode", "basic"),
    ("teamTools.groupId", "team-example"),
    ("teamTools.splunk.splunkEgress.port", 0),
    ("teamTools.splunk.splunkEgress.cidrs", ["splunk.example.test"]),
    ("teamTools.splunk.secretName", "Bad_Name"),
    ("teamTools.splunk.approvedRoles", "docs-admins"),
    ("teamTools.splunk.approvedRoles", ["docs-admins ", "docs-owners"]),
    ("teamTools.splunk.approvedRoles", ["docs-admins", "docs-owners", "docs-admins"]),
])
def test_splunk_gateway_schema_refuses_invalid_values(owui_chart, path, bad):
    values = set_path(_splunk_values(), path, bad)
    r = _splunk_render(owui_chart, values)
    assert r.returncode != 0


# --- Team-tool gateways: the GitLab gateway (ADR-0014) beside or instead of Splunk, each
# with its own Team model registration. Synthetic inputs only.

GITLAB_KEYS = {
    ("ConfigMap", "rag-gitlab-gateway"), ("Deployment", "rag-gitlab-gateway"),
    ("Service", "rag-gitlab-gateway"), ("NetworkPolicy", "rag-gitlab-gateway"),
}
GITLAB_CA = "-----BEGIN CERTIFICATE-----\nR0lUTEFCLVRFU1QtQ0E=\n-----END CERTIFICATE-----\n"
GITLAB_MOUNT = "/etc/mainframe-rag/gitlab-gateway"


def _gitlab_config(mode: str = "bearer", **backend) -> str:
    """A GitLab gateway configuration in the documented shape (team-tools.md), synthetic names."""
    cfg: dict = {
        "gateway": "gitlab",
        "backend": {
            "base_url": "https://gitlab.example.test",
            "ca_file": f"{GITLAB_MOUNT}/ca-bundle.crt",
            "allowed_groups": ["team-example"],
            **backend,
        },
    }
    if mode == "oidc":
        cfg["auth"] = {
            "issuer": "https://idp.example.test/adfs", "audience": "urn:team-tools:gitlab",
            "jwks_url": "https://idp.example.test/adfs/keys", "allowed_groups": ["team-example"],
        }
    return json.dumps(cfg, indent=2)


GITLAB_ADMIN_ROLES = ["docs-admins", "docs-owners"]  # OWUI_ON's admin roles


def _gitlab_values(mode: str = "bearer", gitlab: dict | None = None, splunk: bool = False, **top) -> dict:
    """The GitLab gateway on, granted to the team group with every admin role approved (ADR-0014
    D4 guard (b), second form); Splunk off unless `splunk` (then in bearer mode, as _splunk_values)."""
    values = _splunk_values(splunk=None if splunk else {"enabled": False}, **top)
    values["teamTools"]["gitlab"] = {
        "enabled": True, "authMode": mode, "secretName": "gitlab-gw", "approvedRoles": list(GITLAB_ADMIN_ROLES),
        "config": _gitlab_config(mode), "caBundle": GITLAB_CA,
        "gitlabEgress": {"cidrs": ["203.0.113.30/32"], "port": 443},
        "idpEgress": {"cidrs": ["192.0.2.64/26"], "port": 443},
        **(gitlab or {}),
    }
    return values


def _gitlab(chart, mode="bearer", gitlab=None, splunk=False, **top):
    return run_new_template(_gitlab_values(mode, gitlab, splunk, **top), chart=chart)


def test_gitlab_gateway_off_by_default_changes_nothing(owui_chart):
    """Default off: an explicit off render equals the default, and the gateway's inputs
    alone, while it is off, render nothing either (with Splunk off and with Splunk on)."""
    default = _owui(owui_chart)
    assert _owui(owui_chart, {"teamTools": {"gitlab": {"enabled": False}}}) == default
    assert not any("gitlab" in name for _, name in default)
    off = _gitlab_values(gitlab={"enabled": False})
    bare = json.loads(json.dumps({**OWUI_ON, "models": off["models"], "gateway": off["gateway"]}))
    assert _splunk_render(owui_chart, off).stdout == _splunk_render(owui_chart, bare).stdout
    with_splunk = _gitlab_values(gitlab={"enabled": False}, splunk=True)
    assert _splunk_render(owui_chart, with_splunk).stdout == _splunk_render(owui_chart, _splunk_values()).stdout


def test_gitlab_gateway_alone_adds_its_objects_and_only_touches_open_webui(owui_chart):
    on = _gitlab(owui_chart)
    off = run_new_template(_gitlab_values(gitlab={"enabled": False}), chart=owui_chart)
    assert set(on) - set(off) == GITLAB_KEYS
    assert not SPLUNK_KEYS & set(on)
    changed = {key for key, doc in off.items() if on[key] != doc}
    assert changed == {("Deployment", "rag-openwebui"), ("NetworkPolicy", "rag-openwebui")}


def test_gitlab_gateway_workload_contract(owui_chart):
    docs = _gitlab(owui_chart)
    dep = docs["Deployment", "rag-gitlab-gateway"]
    spec = dep["spec"]
    assert spec["replicas"] == 1 and spec["strategy"] == {"type": "Recreate"}
    pod = spec["template"]["spec"]
    assert _hardening_violations(pod) == []
    assert pod["automountServiceAccountToken"] is False
    (c,) = pod["containers"]
    assert c["image"] == docs["Deployment", "rag-agent"]["spec"]["template"]["spec"]["containers"][0]["image"]
    assert c["command"] == ["python3", "-m", "mainframe_rag.gateways.gitlab"]
    assert c["securityContext"]["readOnlyRootFilesystem"] is True
    assert c["resources"] == {"requests": {"cpu": "50m", "memory": "128Mi"},
                              "limits": {"cpu": "500m", "memory": "512Mi"}}
    for probe in ("readinessProbe", "livenessProbe", "startupProbe"):
        assert c[probe]["httpGet"] == {"path": "/healthz", "port": "http"}
    env = env_map(dep, "gateway")
    # The names the gateway reads (gitlab.py AUTH_MODE_ENV, TOKEN_ENV, BEARER_SECRET_ENV).
    assert env["GATEWAY_CONFIG_FILE"]["value"] == f"{GITLAB_MOUNT}/config.json"
    assert env["GITLAB_AUTH_MODE"]["value"] == "bearer"
    assert env["GITLAB_TOKEN"]["valueFrom"] == {"secretKeyRef": {"name": "gitlab-gw", "key": "gitlab-token"}}
    assert env["GITLAB_GATEWAY_BEARER_SECRET"]["valueFrom"] == {"secretKeyRef": {"name": "gitlab-gw", "key": "bearer-secret"}}
    assert "GITLAB_GATEWAY_TOKEN_EXCHANGE_SECRET" not in env
    assert {k for k, v in env.items() if "value" in v} == {"GATEWAY_CONFIG_FILE", "GITLAB_AUTH_MODE"}
    mounts = {m["name"]: m for m in c["volumeMounts"]}
    assert mounts["config"] == {"name": "config", "mountPath": GITLAB_MOUNT, "readOnly": True}
    assert mounts["tmp"]["mountPath"] == "/tmp"
    _assert_app_read_only_paths(pod, "gateway", {"/tmp"})
    cm = docs["ConfigMap", "rag-gitlab-gateway"]
    assert cm["data"] == {"config.json": _gitlab_config(), "ca-bundle.crt": GITLAB_CA}
    svc = docs["Service", "rag-gitlab-gateway"]["spec"]
    assert svc["type"] == "ClusterIP" and svc["selector"] == {"app": "rag-gitlab-gateway"}
    assert [(p["port"], p["targetPort"]) for p in svc["ports"]] == [(8080, "http")]
    assert not any(kind == "Route" and "gitlab" in name for kind, name in docs)


def test_gitlab_gateway_config_change_rolls_the_pod(owui_chart):
    a = _gitlab(owui_chart)["Deployment", "rag-gitlab-gateway"]
    b = _gitlab(owui_chart, gitlab={"config": _gitlab_config(timeout_s=10)})["Deployment", "rag-gitlab-gateway"]
    c = _gitlab(owui_chart, gitlab={"caBundle": GITLAB_CA + GITLAB_CA})["Deployment", "rag-gitlab-gateway"]
    sums = {d["spec"]["template"]["metadata"]["annotations"]["checksum/config"] for d in (a, b, c)}
    assert len(sums) == 3


GITLAB_CONNECTION_INFO = {"id": "gitlab", "name": "GitLab",
                          "description": "Read-only GitLab projects, merge requests, issues and pipelines (team gateway)"}


def test_open_webui_registers_the_gitlab_gateway_alone_for_the_team_model(owui_chart):
    """ADR-0014 D6 and ADR-0010 TD1/TD3: the same Team model connection as Splunk's, with the
    GitLab gateway as the one MCP tool server; bearer from the Secret via kubelet expansion."""
    docs = _gitlab(owui_chart)
    dep = docs["Deployment", "rag-openwebui"]
    env = env_map(dep, "openwebui")
    assert env["ENABLE_OPENAI_API"]["value"] == "true"
    assert env["ENABLE_TOOL_SERVERS"]["value"] == "true"
    assert env["ENABLE_TOOLS"]["value"] == "false"
    assert env["OPENAI_API_KEYS"]["valueFrom"] == {"secretKeyRef": {"name": "gw-keys", "key": "openwebui-llm-api-key"}}
    assert json.loads(env["OPENAI_API_CONFIGS"]["value"]) == {
        "0": {"enable": True, "model_ids": ["reasoning-test"], "prefix_id": "team"}}
    assert env["TASK_MODEL_EXTERNAL"]["value"] == ""
    assert "MFR_SPLUNK_GATEWAY_KEY" not in env
    assert env["MFR_GITLAB_GATEWAY_KEY"]["valueFrom"] == {"secretKeyRef": {"name": "gitlab-gw", "key": "bearer-secret"}}
    order = [e["name"] for e in container_map(dep)["openwebui"]["env"]]
    assert order.index("MFR_GITLAB_GATEWAY_KEY") < order.index("TOOL_SERVER_CONNECTIONS")
    raw = env["TOOL_SERVER_CONNECTIONS"]["value"]
    secret = "fedcba9876543210" * 4
    (conn,) = json.loads(_expand_k8s_env(raw, {"MFR_GITLAB_GATEWAY_KEY": secret}))
    assert conn == {
        "type": "mcp", "url": "http://rag-gitlab-gateway:8080/mcp", "path": "",
        "auth_type": "bearer", "key": secret,
        "config": {"enable": True, "access_grants": [
            {"principal_type": "group", "principal_id": SPLUNK_GROUP, "permission": "read"}]},
        "info": GITLAB_CONNECTION_INFO,
    }
    assert secret not in raw
    purge = {e["name"] for e in container_map(dep)["chat-purge"].get("env", [])}
    assert not purge & {"MFR_GITLAB_GATEWAY_KEY", "OPENAI_API_KEYS", "TOOL_SERVER_CONNECTIONS"}


@pytest.mark.parametrize("values", [_splunk_values, _gitlab_values], ids=["splunk", "gitlab"])
@pytest.mark.parametrize("mode", ["bearer", "oidc"])
def test_one_gateway_keeps_the_one_team_connection(owui_chart, values, mode):
    """One gateway on: the single connection entry, model id prefix and direct Secret reference
    stay as they were; the per-gateway entries are for several gateways only."""
    env = env_map(run_new_template(values(mode), chart=owui_chart)["Deployment", "rag-openwebui"], "openwebui")
    assert "MFR_TEAM_MODEL_KEY" not in env
    assert env["OPENAI_API_BASE_URLS"] == {"name": "OPENAI_API_BASE_URLS", "value": "https://litellm.example.invalid/v1"}
    assert env["OPENAI_API_KEYS"] == {"name": "OPENAI_API_KEYS", "valueFrom": {
        "secretKeyRef": {"name": "gw-keys", "key": "openwebui-llm-api-key"}}}
    assert json.loads(env["OPENAI_API_CONFIGS"]["value"]) == {
        "0": {"enable": True, "model_ids": ["reasoning-test"], "prefix_id": "team"}}


def test_both_gateways_get_a_team_model_each_and_keep_their_own_objects(owui_chart):
    """Splunk and GitLab together: each gateway's objects are those it renders alone, Open WebUI
    lists both tool servers (Splunk first) under one grant, and reaches both gateways. Each tool
    set gets its own Team model id (ADR-0010 TD1, ADR-0011 D4): one connection entry per gateway
    to the same LiteLLM endpoint, with the same own key and the reasoning model only."""
    both = _gitlab(owui_chart, splunk=True)
    splunk_alone = _splunk(owui_chart)
    gitlab_alone = _gitlab(owui_chart)
    for key in SPLUNK_KEYS:
        assert both[key] == splunk_alone[key], key
    for key in GITLAB_KEYS:
        assert both[key] == gitlab_alone[key], key
    assert set(both) - set(splunk_alone) == GITLAB_KEYS
    dep = both["Deployment", "rag-openwebui"]
    env = env_map(dep, "openwebui")
    order = [e["name"] for e in container_map(dep)["openwebui"]["env"]]
    assert order.count("OPENAI_API_KEYS") == 1 and order.count("TOOL_SERVER_CONNECTIONS") == 1
    for name in ("MFR_SPLUNK_GATEWAY_KEY", "MFR_GITLAB_GATEWAY_KEY"):
        assert order.index(name) < order.index("TOOL_SERVER_CONNECTIONS")
    # v0.13.4 pairs keys with URLs by position and gives a missing key the empty string, so the
    # own key is one Secret reference, defined first, and repeated by kubelet expansion.
    assert env["MFR_TEAM_MODEL_KEY"]["valueFrom"] == {"secretKeyRef": {"name": "gw-keys", "key": "openwebui-llm-api-key"}}
    assert order.index("MFR_TEAM_MODEL_KEY") < order.index("OPENAI_API_KEYS")
    assert "valueFrom" not in env["OPENAI_API_KEYS"]
    own_key = "sk-own-" + "k" * 32
    urls = env["OPENAI_API_BASE_URLS"]["value"].split(";")
    api_keys = _expand_k8s_env(env["OPENAI_API_KEYS"]["value"], {"MFR_TEAM_MODEL_KEY": own_key}).split(";")
    configs = json.loads(env["OPENAI_API_CONFIGS"]["value"])
    assert urls == ["https://litellm.example.invalid/v1"] * 2 and api_keys == [own_key] * 2
    assert configs == {
        "0": {"enable": True, "model_ids": ["reasoning-test"], "prefix_id": "team-splunk"},
        "1": {"enable": True, "model_ids": ["reasoning-test"], "prefix_id": "team-gitlab"}}
    assert own_key not in json.dumps(both["Deployment", "rag-openwebui"])
    purge = {e["name"] for e in container_map(dep)["chat-purge"].get("env", [])}
    assert not purge & {"MFR_TEAM_MODEL_KEY", "OPENAI_API_KEYS", "OPENAI_API_BASE_URLS", "OPENAI_API_CONFIGS"}
    keys = {"MFR_SPLUNK_GATEWAY_KEY": "s" * 40, "MFR_GITLAB_GATEWAY_KEY": "g" * 40}
    conns = json.loads(_expand_k8s_env(env["TOOL_SERVER_CONNECTIONS"]["value"], keys))
    assert [(c["info"]["id"], c["url"], c["key"]) for c in conns] == [
        ("splunk", "http://rag-splunk-gateway:8080/mcp", "s" * 40),
        ("gitlab", "http://rag-gitlab-gateway:8080/mcp", "g" * 40),
    ]
    assert conns[0]["config"] == conns[1]["config"]
    owui = both["NetworkPolicy", "rag-openwebui"]
    for app in ("rag-splunk-gateway", "rag-gitlab-gateway"):
        assert _owui_egress_allows(owui, "ns", {"app": app}, "10.0.0.9", "TCP", 8080), app
    assert not _owui_egress_allows(owui, "ns", {}, "203.0.113.30", "TCP", 443)


def test_gitlab_oidc_mode_forwards_the_user_token_and_reaches_the_idp(owui_chart):
    docs = _gitlab(owui_chart, mode="oidc")
    owui = env_map(docs["Deployment", "rag-openwebui"], "openwebui")
    (conn,) = json.loads(owui["TOOL_SERVER_CONNECTIONS"]["value"])
    assert conn["auth_type"] == "system_oauth" and conn["key"] == ""
    assert "MFR_GITLAB_GATEWAY_KEY" not in owui
    gw = env_map(docs["Deployment", "rag-gitlab-gateway"], "gateway")
    assert gw["GITLAB_AUTH_MODE"]["value"] == "oidc"
    assert "GITLAB_GATEWAY_BEARER_SECRET" not in gw
    assert gw["GITLAB_GATEWAY_TOKEN_EXCHANGE_SECRET"]["valueFrom"] == {"secretKeyRef": {
        "name": "gitlab-gw", "key": "token-exchange-client-secret", "optional": True}}
    policy = docs["NetworkPolicy", "rag-gitlab-gateway"]
    assert _owui_egress_allows(policy, "ns", {}, "192.0.2.70", "TCP", 443)
    bearer = _gitlab(owui_chart)["NetworkPolicy", "rag-gitlab-gateway"]
    assert not _owui_egress_allows(bearer, "ns", {}, "192.0.2.70", "TCP", 443)


def test_gitlab_gateway_policies_admit_open_webui_only_and_reach_gitlab_only(owui_chart):
    docs = _gitlab(owui_chart)
    gw = docs["NetworkPolicy", "rag-gitlab-gateway"]
    assert gw["spec"]["podSelector"] == {"matchLabels": {"app": "rag-gitlab-gateway"}}
    assert set(gw["spec"]["policyTypes"]) == {"Ingress", "Egress"}
    assert policy_allows(gw, "ns", {}, 8080, {"app": "rag-openwebui"})
    for labels in ({"app": "rag-agent"}, {"app": "rag-splunk-gateway"}, {}):
        assert not policy_allows(gw, "ns", {}, 8080, labels)
    assert not policy_allows(gw, "other", {"kubernetes.io/metadata.name": "other"}, 8080, {"app": "rag-openwebui"})
    assert _owui_egress_allows(gw, "ns", {}, "203.0.113.30", "TCP", 443)
    assert not _owui_egress_allows(gw, "ns", {}, "203.0.113.31", "TCP", 443)
    assert not _owui_egress_allows(gw, "ns", {}, "203.0.113.30", "TCP", 22)
    assert not _owui_egress_allows(gw, "ns", {}, "198.51.100.1", "TCP", 4443)
    for ns in ("openshift-dns", "kube-system"):
        assert _owui_egress_allows(gw, ns, {}, "10.0.0.10", "UDP", 53)
    assert not _owui_egress_allows(gw, "ns", {}, "10.0.0.10", "UDP", 53)
    owui = docs["NetworkPolicy", "rag-openwebui"]
    assert _owui_egress_allows(owui, "ns", {"app": "rag-gitlab-gateway"}, "10.0.0.9", "TCP", 8080)
    assert not _owui_egress_allows(owui, "ns", {"app": "rag-splunk-gateway"}, "10.0.0.9", "TCP", 8080)
    assert not _owui_egress_allows(owui, "ns", {}, "203.0.113.30", "TCP", 443)
    off = _gitlab(owui_chart, networkPolicy={"enabled": False, "allowedNamespaces": []})
    assert ("NetworkPolicy", "rag-gitlab-gateway") in off


GITLAB_REQUIRED = [
    ("teamTools.gitlab.secretName", lambda v: v["teamTools"]["gitlab"].update(secretName="")),
    ("teamTools.gitlab.config", lambda v: v["teamTools"]["gitlab"].update(config="")),
    ("teamTools.gitlab.caBundle", lambda v: v["teamTools"]["gitlab"].update(caBundle="")),
    ("teamTools.gitlab.gitlabEgress.cidrs", lambda v: v["teamTools"]["gitlab"]["gitlabEgress"].update(cidrs=[])),
    ("teamTools.model.egress.cidrs", lambda v: v["teamTools"]["model"]["egress"].update(cidrs=[])),
    ("models.reasoning.baseUrl, models.reasoning.model",
     lambda v: v["models"]["reasoning"].update(baseUrl="", model="")),
    ("gateway.apiKeySecretName", lambda v: v["gateway"].update(apiKeySecretName="")),
]


@pytest.mark.parametrize("key,mutate", GITLAB_REQUIRED, ids=[k for k, _ in GITLAB_REQUIRED])
def test_gitlab_gateway_refuses_missing_inputs_naming_the_key(owui_chart, key, mutate):
    values = _gitlab_values()
    mutate(values)
    r = _splunk_render(owui_chart, values)
    assert r.returncode != 0
    assert (f"teamTools.gitlab.enabled=true but required inputs are missing: {key}. Set them, or leave the "
            "gateway off (GITLAB_GATEWAY_ENABLED=false in airgap.env).") in r.stderr
    for leaked in ("R0lUTEFCLVRFU1QtQ0E", "gitlab.example.test", "team-example", "litellm.example.invalid"):
        assert leaked not in r.stderr


@pytest.mark.parametrize("path", [
    "teamTools.gitlab.gitlabEgress.port", "teamTools.model.egress.port", "teamTools.model.apiKeySecretKey"])
def test_gitlab_gateway_refuses_null_ports_and_key_names(owui_chart, path):
    r = _splunk_render(owui_chart, set_path(_gitlab_values(), path, None))
    assert r.returncode != 0
    assert "Team-tool settings must not be empty or null" in r.stderr and path in r.stderr


def test_gitlab_gateway_needs_open_webui_and_the_idp_egress_in_oidc_mode(owui_chart):
    values = _gitlab_values()
    values["openwebui"] = {"enabled": False}
    r = _splunk_render(owui_chart, values)
    assert r.returncode != 0
    assert "teamTools.gitlab.enabled=true requires openwebui.enabled=true" in r.stderr
    values = _gitlab_values("oidc")
    values["teamTools"]["gitlab"]["idpEgress"]["cidrs"] = []
    r = _splunk_render(owui_chart, values)
    assert r.returncode != 0 and "missing: teamTools.gitlab.idpEgress.cidrs" in r.stderr


def test_gitlab_team_model_key_and_ca_rules_hold_without_splunk(owui_chart):
    """The Team model rules (ADR-0010 TD3; one trust file for Open WebUI) apply to GitLab alone."""
    values = _gitlab_values(gateway={"apiKeySecretName": "gw-keys", "apiKeySecretKey": "api-key"})
    values["teamTools"]["model"]["apiKeySecretKey"] = "api-key"
    r = _splunk_render(owui_chart, values)
    assert r.returncode != 0 and "must name Open WebUI's own LiteLLM key (ADR-0010 TD3)" in r.stderr
    values = _gitlab_values()
    values["gateway"]["caConfigMapName"] = "site-ca"
    values["openwebui"]["oidc"] = {**values["openwebui"]["oidc"], "caBundle": FAKE_CA}
    r = _splunk_render(owui_chart, values)
    assert r.returncode != 0
    assert "teamTools.gitlab.enabled=true with gateway.caConfigMapName" in r.stderr


GITLAB_REFUSED = [
    ("not-json", {"config": "{not json"}, "teamTools.gitlab.config must be one JSON object"),
    ("other-gateway", {"config": _gitlab_config().replace('"gitlab"', '"splunk"', 1)},
     'teamTools.gitlab.config: key gateway must be "gitlab"'),
    ("ca-elsewhere", {"config": _gitlab_config(ca_file="/etc/pki/site-ca/ca.pem")},
     "backend.ca_file must be /etc/mainframe-rag/gitlab-gateway/ca-bundle.crt"),
    ("ca-unset", {"config": json.dumps({"gateway": "gitlab", "backend": {"base_url": "https://gitlab.example.test"}})},
     "backend.ca_file must be /etc/mainframe-rag/gitlab-gateway/ca-bundle.crt"),
    ("ca-not-pem", {"caBundle": "-----BEGIN PRIVATE KEY-----\nR0lUTEFC\n-----END PRIVATE KEY-----\n"},
     "teamTools.gitlab.caBundle must hold only PEM certificates"),
]


@pytest.mark.parametrize("patch,want", [(p, w) for _, p, w in GITLAB_REFUSED], ids=[i for i, _, _ in GITLAB_REFUSED])
def test_gitlab_gateway_refuses_inputs_that_do_not_fit_the_render(owui_chart, patch, want):
    r = _splunk_render(owui_chart, _gitlab_values(gitlab=patch))
    assert r.returncode != 0 and want in r.stderr
    assert "R0lUTEFC" not in r.stderr and "team-example" not in r.stderr


def test_gitlab_gateway_oidc_config_needs_auth_and_the_fixed_exchange_variable(owui_chart):
    r = _splunk_render(owui_chart, _gitlab_values("oidc", {"config": _gitlab_config("bearer")}))
    assert r.returncode != 0 and "teamTools.gitlab.config: key auth is required in oidc mode" in r.stderr
    cfg = json.loads(_gitlab_config("oidc"))
    cfg["token_exchange"] = {"token_endpoint": "https://idp.example.test/token", "client_id": "c",
                             "client_secret_env": "SPLUNK_GATEWAY_TOKEN_EXCHANGE_SECRET",
                             "audience": "urn:team-tools:gitlab"}
    r = _splunk_render(owui_chart, _gitlab_values("oidc", {"config": json.dumps(cfg)}))
    assert r.returncode != 0 and "client_secret_env must be GITLAB_GATEWAY_TOKEN_EXCHANGE_SECRET" in r.stderr
    cfg["token_exchange"]["client_secret_env"] = "GITLAB_GATEWAY_TOKEN_EXCHANGE_SECRET"
    assert _splunk_render(owui_chart, _gitlab_values("oidc", {"config": json.dumps(cfg)})).returncode == 0


def test_the_shipped_gitlab_example_configuration_fits_the_chart(owui_chart):
    """deploy/gateways/gitlab-gateway.example.json (also loaded in test_gateway_gitlab.py)
    passes the chart's checks unchanged and reaches the ConfigMap byte for byte."""
    text = (REPO / "deploy" / "gateways" / "gitlab-gateway.example.json").read_text(encoding="utf-8")
    docs = _gitlab(owui_chart, "oidc", {"config": text})
    assert docs["ConfigMap", "rag-gitlab-gateway"]["data"]["config.json"] == text


@pytest.mark.parametrize("path,bad", [
    ("teamTools.gitlab.authMode", "basic"),
    ("teamTools.gitlab.gitlabEgress.port", 0),
    ("teamTools.gitlab.gitlabEgress.cidrs", ["gitlab.example.test"]),
    ("teamTools.gitlab.secretName", "Bad_Name"),
    ("teamTools.gitlab.tokenScopes", ["api"]),
    ("teamTools.gitlab.approvedRoles", "staff"),
    ("teamTools.gitlab.approvedRoles", ["staff ", "docs-admins", "docs-owners"]),
    ("teamTools.gitlab.approvedRoles", ["staff", "staff"]),
])
def test_gitlab_gateway_schema_refuses_invalid_values(owui_chart, path, bad):
    r = _splunk_render(owui_chart, set_path(_gitlab_values(), path, bad))
    assert r.returncode != 0


# ADR-0014 D4 guard (b) at render, as enforced: in bearer mode the gateway knows no user. Every
# admin role is an approved team role, because an Open WebUI admin reaches the tools whatever is
# granted; every sign-in role is one too (the z/OS role guard's rule) unless the tool servers
# are granted to the team group.
GITLAB_GUARD_B = ("teamTools.gitlab.enabled=true refused in bearer mode: every role in openwebui.oidc.adminRoles "
                  "must be listed in teamTools.gitlab.approvedRoles, and every role in "
                  "openwebui.oidc.allowedRoles too unless teamTools.groupId names the team group (ADR-0014 D4 "
                  "guard (b)); role names are not shown. Approve the roles after the premise review, or leave "
                  "the gateway off (GITLAB_GATEWAY_ENABLED=false in airgap.env)")
GITLAB_TEAM_ROLES = ["staff", "docs-admins", "docs-owners"]  # OWUI_ON's sign-in and admin roles


def _gitlab_guard_values(mode="bearer", *, group="", approved=None, allowed=None, admins=None, splunk=False) -> dict:
    """The GitLab gateway on with no team group unless `group` and no approved role unless
    `approved`; `allowed`/`admins` replace Open WebUI's sign-in and admin role lists. With
    `splunk`, the Splunk gateway beside it approves, in its own list, every role in use, so the
    GitLab gateway's rule is the one that answers."""
    values = _gitlab_values(mode, splunk=splunk)
    values["teamTools"]["groupId"] = group
    del values["teamTools"]["gitlab"]["approvedRoles"]
    if approved is not None:
        values["teamTools"]["gitlab"]["approvedRoles"] = approved
    for key, roles in (("allowedRoles", allowed), ("adminRoles", admins)):
        if roles is not None:
            values["openwebui"]["oidc"][key] = roles
    if splunk:
        oidc = values["openwebui"]["oidc"]
        in_use = [role for key in ("allowedRoles", "adminRoles") for role in oidc[key].split(",") if role]
        values["teamTools"]["splunk"]["approvedRoles"] = list(dict.fromkeys(in_use))
    return values


def _tool_server_grants(docs) -> dict:
    env = env_map(docs["Deployment", "rag-openwebui"], "openwebui")
    return {c["info"]["id"]: c["config"]["access_grants"] for c in json.loads(env["TOOL_SERVER_CONNECTIONS"]["value"])}


@pytest.mark.parametrize("allowed,admins,approved", [
    ("all-employees", "it-admins", None),
    (None, None, None),
    (None, None, ["staff"]),
    (None, None, ["docs-admins", "docs-owners"]),
    ("staff,contractors", None, GITLAB_TEAM_ROLES),
    (None, "docs-admins,docs-owners,site-admins", GITLAB_TEAM_ROLES),
    (None, None, ["STAFF", "docs-admins", "docs-owners"]),
], ids=["wider-sign-in", "nothing-approved", "admin-roles-not-approved", "sign-in-role-not-approved",
        "extra-sign-in-role", "extra-admin-role", "case"])
def test_gitlab_bearer_mode_without_approved_roles_or_the_team_group_is_refused(owui_chart, allowed, admins, approved):
    for splunk in (False, True):
        values = _gitlab_guard_values(approved=approved, allowed=allowed, admins=admins, splunk=splunk)
        r = _splunk_render(owui_chart, values)
        assert r.returncode != 0
        assert GITLAB_GUARD_B in r.stderr
        for name in ("all-employees", "it-admins", "contractors", "site-admins", "staff", "docs-admins", "docs-owners"):
            assert name not in r.stderr


def test_gitlab_bearer_mode_with_no_sign_in_role_never_renders(owui_chart):
    """An empty role list is not 'every role approved': no render, whichever check answers first,
    without the team group and with it (no admin role at all, or no role at all)."""
    for group, allowed in (("", ""), (SPLUNK_GROUP, None), (SPLUNK_GROUP, "")):
        values = _gitlab_guard_values(group=group, approved=GITLAB_TEAM_ROLES, allowed=allowed, admins="")
        r = _splunk_render(owui_chart, values)
        assert r.returncode != 0, (group, allowed)
        assert "rag-gitlab-gateway" not in r.stdout


def test_gitlab_bearer_mode_does_not_take_the_zos_read_approval(owui_chart):
    """Approval for z/OS reads rests on another premise (ADR-0012 E3)."""
    values = _gitlab_guard_values()
    values["zosRead"] = {"approvedRoles": GITLAB_TEAM_ROLES}
    r = _splunk_render(owui_chart, values)
    assert r.returncode != 0 and GITLAB_GUARD_B in r.stderr


# The team group is set: an Open WebUI admin still reaches the tool server and the Team model
# without a grant, so an admin role that is not an approved team role never renders. The match
# is the exact name, as Open WebUI compares role names.
@pytest.mark.parametrize("allowed,admins,approved", [
    ("zq-all-employees", "zq-it-admins", None),
    (None, None, None),
    ("zq-all-employees", "zq-team-leads", []),
    ("zq-all-employees", "zq-it-admins", ["zq-all-employees"]),
    ("zq-all-employees", "zq-team-leads", ["ZQ-TEAM-LEADS"]),
    ("zq-all-employees", "ZQ-TEAM-LEADS", ["zq-team-leads"]),
    ("zq-all-employees", "zq-team", ["zq-team-leads"]),
    ("zq-all-employees", "zq-team-leads", ["zq-team"]),
    ("zq-all-employees", "zq-team-leads,zq-it-admins", ["zq-team-leads"]),
    ("zq-all-employees", "zq-it-admins,zq-team-leads", ["zq-team-leads"]),
    (None, None, ["docs-admins"]),
], ids=["wider-sign-in-and-admin-nothing-approved", "stock-roles-nothing-approved", "empty-list",
        "sign-in-role-approved-admin-role-not", "approved-in-another-case", "admin-role-in-another-case",
        "admin-role-is-a-prefix-of-the-approved", "approved-is-a-prefix-of-the-admin-role",
        "second-admin-role-not-approved", "first-admin-role-not-approved", "one-of-the-stock-admin-roles"])
def test_gitlab_bearer_mode_with_the_team_group_is_refused_while_an_admin_role_is_not_approved(
        owui_chart, allowed, admins, approved):
    for splunk in (False, True):
        values = _gitlab_guard_values(group=SPLUNK_GROUP, approved=approved, allowed=allowed, admins=admins,
                                      splunk=splunk)
        r = _splunk_render(owui_chart, values)
        assert r.returncode != 0
        assert GITLAB_GUARD_B in r.stderr
        for shown in ("zq-", "ZQ-", "staff", "docs-admins", "docs-owners", SPLUNK_GROUP, SPLUNK_GROUP[:8]):
            assert shown not in r.stderr


def test_gitlab_bearer_mode_with_the_team_group_does_not_take_the_zos_read_approval(owui_chart):
    values = _gitlab_guard_values(group=SPLUNK_GROUP, allowed="zq-all-employees", admins="zq-team-leads")
    values["zosRead"] = {"approvedRoles": ["zq-all-employees", "zq-team-leads"]}
    r = _splunk_render(owui_chart, values)
    assert r.returncode != 0 and GITLAB_GUARD_B in r.stderr


@pytest.mark.parametrize("approved", [["zq-team-leads "], [""], ["zq-team-leads,zq-team-owners"], "zq-team-leads",
                                      ["zq-team-leads", "zq-team-leads"]],
                         ids=["trailing-space", "empty-item", "comma-list-in-one-item", "string", "duplicate"])
def test_gitlab_bearer_mode_with_the_team_group_refuses_a_malformed_approved_list(owui_chart, approved):
    values = _gitlab_guard_values(group=SPLUNK_GROUP, approved=approved, allowed="zq-all-employees",
                                  admins="zq-team-leads,zq-team-owners")
    r = _splunk_render(owui_chart, values)
    assert r.returncode != 0
    assert "rag-gitlab-gateway" not in r.stdout


def test_gitlab_bearer_mode_with_the_team_group_and_every_admin_role_approved_renders_whoever_signs_in(owui_chart):
    """Second form: the sign-in role is wider than the team and unapproved; the only grant on
    each tool server is the team group, never everyone, and the approved list renders nowhere."""
    grant = [{"principal_type": "group", "principal_id": SPLUNK_GROUP, "permission": "read"}]
    chosen = {"group": SPLUNK_GROUP, "allowed": "zq-all-employees", "admins": "zq-team-leads,zq-team-owners",
              "approved": ["zq-team-owners", "extra-approved", "zq-team-leads"]}
    values = _gitlab_guard_values(**chosen)
    r = _splunk_render(owui_chart, values)
    assert r.returncode == 0, r.stderr
    assert "extra-approved" not in r.stdout
    assert _tool_server_grants(run_new_template(values, chart=owui_chart)) == {"gitlab": grant}
    both = _gitlab_guard_values(**chosen, splunk=True)
    assert _tool_server_grants(run_new_template(both, chart=owui_chart)) == {"splunk": grant, "gitlab": grant}


def test_the_splunk_gateway_alone_is_refused_with_admin_roles_outside_the_team(owui_chart):
    """The admin-role rule is every bearer-mode gateway's: a Splunk gateway granted to the team
    group never renders with an admin role that is not approved for it. With that role approved
    it renders, and renders the same bytes with the GitLab block present but off."""
    splunk = _splunk_values()
    splunk["openwebui"]["oidc"].update({"allowedRoles": "all-employees", "adminRoles": "it-admins"})
    refused = _splunk_render(owui_chart, splunk)
    assert refused.returncode != 0 and SPLUNK_GUARD_B in refused.stderr
    assert "rag-splunk-gateway" not in refused.stdout
    splunk["teamTools"]["splunk"]["approvedRoles"] = ["it-admins"]
    plain = _splunk_render(owui_chart, splunk)
    assert plain.returncode == 0, plain.stderr
    off = _gitlab_guard_values(group=SPLUNK_GROUP, allowed="all-employees", admins="it-admins", splunk=True)
    off["teamTools"]["splunk"]["approvedRoles"] = ["it-admins"]
    off["teamTools"]["gitlab"]["enabled"] = False
    assert _splunk_render(owui_chart, off).stdout == plain.stdout


def test_gitlab_bearer_mode_with_every_role_approved_renders_without_a_group(owui_chart):
    """First form: only approved team roles sign in; the tool server is then admin-only, and the
    approved list itself renders nowhere."""
    values = _gitlab_guard_values(approved=["docs-owners", "extra-approved", "staff", "docs-admins"])
    r = _splunk_render(owui_chart, values)
    assert r.returncode == 0, r.stderr
    assert "extra-approved" not in r.stdout
    assert _tool_server_grants(run_new_template(values, chart=owui_chart)) == {"gitlab": []}
    with_group = _splunk_render(owui_chart, _gitlab_guard_values(group=SPLUNK_GROUP, approved=GITLAB_ADMIN_ROLES))
    assert with_group.returncode == 0, with_group.stderr
    assert _splunk_render(owui_chart, values).stdout != with_group.stdout


def test_gitlab_oidc_mode_and_gateway_off_render_without_approved_roles_or_a_group(owui_chart):
    """Guard (b) belongs to bearer mode; a gateway that is off renders nothing, whatever its inputs say."""
    oidc = _gitlab_guard_values("oidc", allowed="all-employees", admins="it-admins")
    assert _tool_server_grants(run_new_template(oidc, chart=owui_chart)) == {"gitlab": []}
    off = _gitlab_guard_values(approved=["nobody"], allowed="all-employees", admins="it-admins")
    off["teamTools"]["gitlab"]["enabled"] = False
    bare = {key: val for key, val in off.items() if key != "teamTools"}
    r = _splunk_render(owui_chart, off)
    assert r.returncode == 0, r.stderr
    assert r.stdout == _splunk_render(owui_chart, bare).stdout


# The Splunk gateway's bearer-mode guard at render (ADR-0015 D7: the deployment guards of ADR-0014
# D4 applied to this gateway). The rule and the message family are the GitLab gateway's above; the
# approved list is this gateway's own, because it records another premise (ADR-0015 E1).
SPLUNK_GUARD_B = ("teamTools.splunk.enabled=true refused in bearer mode: every role in openwebui.oidc.adminRoles "
                  "must be listed in teamTools.splunk.approvedRoles, and every role in "
                  "openwebui.oidc.allowedRoles too unless teamTools.groupId names the team group (ADR-0015 D7, "
                  "ADR-0014 D4 guard (b)); role names are not shown. Approve the roles after the premise review, "
                  "or leave the gateway off (SPLUNK_GATEWAY_ENABLED=false in airgap.env)")


def _splunk_guard_values(mode="bearer", *, group="", approved=None, allowed=None, admins=None) -> dict:
    """The Splunk gateway on with no team group unless `group` and no approved role unless
    `approved`; `allowed`/`admins` replace Open WebUI's sign-in and admin role lists."""
    values = _splunk_values(mode)
    values["teamTools"]["groupId"] = group
    values["teamTools"]["splunk"].pop("approvedRoles", None)
    if approved is not None:
        values["teamTools"]["splunk"]["approvedRoles"] = approved
    for key, roles in (("allowedRoles", allowed), ("adminRoles", admins)):
        if roles is not None:
            values["openwebui"]["oidc"][key] = roles
    return values


@pytest.mark.parametrize("allowed,admins,approved", [
    ("all-employees", "it-admins", None),
    (None, None, None),
    (None, None, []),
    (None, None, ["staff"]),
    (None, None, ["docs-admins", "docs-owners"]),
    ("staff,contractors", None, GITLAB_TEAM_ROLES),
    (None, "docs-admins,docs-owners,site-admins", GITLAB_TEAM_ROLES),
    (None, None, ["STAFF", "docs-admins", "docs-owners"]),
], ids=["wider-sign-in", "nothing-approved", "empty-list", "admin-roles-not-approved", "sign-in-role-not-approved",
        "extra-sign-in-role", "extra-admin-role", "case"])
def test_splunk_bearer_mode_without_approved_roles_or_the_team_group_is_refused(owui_chart, allowed, admins, approved):
    r = _splunk_render(owui_chart, _splunk_guard_values(approved=approved, allowed=allowed, admins=admins))
    assert r.returncode != 0
    assert SPLUNK_GUARD_B in r.stderr
    assert "rag-splunk-gateway" not in r.stdout
    for name in ("all-employees", "it-admins", "contractors", "site-admins", "staff", "docs-admins", "docs-owners"):
        assert name not in r.stderr


def test_splunk_bearer_mode_with_no_sign_in_role_never_renders(owui_chart):
    """An empty role list is not 'every role approved': no render, whichever check answers first,
    without the team group and with it (no admin role at all, or no role at all)."""
    for group, allowed in (("", ""), (SPLUNK_GROUP, None), (SPLUNK_GROUP, "")):
        values = _splunk_guard_values(group=group, approved=GITLAB_TEAM_ROLES, allowed=allowed, admins="")
        r = _splunk_render(owui_chart, values)
        assert r.returncode != 0, (group, allowed)
        assert "rag-splunk-gateway" not in r.stdout


@pytest.mark.parametrize("group,allowed,admins", [("", None, None), (SPLUNK_GROUP, "zq-all-employees", "zq-team-leads")],
                         ids=["no-group", "team-group"])
def test_splunk_bearer_mode_does_not_take_another_approval(owui_chart, group, allowed, admins):
    """Approval for the GitLab gateway or for z/OS reads rests on another premise (ADR-0014 E4,
    ADR-0012 E3): neither list approves a role for the Splunk gateway, with the GitLab gateway
    off or on beside it."""
    in_use = GITLAB_TEAM_ROLES if not group else ["zq-all-employees", "zq-team-leads"]
    values = _splunk_guard_values(group=group, allowed=allowed, admins=admins)
    values["zosRead"] = {"approvedRoles": in_use}
    values["teamTools"]["gitlab"] = {"enabled": False, "approvedRoles": in_use}
    r = _splunk_render(owui_chart, values)
    assert r.returncode != 0 and SPLUNK_GUARD_B in r.stderr
    beside = _gitlab_guard_values(group=group, approved=in_use, allowed=allowed, admins=admins, splunk=True)
    del beside["teamTools"]["splunk"]["approvedRoles"]
    r = _splunk_render(owui_chart, beside)
    assert r.returncode != 0 and SPLUNK_GUARD_B in r.stderr and GITLAB_GUARD_B not in r.stderr


# The team group is set: an Open WebUI admin still reaches the tool server and the Team model
# without a grant, so an admin role that is not an approved team role never renders. The match
# is the exact name, as Open WebUI compares role names.
@pytest.mark.parametrize("allowed,admins,approved", [
    ("zq-all-employees", "zq-it-admins", None),
    (None, None, None),
    ("zq-all-employees", "zq-team-leads", []),
    ("zq-all-employees", "zq-it-admins", ["zq-all-employees"]),
    ("zq-all-employees", "zq-team-leads", ["ZQ-TEAM-LEADS"]),
    ("zq-all-employees", "ZQ-TEAM-LEADS", ["zq-team-leads"]),
    ("zq-all-employees", "zq-team", ["zq-team-leads"]),
    ("zq-all-employees", "zq-team-leads", ["zq-team"]),
    ("zq-all-employees", "zq-team-leads,zq-it-admins", ["zq-team-leads"]),
    ("zq-all-employees", "zq-it-admins,zq-team-leads", ["zq-team-leads"]),
    (None, None, ["docs-admins"]),
], ids=["wider-sign-in-and-admin-nothing-approved", "stock-roles-nothing-approved", "empty-list",
        "sign-in-role-approved-admin-role-not", "approved-in-another-case", "admin-role-in-another-case",
        "admin-role-is-a-prefix-of-the-approved", "approved-is-a-prefix-of-the-admin-role",
        "second-admin-role-not-approved", "first-admin-role-not-approved", "one-of-the-stock-admin-roles"])
def test_splunk_bearer_mode_with_the_team_group_is_refused_while_an_admin_role_is_not_approved(
        owui_chart, allowed, admins, approved):
    values = _splunk_guard_values(group=SPLUNK_GROUP, approved=approved, allowed=allowed, admins=admins)
    r = _splunk_render(owui_chart, values)
    assert r.returncode != 0
    assert SPLUNK_GUARD_B in r.stderr
    assert "rag-splunk-gateway" not in r.stdout
    for shown in ("zq-", "ZQ-", "staff", "docs-admins", "docs-owners", SPLUNK_GROUP, SPLUNK_GROUP[:8]):
        assert shown not in r.stderr


@pytest.mark.parametrize("approved", [["zq-team-leads "], [""], ["zq-team-leads,zq-team-owners"], "zq-team-leads",
                                      ["zq-team-leads", "zq-team-leads"]],
                         ids=["trailing-space", "empty-item", "comma-list-in-one-item", "string", "duplicate"])
def test_splunk_bearer_mode_with_the_team_group_refuses_a_malformed_approved_list(owui_chart, approved):
    values = _splunk_guard_values(group=SPLUNK_GROUP, approved=approved, allowed="zq-all-employees",
                                  admins="zq-team-leads,zq-team-owners")
    r = _splunk_render(owui_chart, values)
    assert r.returncode != 0
    assert "rag-splunk-gateway" not in r.stdout


def test_splunk_bearer_mode_with_the_team_group_and_every_admin_role_approved_renders_whoever_signs_in(owui_chart):
    """Second form: the sign-in role is wider than the team and unapproved; the only grant on the
    tool server is the team group, never everyone, and the approved list renders nowhere."""
    grant = [{"principal_type": "group", "principal_id": SPLUNK_GROUP, "permission": "read"}]
    values = _splunk_guard_values(group=SPLUNK_GROUP, allowed="zq-all-employees", admins="zq-team-leads,zq-team-owners",
                                  approved=["zq-team-owners", "extra-approved", "zq-team-leads"])
    r = _splunk_render(owui_chart, values)
    assert r.returncode == 0, r.stderr
    assert "extra-approved" not in r.stdout
    assert _tool_server_grants(run_new_template(values, chart=owui_chart)) == {"splunk": grant}
    # The list decides only whether the chart renders: another accepted list renders the same bytes.
    values["teamTools"]["splunk"]["approvedRoles"] = ["zq-team-leads", "zq-team-owners"]
    assert _splunk_render(owui_chart, values).stdout == r.stdout


def test_splunk_bearer_mode_with_every_role_approved_renders_without_a_group(owui_chart):
    """First form: only approved team roles sign in; the tool server is then admin-only, and the
    approved list itself renders nowhere."""
    values = _splunk_guard_values(approved=["docs-owners", "extra-approved", "staff", "docs-admins"])
    r = _splunk_render(owui_chart, values)
    assert r.returncode == 0, r.stderr
    assert "extra-approved" not in r.stdout
    assert _tool_server_grants(run_new_template(values, chart=owui_chart)) == {"splunk": []}


def test_splunk_oidc_mode_and_gateway_off_render_without_approved_roles_or_a_group(owui_chart):
    """The guard belongs to bearer mode: in oidc mode the gateway verifies each user itself, and
    the render does not depend on the list. A gateway that is off renders nothing, whatever its
    inputs say."""
    oidc = _splunk_guard_values("oidc", allowed="all-employees", admins="it-admins")
    assert "approvedRoles" not in oidc["teamTools"]["splunk"]
    plain = _splunk_render(owui_chart, oidc)
    assert plain.returncode == 0, plain.stderr
    assert _tool_server_grants(run_new_template(oidc, chart=owui_chart)) == {"splunk": []}
    oidc["teamTools"]["splunk"]["approvedRoles"] = ["nobody"]
    assert _splunk_render(owui_chart, oidc).stdout == plain.stdout
    off = _splunk_guard_values(approved=["nobody"], allowed="all-employees", admins="it-admins")
    off["teamTools"]["splunk"]["enabled"] = False
    bare = {key: val for key, val in off.items() if key != "teamTools"}
    r = _splunk_render(owui_chart, off)
    assert r.returncode == 0, r.stderr
    assert r.stdout == _splunk_render(owui_chart, bare).stdout


@pytest.mark.parametrize("group", ["", SPLUNK_GROUP], ids=["no-group", "team-group"])
def test_each_bearer_mode_gateway_needs_its_own_approved_list(owui_chart, group):
    """Both gateways on in bearer mode: a role approved for one is not approved for the other.
    The Splunk gateway's refusal answers first when both would refuse, as in the mapper."""
    roles = ["zq-all-employees", "zq-team-leads"] if not group else ["zq-team-leads"]
    for splunk, gitlab, message in ((None, None, SPLUNK_GUARD_B), (None, roles, SPLUNK_GUARD_B),
                                    (roles, None, GITLAB_GUARD_B), (roles, roles, None)):
        values = _gitlab_guard_values(group=group, approved=gitlab, allowed="zq-all-employees", admins="zq-team-leads",
                                      splunk=True)
        del values["teamTools"]["splunk"]["approvedRoles"]
        if splunk is not None:
            values["teamTools"]["splunk"]["approvedRoles"] = splunk
        r = _splunk_render(owui_chart, values)
        if message is None:
            assert r.returncode == 0, r.stderr
            continue
        assert r.returncode != 0, (splunk, gitlab)
        assert message in r.stderr and "zq-" not in r.stderr
        assert (GITLAB_GUARD_B if message is SPLUNK_GUARD_B else SPLUNK_GUARD_B) not in r.stderr


# --- z/OS dataset-read pilot (ADR-0012): default off ---

# A docs Pipe stand-in that carries the audit-tag marker (the string literal
# "RAG_ZOS_AUDIT_TAG"): the chart refuses reads unless its shipped Pipe does
# (ADR-0012 D3(d)).
ZOS_PIPE = 'class Pipe:\n    pass\n\nZOS_AUDIT_ENV = "RAG_ZOS_AUDIT_TAG"\n'
ZOS_PIPE_REFUSAL = ("zosRead.enabled=true refused: the docs Pipe this chart ships has no z/OS audit tag "
                    "(ADR-0012 D3(d)), so reads would be unattributed")


@pytest.fixture(scope="module")
def zos_chart(tmp_path_factory):
    import shutil

    root = tmp_path_factory.mktemp("zos") / "mainframe-rag"
    shutil.copytree(CHART, root)
    (root / "files" / "openwebui" / "docs_pipe.py").write_text(ZOS_PIPE, encoding="utf-8")
    return root


ZOS_OBJECTS = {("Deployment", "rag-mcp-ftp"), ("Service", "rag-mcp-ftp"), ("NetworkPolicy", "rag-mcp-ftp")}
ZOS_CA = "-----BEGIN CERTIFICATE-----\nWk9TLVRFU1QtQ0E=\n-----END CERTIFICATE-----\n"
ZOS_ALLOWLIST = ["SYS1.PARMLIB(IEASYS00)", "TEAM.A$B.JCL(#RUN@1)", "TEAM.NOTES"]
ZOS_REFUSED_ROLES = ("zosRead.enabled=true refused: every role in openwebui.oidc.allowedRoles and "
                     "openwebui.oidc.adminRoles must be listed in zosRead.approvedRoles (ADR-0012 D3 guard (b)); "
                     "role names are not shown")


def _zos_values(zos: dict | None = None, ftp: dict | None = None, **top) -> dict:
    values = json.loads(json.dumps(OWUI_ON))
    values["zosRead"] = {
        "enabled": True, "secretName": "zos-read", "auditKey": {"secretName": "zos-audit"},
        "bridgeToken": {"secretName": "zos-bridge"}, "pipeSecret": {"secretName": "zos-pipe"},
        "approvedRoles": ["staff", "docs-admins", "docs-owners"],
        "datasetAllowlist": list(ZOS_ALLOWLIST),
        "ftp": {"host": "192.0.2.44", "hostIp": "192.0.2.44", "passivePorts": {"first": 50000, "last": 50100},
                "transportMode": "plain", "plainAccepted": True, **(ftp or {})},
        **(zos or {}),
    }
    for key, val in top.items():
        if isinstance(val, dict) and isinstance(values.get(key), dict):
            values[key] = merge_values(values[key], val)
        else:
            values[key] = val
    return values


def _zos(chart, zos=None, ftp=None, **top):
    return run_new_template(_zos_values(zos, ftp, **top), chart=chart)


def _zos_fail(chart, zos=None, ftp=None, **top):
    r = _helm_template_with_values(merge_values(base_values(), _zos_values(zos, ftp, **top)), chart=chart)
    assert r.returncode != 0, "render was accepted"
    return r.stderr


def test_zos_reads_off_by_default_change_nothing(zos_chart):
    """Default off: an explicit off equals the default, the inputs alone render
    nothing, and no object or agent variable names the bridge."""
    default = _owui(zos_chart)
    assert _owui(zos_chart, {"zosRead": {"enabled": False}}) == default
    assert not ZOS_OBJECTS & set(default)
    assert not [n for n in env_map(default["Deployment", "rag-agent"]) if n.startswith("ZOWE_MCP_")]
    assert not [n for n in env_map(default["Deployment", "rag-openwebui"], "openwebui") if n.startswith("RAG_ZOS_")]
    inputs = _zos_values({"enabled": False})
    plain = json.loads(json.dumps(OWUI_ON))
    assert (_helm_template_with_values(merge_values(base_values(), inputs), chart=zos_chart).stdout
            == _helm_template_with_values(merge_values(base_values(), plain), chart=zos_chart).stdout)
    assert "rag-mcp-ftp" not in yaml.safe_dump(run_new_template({}))


def test_zos_reads_enabled_adds_the_bridge_and_only_touches_the_agent(zos_chart):
    on = _zos(zos_chart)
    off = run_new_template(_zos_values({"enabled": False}), chart=zos_chart)
    assert set(on) - set(off) == ZOS_OBJECTS and set(off) <= set(on)
    assert {key for key in off if on[key] != off[key]} == {("Deployment", "rag-agent"), ("Deployment", "rag-openwebui")}
    # Open WebUI changes by exactly the docs Pipe's audit-tag pair and its Pipe secret.
    on_owui = env_map(on["Deployment", "rag-openwebui"], "openwebui")
    off_owui = env_map(off["Deployment", "rag-openwebui"], "openwebui")
    assert set(on_owui) - set(off_owui) == {"RAG_ZOS_AUDIT_TAG", "RAG_ZOS_AUDIT_KEY", "RAG_ZOS_PIPE_SECRET"}
    assert {n: e for n, e in on_owui.items() if n in off_owui} == off_owui
    # ADR-0012 G5: the cluster-admin EgressIP is never a chart object, and nothing is a Route to the bridge.
    assert not [key for key in on if key[0] in ("EgressIP", "Route") and "mcp" in key[1]]
    assert "k8s.ovn.org" not in yaml.safe_dump(list(on.values()))


def test_zos_bridge_workload_contract(zos_chart):
    docs = _zos(zos_chart, images={"agent": {"repository": "reg.internal/agent", "tag": IMAGE_SHA}})
    dep = docs["Deployment", "rag-mcp-ftp"]
    assert dep["spec"]["replicas"] == 1 and dep["spec"]["strategy"] == {"type": "Recreate"}
    # ADR-0012 D4: the cluster-admin EgressIP selects exactly this label.
    assert dep["spec"]["selector"] == {"matchLabels": {"app": "rag-mcp-ftp"}}
    assert dep["spec"]["template"]["metadata"]["labels"] == {"app": "rag-mcp-ftp"}
    pod = dep["spec"]["template"]["spec"]
    assert _hardening_violations(pod) == []
    assert pod["automountServiceAccountToken"] is False and pod["enableServiceLinks"] is False
    (c,) = pod["containers"]
    assert c["name"] == "bridge"
    assert c["image"] == container_map(docs["Deployment", "rag-agent"])["agent"]["image"]
    assert c["securityContext"]["readOnlyRootFilesystem"] is True
    assert c["command"] == ["python3", "-m", "mainframe_rag.mcp", "--transport", "http",
                            "--host", "0.0.0.0", "--port", "8081"]
    assert "--mock" not in yaml.safe_dump(dep) and "MCP_MOCK_DIR" not in yaml.safe_dump(dep)
    assert c["ports"] == [{"containerPort": 8081, "name": "http"}]
    for probe in ("readinessProbe", "livenessProbe"):
        assert c[probe]["httpGet"] == {"path": "/healthz", "port": "http"}
    assert c["resources"] == {"requests": {"cpu": "50m", "memory": "128Mi"},
                              "limits": {"cpu": "500m", "memory": "512Mi"}}
    env = env_map(dep, "bridge")
    assert {n: e["value"] for n, e in env.items() if "value" in e} == {
        "MCP_FTP_HOST": "192.0.2.44", "MCP_FTP_PORT": "21", "MCP_FTP_TRANSPORT_MODE": "plain",
        "MCP_FTP_PLAIN_ACCEPTED": "true", "MCP_FTP_ENCODING": "latin-1",
        "MCP_DATASET_ALLOWLIST": "SYS1.PARMLIB(IEASYS00),TEAM.A$$B.JCL(#RUN@1),TEAM.NOTES",
        "MCP_ENABLED_TOOLS": "dataset_read",
    }
    # Credentials are references only: the READ-only ID and the caller bearer.
    assert {n: e["valueFrom"] for n, e in env.items() if "valueFrom" in e} == {
        "MCP_FTP_USER": {"secretKeyRef": {"name": "zos-read", "key": "ftp-user"}},
        "MCP_FTP_PASSWORD": {"secretKeyRef": {"name": "zos-read", "key": "ftp-password"}},
        "MCP_BRIDGE_AUTH_TOKEN": {"secretKeyRef": {"name": "zos-bridge", "key": "bridge-token"}},
        # The node address for the probes (downward API): the source address without an EgressIP.
        # apiVersion is rendered as the API server defaults it, so the live object equals the render
        # (the Kind lane's check_zos_bridge_mock compares the two).
        "MCP_NODE_IP": {"fieldRef": {"apiVersion": "v1", "fieldPath": "status.hostIP"}},
    }
    # No node pin unless zosRead.nodeNames is set: the scheduler places the pod as before.
    assert "affinity" not in pod and "nodeSelector" not in pod
    svc = docs["Service", "rag-mcp-ftp"]
    assert svc["spec"]["type"] == "ClusterIP" and svc["spec"]["selector"] == {"app": "rag-mcp-ftp"}
    assert svc["spec"]["ports"] == [{"name": "http", "port": 8081, "targetPort": "http", "protocol": "TCP"}]


def test_zos_allowlist_reaches_the_bridge_parser_exactly_through_kubelet_expansion(zos_chart):
    """Names carry $ # @ ( ): the rendered value, after kubelet $(VAR)/$$ expansion
    with every earlier variable defined, parses to exactly the operator's list."""
    from mainframe_rag.mcp.bridge import parse_dataset_allowlist

    tricky = ["A$.B(C)", "X.$(MCP)", "TEAM.A$$B", "#A.@B($C)"]
    docs = _zos(zos_chart, {"datasetAllowlist": tricky})
    container = container_map(docs["Deployment", "rag-mcp-ftp"])["bridge"]
    earlier = {e["name"]: e.get("value", "secret") for e in container["env"]}
    earlier["MCP"] = "EXPANDED"  # a hostile earlier variable must not be substituted
    raw = env_map(docs["Deployment", "rag-mcp-ftp"], "bridge")["MCP_DATASET_ALLOWLIST"]["value"]
    assert parse_dataset_allowlist(_expand_k8s_env(raw, earlier)) == tuple(tricky)


def test_zos_library_list_renders_only_when_set_and_reaches_the_bridge_parser(zos_chart):
    """The member list alone renders no MCP_LIBRARY_ALLOWLIST (an existing site's bridge is
    unchanged); a library list alone satisfies the required input and reaches the parser exactly."""
    from mainframe_rag.mcp.bridge import parse_library_allowlist

    assert "MCP_LIBRARY_ALLOWLIST" not in env_map(_zos(zos_chart)["Deployment", "rag-mcp-ftp"], "bridge")
    libraries = ["SYS1.PROCLIB", "TEAM.A$$B.LIB", "#A.@B$"]
    docs = _zos(zos_chart, {"datasetAllowlist": [], "libraryAllowlist": libraries})
    container = container_map(docs["Deployment", "rag-mcp-ftp"])["bridge"]
    earlier = {e["name"]: e.get("value", "secret") for e in container["env"]}
    env = env_map(docs["Deployment", "rag-mcp-ftp"], "bridge")
    assert env["MCP_DATASET_ALLOWLIST"]["value"] == ""
    raw = env["MCP_LIBRARY_ALLOWLIST"]["value"]
    assert raw == "SYS1.PROCLIB,TEAM.A$$$$B.LIB,#A.@B$$"
    assert parse_library_allowlist(_expand_k8s_env(raw, earlier)) == tuple(libraries)


def test_zos_agent_wiring_references_only_the_bearer(zos_chart):
    docs = _zos(zos_chart)
    env = env_map(docs["Deployment", "rag-agent"])
    assert env["ZOWE_MCP_ENABLED"]["value"] == "true"
    assert env["ZOWE_MCP_BASE_URL"]["value"] == "http://rag-mcp-ftp:8081"
    assert env["ZOWE_MCP_DRY_RUN"]["value"] == "false"
    bridge = env_map(docs["Deployment", "rag-mcp-ftp"], "bridge")
    assert env["ZOWE_MCP_AUTH_TOKEN"]["valueFrom"] == bridge["MCP_BRIDGE_AUTH_TOKEN"]["valueFrom"]
    agent_yaml = yaml.safe_dump(docs["Deployment", "rag-agent"])
    assert "ftp-user" not in agent_yaml and "ftp-password" not in agent_yaml
    # The Pipe secret, the same Secret and key Open WebUI references.
    owui = env_map(docs["Deployment", "rag-openwebui"], "openwebui")
    assert env["ZOWE_MCP_PIPE_SECRET"] == {"name": "ZOWE_MCP_PIPE_SECRET", "valueFrom": {
        "secretKeyRef": {"name": "zos-pipe", "key": "pipe-secret"}}}
    assert owui["RAG_ZOS_PIPE_SECRET"] == {"name": "RAG_ZOS_PIPE_SECRET", "valueFrom": {
        "secretKeyRef": {"name": "zos-pipe", "key": "pipe-secret"}}}
    assert "pipe-secret" not in yaml.safe_dump(docs["Deployment", "rag-mcp-ftp"])
    # Hash mode and every other agent variable stay as they were.
    off = env_map(run_new_template(_zos_values({"enabled": False}), chart=zos_chart)["Deployment", "rag-agent"])
    assert {n: e for n, e in env.items() if not n.startswith("ZOWE_MCP_")} == off
    assert "EMBED_MODE" not in env and "ALLOW_HASH_MODE" not in env
    dry = env_map(_zos(zos_chart, {"dryRun": True})["Deployment", "rag-agent"])
    assert dry["ZOWE_MCP_DRY_RUN"]["value"] == "true"


def test_zos_bridge_node_pin_is_a_required_hostname_affinity_and_changes_nothing_else(zos_chart):
    """zosRead.nodeNames (ZOS_BRIDGE_NODES) adds one required node affinity on
    kubernetes.io/hostname to the bridge pod; every other object and field renders as unpinned.
    A name that YAML would read as a number stays a string."""
    nodes = ["worker-a", "worker-b.example", "10"]
    unpinned = _zos(zos_chart)
    pinned = _zos(zos_chart, {"nodeNames": nodes})
    assert {key for key in pinned if pinned[key] != unpinned[key]} == {("Deployment", "rag-mcp-ftp")}
    assert set(pinned) == set(unpinned)
    dep = json.loads(json.dumps(pinned["Deployment", "rag-mcp-ftp"]))
    affinity = dep["spec"]["template"]["spec"].pop("affinity")
    assert dep == unpinned["Deployment", "rag-mcp-ftp"]
    assert affinity == {"nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": {"nodeSelectorTerms": [
        {"matchExpressions": [{"key": "kubernetes.io/hostname", "operator": "In", "values": nodes}]}]}}}


def test_zos_bridge_network_policy_admits_agent_pods_and_reaches_one_host(zos_chart):
    policy = _zos(zos_chart, ftp={"port": 2121})["NetworkPolicy", "rag-mcp-ftp"]["spec"]
    assert policy["podSelector"] == {"matchLabels": {"app": "rag-mcp-ftp"}}
    assert sorted(policy["policyTypes"]) == ["Egress", "Ingress"]
    assert policy["ingress"] == [{"from": [{"podSelector": {"matchLabels": {"app": "rag-agent"}}}],
                                  "ports": [{"protocol": "TCP", "port": 8081}]}]
    dns, zos = policy["egress"]
    assert dns["to"] == [{"namespaceSelector": {"matchExpressions": [
        {"key": "kubernetes.io/metadata.name", "operator": "In", "values": ["openshift-dns", "kube-system"]}]}}]
    assert {(p["protocol"], p["port"]) for p in dns["ports"]} == {("UDP", 53), ("TCP", 53), ("UDP", 5353), ("TCP", 5353)}
    assert zos == {"to": [{"ipBlock": {"cidr": "192.0.2.44/32"}}],
                   "ports": [{"protocol": "TCP", "port": 2121},
                             {"protocol": "TCP", "port": 50000, "endPort": 50100}]}


def test_zos_ftps_mode_mounts_the_site_ca_and_never_marks_plain_accepted(zos_chart):
    docs = _zos(zos_chart, ftp={"transportMode": "ftps", "plainAccepted": False, "caBundle": ZOS_CA,
                                 "host": "zos.example.invalid"})
    assert docs["ConfigMap", "rag-mcp-ftp"]["data"] == {"ca-bundle.crt": ZOS_CA}
    dep = docs["Deployment", "rag-mcp-ftp"]
    env = env_map(dep, "bridge")
    assert env["MCP_FTP_TRANSPORT_MODE"]["value"] == "ftps"
    assert env["MCP_FTP_CA_FILE"]["value"] == "/etc/mainframe-rag/mcp-ftp/ca-bundle.crt"
    assert "MCP_FTP_PLAIN_ACCEPTED" not in env
    mounts = {m["name"]: m for m in container_map(dep)["bridge"]["volumeMounts"]}
    assert mounts["ca"] == {"name": "ca", "mountPath": "/etc/mainframe-rag/mcp-ftp", "readOnly": True}
    # Plain mode renders no CA object and no CA variable.
    plain = _zos(zos_chart)
    assert ("ConfigMap", "rag-mcp-ftp") not in plain
    assert "MCP_FTP_CA_FILE" not in env_map(plain["Deployment", "rag-mcp-ftp"], "bridge")


def test_zos_opt_in_jes_tools_carry_their_prefixes(zos_chart):
    docs = _zos(zos_chart, {"enabledTools": ["dataset_read", "job_status", "jes_spool_read"],
                             "jesJobnamePrefixes": ["TEAM", "$OPS"], "jesOwnerPrefixes": ["OPSUSR"]})
    env = env_map(docs["Deployment", "rag-mcp-ftp"], "bridge")
    assert env["MCP_ENABLED_TOOLS"]["value"] == "dataset_read,job_status,jes_spool_read"
    assert env["MCP_JES_JOBNAME_PREFIXES"]["value"] == "TEAM,$$OPS"
    assert env["MCP_JES_OWNER_PREFIXES"]["value"] == "OPSUSR"


def test_zos_reads_turn_on_the_docs_pipe_audit_tag_with_its_key_reference(zos_chart):
    """ADR-0012 D3(d): the docs Pipe tags every agent call exactly when
    the agent's dataset reads are on (dry run included), with its key only by
    Secret reference; never a value in the render."""
    for dry in (False, True):
        owui = env_map(_zos(zos_chart, {"dryRun": dry})["Deployment", "rag-openwebui"], "openwebui")
        assert owui["RAG_ZOS_AUDIT_TAG"] == {"name": "RAG_ZOS_AUDIT_TAG", "value": "true"}
        assert owui["RAG_ZOS_AUDIT_KEY"] == {"name": "RAG_ZOS_AUDIT_KEY", "valueFrom": {
            "secretKeyRef": {"name": "zos-audit", "key": "audit-key"}}}
    custom = _zos(zos_chart, {"auditKey": {"secretName": "site-audit", "key": "hmac"}})
    custom_env = env_map(custom["Deployment", "rag-openwebui"], "openwebui")
    assert custom_env["RAG_ZOS_AUDIT_KEY"]["valueFrom"] == {"secretKeyRef": {"name": "site-audit", "key": "hmac"}}
    # Off (the default, or with every other input set): no audit variable at all.
    off_docs = run_new_template(_zos_values({"enabled": False}), chart=zos_chart)
    off = env_map(off_docs["Deployment", "rag-openwebui"], "openwebui")
    assert not [n for n in off if n.startswith("RAG_ZOS_")]


@pytest.mark.parametrize("audit,want", [
    ({}, ("zosRead.enabled=true refused without zosRead.auditKey.secretName: the docs Pipe tags every agent call "
          "with a keyed audit tag (ADR-0012 D3(d)) and answers nothing without its key")),
    ({"secretName": "zos-read"}, ("zosRead.auditKey.secretName must not be zosRead.secretName: the Open WebUI pod "
                                  "must not reference the Secret that holds the z/OS ID")),
    ({"secretName": "zos-audit", "key": ""}, "zosRead.auditKey.key must not be empty"),
], ids=["no-audit-secret", "audit-secret-is-the-zos-secret", "empty-key"])
def test_zos_reads_refuse_a_missing_or_shared_audit_key_reference(zos_chart, audit, want):
    assert want in _zos_fail(zos_chart, {"auditKey": audit})


def test_zos_reads_without_open_webui_need_no_audit_key():
    """No Open WebUI, no docs Pipe: nothing to tag and no key to reference."""
    values = _zos_values({"approvedRoles": [], "auditKey": {}, "dryRun": True})
    values["openwebui"] = {"enabled": False}
    docs = run_new_template(values)
    assert set(docs) >= ZOS_OBJECTS and ("Deployment", "rag-openwebui") not in docs


def test_zos_reads_need_the_shipped_pipe_to_carry_the_audit_tag(owui_chart, zos_chart):
    """ADR-0012 D3(d): RAG_ZOS_AUDIT_* do nothing unless the Pipe the
    chart mounts has the audit-tag code; without its marker the render refuses, with
    it the same values render."""
    assert ZOS_PIPE_REFUSAL in _zos_fail(owui_chart)  # a Pipe without the marker
    assert set(_zos(zos_chart)) >= ZOS_OBJECTS  # the same values, a Pipe with it
    # The chart as shipped: refused exactly while its Pipe lacks the marker.
    shipped = (CHART / "files" / "openwebui" / "docs_pipe.py").read_text(encoding="utf-8")
    r = _helm_template_with_values(merge_values(base_values(), _zos_values()), chart=CHART)
    if '"RAG_ZOS_AUDIT_TAG"' in shipped:
        assert r.returncode == 0, r.stderr
    else:
        assert r.returncode != 0 and ZOS_PIPE_REFUSAL in r.stderr


def test_zos_reads_without_open_webui_are_dry_run_only():
    """Without Open WebUI there is no role list and no audit
    tag, so only a dry run is accepted."""
    values = _zos_values({"approvedRoles": [], "auditKey": {}})
    values["openwebui"] = {"enabled": False}
    r = _helm_template_with_values(merge_values(base_values(), values))
    assert r.returncode != 0
    assert ("zosRead.enabled=true with openwebui.enabled=false is accepted only with zosRead.dryRun=true"
            in r.stderr)


ZOS_TOKEN_SHARED = "zosRead.bridgeToken.secretName must differ from zosRead.secretName and zosRead.auditKey.secretName"


@pytest.mark.parametrize("token,want", [
    ({}, "zosRead.enabled=true refused without zosRead.bridgeToken.secretName"),
    ({"secretName": "zos-read"}, ZOS_TOKEN_SHARED),
    ({"secretName": "zos-audit"}, ZOS_TOKEN_SHARED),
], ids=["no-token-secret", "token-in-the-zos-id-secret", "token-in-the-audit-secret"])
def test_zos_reads_need_the_bearer_in_its_own_secret(zos_chart, token, want):
    assert want in _zos_fail(zos_chart, {"bridgeToken": token})


ZOS_PIPE_MISSING = ("zosRead.enabled=true refused without zosRead.pipeSecret.secretName: the agent reads z/OS only "
                    "for requests that carry the docs Pipe's secret (ADR-0012 D3(e), #1400). Create the Secret (key "
                    "pipe-secret) and set it, or keep z/OS reads off (ZOS_READ_ENABLED=false in airgap.env)")
ZOS_PIPE_SHARED = ("zosRead.pipeSecret.secretName must differ from zosRead.secretName, zosRead.bridgeToken.secretName "
                   "and zosRead.auditKey.secretName: the Pipe secret has its own Secret, rotation and readers")


@pytest.mark.parametrize("pipe,want", [
    ({}, ZOS_PIPE_MISSING),
    ({"secretName": ""}, ZOS_PIPE_MISSING),
    ({"secretName": "zos-read"}, ZOS_PIPE_SHARED),
    ({"secretName": "zos-bridge"}, ZOS_PIPE_SHARED),
    ({"secretName": "zos-audit"}, ZOS_PIPE_SHARED),
], ids=["no-pipe-secret", "empty-pipe-secret", "pipe-in-the-zos-id-secret", "pipe-in-the-bearer-secret",
        "pipe-in-the-audit-secret"])
def test_zos_reads_need_the_pipe_secret_in_its_own_secret(zos_chart, pipe, want):
    """Refused always, with Open WebUI on, and also with it off in a dry
    run (the agent still plans reads only for callers holding the secret)."""
    assert want in _zos_fail(zos_chart, {"pipeSecret": pipe})
    if pipe.get("secretName") != "zos-audit":  # without Open WebUI no audit Secret is set
        no_owui = _zos_values({"approvedRoles": [], "auditKey": {}, "dryRun": True, "pipeSecret": pipe})
        no_owui["openwebui"] = {"enabled": False}
        r = _helm_template_with_values(merge_values(base_values(), no_owui))
        assert r.returncode != 0 and want in r.stderr


def test_zos_reads_without_open_webui_reference_the_pipe_secret_on_the_agent_only():
    values = _zos_values({"approvedRoles": [], "auditKey": {}, "dryRun": True})
    values["openwebui"] = {"enabled": False}
    docs = run_new_template(values)
    env = env_map(docs["Deployment", "rag-agent"])
    assert env["ZOWE_MCP_PIPE_SECRET"]["valueFrom"] == {"secretKeyRef": {"name": "zos-pipe", "key": "pipe-secret"}}


# --- ADR-0012 D3(c) amendment:
# with reads on, no monitoring namespace reaches the agent port, and no agent
# ServiceMonitor points at it; metrics themselves stay on (no refusal).

def _agent_ingress_policies(docs):
    """Every rendered NetworkPolicy that selects the agent pods, with its ingress rules."""
    labels = docs["Deployment", "rag-agent"]["spec"]["template"]["metadata"]["labels"]
    return {name: doc["spec"].get("ingress") or [] for (kind, name), doc in docs.items()
            if kind == "NetworkPolicy" and "Ingress" in doc["spec"].get("policyTypes", ["Ingress"])
            and doc["spec"]["podSelector"].get("matchLabels", {}).items() <= labels.items()}


def _cross_namespace_peers(docs):
    return [(name, peer) for name, rules in _agent_ingress_policies(docs).items()
            for rule in rules for peer in rule.get("from", [{}]) if set(peer) != {"podSelector"}]


@pytest.mark.parametrize("metrics", [False, True], ids=["metrics-off", "metrics-on"])
def test_zos_reads_on_admit_no_monitoring_namespace_and_keep_metrics(zos_chart, metrics):
    docs = _zos(zos_chart, metrics={"enabled": metrics})
    assert _cross_namespace_peers(docs) == []
    assert docs[POLICY_KEY]["spec"]["ingress"] == [
        {"from": [{"podSelector": {}}], "ports": [{"protocol": "TCP", "port": 8080}]}]
    assert ("ServiceMonitor", "rag-agent") not in docs  # nothing points at a blocked port
    # Not a refusal: exposition follows METRICS_ENABLED for in-namespace scrapes.
    assert env_map(docs["Deployment", "rag-agent"])["METRICS_ENABLED"]["value"] == str(metrics).lower()


@pytest.mark.parametrize("metrics", [False, True], ids=["metrics-off", "metrics-on"])
def test_zos_reads_off_keep_the_platform_scrape_exactly(zos_chart, metrics):
    """Reads off: a populated, disabled zosRead block changes nothing, metrics on or off."""
    values = _zos_values(metrics={"enabled": metrics})
    values["zosRead"]["enabled"] = False
    off = run_new_template(values, chart=zos_chart)
    plain = run_new_template({k: v for k, v in values.items() if k != "zosRead"}, chart=zos_chart)
    assert off == plain
    peers = _cross_namespace_peers(off)
    if metrics:
        assert peers == [("rag-agent-ingress", {"namespaceSelector": {"matchLabels": MONITORING_LABEL}}),
                         ("rag-agent-ingress", {"namespaceSelector": {"matchLabels": UWM_NAME}})]
        assert ("ServiceMonitor", "rag-agent") in off
    else:
        assert peers == [] and ("ServiceMonitor", "rag-agent") not in off


def test_agent_ingress_rule_sources_are_the_three_known_ones():
    """Enumerates every ingress rule source in the agent policy template, so a new
    one must be classified against the z/OS guard below before it can land."""
    text = (CHART / "templates" / "networkpolicy.yaml").read_text(encoding="utf-8")
    assert text.count("- from:") == 3
    guards = re.findall(r"\{\{-\s*(?:if|with)\s+([^}]*?)\s*\}\}", text)
    assert guards == [".Values.networkPolicy.enabled",  # the policy itself (refused off with reads on)
                      'include "mainframe-rag.agentPlatformScrape" .',  # monitoring (off with reads on)
                      ".Values.networkPolicy.allowedNamespaces"]  # extra namespaces (refused with reads on)


@pytest.mark.parametrize("top,refusal", [
    ({}, None),
    ({"metrics": {"enabled": True}}, None),
    ({"metrics": {"enabled": True, "serviceMonitor": {"enabled": True}}}, None),
    ({"metrics": {"enabled": True, "serviceMonitor": {"enabled": False}}}, None),
    ({"metrics": {"enabled": True}, "feedback": {"enabled": True, "secretName": "fb"}}, None),
    # No Route reaches the agent (ADR-0018): the schema refuses the retired value.
    ({"route": {"enabled": True}}, "at '/route': additional properties 'enabled' not allowed"),
    ({"networkPolicy": {"allowedNamespaces": ["zq-tools"]}}, "refused with networkPolicy.allowedNamespaces set"),
    ({"networkPolicy": {"enabled": False}}, "refused with networkPolicy.enabled=false"),
], ids=["defaults", "metrics", "metrics-monitor-on", "metrics-monitor-off", "metrics-feedback", "route",
        "namespaces", "policy-off"])
def test_no_knob_readds_a_cross_namespace_ingress_to_the_agent_with_reads_on(zos_chart, top, refusal):
    values = merge_values(base_values(), _zos_values(**top))
    r = _helm_template_with_values(values, chart=zos_chart)
    if refusal:
        assert r.returncode != 0 and refusal in r.stderr
        return
    assert r.returncode == 0, r.stderr
    docs = {(d["kind"], d["metadata"]["name"]): d for d in yaml.safe_load_all(r.stdout) if d}
    assert _cross_namespace_peers(docs) == []
    assert ("ServiceMonitor", "rag-agent") not in docs


def test_zos_reads_accept_feedback_and_ratings_on(zos_chart):
    """ADR-0012 D6 (Option 7A): render does not refuse FEEDBACK_ENABLED=true;
    observation turns are suppressed in the agent instead."""
    docs = _zos(zos_chart, **FEEDBACK_ON)
    assert set(docs) >= ZOS_OBJECTS and ("StatefulSet", "rag-feedback") in docs


def test_zos_reads_without_open_webui_have_no_role_list_to_check():
    """The role guard reads the rendered sign-in lists; with the front end off
    there is none."""
    values = _zos_values({"approvedRoles": [], "dryRun": True})
    values["openwebui"] = {"enabled": False}
    docs = run_new_template(values)
    assert set(docs) >= ZOS_OBJECTS


@pytest.mark.parametrize("allowed,admins,approved", [
    ("staff,contractors", "docs-admins", ["staff", "docs-admins"]),
    ("staff", "docs-admins,site-admins", ["staff", "docs-admins"]),
    ("staff", "docs-admins", ["staff"]),
    ("staff", "docs-admins", []),
    ("staff", "docs-admins", ["STAFF", "docs-admins"]),
], ids=["extra-sign-in-role", "extra-admin-role", "admin-role-not-approved", "nothing-approved", "case"])
def test_zos_reads_refuse_a_sign_in_or_admin_role_outside_the_approved_roles(zos_chart, allowed, admins, approved):
    err = _zos_fail(zos_chart, {"approvedRoles": approved},
                    openwebui={"oidc": {"allowedRoles": allowed, "adminRoles": admins}})
    assert ZOS_REFUSED_ROLES in err
    for name in ("contractors", "site-admins"):
        assert name not in err


def test_zos_reads_accept_approved_roles_that_cover_both_lists(zos_chart):
    docs = _zos(zos_chart, {"approvedRoles": ["docs-owners", "extra-approved", "staff", "docs-admins"]})
    assert set(docs) >= ZOS_OBJECTS


@pytest.mark.parametrize("top,want", [
    # The console Route is retired (ADR-0018): the schema refuses it before guard (c).
    ({"route": {"enabled": True}}, "at '/route': additional properties 'enabled' not allowed"),
    ({"networkPolicy": {"enabled": False}},
     ("zosRead.enabled=true refused with networkPolicy.enabled=false (AGENT_NETWORK_POLICY): z/OS reads are limited "
     "to signed-in team members (ADR-0012 D3 guard (c))")),
    ({"networkPolicy": {"enabled": True, "allowedNamespaces": ["tools"]}},
     ("zosRead.enabled=true refused with networkPolicy.allowedNamespaces set (AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES): "
     "z/OS reads are limited to signed-in team members (ADR-0012 D3 guard (c))")),
], ids=["agent-route", "network-policy-off", "extra-namespaces"])
def test_zos_reads_refuse_readers_outside_signed_in_team_members(zos_chart, top, want):
    assert want in _zos_fail(zos_chart, **top)


ZOS_REFUSED = [
    ("no-secret", {"secretName": ""}, {}, "required inputs are missing: zosRead.secretName."),
    ("no-allowlist", {"datasetAllowlist": []}, {}, "required inputs are missing: zosRead.datasetAllowlist."),
    ("no-host-ip-ports", {}, {"host": "", "hostIp": "", "passivePorts": {"first": 0, "last": 0}},
     "required inputs are missing: zosRead.ftp.host, zosRead.ftp.hostIp, zosRead.ftp.passivePorts."),
    ("mode-unset", {}, {"transportMode": ""},
     "zosRead.ftp.transportMode must be ftps or plain: the operator pins the transport, with no fallback (ADR-0012 D5)"),
    ("plain-not-accepted", {}, {"plainAccepted": False},
     ("zosRead.ftp.transportMode=plain requires zosRead.ftp.plainAccepted=true: the site security owner's written "
     "acceptance of plain FTP (ADR-0012 D5)")),
    ("ftps-no-ca", {}, {"transportMode": "ftps"}, "required inputs are missing: zosRead.ftp.caBundle."),
    ("ftps-ca-not-pem", {}, {"transportMode": "ftps", "caBundle": "-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----\n"},
     "zosRead.ftp.caBundle must hold only PEM certificates"),
    ("passive-reversed", {}, {"passivePorts": {"first": 50100, "last": 50000}},
     "zosRead.ftp.passivePorts.first must not be above zosRead.ftp.passivePorts.last"),
    ("ip-host-differs", {}, {"host": "192.0.2.45"},
     "zosRead.ftp.host is an IPv4 address that differs from zosRead.ftp.hostIp: the bridge reaches one z/OS host"),
    ("uss-read", {"enabledTools": ["dataset_read", "uss_read"]}, {}, "at '/zosRead/enabledTools/1'"),
    ("no-tools", {"enabledTools": []}, {}, "zosRead.enabledTools must name at least one approved tool (ADR-0012 D7)"),
    ("jes-without-prefix", {"enabledTools": ["dataset_read", "job_status"]}, {},
     ("zosRead.enabledTools names a JES tool but zosRead.jesJobnamePrefixes and zosRead.jesOwnerPrefixes are both "
     "empty: the bridge would deny every job")),
]


@pytest.mark.parametrize("zos,ftp,want", [(z, f, w) for _, z, f, w in ZOS_REFUSED], ids=[i for i, _, _, _ in ZOS_REFUSED])
def test_zos_reads_refuse_inputs_that_do_not_fit_the_render(zos_chart, zos, ftp, want):
    err = _zos_fail(zos_chart, zos, ftp)
    assert want in err
    assert "AAAA" not in err


@pytest.mark.parametrize("path,bad", [
    ("zosRead.datasetAllowlist", ["sys1.parmlib"]),
    ("zosRead.datasetAllowlist", ["SYS1.*"]),
    ("zosRead.datasetAllowlist", ["SYS1.GDG(-1)"]),
    ("zosRead.datasetAllowlist", ["'SYS1.PARMLIB'"]),
    ("zosRead.datasetAllowlist", ["SYS1.PARMLIB,SYS1.PROCLIB"]),
    ("zosRead.libraryAllowlist", ["SYS1.PARMLIB(IEASYS00)"]),  # a member: the one pattern difference
    ("zosRead.libraryAllowlist", "SYS1.PARMLIB"),  # not a list
    ("zosRead.enabledTools", ["write_dataset"]),
    ("zosRead.jesJobnamePrefixes", ["PAY*"]),
    ("zosRead.ftp.hostIp", "192.0.2.0/24"),
    ("zosRead.ftp.hostIp", "zos.example.invalid"),
    ("zosRead.ftp.transportMode", "auto"),
    ("zosRead.ftp.port", 0),
    ("zosRead.ftp.host", "ftp://192.0.2.44"),
    ("zosRead.secretName", "Bad_Name"),
    ("zosRead.approvedRoles", "staff"),
    ("zosRead.approvedRoles", ["staff ", "docs-admins", "docs-owners"]),
    ("zosRead.mock", "/fixtures"),
    ("zosRead.auditKey.secretName", "Bad_Name"),
    ("zosRead.bridgeToken.secretName", "Bad_Name"),
    ("zosRead.pipeSecret.secretName", "Bad_Name"),
    ("zosRead.auditKey.key", "bad key"),
    ("zosRead.nodeNames", ["worker_a!"]),
    ("zosRead.nodeNames", ["a" * 64]),
    ("zosRead.nodeNames", "worker-a"),  # not a list
])
def test_zos_reads_schema_refuses_invalid_values(zos_chart, path, bad):
    values = set_path(_zos_values(), path, bad)
    r = _helm_template_with_values(merge_values(base_values(), values), chart=zos_chart)
    assert r.returncode != 0
    # The schema names the offending path (a chart without zosRead would refuse
    # the whole block instead, so this cannot pass for the wrong reason).
    parent, _, leaf = path.rpartition(".")
    where = f"at '/{path.replace('.', '/')}" if leaf != "mock" else f"at '/{parent.replace('.', '/')}'"
    assert where in r.stderr, r.stderr
    assert leaf != "mock" or "'mock'" in r.stderr


# --- Tool-directed research (ADR-0017 D10): default off ---

TOOLS_OWUI_ENV = "RAG_TOOL_RESEARCH"
TOOLS_NEEDS_MODE = ("toolResearch.tools is set while toolResearch.enabled=false: a tool switch needs the mode "
                    "switch (ADR-0017 D10)")
TOOLS_CATALOGUE = ("toolResearch.tools must be a subset of dataset_read, manuals_search, splunk_search, read_file, "
                   "read_job_log (ADR-0017 D3); tool names are not shown")
TOOLS_NEEDS_ZOS = ("toolResearch.tools names dataset_read without zosRead.enabled=true: the tool's render guards "
                   "are the z/OS read's (ADR-0017 D4, D10; ADR-0012 D3)")
TOOLS_NEED_SECRET = (
    "toolResearch.tools lists a tool without toolResearch.pipeSecret.secretName: the agent answers a "
    "tool-research request only with the entry's own Pipe-held secret (ADR-0017 D4). Create the Secret (key "
    "pipe-secret) and set it (TOOL_RESEARCH_PIPE_SECRET in airgap.env), or clear TOOL_RESEARCH_TOOLS")
TOOLS_SECRET_REUSED = (
    "toolResearch.pipeSecret.secretName must differ from every zosRead Secret and from "
    "toolResearch.auditKey.secretName: the entry's secret has its own Secret, rotation and readers")
TOOLS_NEED_AUDIT = (
    "toolResearch.tools lists a tool without toolResearch.auditKey.secretName while zosRead.enabled=false: the "
    "docs Pipe tags every tool-research call with a keyed audit tag (ADR-0017 D4) and makes no such call "
    "without its key. Create the Secret and set it (TOOL_RESEARCH_AUDIT_SECRET in airgap.env), or clear "
    "TOOL_RESEARCH_TOOLS")
TOOLS_ONE_AUDIT_KEY = (
    "toolResearch.auditKey must be empty or name the Secret and key of zosRead.auditKey while "
    "zosRead.enabled=true: a user has one audit tag on every audit line (ADR-0017 D4). Clear "
    "TOOL_RESEARCH_AUDIT_SECRET, or set it and TOOL_RESEARCH_AUDIT_SECRET_KEY to the z/OS read's")
TOOLS_PIPE_REF = {"secretKeyRef": {"name": "rag-tools-pipe", "key": "pipe-secret"}}


def _tools_values(tools: dict | None = None, zos: dict | None = None, **top) -> dict:
    """z/OS reads on with the mode on, its z/OS tool listed and the entry's own Secret named."""
    return _zos_values(zos, toolResearch={"enabled": True, "tools": ["dataset_read"],
                                          "pipeSecret": {"secretName": "rag-tools-pipe"}, **(tools or {})}, **top)


def _tools_alone_values(tools: dict | None = None, **top) -> dict:
    """z/OS reads off and no z/OS value at all: the mode on with the manuals search listed, the
    entry's own Secret and its own audit-key Secret."""
    values = json.loads(json.dumps(OWUI_ON))
    values["toolResearch"] = {"enabled": True, "tools": ["manuals_search"],
                              "pipeSecret": {"secretName": "rag-tools-pipe"},
                              "auditKey": {"secretName": "rag-tools-audit"}, **(tools or {})}
    for key, val in top.items():
        values[key] = merge_values(values[key], val) if isinstance(values.get(key), dict) else val
    return values


def _tools_fail(chart, values: dict) -> str:
    r = _helm_template_with_values(merge_values(base_values(), values), chart=chart)
    assert r.returncode != 0, "render was accepted"
    return r.stderr


def test_tool_research_off_by_default_changes_nothing(zos_chart):
    """No key, an explicit off and an empty tool list render the same bytes, with z/OS reads
    off and on, and no agent or Open WebUI variable names the mode."""
    with open(CHART / "values.yaml", encoding="utf-8") as f:
        assert yaml.safe_load(f)["toolResearch"] == {
            "enabled": False, "tools": [], "pipeSecret": {"secretName": ""},
            "auditKey": {"secretName": "", "key": "audit-key"},
            "splunk": {"secretName": "", "smf": {}, "pacedCheck": False}, "gitlab": {"secretName": ""}}
    named = {"pipeSecret": {"secretName": "rag-tools-pipe"}, "auditKey": {"secretName": "rag-tools-audit"}}
    for inputs in (json.loads(json.dumps(OWUI_ON)), _zos_values()):
        absent = _helm_template_with_values(merge_values(base_values(), inputs), chart=zos_chart)
        assert absent.returncode == 0, absent.stderr
        # Off is off: the Secret references alone, with the mode off, render nothing either.
        for block in ({"enabled": False}, {"enabled": False, "tools": []}, {"tools": []}, {}, named,
                      {"enabled": False, **named}):
            explicit = _helm_template_with_values(
                merge_values(base_values(), {**inputs, "toolResearch": block}), chart=zos_chart)
            assert explicit.returncode == 0, explicit.stderr
            assert explicit.stdout == absent.stdout, block
        assert "TOOL_RESEARCH" not in absent.stdout
    default = _zos(zos_chart)
    assert not [n for n in env_map(default["Deployment", "rag-agent"]) if n.startswith("TOOL_RESEARCH")]
    assert TOOLS_OWUI_ENV not in env_map(default["Deployment", "rag-openwebui"], "openwebui")


def test_tool_research_on_sets_the_agent_and_the_pipe_switch_together(zos_chart, monkeypatch):
    """ADR-0017 D10: one chart block sets the agent's mode and tool list and the docs Pipe's
    entry switch; nothing else changes, and the agent's own start-up rules accept the pod."""
    from mainframe_rag.config import Settings

    on, off = run_new_template(_tools_values(), chart=zos_chart), _zos(zos_chart)
    assert set(on) == set(off)
    assert {key for key in off if on[key] != off[key]} == {
        ("Deployment", "rag-agent"), ("Deployment", "rag-openwebui")}
    agent, agent_off = env_map(on["Deployment", "rag-agent"]), env_map(off["Deployment", "rag-agent"])
    assert {n: e for n, e in agent.items() if n not in agent_off} == {
        "TOOL_RESEARCH_ENABLED": {"name": "TOOL_RESEARCH_ENABLED", "value": "true"},
        "TOOL_RESEARCH_TOOLS": {"name": "TOOL_RESEARCH_TOOLS", "value": "dataset_read"},
        "TOOL_RESEARCH_ENTRY_SECRET": {"name": "TOOL_RESEARCH_ENTRY_SECRET", "valueFrom": TOOLS_PIPE_REF}}
    assert {n: e for n, e in agent.items() if n in agent_off} == agent_off
    owui = env_map(on["Deployment", "rag-openwebui"], "openwebui")
    owui_off = env_map(off["Deployment", "rag-openwebui"], "openwebui")
    # The entry's own secret, by reference only, in both pods. With z/OS reads on the audit
    # tag is the read's, so the entry gets no key of its own.
    assert {n: e for n, e in owui.items() if n not in owui_off} == {
        TOOLS_OWUI_ENV: {"name": TOOLS_OWUI_ENV, "value": "true"},
        "RAG_TOOL_RESEARCH_ENTRY_SECRET": {"name": "RAG_TOOL_RESEARCH_ENTRY_SECRET", "valueFrom": TOOLS_PIPE_REF}}
    assert {n: e for n, e in owui.items() if n in owui_off} == owui_off
    assert owui["DEFAULT_MODELS"]["value"] == "mainframe_rag_docs.standard"
    # The z/OS read keeps its own secret and key, unchanged and never the entry's.
    assert owui["RAG_ZOS_AUDIT_TAG"]["value"] == "true"
    assert owui["RAG_ZOS_PIPE_SECRET"]["valueFrom"] == agent["ZOWE_MCP_PIPE_SECRET"]["valueFrom"]
    assert agent["ZOWE_MCP_PIPE_SECRET"]["valueFrom"] != agent["TOOL_RESEARCH_ENTRY_SECRET"]["valueFrom"]
    # No tier construct and no deadline value ride on the switch.
    assert "TOOL_RESEARCH_DEADLINE_S" not in agent and "CHAT_STREAM_PROGRESS_ENABLED" not in agent
    for name in ("TOOL_RESEARCH_ENABLED", "TOOL_RESEARCH_TOOLS", "ZOWE_MCP_ENABLED", "REQUEST_DEADLINE_S"):
        monkeypatch.setenv(name, agent[name]["value"])
    monkeypatch.setenv("ZOWE_MCP_BASE_URL", agent["ZOWE_MCP_BASE_URL"]["value"])
    settings = Settings(_env_file=None)
    assert settings.tool_research_enabled is True
    assert settings.tool_research_tool_names() == ("dataset_read",)
    assert "tool_research_entry_secret" in Settings.model_fields  # the variable the pod gets


def test_tool_research_with_the_manuals_search_alone_renders_without_zos_reads(owui_chart, monkeypatch):
    """ADR-0017 D4: the manuals search reads nothing live, so the mode renders with z/OS
    reads off: no bridge, no z/OS variable in either pod. The agent gets the mode, the list
    and the entry's secret; the Pipe gets the entry switch, the same secret and the entry's
    own audit key; and the agent's own start-up rules accept the pod."""
    from mainframe_rag.agent.answer_tools import start_catalogue
    from mainframe_rag.config import Settings

    on, off = run_new_template(_tools_alone_values(), chart=owui_chart), _owui(owui_chart)
    assert set(on) == set(off) and not {key for key in on if "mcp-ftp" in key[1]}
    assert {key for key in off if on[key] != off[key]} == {
        ("Deployment", "rag-agent"), ("Deployment", "rag-openwebui")}
    agent, agent_off = env_map(on["Deployment", "rag-agent"]), env_map(off["Deployment", "rag-agent"])
    assert {n: e for n, e in agent.items() if n not in agent_off} == {
        "TOOL_RESEARCH_ENABLED": {"name": "TOOL_RESEARCH_ENABLED", "value": "true"},
        "TOOL_RESEARCH_TOOLS": {"name": "TOOL_RESEARCH_TOOLS", "value": "manuals_search"},
        "TOOL_RESEARCH_ENTRY_SECRET": {"name": "TOOL_RESEARCH_ENTRY_SECRET", "valueFrom": TOOLS_PIPE_REF}}
    assert {n: e for n, e in agent.items() if n in agent_off} == agent_off
    owui = env_map(on["Deployment", "rag-openwebui"], "openwebui")
    owui_off = env_map(off["Deployment", "rag-openwebui"], "openwebui")
    assert {n: e for n, e in owui.items() if n not in owui_off} == {
        TOOLS_OWUI_ENV: {"name": TOOLS_OWUI_ENV, "value": "true"},
        "RAG_TOOL_RESEARCH_ENTRY_SECRET": {"name": "RAG_TOOL_RESEARCH_ENTRY_SECRET", "valueFrom": TOOLS_PIPE_REF},
        "RAG_TOOL_RESEARCH_AUDIT_KEY": {"name": "RAG_TOOL_RESEARCH_AUDIT_KEY", "valueFrom": {
            "secretKeyRef": {"name": "rag-tools-audit", "key": "audit-key"}}}}
    assert {n: e for n, e in owui.items() if n in owui_off} == owui_off
    assert not [n for n in (*agent, *owui) if n.startswith(("ZOWE_", "RAG_ZOS_"))]
    for name in ("TOOL_RESEARCH_ENABLED", "TOOL_RESEARCH_TOOLS", "REQUEST_DEADLINE_S"):
        monkeypatch.setenv(name, agent[name]["value"])
    settings = Settings(_env_file=None)
    assert settings.zowe_mcp_enabled is False
    assert start_catalogue(settings, None) == ("manuals_search",)
    # Its own audit-key data key, and Open WebUI off (a caller that holds the Secret): the
    # agent's variables alone, and no audit key is asked for.
    keyed = run_new_template(_tools_alone_values({"auditKey": {"secretName": "rag-tools-audit", "key": "k2"}}),
                             chart=owui_chart)
    assert env_map(keyed["Deployment", "rag-openwebui"], "openwebui")["RAG_TOOL_RESEARCH_AUDIT_KEY"][
        "valueFrom"] == {"secretKeyRef": {"name": "rag-tools-audit", "key": "k2"}}
    headless = run_new_template(
        _tools_alone_values({"auditKey": {"secretName": ""}}, openwebui={"enabled": False}), chart=owui_chart)
    assert not {key for key in headless if key[1].startswith("rag-openwebui")}
    assert env_map(headless["Deployment", "rag-agent"])["TOOL_RESEARCH_ENTRY_SECRET"]["valueFrom"] == TOOLS_PIPE_REF


@pytest.mark.parametrize("top", [
    {"networkPolicy": {"enabled": False}}, {"networkPolicy": {"allowedNamespaces": ["tools"]}},
    {"metrics": {"enabled": True}},
])
def test_the_manuals_search_alone_takes_no_guard_of_the_zos_read(owui_chart, top):
    """The approved-roles and caller-path guards belong to the z/OS source (ADR-0012 D3). The
    manuals search returns what every signed-in user may read, and a caller that bypasses
    the Pipe has no secret, so the mode alone closes no path and changes no policy."""
    on = run_new_template(_tools_alone_values(**top), chart=owui_chart)
    off = _owui(owui_chart, top)
    assert {key for key in off if on[key] != off[key]} == {
        ("Deployment", "rag-agent"), ("Deployment", "rag-openwebui")}


def test_tool_research_entry_is_listed_only_while_the_agent_can_run_the_mode(zos_chart, owui_chart):
    """The agent refuses every turn while its catalogue is empty (ADR-0017 D3): no tool
    listed, or a listed tool its source does not register. The Pipe's switch is then not
    rendered, with or without z/OS reads. With Open WebUI off (a dry run) only the agent's
    variables render."""
    empty = run_new_template(_tools_values({"tools": []}), chart=zos_chart)
    agent = env_map(empty["Deployment", "rag-agent"])
    assert agent["TOOL_RESEARCH_ENABLED"]["value"] == "true" and "TOOL_RESEARCH_TOOLS" not in agent
    assert empty["Deployment", "rag-openwebui"] == _zos(zos_chart)["Deployment", "rag-openwebui"]
    jes = {"enabledTools": ["job_status"], "jesJobnamePrefixes": ["TEAM"]}
    unregistered = run_new_template(_tools_values(zos=jes), chart=zos_chart)
    assert env_map(unregistered["Deployment", "rag-agent"])["TOOL_RESEARCH_TOOLS"]["value"] == "dataset_read"
    assert unregistered["Deployment", "rag-openwebui"] == _zos(zos_chart, jes)["Deployment", "rag-openwebui"]
    alone = _owui(owui_chart, {"toolResearch": {"enabled": True}})
    plain = _owui(owui_chart)
    assert {key for key in plain if alone[key] != plain[key]} == {("Deployment", "rag-agent")}
    agent, agent_off = env_map(alone["Deployment", "rag-agent"]), env_map(plain["Deployment", "rag-agent"])
    assert {n: e["value"] for n, e in agent.items() if n not in agent_off} == {"TOOL_RESEARCH_ENABLED": "true"}
    dry = run_new_template(_tools_values(zos={"dryRun": True}, openwebui={"enabled": False}), chart=zos_chart)
    assert not {key for key in dry if key[1].startswith("rag-openwebui")}
    assert env_map(dry["Deployment", "rag-agent"])["TOOL_RESEARCH_TOOLS"]["value"] == "dataset_read"
    assert TOOLS_OWUI_ENV not in yaml.safe_dump(list(dry.values()))


@pytest.mark.parametrize(("values", "want"), [
    pytest.param(lambda: _zos_values(toolResearch={"tools": ["dataset_read"]}), TOOLS_NEEDS_MODE,
                 id="tool without the mode"),
    pytest.param(lambda: _zos_values(toolResearch={"enabled": False, "tools": ["dataset_read"]}),
                 TOOLS_NEEDS_MODE, id="tool with the mode off"),
    pytest.param(lambda: _tools_values({"tools": ["dataset_read", "job_status"]}), TOOLS_CATALOGUE,
                 id="a bridge tool outside the mode's catalogue"),
    pytest.param(lambda: _tools_values({"tools": ["gitlab_search"]}), TOOLS_CATALOGUE,
                 id="unknown tool"),
    pytest.param(lambda: _zos_values(toolResearch={"tools": ["no_such_tool"]}), TOOLS_CATALOGUE,
                 id="unknown tool with the mode off"),
    pytest.param(lambda: _tools_values(zos={"enabled": False}), TOOLS_NEEDS_ZOS,
                 id="z/OS tool with z/OS reads off"),
    pytest.param(lambda: {**json.loads(json.dumps(OWUI_ON)),
                          "toolResearch": {"enabled": True, "tools": ["dataset_read"]}},
                 TOOLS_NEEDS_ZOS, id="z/OS tool on a chart with no z/OS block"),
    pytest.param(lambda: _tools_values({"tools": ["manuals_search", "dataset_read"]}, zos={"enabled": False}),
                 TOOLS_NEEDS_ZOS, id="both tools with z/OS reads off"),
    pytest.param(lambda: _tools_alone_values({"tools": ["manuals_search", "dataset_read"]}),
                 TOOLS_NEEDS_ZOS, id="both tools on a chart with no z/OS block"),
    pytest.param(lambda: _tools_values({"pipeSecret": {"secretName": ""}}), TOOLS_NEED_SECRET,
                 id="the z/OS tool with z/OS reads on and no entry Secret"),
    pytest.param(lambda: _zos_values(toolResearch={"enabled": True, "tools": ["dataset_read"]}),
                 TOOLS_NEED_SECRET, id="the z/OS tool with z/OS reads on and no entry Secret block"),
    pytest.param(lambda: _tools_alone_values({"pipeSecret": {"secretName": ""}}), TOOLS_NEED_SECRET,
                 id="the manuals search alone and no entry Secret"),
    pytest.param(lambda: _tools_alone_values({"pipeSecret": {"secretName": ""}}, openwebui={"enabled": False}),
                 TOOLS_NEED_SECRET, id="no entry Secret with Open WebUI off too"),
    *[pytest.param(lambda name=name: _tools_values({"pipeSecret": {"secretName": name}}), TOOLS_SECRET_REUSED,
                   id=f"the entry Secret is {name}") for name in ("zos-read", "zos-bridge", "zos-pipe", "zos-audit")],
    pytest.param(lambda: _tools_alone_values({"pipeSecret": {"secretName": "rag-tools-audit"}}),
                 TOOLS_SECRET_REUSED, id="the entry Secret is the entry's audit Secret"),
    pytest.param(lambda: _tools_alone_values({"auditKey": {"secretName": ""}}), TOOLS_NEED_AUDIT,
                 id="the manuals search alone and no audit Secret"),
    pytest.param(lambda: _tools_alone_values({"auditKey": {"secretName": "rag-tools-audit", "key": ""}}),
                 "toolResearch.auditKey.key must not be empty", id="an empty audit data key"),
    pytest.param(lambda: _tools_values({"auditKey": {"secretName": "rag-tools-audit"}}), TOOLS_ONE_AUDIT_KEY,
                 id="a second audit Secret with z/OS reads on"),
    pytest.param(lambda: _tools_values({"auditKey": {"secretName": "zos-audit", "key": "other-key"}}),
                 TOOLS_ONE_AUDIT_KEY, id="another data key of the read's audit Secret"),
])
def test_tool_research_refusals_are_fixed_messages(zos_chart, values, want):
    """ADR-0017 D10: a tool switch without the mode switch or without its render guards (D4)
    is refused, as is a name outside the closed catalogue (D3). Nothing renders, and no tool
    name or other value is echoed."""
    stderr = _tools_fail(zos_chart, values())
    assert want in stderr
    for value in ("gitlab_search", "no_such_tool", "job_status", "zos-pipe", "zos-audit", "zos-read",
                  "zos-bridge", "rag-tools-pipe", "rag-tools-audit", "other-key"):
        assert value not in stderr.split("execution error")[-1]


def test_tool_research_with_zos_reads_on_takes_the_reads_audit_key_named_again_or_not(zos_chart):
    """One audit key per deployment: with z/OS reads on the entry's tag is the read's, so the
    entry's audit Secret may stay empty, or name the read's Secret and key again (a site that
    ran the mode first keeps its key when it turns z/OS reads on). Both render the same."""
    plain = run_new_template(_tools_values(), chart=zos_chart)
    again = run_new_template(_tools_values({"auditKey": {"secretName": "zos-audit", "key": "audit-key"}}),
                             chart=zos_chart)
    assert again == plain
    assert "RAG_TOOL_RESEARCH_AUDIT_KEY" not in env_map(plain["Deployment", "rag-openwebui"], "openwebui")


@pytest.mark.parametrize(("top", "zos", "want"), [
    pytest.param({"route": {"enabled": True}}, None,
                 "at '/route': additional properties 'enabled' not allowed", id="agent Route on"),
    pytest.param({"networkPolicy": {"enabled": False}}, None,
                 "zosRead.enabled=true refused with networkPolicy.enabled=false (AGENT_NETWORK_POLICY)",
                 id="agent NetworkPolicy off"),
    pytest.param({"networkPolicy": {"allowedNamespaces": ["tools"]}}, None,
                 "zosRead.enabled=true refused with networkPolicy.allowedNamespaces set", id="extra namespace"),
    pytest.param({}, {"approvedRoles": ["staff", "docs-admins"]}, ZOS_REFUSED_ROLES, id="unapproved admin role"),
    pytest.param({}, {"approvedRoles": ["docs-admins", "docs-owners"]}, ZOS_REFUSED_ROLES,
                 id="unapproved sign-in role"),
    pytest.param({}, {"pipeSecret": {"secretName": ""}},
                 "zosRead.enabled=true refused without zosRead.pipeSecret.secretName", id="no Pipe secret"),
    pytest.param({}, {"auditKey": {"secretName": ""}},
                 "zosRead.enabled=true refused without zosRead.auditKey.secretName", id="no audit key"),
])
def test_tool_research_never_renders_with_an_open_caller_path_or_an_unapproved_role(zos_chart, top, zos, want):
    """ADR-0017 D4: the tool switch is refused unless every sign-in and admin role is approved
    for its source and the caller paths of ADR-0012 D3(c) are closed. In this stage the only
    source is z/OS, so the z/OS read's own refusals, by their one owner, are the guard."""
    assert want in _tools_fail(zos_chart, _tools_values(zos=zos, **top))


def test_tool_research_keeps_the_monitoring_namespace_out_of_the_agent(zos_chart):
    """ADR-0012 D3(c): with the mode on, metrics render no ServiceMonitor and no monitoring
    ingress, exactly as with z/OS reads alone."""
    docs = run_new_template(_tools_values(metrics={"enabled": True}), chart=zos_chart)
    assert not [key for key in docs if key[0] == "ServiceMonitor"]
    policy = yaml.safe_dump(docs["NetworkPolicy", "rag-agent-ingress"])
    assert "monitoring" not in policy and "namespaceSelector" not in policy
    assert docs["NetworkPolicy", "rag-agent-ingress"] == _zos(
        zos_chart, metrics={"enabled": True})["NetworkPolicy", "rag-agent-ingress"]


def test_tool_research_chart_catalogue_is_the_agents():
    """The chart's refusal names the catalogue; it is the agent's closed tool table, so a tool
    the agent gains fails here until the chart accepts it."""
    from mainframe_rag.agent.answer_tools import SOURCE_TOOLS
    from mainframe_rag.config import TOOL_RESEARCH_TOOL_NAMES

    helpers = (CHART / "templates" / "_helpers.tpl").read_text(encoding="utf-8")
    (listed,) = re.findall(r'\$catalogue := list((?: "[a-z_]+")+) -', helpers)
    assert tuple(re.findall(r'"([a-z_]+)"', listed)) == TOOL_RESEARCH_TOOL_NAMES == tuple(SOURCE_TOOLS)
    assert TOOLS_CATALOGUE.startswith(
        f"toolResearch.tools must be a subset of {', '.join(TOOL_RESEARCH_TOOL_NAMES)} ")
    # The names whose source is the bridge, which must register a tool before the agent
    # offers it (answer_tools.start_catalogue); the manuals search and the Splunk search
    # need no registration.
    (bridged,) = re.findall(r'\$bridged := list((?: "[a-z_]+")+) -', helpers)
    assert tuple(re.findall(r'"([a-z_]+)"', bridged)) == tuple(
        name for name, source in SOURCE_TOOLS.items() if source == "zos")
    # The listing rule names no tool beyond that list: it follows the lists, not one name.
    entry = helpers.split('define "mainframe-rag.toolResearchEntry"')[1].split("{{- end -}}\n{{- end -}}")[0]
    assert [line for line in entry.splitlines()
            if any(f'"{name}"' in line for name in TOOL_RESEARCH_TOOL_NAMES)] == [
        next(line for line in entry.splitlines() if "$bridged :=" in line)]


# Each source's render decisions (ADR-0017 D4, D6, D10): the refusals its tools get with a need
# taken away, and whether listing one closes the agent's caller paths (no agent ServiceMonitor, no
# monitoring ingress). The chart cannot read the agent's table, so its guards name tools; a source
# added to the table needs an entry here, which is its decision. A z/OS tool is refused without
# zosRead.enabled, whose own rule closes the paths; the manuals search is the agent's own retrieval.
_METRICS_ON = {"metrics": {"enabled": True, "serviceMonitor": {"enabled": True}}}
_SOURCE_RENDER_DECISIONS: dict[str, tuple[tuple[tuple[object, str], ...], object]] = {
    "zos": (((lambda tool: _tools_alone_values({"tools": [tool]}),
              "toolResearch.tools names dataset_read without zosRead.enabled=true"),), None),
    "manuals": ((), None),
    "splunk": (((lambda tool: _tools_alone_values({"tools": [tool]}),
                 "toolResearch.tools names splunk_search without teamTools.splunk.enabled=true"),
                (lambda tool: _splunk_tool_values(tools=(tool,), splunk_tool={
                    "secretName": "rag-tools-splunk", "smf": {"smf30": dict(SPLUNK_SMF30)}, "pacedCheck": False}),
                 "toolResearch.tools names splunk_search before ADR-0017 D6's precondition holds")),
               lambda tool: _splunk_tool_values(tools=(tool,))),
    "gitlab": (((lambda tool: _tools_alone_values({"tools": [tool]}),
                 "toolResearch.tools names read_file or read_job_log without teamTools.gitlab.enabled=true"),),
               lambda tool: _gitlab_tool_values(tools=(tool,))),
}


def _render_misses(chart, table: dict[str, str]) -> list[str]:
    """Each tool of `table` listed alone in `chart`: its source's refusals, and no agent
    ServiceMonitor or monitoring ingress while a tool of a source that closes the caller paths is
    listed. Returns what did not hold."""
    misses: list[str] = []
    for tool, source in table.items():
        if source not in _SOURCE_RENDER_DECISIONS:
            misses.append(f"chart: no render decision for source {source} ({tool})")
            continue
        refusals, closing = _SOURCE_RENDER_DECISIONS[source]
        for values, refusal in refusals:
            r = _helm_template_with_values(merge_values(base_values(), values(tool)), chart=chart)
            if r.returncode == 0:
                misses.append(f"chart: {tool} is not refused ({refusal[:48]})")
            elif refusal not in r.stderr:
                misses.append(f"chart: {tool} is refused otherwise ({refusal[:48]})")
        if closing is not None:
            r = _helm_template_with_values(merge_values(merge_values(base_values(), closing(tool)), _METRICS_ON), chart=chart)
            docs = {(d["kind"], d["metadata"]["name"]): d for d in yaml.safe_load_all(r.stdout) if d} if not r.returncode else {}
            policy = yaml.safe_dump(docs.get(("NetworkPolicy", "rag-agent-ingress"), "monitoring"))
            if r.returncode or ("ServiceMonitor", "rag-agent") in docs or "monitoring" in policy:
                misses.append(f"chart: {tool} listed leaves the agent's monitoring path open")
    return misses


def test_every_declared_tool_gets_its_sources_render_guards_and_closes_the_monitoring_path(owui_chart):
    """The chart's source guards, its paced-check rule and the monitoring path follow every tool
    of the agent's table (eight renders: a refusal each and one monitored render per gateway
    tool). The monitored path is open with the manuals search alone, so its absence is the tool's."""
    from mainframe_rag.agent.answer_tools import SOURCE_TOOLS

    assert _render_misses(owui_chart, dict(SOURCE_TOOLS)) == []
    open_path = run_new_template(merge_values(_tools_alone_values(), _METRICS_ON), chart=owui_chart)
    assert ("ServiceMonitor", "rag-agent") in open_path
    assert _render_misses(owui_chart, {"read_memo": "memo"}) == ["chart: no render decision for source memo (read_memo)"]


def test_a_second_tool_of_a_source_the_chart_guards_by_name_fails_naming_the_chart(owui_chart, tmp_path):
    """A Splunk tool added to the chart's catalogue only (what the catalogue test forces) is not
    covered by guards that name splunk_search: the check above names each guard it misses."""
    import shutil

    chart = tmp_path / "mainframe-rag"
    shutil.copytree(owui_chart, chart)
    helpers = chart / "templates" / "_helpers.tpl"
    listed = '"splunk_search" "read_file" "read_job_log" -}}'
    before = helpers.read_text(encoding="utf-8")
    helpers.write_text(before.replace(listed, listed.replace(" -}}", ' "splunk_stub" -}}'), 1), encoding="utf-8")
    assert helpers.read_text(encoding="utf-8") != before
    assert _render_misses(chart, {"splunk_stub": "splunk"}) == [
        "chart: splunk_stub is not refused (toolResearch.tools names splunk_search without t)",
        "chart: splunk_stub is not refused (toolResearch.tools names splunk_search before AD)",
        "chart: splunk_stub listed leaves the agent's monitoring path open"]



# --- splunk_search: the agent as the Splunk gateway's second caller (ADR-0017 D4) ---

SPLUNK_SMF30 = {"index": "app_test", "sourcetype": "st:a", "retention_days": 30, "job": "F1", "step": "F2",
                "procstep": "F3", "program": "F4", "completion": "F5", "abend": "F6", "subtype": "F7"}
SPLUNK_AGENT_REF = {"secretKeyRef": {"name": "rag-tools-splunk", "key": "agent-secret"}}
SPLUNK_TOOL_D6 = (
    "toolResearch.tools names splunk_search before ADR-0017 D6's precondition holds: no Splunk tool is offered "
    "before the paced check and an approved operation deadline (D10 step 5). It needs "
    "toolResearch.splunk.pacedCheck=true (TOOL_RESEARCH_SPLUNK_PACED_CHECK, the operator's record that the paced "
    "check passed) and an operation deadline above 300 s and below route.timeoutSeconds: set "
    "route.timeoutSeconds (ROUTE_TIMEOUT_S) to 302 or more and tunables.agent.TOOL_RESEARCH_DEADLINE_S above 300 "
    "and below it, or remove splunk_search from TOOL_RESEARCH_TOOLS")
SPLUNK_TOOL_GATEWAY_OFF = (
    "toolResearch.tools names splunk_search without teamTools.splunk.enabled=true: the tool reads through the "
    "Splunk gateway, as its second caller (ADR-0017 D4; ADR-0015). Deploy the gateway (SPLUNK_GATEWAY_ENABLED=true "
    "in airgap.env), or remove splunk_search from TOOL_RESEARCH_TOOLS")
SPLUNK_TOOL_NO_SECRET = (
    "toolResearch.tools names splunk_search without toolResearch.splunk.secretName: the agent calls the Splunk "
    "gateway with a bearer secret of its own, never Open WebUI's (ADR-0017 D4). Create the Secret (key "
    "agent-secret) and set it (TOOL_RESEARCH_SPLUNK_SECRET in airgap.env), or remove splunk_search from "
    "TOOL_RESEARCH_TOOLS")
SPLUNK_TOOL_SECRET_REUSED = (
    "toolResearch.splunk.secretName must differ from teamTools.splunk.secretName, toolResearch.pipeSecret.secretName, "
    "toolResearch.auditKey.secretName and every zosRead Secret: the agent's gateway secret has its own Secret, "
    "rotation and readers")
SPLUNK_TOOL_NO_SMF = (
    "toolResearch.tools names splunk_search without a block in toolResearch.splunk.smf (smf30, smf14_15 or "
    "smf62_64): the gateway's SMF templates have no default site names (ADR-0017 D3). Set at least one "
    "(TOOL_RESEARCH_SPLUNK_SMF30, TOOL_RESEARCH_SPLUNK_SMF14_15 or TOOL_RESEARCH_SPLUNK_SMF62_64 in airgap.env), or "
    "remove splunk_search from TOOL_RESEARCH_TOOLS")
SPLUNK_TOOL_SMF30_KEYS = (
    "toolResearch.splunk.smf.smf30 must have exactly the keys index, sourcetype, retention_days, job, step, procstep, "
    "program, completion, abend, subtype (ADR-0017 D3); names and values are not shown (TOOL_RESEARCH_SPLUNK_SMF30 "
    "in airgap.env)")
SPLUNK_TOOL_ROLES = (
    "toolResearch.tools names splunk_search: every role in openwebui.oidc.allowedRoles and openwebui.oidc.adminRoles "
    "must be listed in teamTools.splunk.approvedRoles, in either gateway auth mode (ADR-0017 D4); role names are not "
    "shown. Approve the role after the premise review (SPLUNK_GATEWAY_APPROVED_ROLES in airgap.env), or remove "
    "splunk_search from TOOL_RESEARCH_TOOLS")


def _splunk_tool_values(mode: str = "bearer", splunk_tool: dict | None = None, tools=("manuals_search", "splunk_search"),
                        gateway: dict | None = None) -> dict:
    """The Splunk gateway on with every sign-in and admin role approved, and the mode on with the
    manuals search and the Splunk search listed: the entry's Secrets, the agent's own gateway
    Secret and the SMF 30 site names. `splunk_tool` replaces the toolResearch.splunk block."""
    values = _splunk_values(mode, {"approvedRoles": ["staff", *SPLUNK_ADMIN_ROLES], **(gateway or {})})
    values["toolResearch"] = {
        "enabled": True, "tools": list(tools), "pipeSecret": {"secretName": "rag-tools-pipe"},
        "auditKey": {"secretName": "rag-tools-audit"},
        "splunk": {"secretName": "rag-tools-splunk", "smf": {"smf30": dict(SPLUNK_SMF30)}, "pacedCheck": True}
        if splunk_tool is None else {"pacedCheck": True, **splunk_tool}}
    # ADR-0017 D6: an operation deadline above 300 s and, with the paced-check record, below the
    # route timeout.
    values["requestDeadlineSeconds"] = 301
    values.setdefault("route", {})["timeoutSeconds"] = 600
    return values


def test_splunk_search_makes_the_agent_the_gateways_second_caller(owui_chart, monkeypatch):
    """With splunk_search listed the agent gets the gateway's URL and its own bearer by reference;
    the gateway gets the same reference, the SMF site names as smf.json in its configuration
    (which rolls the pod) and the agent's pods in its ingress. Nothing else changes, and the
    caller mode's own Secret and ingress stay as they were. The gateway's loader takes the
    rendered names file and the agent starts with the tool from the rendered pod."""
    from mainframe_rag.config import Settings
    from mainframe_rag.gateways import smf

    on = run_new_template(_splunk_tool_values(), chart=owui_chart)
    off = run_new_template(_splunk_tool_values(tools=("manuals_search",)), chart=owui_chart)
    assert set(on) == set(off)
    assert {key for key in off if on[key] != off[key]} == {
        ("Deployment", "rag-agent"), *(key for key in SPLUNK_KEYS if key[0] != "Service")}
    agent, agent_off = env_map(on["Deployment", "rag-agent"]), env_map(off["Deployment", "rag-agent"])
    assert {n: e for n, e in agent.items() if n not in agent_off} == {
        "TOOL_RESEARCH_SPLUNK_URL": {"name": "TOOL_RESEARCH_SPLUNK_URL", "value": "http://rag-splunk-gateway:8080"},
        "TOOL_RESEARCH_SPLUNK_SECRET": {"name": "TOOL_RESEARCH_SPLUNK_SECRET", "valueFrom": SPLUNK_AGENT_REF}}
    # The paced-check record renders with any tool list: it also lifts the mode deadline's bound.
    assert agent["TOOL_RESEARCH_SPLUNK_PACED_CHECK"] == agent_off["TOOL_RESEARCH_SPLUNK_PACED_CHECK"] == {
        "name": "TOOL_RESEARCH_SPLUNK_PACED_CHECK", "value": "true"}
    assert agent["TOOL_RESEARCH_TOOLS"]["value"] == "manuals_search,splunk_search"
    gw, gw_off = on["Deployment", "rag-splunk-gateway"], off["Deployment", "rag-splunk-gateway"]
    env, env_off = env_map(gw, "gateway"), env_map(gw_off, "gateway")
    assert {n: e for n, e in env.items() if n not in env_off} == {
        "SPLUNK_GATEWAY_AGENT_SECRET": {"name": "SPLUNK_GATEWAY_AGENT_SECRET", "valueFrom": SPLUNK_AGENT_REF},
        "SPLUNK_SMF_NAMES_FILE": {"name": "SPLUNK_SMF_NAMES_FILE", "value": f"{SPLUNK_MOUNT}/smf.json"}}
    assert {n: e for n, e in env.items() if n in env_off} == env_off
    mounts = gw["spec"]["template"]["spec"]["containers"][0]["volumeMounts"]
    assert {"name": "config", "mountPath": SPLUNK_MOUNT, "readOnly": True} in mounts
    data, data_off = on["ConfigMap", "rag-splunk-gateway"]["data"], off["ConfigMap", "rag-splunk-gateway"]["data"]
    names = json.loads(data.pop("smf.json"))
    assert names == {"smf30": SPLUNK_SMF30} and data == data_off
    assert env["SPLUNK_SMF_NAMES_FILE"]["value"].endswith("/smf.json") and smf.NAMES_FILE_ENV == "SPLUNK_SMF_NAMES_FILE"
    allowed = json.loads(data["config.json"])["backend"]["allowed_indexes"]
    assert smf.site_names_from_doc(names, smf.load_templates()[0], allowed) == names
    checksum = "checksum/config"
    assert (gw["spec"]["template"]["metadata"]["annotations"][checksum]
            != gw_off["spec"]["template"]["metadata"]["annotations"][checksum])
    policy = on["NetworkPolicy", "rag-splunk-gateway"]
    for labels in ({"app": "rag-agent"}, {"app": "rag-openwebui"}):
        assert policy_allows(policy, "ns", {}, 8080, labels)
    for labels in ({"app": "rag-feedback"}, {}):
        assert not policy_allows(policy, "ns", {}, 8080, labels)
    assert not policy_allows(policy, "ns", {}, 8081, {"app": "rag-agent"})
    assert not policy_allows(policy, "other", {"kubernetes.io/metadata.name": "other"}, 8080, {"app": "rag-agent"})
    assert policy["spec"]["egress"] == off["NetworkPolicy", "rag-splunk-gateway"]["spec"]["egress"]
    for name in ("TOOL_RESEARCH_ENABLED", "TOOL_RESEARCH_TOOLS", "TOOL_RESEARCH_SPLUNK_URL", "REQUEST_DEADLINE_S",
                 "TOOL_RESEARCH_SPLUNK_PACED_CHECK"):
        monkeypatch.setenv(name, agent[name]["value"])
    monkeypatch.setenv("TOOL_RESEARCH_SPLUNK_SECRET", "Sa7_-" * 8)  # the Secret's value, a stand-in
    assert Settings(_env_file=None).tool_research_tool_names() == ("manuals_search", "splunk_search")


def test_splunk_search_admits_no_monitoring_namespace_and_keeps_metrics(owui_chart):
    """ADR-0017 D4 closes the caller paths of ADR-0012 D3(c) for splunk_search as for z/OS
    reads: with metrics on, no monitoring namespace reaches the agent port and no agent
    ServiceMonitor points at it; unlisting the tool restores both."""
    values = {**_splunk_tool_values(), "metrics": {"enabled": True}}
    on = run_new_template(values, chart=owui_chart)
    assert _cross_namespace_peers(on) == [] and ("ServiceMonitor", "rag-agent") not in on
    assert env_map(on["Deployment", "rag-agent"])["METRICS_ENABLED"]["value"] == "true"
    off = run_new_template({**_splunk_tool_values(tools=("manuals_search",)), "metrics": {"enabled": True}},
                           chart=owui_chart)
    assert _cross_namespace_peers(off) != [] and ("ServiceMonitor", "rag-agent") in off


def test_splunk_search_not_listed_renders_its_values_nowhere(owui_chart):
    """The agent's gateway Secret and the SMF site names, set while splunk_search is not listed
    (with the mode on or off), render the same bytes as no such values (the paced-check record,
    which also lifts the mode deadline's bound, renders whenever it is set)."""
    for tools, enabled in ((("manuals_search",), True), ((), False)):
        values = _splunk_tool_values(tools=tools)
        values["toolResearch"]["enabled"] = enabled
        named = _splunk_render(owui_chart, values)
        values["toolResearch"]["splunk"] = {"pacedCheck": True}
        bare = _splunk_render(owui_chart, values)
        assert named.returncode == bare.returncode == 0, named.stderr + bare.stderr
        assert named.stdout == bare.stdout
        assert "SPLUNK_SMF" not in named.stdout and "agent-secret" not in named.stdout


@pytest.mark.parametrize(("values", "want"), [
    pytest.param(lambda: _splunk_tool_values(gateway={"enabled": False}), SPLUNK_TOOL_GATEWAY_OFF,
                 id="the gateway off"),
    pytest.param(lambda: _splunk_tool_values(splunk_tool={"smf": {"smf30": dict(SPLUNK_SMF30)}}),
                 SPLUNK_TOOL_NO_SECRET, id="no agent Secret"),
    pytest.param(lambda: _splunk_tool_values(splunk_tool={"secretName": "splunk-gw", "smf": {"smf30": SPLUNK_SMF30}}),
                 SPLUNK_TOOL_SECRET_REUSED, id="the agent Secret is Open WebUI's"),
    pytest.param(lambda: _splunk_tool_values(splunk_tool={"secretName": "rag-tools-splunk", "smf": {}}),
                 SPLUNK_TOOL_NO_SMF, id="no SMF block"),
    pytest.param(lambda: _splunk_tool_values(splunk_tool={"secretName": "rag-tools-splunk", "smf": {
        "smf30": {k: v for k, v in SPLUNK_SMF30.items() if k != "abend"}}}), SPLUNK_TOOL_SMF30_KEYS,
                 id="a block without one of its names"),
    pytest.param(lambda: _splunk_tool_values(splunk_tool={"secretName": "rag-tools-splunk", "smf": {
        "smf30": {**SPLUNK_SMF30, "dataset": "F8"}}}), SPLUNK_TOOL_SMF30_KEYS, id="a block with another name"),
    pytest.param(lambda: _splunk_tool_values(splunk_tool={"secretName": "rag-tools-splunk", "smf": {
        "smf30": {**SPLUNK_SMF30, "job": "1st"}}}),
                 "toolResearch.splunk.smf.smf30.job must be a field name: a letter, then up to 63 of A-Z, a-z, 0-9 "
                 "or '_'; the value is not shown (TOOL_RESEARCH_SPLUNK_SMF30 in airgap.env)",
                 id="a field name of another shape"),
    pytest.param(lambda: _splunk_tool_values(splunk_tool={"secretName": "rag-tools-splunk", "smf": {
        "smf30": {**SPLUNK_SMF30, "index": "idx_other"}}}),
                 "toolResearch.splunk.smf.smf30.index must be listed in backend.allowed_indexes of "
                 "teamTools.splunk.config: the gateway refuses to start otherwise (ADR-0015 D2); the value is not "
                 "shown (TOOL_RESEARCH_SPLUNK_SMF30 in airgap.env)", id="an index the gateway may not search"),
    pytest.param(lambda: _splunk_tool_values("oidc", gateway={"approvedRoles": list(SPLUNK_ADMIN_ROLES)}),
                 SPLUNK_TOOL_ROLES, id="a sign-in role outside the gateway's approved roles in oidc mode"),
    pytest.param(lambda: {**_splunk_tool_values(), "networkPolicy": {"enabled": False, "allowedNamespaces": []}},
                 "toolResearch.tools names splunk_search with networkPolicy.enabled=false (AGENT_NETWORK_POLICY): "
                 "the agent's callers are limited to this namespace", id="the agent NetworkPolicy off"),
    pytest.param(lambda: {**_splunk_tool_values(), "networkPolicy": {"enabled": True, "allowedNamespaces": ["staff"]}},
                 "toolResearch.tools names splunk_search with networkPolicy.allowedNamespaces set "
                 "(AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES)", id="another namespace admitted to the agent"),
    pytest.param(lambda: _splunk_tool_values(splunk_tool={"secretName": "rag-tools-splunk", "smf": {
        "smf30": dict(SPLUNK_SMF30)}, "pacedCheck": False}), SPLUNK_TOOL_D6, id="the paced check not recorded"),
    pytest.param(lambda: {**_splunk_tool_values(), "requestDeadlineSeconds": 300}, SPLUNK_TOOL_D6,
                 id="an operation deadline at the route timeout"),
    pytest.param(lambda: {**_splunk_tool_values(), "tunables": {"agent": {"TOOL_RESEARCH_DEADLINE_S": 299}}},
                 SPLUNK_TOOL_D6, id="the mode's own deadline below the route timeout"),
])
def test_splunk_search_refusals_are_fixed_messages(owui_chart, values, want):
    """ADR-0017 D4: splunk_search is refused without the gateway, without the agent's own
    Secret, without SMF site names in their exact shape, and unless every sign-in and admin
    role is the gateway's approved role in either auth mode. No name or value is echoed."""
    stderr = _tools_fail(owui_chart, values())
    assert want in stderr
    shown = stderr.split("execution error")[-1]
    for value in ("rag-tools-splunk", "splunk-gw", "idx_other", "st:a", "1st", "F8", "staff", "docs-admins"):
        assert value not in shown, value


# --- read_file and read_job_log: the agent as the GitLab gateway's second caller (ADR-0017 D4) ---

GITLAB_AGENT_REF = {"secretKeyRef": {"name": "rag-tools-gitlab", "key": "agent-secret"}}
_GITLAB_TOOL_REMOVE = "or remove read_file and read_job_log from TOOL_RESEARCH_TOOLS"
_GITLAB_TOOL_PATHS = ("the agent's callers are limited to this namespace while it can read GitLab (ADR-0017 D4; "
                      f"ADR-0012 D3 guard (c)); change it, {_GITLAB_TOOL_REMOVE}")
GITLAB_TOOL_ROLES = (
    "toolResearch.tools names read_file or read_job_log: every role in openwebui.oidc.allowedRoles and "
    "openwebui.oidc.adminRoles must be listed in teamTools.gitlab.approvedRoles, in either gateway auth mode "
    "(ADR-0017 D4; ADR-0014 D4 guard (b), E4); role names are not shown. Approve the role after the premise review "
    f"(GITLAB_GATEWAY_APPROVED_ROLES in airgap.env), {_GITLAB_TOOL_REMOVE}")
_GITLAB_READS = ("manuals_search", "read_file", "read_job_log")


def _gitlab_tool_values(mode: str = "bearer", tools=_GITLAB_READS, gateway: dict | None = None,
                        secret: str | None = "rag-tools-gitlab") -> dict:
    """The GitLab gateway on with every sign-in and admin role approved, and the mode on with
    `tools` listed: the entry's Secrets and the agent's own gateway Secret (none when None)."""
    values = _gitlab_values(mode, {"approvedRoles": ["staff", *GITLAB_ADMIN_ROLES], **(gateway or {})})
    values["toolResearch"] = {
        "enabled": True, "tools": list(tools), "pipeSecret": {"secretName": "rag-tools-pipe"},
        "auditKey": {"secretName": "rag-tools-audit"}, **({"gitlab": {"secretName": secret}} if secret else {})}
    return values


@pytest.mark.parametrize("mode", ["bearer", "oidc"])
def test_gitlab_reads_make_the_agent_the_gateways_second_caller(owui_chart, monkeypatch, mode):
    """In either auth mode, with a GitLab read listed the agent gets the gateway's URL and its own
    bearer by reference, the gateway gets the same reference as GITLAB_GATEWAY_AGENT_SECRET and
    the agent's pods in its ingress, and nothing else changes. The agent starts with the tools
    from the rendered pod."""
    from mainframe_rag.config import Settings

    on = run_new_template(_gitlab_tool_values(mode), chart=owui_chart)
    off = run_new_template(_gitlab_tool_values(mode, tools=("manuals_search",)), chart=owui_chart)
    assert set(on) == set(off)
    assert {key for key in off if on[key] != off[key]} == {
        ("Deployment", "rag-agent"), ("Deployment", "rag-gitlab-gateway"), ("NetworkPolicy", "rag-gitlab-gateway")}
    agent, agent_off = env_map(on["Deployment", "rag-agent"]), env_map(off["Deployment", "rag-agent"])
    assert {n: e for n, e in agent.items() if n not in agent_off} == {
        "TOOL_RESEARCH_GITLAB_URL": {"name": "TOOL_RESEARCH_GITLAB_URL", "value": "http://rag-gitlab-gateway:8080"},
        "TOOL_RESEARCH_GITLAB_SECRET": {"name": "TOOL_RESEARCH_GITLAB_SECRET", "valueFrom": GITLAB_AGENT_REF}}
    env = env_map(on["Deployment", "rag-gitlab-gateway"], "gateway")
    env_off = env_map(off["Deployment", "rag-gitlab-gateway"], "gateway")
    assert {n: e for n, e in env.items() if n not in env_off} == {
        "GITLAB_GATEWAY_AGENT_SECRET": {"name": "GITLAB_GATEWAY_AGENT_SECRET", "valueFrom": GITLAB_AGENT_REF}}
    assert {n: e for n, e in env.items() if n in env_off} == env_off
    policy = on["NetworkPolicy", "rag-gitlab-gateway"]
    for labels in ({"app": "rag-agent"}, {"app": "rag-openwebui"}):
        assert policy_allows(policy, "ns", {}, 8080, labels)
    for labels in ({"app": "rag-feedback"}, {}):
        assert not policy_allows(policy, "ns", {}, 8080, labels)
    assert not policy_allows(policy, "ns", {}, 8081, {"app": "rag-agent"})
    assert not policy_allows(policy, "other", {"kubernetes.io/metadata.name": "other"}, 8080, {"app": "rag-agent"})
    assert not policy_allows(off["NetworkPolicy", "rag-gitlab-gateway"], "ns", {}, 8080, {"app": "rag-agent"})
    assert policy["spec"]["egress"] == off["NetworkPolicy", "rag-gitlab-gateway"]["spec"]["egress"]
    for name in ("TOOL_RESEARCH_ENABLED", "TOOL_RESEARCH_TOOLS", "TOOL_RESEARCH_GITLAB_URL", "REQUEST_DEADLINE_S"):
        monkeypatch.setenv(name, agent[name]["value"])
    monkeypatch.setenv("TOOL_RESEARCH_GITLAB_SECRET", "Ga7_-" * 8)  # the Secret's value, a stand-in
    assert Settings(_env_file=None).tool_research_tool_names() == _GITLAB_READS


def test_gitlab_reads_admit_no_monitoring_namespace_and_keep_metrics(owui_chart):
    """ADR-0017 D4 closes the caller paths of ADR-0012 D3(c) for the GitLab reads: with metrics
    on, no monitoring namespace reaches the agent port and no agent ServiceMonitor points at it;
    unlisting the reads restores both."""
    on = run_new_template({**_gitlab_tool_values(), "metrics": {"enabled": True}}, chart=owui_chart)
    assert _cross_namespace_peers(on) == [] and ("ServiceMonitor", "rag-agent") not in on
    assert env_map(on["Deployment", "rag-agent"])["METRICS_ENABLED"]["value"] == "true"
    off = run_new_template({**_gitlab_tool_values(tools=("manuals_search",)), "metrics": {"enabled": True}},
                           chart=owui_chart)
    assert _cross_namespace_peers(off) != [] and ("ServiceMonitor", "rag-agent") in off


def test_gitlab_reads_not_listed_render_their_values_nowhere(owui_chart):
    """The agent's GitLab Secret, set while no GitLab read is listed (with the mode on or off),
    renders the same bytes as no such value: the GitLab gateway and the agent are unchanged."""
    for tools, enabled in ((("manuals_search",), True), ((), False)):
        named = _gitlab_tool_values(tools=tools)
        named["toolResearch"]["enabled"] = enabled
        bare = _gitlab_tool_values(tools=tools, secret=None)
        bare["toolResearch"]["enabled"] = enabled
        named_r, bare_r = _splunk_render(owui_chart, named), _splunk_render(owui_chart, bare)
        assert named_r.returncode == bare_r.returncode == 0, named_r.stderr + bare_r.stderr
        assert named_r.stdout == bare_r.stdout
        assert "rag-tools-gitlab" not in named_r.stdout and "agent-secret" not in named_r.stdout


@pytest.mark.parametrize(("values", "want"), [
    pytest.param(lambda: _gitlab_tool_values(tools=("read_job_log",), gateway={"enabled": False}),
                 "toolResearch.tools names read_file or read_job_log without teamTools.gitlab.enabled=true: the tools "
                 "read through the GitLab gateway, as its second caller (ADR-0017 D4; ADR-0014). Deploy the gateway "
                 f"(GITLAB_GATEWAY_ENABLED=true in airgap.env), {_GITLAB_TOOL_REMOVE}", id="the gateway off, one read"),
    pytest.param(lambda: {**_gitlab_tool_values(), "networkPolicy": {"enabled": False, "allowedNamespaces": []}},
                 "toolResearch.tools names read_file or read_job_log with networkPolicy.enabled=false "
                 f"(AGENT_NETWORK_POLICY): {_GITLAB_TOOL_PATHS}", id="the agent NetworkPolicy off"),
    pytest.param(lambda: {**_gitlab_tool_values(), "networkPolicy": {"enabled": True, "allowedNamespaces": ["staff"]}},
                 "toolResearch.tools names read_file or read_job_log with networkPolicy.allowedNamespaces set "
                 f"(AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES): {_GITLAB_TOOL_PATHS}",
                 id="another namespace admitted to the agent"),
    pytest.param(lambda: _gitlab_tool_values(secret=None),
                 "toolResearch.tools names read_file or read_job_log without toolResearch.gitlab.secretName: the agent "
                 "calls the GitLab gateway with a bearer secret of its own, never Open WebUI's (ADR-0017 D4). Create "
                 "the Secret (key agent-secret) and set it (TOOL_RESEARCH_GITLAB_SECRET in airgap.env), "
                 + _GITLAB_TOOL_REMOVE, id="no agent Secret"),
    pytest.param(lambda: _gitlab_tool_values(secret="gitlab-gw"),
                 "toolResearch.gitlab.secretName must differ from teamTools.gitlab.secretName, "
                 "toolResearch.splunk.secretName, toolResearch.pipeSecret.secretName, toolResearch.auditKey.secretName "
                 "and every zosRead Secret: the agent's gateway secret has its own Secret, rotation and readers",
                 id="the agent Secret is Open WebUI's"),
    # In bearer mode the gateway's own guard passes (the team group named, the admin roles
    # approved); the agent sees no group on the Docs path, so the sign-in role must be approved.
    pytest.param(lambda: _gitlab_tool_values(gateway={"approvedRoles": list(GITLAB_ADMIN_ROLES)}), GITLAB_TOOL_ROLES,
                 id="a sign-in role outside the approved roles in bearer mode"),
    pytest.param(lambda: _gitlab_tool_values("oidc", gateway={"approvedRoles": list(GITLAB_ADMIN_ROLES)}),
                 GITLAB_TOOL_ROLES, id="a sign-in role outside the approved roles in oidc mode"),
])
def test_gitlab_reads_refusals_are_fixed_messages(owui_chart, values, want):
    """ADR-0017 D4: the GitLab reads are refused without the gateway, with open caller paths,
    without the agent's own Secret, without a sign-in role, and unless every sign-in and admin
    role is the gateway's approved role in either auth mode. No name or value is echoed."""
    stderr = _tools_fail(owui_chart, values())
    assert want in stderr
    shown = stderr.split("execution error")[-1]
    for value in ("rag-tools-gitlab", "gitlab-gw", "staff", "docs-admins"):
        assert value not in shown, value

_BOTH_TOOLS = ["dataset_read", "manuals_search"]


@pytest.mark.parametrize("tools", [[], ["dataset_read"], ["manuals_search"], _BOTH_TOOLS, _BOTH_TOOLS[::-1]])
@pytest.mark.parametrize("registered", [["dataset_read"], ["job_status"], ["dataset_read", "job_status"]])
def test_tool_research_entry_is_listed_exactly_when_the_agents_catalogue_is_not_empty(
        zos_chart, tools, registered):
    """ADR-0017 D3, D10: the agent offers the operator's whole list when the bridge registers
    every z/OS tool on it, else nothing, and it refuses every turn with nothing to offer. The
    chart lists the docs Pipe's entry for exactly the selections the agent's own rule gives a
    catalogue for, and hands the agent the list as written."""
    from mainframe_rag.agent.answer_tools import start_catalogue
    from mainframe_rag.config import Settings

    offered = start_catalogue(
        Settings(_env_file=None, tool_research_enabled=True, tool_research_tools=",".join(tools),
                 zowe_mcp_enabled=True, request_deadline_s=3600.0), registered)
    zos = {"enabledTools": registered,
           **({"jesJobnamePrefixes": ["TEAM"]} if "job_status" in registered else {})}
    docs = run_new_template(_tools_values({"tools": tools}, zos=zos), chart=zos_chart)
    agent = env_map(docs["Deployment", "rag-agent"])
    assert agent["TOOL_RESEARCH_ENABLED"]["value"] == "true"
    assert agent.get("TOOL_RESEARCH_TOOLS", {"value": ""})["value"] == ",".join(tools)
    listed = TOOLS_OWUI_ENV in env_map(docs["Deployment", "rag-openwebui"], "openwebui")
    assert listed is bool(offered), (tools, registered, offered)
    # Written out as well, so the agent's rule cannot move both sides at once unseen.
    assert listed is (bool(tools) and ("dataset_read" not in tools or "dataset_read" in registered))


@pytest.mark.parametrize("block", [
    {"enabled": "true"}, {"enabled": 1}, {"tools": "dataset_read"}, {"tools": [1]},
    {"tools": ["dataset_read", "dataset_read"]}, {"tools": ["Dataset Read"]}, {"tools": [""]},
    {"tiers": []}, {"enabled": True, "deadlineSeconds": 400},
    {"pipeSecret": "rag-tools-pipe"}, {"pipeSecret": {"secretName": "Bad_Name"}},
    {"pipeSecret": {"secretName": "rag-tools-pipe", "value": "x" * 40}}, {"pipeSecret": {"key": "pipe-secret"}},
    {"auditKey": {"secretName": "rag-tools-audit", "key": "bad key"}}, {"auditKey": {"value": "x" * 40}},
])
def test_tool_research_schema_refuses_invalid_selection(zos_chart, block):
    r = _helm_template_with_values(merge_values(base_values(), _zos_values(toolResearch=block)), chart=zos_chart)
    assert r.returncode != 0 and "toolResearch" in r.stderr


def test_tool_research_switch_renders_with_the_shipped_pipe():
    """The shipped Pipe reads the switch the chart renders."""
    pipe = (CHART / "files" / "openwebui" / "docs_pipe.py").read_text(encoding="utf-8")
    assert f'TOOL_RESEARCH_ENV = "{TOOLS_OWUI_ENV}"' in pipe
    docs = run_new_template(_tools_values())
    owui = env_map(docs["Deployment", "rag-openwebui"], "openwebui")
    assert owui[TOOLS_OWUI_ENV]["value"] == "true"
    # The entry's secret and, with z/OS reads off, its audit key, under the names the Pipe reads.
    alone = env_map(run_new_template(_tools_alone_values())["Deployment", "rag-openwebui"], "openwebui")
    for constant, name, rendered in (("TOOL_RESEARCH_SECRET_ENV", "RAG_TOOL_RESEARCH_ENTRY_SECRET", owui),
                                     ("TOOL_RESEARCH_AUDIT_KEY_ENV", "RAG_TOOL_RESEARCH_AUDIT_KEY", alone)):
        assert f'{constant} = "{name}"' in pipe and "secretKeyRef" in rendered[name]["valueFrom"]


def test_no_render_reaches_the_agent_through_a_route_or_an_oauth_port(owui_chart):
    """ADR-0018 (replacing the ADR-0012 D3(c) render refusal): with every optional component
    on, nothing routes to the agent Service, which exposes only its in-cluster HTTP port."""
    docs = _owui(owui_chart, {**FEEDBACK_ON, "metrics": {"enabled": True}})
    backends = {(key[1], doc["spec"]["to"]["name"]) for key, doc in docs.items() if key[0] == "Route"}
    assert backends == {("rag-openwebui", "rag-openwebui")}
    assert ("ServiceAccount", "rag-agent") not in docs
    svc = docs["Service", "rag-agent"]
    assert svc["spec"]["ports"] == [{"name": "http", "port": 8080, "targetPort": "http"}]
    assert "annotations" not in svc["metadata"]
    pod = docs["Deployment", "rag-agent"]["spec"]["template"]["spec"]
    assert [c["name"] for c in pod["containers"]] == ["agent"]
    assert "serviceAccountName" not in pod
    assert not [v for v in pod["volumes"] if "secret" in v]
    policy = docs[POLICY_KEY]["spec"]["ingress"]
    assert {p["port"] for rule in policy for p in rule["ports"]} == {8080}
    assert not [rule for rule in policy for peer in rule["from"]
                if peer.get("namespaceSelector", {}).get("matchLabels") == ROUTER_LABEL]


# ------------------------------------------------- scheduled site evaluation

SITE_EVAL_OBJECTS = {("CronJob", "rag-site-eval"), ("PersistentVolumeClaim", "rag-site-eval")}
SITE_EVAL_ENV = ("SITE_EVAL_WINDOW_MINUTES", "SITE_EVAL_MAX_CALLS", "SITE_EVAL_PAUSE_S", "SITE_EVAL_ROWS",
                 "SITE_EVAL_CONCURRENCY", "SITE_EVAL_STOP_AFTER_FAILURES", "SITE_EVAL_JOB")


def _pod_spec(doc: dict) -> dict:
    """The PodSpec of a workload, a CronJob's included (one level deeper)."""
    if doc["kind"] == "CronJob":
        return doc["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    return doc["spec"]["template"]["spec"]


def _every_agent_env_values(**site_eval) -> dict:
    """Every optional agent env entry on: feedback, z/OS reads, tool research, the gateway key
    and CA, OpenObserve (the base values' tracing), metrics, optional model fields, tunables."""
    values = _tools_values()
    merge_values(values, {
        **FEEDBACK_ON,
        "gateway": {"apiKeySecretName": "gw-keys", "caConfigMapName": "gw-ca"},
        "metrics": {"enabled": True},
        "requestDeadlineSeconds": 200,
        "models": {"embedding": {"maxInputChars": 4000},
                   "reasoning": {"baseUrl": "http://llm/v1", "model": "m", "maxModelLen": 65536,
                                 "chatImagesEnabled": True, "chatImageMaxBytes": 2097152,
                                 "extraBody": {"a": 1}}},
        "tunables": {"agent": {"RESEARCH_MAX_ROUNDS": 1, "HTTP_CONNECT_RETRIES": 3}},
    })
    if site_eval:
        values["siteEval"] = site_eval
    return values


def test_site_eval_off_by_default_renders_nothing_and_changes_nothing(zos_chart):
    """Default off: no rag-site-eval object and no SITE_EVAL_* entry anywhere; an explicit
    off with every other siteEval value set renders the default bytes."""
    for values in (base_values(), merge_values(base_values(), _every_agent_env_values())):
        chart = zos_chart if "zosRead" in values else CHART
        default = _helm_template_with_values(values, chart=chart)
        assert default.returncode == 0, default.stderr
        assert "rag-site-eval" not in default.stdout and "SITE_EVAL" not in default.stdout
        off = merge_values(json.loads(json.dumps(values)), {"siteEval": {
            "enabled": False, "start": "23:59", "windowMinutes": 720, "maxCalls": 102, "pauseSeconds": 0.5,
            "rows": 48, "concurrency": 4, "stopAfterFailures": 10}})
        explicit = _helm_template_with_values(off, chart=chart)
        assert explicit.returncode == 0, explicit.stderr
        assert explicit.stdout == default.stdout


def test_site_eval_on_adds_one_cronjob_and_one_claim_and_changes_nothing_else(zos_chart):
    """On adds exactly the CronJob and the claim; every other object, the agent Deployment and
    every NetworkPolicy included, is unchanged. No policy selects the evaluation pod, so none
    admits traffic to it; none is needed for Qdrant or the model gateway (no policy there
    admits callers by pod label)."""
    for extra, chart in (({}, CHART), (_every_agent_env_values(), zos_chart)):
        off = run_new_template(extra, chart=chart)
        on = run_new_template({**extra, "siteEval": {"enabled": True}}, chart=chart)
        assert set(on) - set(off) == SITE_EVAL_OBJECTS and set(off) <= set(on)
        assert {key for key in off if on[key] != off[key]} == set()
        pod_labels = on["CronJob", "rag-site-eval"]["spec"]["jobTemplate"]["spec"]["template"]["metadata"]["labels"]
        for key, policy in on.items():
            if key[0] == "NetworkPolicy":
                selector = policy["spec"]["podSelector"].get("matchLabels") or {}
                assert selector and any(pod_labels.get(k) != v for k, v in selector.items()), key


# The Secret references the evaluation pod may hold: the read-only Qdrant key and the gateway's
# model keys, the ones its own agent process calls with. Any other is refused by name.
SITE_EVAL_SECRET_ENV = {"QDRANT_API_KEY", "LLM_API_KEY", "EMBED_API_KEY", "RERANK_API_KEY"}


def _secret_refs(doc) -> set:
    """Every (Secret, key) a rendered object references, wherever it sits."""
    found = set()

    def walk(node):
        if isinstance(node, dict):
            ref = node.get("secretKeyRef")
            if isinstance(ref, dict):
                found.add((ref.get("name"), ref.get("key")))
            if isinstance(node.get("secret"), dict):    # a volume, or a projected source
                secret = node["secret"]
                found.add((secret.get("secretName") or secret.get("name"), "*volume*"))
            if isinstance(node.get("secretRef"), dict):
                found.add((node["secretRef"].get("name"), "*envFrom*"))
            for pull in node.get("imagePullSecrets") or ():
                found.add((pull.get("name"), "*imagePullSecrets*"))
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(doc)
    return found


def test_site_eval_job_env_is_the_agent_env_in_order_without_unlisted_secrets(zos_chart):
    """One env list: the Job's entries are the agent container's, in the same order, less every
    Secret reference not in the allowed set, then the five SITE_EVAL_* entries; no name twice;
    the agent gains none of them."""
    for extra, chart in (({}, CHART), (_every_agent_env_values(), zos_chart)):
        docs = run_new_template({**extra, "siteEval": {"enabled": True}}, chart=chart)
        agent = container_map(docs["Deployment", "rag-agent"])["agent"]["env"]
        job = next(c for c in _pod_spec(docs["CronJob", "rag-site-eval"])["containers"] if c["name"] == "site-eval")
        names = [e["name"] for e in job["env"]]
        assert len(names) == len(set(names)), "duplicate env name"
        carried = [e for e in agent if "valueFrom" not in e or e["name"] in SITE_EVAL_SECRET_ENV]
        assert job["env"][:len(carried)] == carried
        assert tuple(names[len(carried):]) == SITE_EVAL_ENV
        assert not [e for e in agent if e["name"].startswith("SITE_EVAL")]
        env = {e["name"]: e for e in job["env"]}
        assert env["SITE_EVAL_JOB"] == {"name": "SITE_EVAL_JOB", "valueFrom": {
            "fieldRef": {"fieldPath": "metadata.labels['job-name']"}}}
        # The read-only Qdrant key, never the writer key.
        assert env["QDRANT_API_KEY"]["valueFrom"]["secretKeyRef"]["key"] == "read-only-api-key"
    every = env_map({"spec": {"template": {"spec": _pod_spec(docs["CronJob", "rag-site-eval"])}}}, "site-eval")
    for name in ("FEEDBACK_ENABLED", "ZOWE_MCP_ENABLED", "TOOL_RESEARCH_ENABLED", "SSL_CERT_FILE",
                 "LLM_API_KEY", "RESEARCH_MAX_ROUNDS"):
        assert name in every, name
    for name in ("FEEDBACK_API_KEY", "ZOWE_MCP_AUTH_TOKEN", "ZOWE_MCP_PIPE_SECRET", "OTEL_EXPORTER_OTLP_HEADERS",
                 "TOOL_RESEARCH_ENTRY_SECRET"):
        assert name not in every, name


@pytest.mark.parametrize("key", [None, "shared-key"])
def test_site_eval_pod_holds_only_the_secrets_its_agent_process_calls_with(zos_chart, key):
    """Every integration on (feedback, z/OS reads with their bridge token, Pipe secret and audit
    key, tool research, Open WebUI, OpenObserve, the gateway key and CA, metrics): the CronJob
    references exactly the read-only Qdrant key and the gateway's three model keys, and no
    other Secret by env, envFrom, volume or projected volume; the image pull Secret (the
    kubelet's, not the process's) is the only other reference. The agent Deployment keeps every reference it had."""
    values = _every_agent_env_values()
    merge_values(values, {"pullSecret": {"name": "pull"}})
    if key:
        merge_values(values, {"gateway": {"apiKeySecretKey": key}})
    docs = run_new_template({**values, "siteEval": {"enabled": True}}, chart=zos_chart)
    agent_env = env_map(docs["Deployment", "rag-agent"])
    qdrant = agent_env["QDRANT_API_KEY"]["valueFrom"]["secretKeyRef"]["name"]
    assert agent_env["QDRANT_API_KEY"]["valueFrom"]["secretKeyRef"]["key"] == "read-only-api-key"
    allowed = {(qdrant, "read-only-api-key")} | {
        ("gw-keys", key or default) for default in ("llm-api-key", "embed-api-key", "rerank-api-key")}
    # The image pull Secret is the kubelet's, never in the process environment.
    assert _secret_refs(docs["CronJob", "rag-site-eval"]) == allowed | {("pull", "*imagePullSecrets*")}
    held = {(e["valueFrom"]["secretKeyRef"]["name"], e["valueFrom"]["secretKeyRef"]["key"])
            for e in agent_env.values() if "secretKeyRef" in e.get("valueFrom", {})}
    assert held > allowed       # the serving agent still holds its integration credentials
    for name in ("fb-secret", "zos-bridge", "zos-pipe", "zos-audit", "zos-read", "rag-tools-pipe",
                 "openobserve-credentials", "owui-secrets"):
        assert name not in {n for n, _ in _secret_refs(docs["CronJob", "rag-site-eval"])}
    # The tool-research entry's own Secret is in the agent's list, and only there filtered out.
    assert ("rag-tools-pipe", "pipe-secret") in held


def test_site_eval_pod_holds_only_the_qdrant_key_with_tool_research_alone(zos_chart):
    """Tool research on with z/OS reads off: the entry's Secret (agent) and its audit key (Open
    WebUI only) stay with the serving pods; without a gateway key the pod holds the read-only
    Qdrant key alone."""
    docs = run_new_template({**_tools_alone_values(), "siteEval": {"enabled": True}}, chart=zos_chart)
    qdrant = env_map(docs["Deployment", "rag-agent"])["QDRANT_API_KEY"]["valueFrom"]["secretKeyRef"]["name"]
    assert _secret_refs(docs["CronJob", "rag-site-eval"]) == {(qdrant, "read-only-api-key")}
    assert ("rag-tools-pipe", "pipe-secret") in _secret_refs(docs["Deployment", "rag-agent"])
    assert ("rag-tools-audit", "audit-key") in _secret_refs(docs["Deployment", "rag-openwebui"])


def _night_env(container: dict) -> dict:
    """A rendered container's environment as a process would see it: a Secret reference reads
    as a stand-in value; the job-name label as a Job started by hand."""
    env = {}
    for entry in container["env"]:
        source = entry.get("valueFrom") or {}
        if "secretKeyRef" in source:
            env[entry["name"]] = "secret-" + source["secretKeyRef"]["key"]
        elif "fieldRef" in source:
            env[entry["name"]] = "rag-site-eval-rehearse-1"
        else:
            env[entry["name"]] = entry["value"]
    return env


# Each serving integration the night switches off, as chart values (z/OS reads, tool research
# and Open WebUI need the z/OS chart); research mode stays on, as served.
SITE_EVAL_SWITCH_VALUES = {
    "feedback": FEEDBACK_ON,
    "metrics": {"metrics": {"enabled": True}},
    "zos_reads": _zos_values(),
    "tool_research": _tools_values({"tools": ["dataset_read", "manuals_search"]}),
    "tool_research_alone": _tools_alone_values(),
    "research_mode": {"requestDeadlineSeconds": 270, "models": {"reasoning": {"researchModeEnabled": True}}},
}

_CHILD_AGENT = """
import http.server, json, sys
from mainframe_rag.config import Settings
port = int(sys.argv[sys.argv.index("--port") + 1])
print(json.dumps({"action": "settings_away_from_default", "settings": Settings().away_from_default()}),
      flush=True)
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200 if self.path == "/livez" else 404)
        self.end_headers()
    def log_message(self, *args):
        pass
http.server.HTTPServer(("127.0.0.1", port), H).serve_forever()
"""


# "all": every switch together; tool research alone means z/OS reads off, so it is not among them.
@pytest.mark.parametrize("switches", [(name,) for name in SITE_EVAL_SWITCH_VALUES] + [
    tuple(name for name in SITE_EVAL_SWITCH_VALUES if name != "tool_research_alone")],
                         ids=[*SITE_EVAL_SWITCH_VALUES, "all"])
def test_site_eval_pod_runs_a_night_with_every_serving_switch_on(zos_chart, tmp_path, monkeypatch, switches):
    """The rendered pod environment, each serving integration on alone and all together (trace
    export is the base values' OpenObserve): the night's configuration loads, its own agent
    process (a real Settings in a child of the module's own launcher) reports the expected
    start-up list, and the night ends ran / rehearsed. The expected list is the same whether it
    is derived from the CronJob's environment or the serving Deployment's."""
    import sys

    from mainframe_rag.eval import site_night as sn

    values = {"siteEval": {"enabled": True}}
    for name in switches:
        values = merge_values(values, json.loads(json.dumps(SITE_EVAL_SWITCH_VALUES[name])))
    docs = run_new_template(values, chart=zos_chart)
    job = next(c for c in _pod_spec(docs["CronJob", "rag-site-eval"])["containers"] if c["name"] == "site-eval")
    env = _night_env(job)
    serving = _night_env(container_map(docs["Deployment", "rag-agent"])["agent"])
    assert sn.expected_settings(env) == sn.expected_settings(serving)
    src = str(Path(sn.__file__).resolve().parents[2])
    env.update(PATH=os.environ.get("PATH", ""), PYTHONPATH=src, ORT_DISABLE_TELEMETRY="1",
               SITE_EVAL_PAUSE_S="0")

    class Identity:
        def __init__(self, _settings, expected, release):
            self.expected = expected

        def read(self):
            return sn.Identity(servable=True, release="r", build="b", model="m", settings=self.expected)

        def build(self):
            return "b"

    class Generator:
        def __init__(self, *_args):
            pass

        def part(self, *, seed, positions, want, seen, gate):
            asked = list(positions)[:want or 2]
            for _ in asked:
                gate.call(lambda: True, 1)
            rows = [{"id": f"GEN-{i:012x}", "query": "q", "gold_chunk_ids": ["c"]} for i in asked]
            return sn.GoldPart(rows=rows, manifest={"counts": {"sampled": len(rows), "kept": len(rows)}},
                               asked=asked, failed=[])

    class Agents(sn.SiteAgents):
        def __init__(self, pod_env, tmp):
            super().__init__(pod_env, tmp, start_s=60, argv=[sys.executable, "-c", _CHILD_AGENT])

    monkeypatch.setattr(sn, "SiteIdentity", Identity)
    monkeypatch.setattr(sn, "SiteGenerator", Generator)
    monkeypatch.setattr(sn, "SiteAgents", Agents)
    monkeypatch.setattr(sn.SiteAgent, "ask", lambda self, row: {"verdict": "pass", "seconds": 1.0})
    root, receipt = tmp_path / "lab", tmp_path / "termination"
    assert sn._main(root, receipt, env) == 0
    got = json.loads(receipt.read_text())
    assert (got["state"], got["reason"], got["units"]) == ("ran", "rehearsed", "4/4")


@pytest.mark.parametrize(("site", "schedule", "deadline", "numbers"), [
    ({}, "30 1 * * *", 240 * 60 + 1200, ("240", "600", "2", "200", "1", "3")),
    ({"start": "08:09", "windowMinutes": 30, "maxCalls": 102, "pauseSeconds": 0, "rows": 48, "concurrency": 2,
      "stopAfterFailures": 1}, "9 8 * * *", 30 * 60 + 1200, ("30", "102", "0", "48", "2", "1")),
    ({"start": "23:59", "windowMinutes": 720, "maxCalls": 20000, "pauseSeconds": 0.5, "rows": 400,
      "concurrency": 4, "stopAfterFailures": 10}, "59 23 * * *", 720 * 60 + 1200,
     ("720", "20000", "0.5", "400", "4", "10")),
    ({"start": "00:00"}, "0 0 * * *", 240 * 60 + 1200, ("240", "600", "2", "200", "1", "3")),
])
def test_site_eval_cronjob_contract(site, schedule, deadline, numbers):
    resources = {"requests": {"cpu": "300m", "memory": "600Mi"}, "limits": {"cpu": "3", "memory": "3Gi"}}
    docs = run_new_template({"siteEval": {"enabled": True, **site}, "resources": {"agent": resources},
                             "gateway": {"caConfigMapName": "model-ca"}, "pullSecret": {"name": "pull"},
                             "_namespace": "rag-ns"})
    cron = docs["CronJob", "rag-site-eval"]
    assert cron["metadata"] == {"name": "rag-site-eval", "namespace": "rag-ns", "labels": {"app": "rag-site-eval"}}
    spec = cron["spec"]
    assert spec["schedule"] == schedule
    assert (spec["concurrencyPolicy"], spec["startingDeadlineSeconds"]) == ("Forbid", 3600)
    assert (spec["successfulJobsHistoryLimit"], spec["failedJobsHistoryLimit"]) == (7, 7)
    job = spec["jobTemplate"]["spec"]
    assert spec["jobTemplate"]["metadata"]["labels"] == {"app": "rag-site-eval"}
    assert job["backoffLimit"] == 2 and job["activeDeadlineSeconds"] == deadline
    assert job["podFailurePolicy"] == {"rules": [
        {"action": "FailJob", "onExitCodes": {"containerName": "site-eval", "operator": "In", "values": [3]}},
        {"action": "Ignore", "onPodConditions": [{"type": "DisruptionTarget"}]},
    ]}
    assert job["template"]["metadata"]["labels"] == {"app": "rag-site-eval"}
    pod = _pod_spec(cron)
    assert pod["restartPolicy"] == "Never" and pod["automountServiceAccountToken"] is False
    assert "serviceAccountName" not in pod and "serviceAccount" not in pod
    assert pod["imagePullSecrets"] == [{"name": "pull"}]
    # The ingest Job's pod and container hardening, exactly.
    ingest = _pod_spec(run_new_job_only({"ingest": {"corpusPVC": "corpus"}})["Job", "ingest"])
    assert pod["securityContext"] == ingest["securityContext"]
    (container,) = pod["containers"]
    assert container["securityContext"] == ingest["containers"][0]["securityContext"]
    agent = container_map(docs["Deployment", "rag-agent"])["agent"]
    assert container["name"] == "site-eval" and container["image"] == agent["image"]
    assert container["imagePullPolicy"] == agent["imagePullPolicy"]
    assert container["command"] == ["python3", "-m", "mainframe_rag.eval.site_night"]
    assert container["args"] == ["--root", "/lab"]
    assert (container["terminationMessagePath"], container["terminationMessagePolicy"]) == (
        "/dev/termination-log", "File")
    assert container["resources"] == resources == agent["resources"]
    assert "ports" not in container and "readinessProbe" not in container
    env = {e["name"]: e.get("value") for e in container["env"]}
    assert tuple(env[name] for name in SITE_EVAL_ENV[:6]) == numbers
    _assert_app_read_only_paths(pod, "site-eval", {"/tmp", "/lab"})
    mounts = {m["mountPath"]: m for m in container["volumeMounts"]}
    volumes = {v["name"]: v for v in pod["volumes"]}
    assert volumes[mounts["/lab"]["name"]]["persistentVolumeClaim"] == {"claimName": "rag-site-eval"}
    assert mounts["/etc/gateway-ca"]["readOnly"] is True
    assert volumes[mounts["/etc/gateway-ca"]["name"]] == next(
        v for v in _pod_spec(docs["Deployment", "rag-agent"])["volumes"] if v["name"] == "gateway-ca")


def test_site_eval_arms_render_one_variable_only_when_set():
    """Unset (no arm) renders the CronJob of main byte for byte; set, the pod gains
    SITE_EVAL_ARMS as its last entry and nothing else changes: no arm key is in the pod's own
    environment (the night applies the arm to its candidate process only), no other object
    moves."""
    off = run_new_template({"siteEval": {"enabled": True}})
    unset = run_new_template({"siteEval": {"enabled": True, "arms": ""}})
    on = run_new_template({"siteEval": {"enabled": True, "arms": "ANSWER_HIT_LIMIT:32,ANSWER_SELECT_ENABLED:false"}})
    assert unset == off
    assert {key for key in off if on[key] != off[key]} == {("CronJob", "rag-site-eval")}
    before = _pod_spec(off["CronJob", "rag-site-eval"])["containers"][0]["env"]
    after = _pod_spec(on["CronJob", "rag-site-eval"])["containers"][0]["env"]
    assert after == [*before, {"name": "SITE_EVAL_ARMS", "value": "ANSWER_HIT_LIMIT:32,ANSWER_SELECT_ENABLED:false"}]


def test_site_eval_claim_is_kept_rwo_1gi_on_the_data_class():
    """Turning the key off removes the CronJob (Helm prunes what the release no longer renders)
    and keeps the claim: helm.sh/resource-policy keep, like the chart's other data claims."""
    on = run_new_template({"siteEval": {"enabled": True}, "storage": {"className": "block-rwo"}})
    claim = on["PersistentVolumeClaim", "rag-site-eval"]
    assert claim["metadata"]["annotations"] == {"helm.sh/resource-policy": "keep"}
    assert claim["metadata"]["labels"] == {"app": "rag-site-eval"}
    assert claim["spec"] == {"accessModes": ["ReadWriteOnce"], "storageClassName": "block-rwo",
                             "resources": {"requests": {"storage": "1Gi"}}}
    feedback = run_new_template({**FEEDBACK_ON, "storage": {"className": "block-rwo"}})
    assert claim["spec"]["storageClassName"] == feedback["PersistentVolumeClaim", "rag-feedback-data"]["spec"][
        "storageClassName"]
    off = run_new_template({"siteEval": {"enabled": False}, "storage": {"className": "block-rwo"}})
    assert not SITE_EVAL_OBJECTS & set(off)


def test_site_eval_never_renders_in_the_ingest_or_generations_render(tmp_path):
    """ingest.sh and generations.sh render only the ingest Job (and the work claim) templates:
    with the key on, those renders are the bytes of the key off and hold neither object."""
    on = {"siteEval": {"enabled": True}}
    for mode, templates in (
            ({"ingest": {"enabled": True, "corpusPVC": "corpus"}},
             ("templates/ingest-job.yaml", "templates/ingest-work-pvc.yaml")),
            ({"ingest": {"enabled": False, "generations": {"args": ["list"]}}}, ("templates/ingest-job.yaml",))):
        for template in templates:
            renders = []
            for extra in ({}, on):
                values_file = tmp_path / "values.yaml"
                values_file.write_text(yaml.safe_dump(
                    merge_values(merge_values(base_values(), json.loads(json.dumps(mode))), extra)))
                r = run(["helm", "template", "mainframe-rag", str(CHART), "--namespace", "ns",
                         "-f", str(values_file), "--show-only", template], cwd=REPO)
                assert r.returncode == 0, r.stderr
                renders.append(r.stdout)
            assert renders[0] == renders[1], (mode, template)
            assert "rag-site-eval" not in renders[1] and "CronJob" not in renders[1]


@pytest.mark.parametrize("site", [
    {"start": "25:00"}, {"start": "1:30"}, {"start": "24:00"}, {"start": "12:60"}, {"start": ""},
    {"start": "01:30:00"}, {"windowMinutes": 5}, {"windowMinutes": 29}, {"windowMinutes": 721},
    {"windowMinutes": 240.5}, {"maxCalls": 20001}, {"maxCalls": -1}, {"maxCalls": 0}, {"maxCalls": 101}, {"rows": 47}, {"rows": 401},
    {"pauseSeconds": 61}, {"pauseSeconds": -1}, {"pauseSeconds": "2"}, {"enabled": "true"},
    {"arms": "x"}, {"arms": "ANSWER_HIT_LIMIT:32,"}, {"arms": "ANSWER_HIT_LIMIT=32;RERANK_ENABLED=true"},
    {"storageSize": "2Gi"}, {"resources": {}},
    # An explicit null drops the value; the key must not render a zero or "<nil>".
    {"start": None}, {"windowMinutes": None}, {"maxCalls": None}, {"pauseSeconds": None}, {"rows": None},
    {"concurrency": 0}, {"concurrency": 5}, {"concurrency": 1.5}, {"concurrency": None},
    {"stopAfterFailures": 0}, {"stopAfterFailures": 11}, {"stopAfterFailures": None},
])
def test_site_eval_schema_refuses_invalid_selection(site):
    values = merge_values(base_values(), {"siteEval": {"enabled": True, **site}})
    r = _helm_template_with_values(values)
    assert r.returncode != 0 and "siteEval" in r.stderr, site


def test_site_eval_objects_are_in_the_deploy_ownership_inventory():
    """The next deploy adopts what this one created: every object the release renders with the
    key on passes the application ownership preflight."""
    from scripts.airgap import check_app_ownership

    docs = run_new_template({"siteEval": {"enabled": True}, **FEEDBACK_ON})
    items = [{"apiVersion": d["apiVersion"], "kind": d["kind"],
              "metadata": {"name": d["metadata"]["name"], "namespace": d["metadata"]["namespace"]}}
             for d in docs.values()]
    assert {(i["kind"], i["metadata"]["name"]) for i in items} >= SITE_EVAL_OBJECTS
    check_app_ownership.check({"kind": "List", "items": items}, "ns")
