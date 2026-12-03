#!/usr/bin/env python3
"""Map resolved operator environment to first-party Helm release values.

Issue #448: generated deployment and explicit ingest values.

Reads the ALREADY-RESOLVED environment (common.sh owns alias, precedence,
and file loading; this script never parses airgap.env and never reorders
precedence) and writes dist/mainframe-rag-release-values.yaml. Callers must
export the input set first: sourced files (collection-policy preset,
airgap.env) leave plain assignments shell-local, invisible to child
processes (map_app_values performs this export). The YAML is
emitted by a small deterministic stdlib-only serializer (no pyyaml
dependency, bastion-friendly): strings via JSON double-quoting (valid YAML,
byte-exact round-trip including spaces, pipes, ampersands and newlines),
integers/booleans native, fixed key order.

Fail-closed: exit 1 with "FAIL: ..." on any missing/invalid selected input,
mirroring the shell preflight rules. Never prints secret values.

Invoked by deploy.sh/ingest.sh and the identical dry-run/CI rendering paths.
"""

from __future__ import annotations

import os
import re
import sys
import typing
from pathlib import Path

try:
    from scripts.airgap.model_config import (
        MODEL_CONFIG_KEYS,
        SIZING_ENV_KEYS,
        JsonObject,
        agent_resources,
        embedding_overrides,
        feedback_config,
        ingest_overrides,
        ingest_resources,
        network_policy,
        openwebui_config,
        parse_strict_bool,
        pem_certificates,
        reasoning_overrides,
        request_overrides,
        require_in_place_retired,
        require_no_retired_keys,
        require_one_follow_up_mode,
        team_tools_config,
        validate_model_config,
        yaml_json_string,
        zos_read_config,
    )
except ModuleNotFoundError:
    # Run as a file (python3 -I): the sibling, searched after the standard library.
    sys.path.append(str(Path(__file__).resolve().parent))
    from model_config import (  # type: ignore[no-redef]  # Direct bastion-script execution.
        MODEL_CONFIG_KEYS,
        SIZING_ENV_KEYS,
        JsonObject,
        agent_resources,
        embedding_overrides,
        feedback_config,
        ingest_overrides,
        ingest_resources,
        network_policy,
        openwebui_config,
        parse_strict_bool,
        pem_certificates,
        reasoning_overrides,
        request_overrides,
        require_in_place_retired,
        require_no_retired_keys,
        require_one_follow_up_mode,
        team_tools_config,
        validate_model_config,
        yaml_json_string,
        zos_read_config,
    )

DEFAULT_OUT = "dist/mainframe-rag-release-values.yaml"


def die(msg: str) -> typing.NoReturn:
    print(f"FAIL: {msg}", file=sys.stderr)
    raise SystemExit(1)


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def positive_int(name: str, raw: str) -> int:
    if not re.fullmatch(r"[0-9]+", raw or "") or int(raw) < 1:
        die(f"{name} must be a positive integer (got {raw!r})")
    return int(raw)


def strict_bool(name: str, raw: str, default: bool) -> bool:
    """Mirror bool_flag in common.sh: unset keeps default, else strict."""
    try:
        return parse_strict_bool(name, raw, default)
    except ValueError as exc:
        die(str(exc))


def optional_bool(name: str, raw: str) -> bool | None:
    """Decoupled backend flags (issue #529 OBS-2): unset (None) follows the
    parent leg; an explicit value must be a boolean."""
    if raw == "":
        return None
    low = raw.lower()
    if low in ("true", "1", "yes"):
        return True
    if low in ("false", "0", "no"):
        return False
    die(f"{name} must be true/false (got {raw!r})")


def lenient_bool(raw: str) -> bool:
    """Operator flags without shell validation (rerank/metrics semantics).

    Only truthy spellings enable; everything else keeps current effective
    behavior (the agent treats any non-"true" rendering as off).
    """
    return raw.lower() in ("true", "1", "yes")


def resolve_otel() -> tuple[bool, str]:
    """Effective tracing leg. Unset means the bundled OpenObserve (ADR-0006,
    #956), the only trace backend: tracing on with an empty endpoint, which the
    chart resolves to that service. off/none/false/0 disables tracing."""
    raw = env("OTEL_EXPORTER_OTLP_ENDPOINT")
    if raw == "":
        return True, ""
    if raw.lower() in ("off", "none", "false", "0"):
        return False, ""
    if raw.startswith(("http://", "https://")):
        return True, raw
    die(f"OTEL_EXPORTER_OTLP_ENDPOINT must be http(s) or off/none/false/0, got {raw!r}")


def observability() -> tuple[bool, str, bool]:
    """The one owner of the observability decisions (issue #529 OBS-2):
    (tracing, endpoint, deploy ServiceMonitor). The trace backend is always the
    bundled OpenObserve while tracing is on. Explicit SERVICEMONITOR_ENABLED
    overrides; unset follows the parent leg. A backend for a disabled leg fails before any manifest
    is rendered. The shell stages consume this (--bundle-decisions) and the
    chart receives the effective booleans, never a default to re-derive."""
    tracing, endpoint = resolve_otel()
    metrics = env("METRICS_ENABLED") == "true"
    monitor = optional_bool("SERVICEMONITOR_ENABLED", env("SERVICEMONITOR_ENABLED"))
    if monitor and not metrics:
        die(
            "SERVICEMONITOR_ENABLED=true requires METRICS_ENABLED=true: refusing to "
            "monitor a disabled endpoint"
        )
    # ADR-0012 D3(c) amendment (maintainer decision 2026-11-28 on PR #1399):
    # while z/OS dataset reads are on the chart admits no monitoring namespace
    # to the agent port, so no ServiceMonitor is deployed (a leftover one is
    # cleaned up like any disabled monitor). Metrics themselves stay on.
    zos_reads = strict_bool("ZOS_READ_ENABLED", env("ZOS_READ_ENABLED"), False)
    return (
        tracing,
        endpoint,
        (metrics if monitor is None else monitor) and not zos_reads,
    )


def split_retire(raw: str) -> list[str]:
    """Mirror the INGEST_RETIRE_DOCS splitting in ingest.sh (shapes stay shell-owned)."""
    entries: list[str] = []
    for chunk in re.split(r"[,\n]", raw):
        entry = chunk.strip(" \t")
        if entry:
            entries.append(entry)
    return entries


def image_digest(role: str) -> dict:
    """Verified registry manifest digest for an image (issue #272), exported
    as IMAGE_DIGEST_<ROLE> by the deploy/ingest identity check. Unset keeps the
    tag-only reference (dry-run, no packed MANIFEST); a malformed value fails
    closed rather than rendering a reference that pins nothing."""
    raw = env(f"IMAGE_DIGEST_{role}")
    if not raw:
        return {}
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", raw):
        die(f"IMAGE_DIGEST_{role} must be a sha256 manifest digest")
    return {"digest": raw}


def emit_yaml(node, indent: int = 0) -> list[str]:
    """Deterministic restricted YAML: mappings (insertion-ordered), lists,
    strings (JSON double-quoted), integers, booleans. Empty mappings render
    as {} so helm schema required-object checks still apply."""
    pad = "  " * indent
    if isinstance(node, dict):
        if not node:
            return [pad + "{}"]
        lines: list[str] = []
        for key, val in node.items():
            if isinstance(val, JsonObject):
                # Operator JSON (#1193): arbitrary keys and strings, so one
                # JSON flow mapping, never block keys built from its text.
                lines.append(f"{pad}{key}: {val.flow()}")
            elif isinstance(val, (dict, list)):
                lines.append(f"{pad}{key}:")
                lines.extend(emit_yaml(val, indent + 1))
            else:
                lines.append(f"{pad}{key}: {emit_scalar(val)}")
        return lines
    if isinstance(node, list):
        if not node:
            return [pad + "[]"]
        lines = []
        for item in node:
            if isinstance(item, (dict, list)):
                lines.append(pad + "-")
                lines.extend(emit_yaml(item, indent + 1))
            else:
                lines.append(f"{pad}- {emit_scalar(item)}")
        return lines
    return [pad + emit_scalar(node)]


def emit_scalar(val) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    return yaml_json_string(val)


def build_values(deploy_only: bool = False, generations_args: list[str] | None = None) -> dict:
    internal_registry = env("INTERNAL_REGISTRY")
    if not internal_registry:
        die("INTERNAL_REGISTRY is not set (copy airgap.env.example to airgap.env)")
    namespace = env("NAMESPACE") or "mainframe-rag"
    if len(namespace) > 63 or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", namespace):
        die("NAMESPACE must be a DNS label of at most 63 characters")
    qdrant_release = env("QDRANT_RELEASE") or "qdrant"
    image_sha = env("IMAGE_SHA")
    if image_sha in ("", "HEAD"):
        die("IMAGE_SHA must be the packed git SHA (see dist/MANIFEST.txt)")
    if not re.fullmatch(r"[0-9a-f]{40}", image_sha):
        die(f"IMAGE_SHA must be a full git SHA (got {image_sha!r})")

    embed_base = env("EMBED_BASE_URL")
    model_config = {name: env(name) for name in MODEL_CONFIG_KEYS}
    model_config["EMBED_BASE_URL"] = embed_base
    try:
        validate_model_config(model_config)
        require_one_follow_up_mode({**model_config, "CHAT_CONDENSE_ENABLED": env("CHAT_CONDENSE_ENABLED")})
    except ValueError as exc:
        die(str(exc))
    if not env("EMBED_MODEL_REVISION"):
        die("EMBED_MODEL_REVISION is required for deploy/ingest (see airgap.env.example)")
    if not re.search(r"\S", env("EMBED_MODEL_REVISION")):
        die("EMBED_MODEL_REVISION must be a non-blank immutable revision")
    dimension = positive_int("DENSE_DIM", env("DENSE_DIM"))

    tracing_enabled, otel_endpoint, monitor_deploy = observability()

    rerank_enabled = lenient_bool(env("RERANK_ENABLED"))
    metrics_enabled = env("METRICS_ENABLED") == "true"
    # Issue #479: operator console selection. Unset keeps the chart default
    # (true); invalid nonempty values fail before mutation. Independent of
    # AGENT_ROUTE — disabling the UI never touches Route/OAuth/TLS wiring.
    ui_enabled = strict_bool("UI_ENABLED", env("UI_ENABLED"), True)

    # Issue #373: agent ingress NetworkPolicy, default on. Strict like the
    # other operator booleans; the allow-list is validated by its one owner.
    try:
        policy_enabled, policy_namespaces = network_policy(os.environ)
    except ValueError as exc:
        die(str(exc))

    # Issue #804: the answer-feedback service, default off. Validated by its
    # one owner; the block (and its resources) is emitted only when enabled,
    # so a deployment that never sets FEEDBACK_ENABLED renders what it did.
    try:
        feedback = feedback_config(os.environ)
    except ValueError as exc:
        die(str(exc))

    # Issue #1074: the Open WebUI docs front end, default on (ADR-0008). Validated by its
    # one owner; the image is emitted only when enabled; OPENWEBUI_ENABLED=false
    # renders `openwebui.enabled=false` (K1: nothing from the block renders).
    try:
        openwebui = openwebui_config(os.environ)
    except ValueError as exc:
        die(str(exc))

    # Optional IdP CA (enterprise CA behind AD FS): added to the public trust
    # stores in the pod. Checked whenever set; fixed texts, never path or content.
    idp_ca_file = env("OPENWEBUI_IDP_CA_FILE")
    idp_ca = ""
    if idp_ca_file:
        try:
            idp_ca = Path(idp_ca_file).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            die("OPENWEBUI_IDP_CA_FILE is unreadable")
        if not idp_ca.strip():
            die("OPENWEBUI_IDP_CA_FILE is blank")
        if not pem_certificates(idp_ca):
            die("OPENWEBUI_IDP_CA_FILE must hold only PEM certificates that load "
                "(-----BEGIN CERTIFICATE----- blocks, no key or other text)")
    if openwebui and idp_ca:
        typing.cast(dict, openwebui["oidc"])["caBundle"] = idp_ca

    # Issue #1077 (ADR-0015): team tools, the Splunk gateway, default off.
    # Validated by its one owner, which also reads the site's gateway config
    # and Splunk CA files; nothing is emitted while it is off, so a deployment
    # that never sets SPLUNK_GATEWAY_ENABLED renders exactly what it did.
    try:
        team_tools = team_tools_config(os.environ)
    except ValueError as exc:
        die(str(exc))

    # Issue #1294 (ADR-0012): read-only z/OS dataset reads, default off.
    # Validated by its one owner, which also owns the ADR's deploy refusals
    # (roles, console Route, agent policy, extra namespaces) and reads the site
    # CA in ftps mode; nothing is emitted while it is off.
    try:
        zos_read = zos_read_config(os.environ)
    except ValueError as exc:
        die(str(exc))

    agent_route = env("AGENT_ROUTE") == "true"
    route_ca = ""
    # The namespace service CA is the destination CA of both reencrypt Routes.
    if agent_route or openwebui:
        ca_file = env("ROUTE_DESTINATION_CA_FILE")
        if not ca_file:
            die(
                "AGENT_ROUTE=true or Open WebUI (on by default; opt out with OPENWEBUI_ENABLED=false) needs ROUTE_DESTINATION_CA_FILE "
                "pointing at the namespace service-CA bundle (Route rendering; "
                "route-off dry-run needs no CA)"
            )
        try:
            route_ca = Path(ca_file).read_text(encoding="utf-8")
        except OSError as exc:
            die(f"ROUTE_DESTINATION_CA_FILE is unreadable: {exc}")
        if not route_ca.strip():
            die("ROUTE_DESTINATION_CA_FILE is blank")

    storage_class = env("STORAGE_CLASS")
    if not storage_class:
        die("STORAGE_CLASS is required (RWO block; NFS is refused)")

    corpus_pvc = env("CORPUS_PVC")
    # The deploy stage never owns the one-shot Job (D3): callers pass
    # --without-ingest-job so steady-state values keep ingest.enabled=false
    # even when CORPUS_PVC is set for a later explicit ingest operation.
    # Generations mode (issue #1373) renders the generations Job instead,
    # never the ingest Job, whatever CORPUS_PVC says.
    ingest_enabled = bool(corpus_pvc) and not deploy_only and not generations_args
    try:
        sizing = ingest_resources({name: env(name) for name in SIZING_ENV_KEYS})
    except ValueError as exc:
        die(str(exc))
    ingest_block: dict = {
        "enabled": False,
        "corpusPVC": "",
        "workers": 4,
        "workSize": env("INGEST_WORK_SIZE") or "100Gi",
        "peerUrls": "",
        "reingest": False,
        "retireDocs": [],
        "authorizeFromCatalog": False,
        "contextualEnabled": False,
        "contextLlmBaseUrl": "",
        "contextLlmModel": "",
        "collectionPolicy": {"shardNumber": 6, "replicationFactor": 3, "writeConsistencyFactor": 2},
        "resources": sizing,
    }
    if ingest_enabled:
        try:
            require_in_place_retired(env("INGEST_ALIAS_PUBLISH"))
        except ValueError as exc:
            die(str(exc))
        qdrant_policy = {
            "shardNumber": positive_int("QDRANT_SHARD_NUMBER", env("QDRANT_SHARD_NUMBER")),
            "replicationFactor": positive_int(
                "QDRANT_REPLICATION_FACTOR", env("QDRANT_REPLICATION_FACTOR")
            ),
            "writeConsistencyFactor": positive_int(
                "QDRANT_WRITE_CONSISTENCY_FACTOR", env("QDRANT_WRITE_CONSISTENCY_FACTOR")
            ),
        }
        retire_docs = split_retire(env("INGEST_RETIRE_DOCS"))
        authorize_from_catalog = strict_bool(
            "INGEST_AUTHORIZE_FROM_CATALOG", env("INGEST_AUTHORIZE_FROM_CATALOG"), False
        )
        if authorize_from_catalog and not retire_docs:
            # The catalog authority only extends an explicit removal (#1005).
            die("INGEST_AUTHORIZE_FROM_CATALOG requires INGEST_RETIRE_DOCS")
        ingest_block = {
            "enabled": True,
            "workSize": env("INGEST_WORK_SIZE") or "100Gi",
            "corpusPVC": corpus_pvc,
            "workers": positive_int("INGEST_WORKERS", env("INGEST_WORKERS") or "4"),
            "reingest": strict_bool("INGEST_REINGEST", env("INGEST_REINGEST"), False),
            "retireDocs": retire_docs,
            "authorizeFromCatalog": authorize_from_catalog,
            "contextualEnabled": strict_bool(
                "CONTEXTUAL_EMBED_ENABLED", env("CONTEXTUAL_EMBED_ENABLED"), False
            ),
            "contextLlmBaseUrl": env("CONTEXT_LLM_BASE_URL"),
            "contextLlmModel": env("CONTEXT_LLM_MODEL"),
            "collectionPolicy": qdrant_policy,
            "peerUrls": env("QDRANT_PEER_URLS"),
            "resources": sizing,
            # Dense embed request bounds (#1406); unset keeps the Settings defaults.
            **ingest_overrides(model_config),
        }

    if generations_args:
        # The listing needs every direct peer and the selected policy, as the
        # publication gate does; no corpus, no publication flags.
        ingest_block["collectionPolicy"] = {
            "shardNumber": positive_int("QDRANT_SHARD_NUMBER", env("QDRANT_SHARD_NUMBER")),
            "replicationFactor": positive_int(
                "QDRANT_REPLICATION_FACTOR", env("QDRANT_REPLICATION_FACTOR")
            ),
            "writeConsistencyFactor": positive_int(
                "QDRANT_WRITE_CONSISTENCY_FACTOR", env("QDRANT_WRITE_CONSISTENCY_FACTOR")
            ),
        }
        ingest_block["peerUrls"] = env("QDRANT_PEER_URLS")
        ingest_block["generations"] = {"args": list(generations_args)}
        # The generations module opens its Qdrant client with the ingest
        # timeout (#1413); it never embeds, so the EMBED_* ingest keys stay out.
        timeout = ingest_overrides(model_config).get("qdrantIngestTimeoutSeconds")
        if timeout is not None:
            ingest_block["qdrantIngestTimeoutSeconds"] = timeout

    reasoning_model = env("LLM_MODEL_REASONING")
    reasoning_base = env("LLM_BASE_URL") if reasoning_model else ""

    try:
        # Site sizing keys AGENT_* (#1348): unset keeps the chart default; the
        # oauth-proxy sidecar keeps its own fixed template resources.
        agent_sizing = agent_resources({name: env(name) for name in SIZING_ENV_KEYS})
    except ValueError as exc:
        die(str(exc))
    resources: dict = {"agent": agent_sizing}
    if feedback:
        # Protected defaults (D8: unmeasured, 10Gi included); not operator keys.
        resources["feedback"] = {
            "requests": {"cpu": "50m", "memory": "64Mi"},
            "limits": {"cpu": "250m", "memory": "256Mi"},
        }

    # OpenObserve and otelcol (ADR-0006, #956) are the only trace/metrics
    # backend: present only for the bundled backend (tracing on, empty endpoint); a set
    # endpoint is the external-collector escape hatch and renders neither. Like every other
    # chart image they carry repository and tag only; the pinned digests live in
    # images.txt and are enforced at pack/load and by the pod-image check.
    optional_images = {}
    if tracing_enabled and not otel_endpoint:
        optional_images["openobserve"] = {
            "repository": f"{internal_registry}/openobserve/openobserve",
            "tag": "v1.1.2",
            "pullPolicy": "IfNotPresent",
        }
        # The collector scrapes /metrics: the chart renders it only with
        # metrics on (metrics.collector.enabled stays null and follows it).
        if metrics_enabled:
            optional_images["otelcol"] = {
                "repository": f"{internal_registry}/otel/opentelemetry-collector-contrib",
                "tag": "0.160.0",
                "pullPolicy": "IfNotPresent",
            }

    if openwebui:
        # Same tag-plus-images.txt pin rule as the other third-party images;
        # the verified registry digest when deploy checked it (#272).
        optional_images["openwebui"] = {
            "repository": f"{internal_registry}/qdrant-pdf-rag-openwebui",
            "tag": "v0.13.4-slim",
            "pullPolicy": "IfNotPresent",
            **image_digest("OPENWEBUI"),
        }
        # ADR-0007 E1: the allow-list proxy sidecar of the same pod.
        optional_images["openwebuiProxy"] = {
            "repository": f"{internal_registry}/nginxinc/nginx-unprivileged",
            "tag": "1.30.6-alpine",
            "pullPolicy": "IfNotPresent",
            **image_digest("OPENWEBUI_PROXY"),
        }

    # Plain Kubernetes (Kind) has no SCC to assign a UID, and the OpenObserve
    # image runs as root: an operator may pin one non-root id for the bundled
    # backend. Unset keeps the restricted-v2 platform-assigned identity.
    oo_values = {}
    run_as_id = env("OPENOBSERVE_RUN_AS_ID")
    if run_as_id:
        if not (tracing_enabled and not otel_endpoint):
            die("OPENOBSERVE_RUN_AS_ID requires the bundled OpenObserve (tracing on, empty OTEL_EXPORTER_OTLP_ENDPOINT)")
        uid = positive_int("OPENOBSERVE_RUN_AS_ID", run_as_id)
        if uid > 65535:
            die(f"OPENOBSERVE_RUN_AS_ID must be at most 65535 (got {run_as_id!r})")
        oo_values = {"openobserve": {"runAsId": uid}}

    return {
        **oo_values,
        "replicaCount": 3,  # rag-agent replicas (#1348, 2026-11-22); no operator key
        "images": {
            **optional_images,
            "agent": {
                "repository": f"{internal_registry}/qdrant-pdf-rag-agent",
                "tag": image_sha,
                "pullPolicy": "IfNotPresent",
                **image_digest("AGENT"),
            },
            "ingest": {
                "repository": f"{internal_registry}/qdrant-pdf-rag-ingest",
                "tag": image_sha,
                "pullPolicy": "IfNotPresent",
                **image_digest("INGEST"),
            },
            "oauthProxy": {
                "repository": f"{internal_registry}/openshift4/ose-oauth-proxy",
                "tag": "v4.14",
                "pullPolicy": "IfNotPresent",
                **image_digest("OAUTH_PROXY"),
            },
        },
        "qdrantRelease": qdrant_release,
        **request_overrides(model_config),
        "models": {
            "embedding": {
                "baseUrl": embed_base,
                "model": env("EMBED_MODEL"),
                "revision": env("EMBED_MODEL_REVISION"),
                "dimension": dimension,
                # One input bound for the agent and the ingest Job (#1413).
                **embedding_overrides(model_config),
            },
            "reasoning": {"baseUrl": reasoning_base, "model": reasoning_model,
                          "condenseEnabled": strict_bool("CHAT_CONDENSE_ENABLED",
                                                         env("CHAT_CONDENSE_ENABLED"), False),
                          **reasoning_overrides(model_config)},
            "rerank": {
                "enabled": rerank_enabled,
                "baseUrl": env("RERANK_BASE_URL"),
                "model": env("RERANK_MODEL") or "BAAI/bge-reranker-v2-m3",
                "endpointOrder": env("RERANK_ENDPOINT_ORDER") or "score_first",
            },
        },
        "gateway": {
            "apiKeySecretName": env("GATEWAY_API_KEY_SECRET"),
            "apiKeySecretKey": env("GATEWAY_API_KEY_SECRET_KEY"),
            "caConfigMapName": env("GATEWAY_CA_CONFIGMAP"),
        },
        "tracing": {
            "enabled": tracing_enabled,
            "endpoint": otel_endpoint,
            "deploymentEnvironment": env("OTEL_DEPLOYMENT_ENVIRONMENT"),
            "serviceName": env("OTEL_SERVICE_NAME"),
        },
        "metrics": {
            "enabled": metrics_enabled,
            "serviceMonitor": {"enabled": monitor_deploy},
        },
        "ui": {"enabled": ui_enabled},
        "networkPolicy": {"enabled": policy_enabled, "allowedNamespaces": policy_namespaces},
        **({"feedback": feedback} if feedback else {}),
        # Default on in the chart: an explicit opt-out must reach the render.
        "openwebui": openwebui if openwebui else {"enabled": False},
        **({"teamTools": team_tools} if team_tools else {}),
        **({"zosRead": zos_read} if zos_read else {}),
        "route": {
            "enabled": agent_route,
            "timeoutSeconds": 300,
            "destinationCA": route_ca,
        },
        "storage": {"className": storage_class},
        "ingest": ingest_block,
        "pullSecret": {"name": env("PULL_SECRET")},
        "resources": resources,
        "_meta": {"namespace": namespace},
    }


def print_bundle_decisions() -> None:
    """Shell-safe assignments the airgap stages `eval` (common.sh
    resolve_observability): the one owner's decisions, never re-derived."""
    import shlex

    tracing, endpoint, monitor = observability()
    print(f"OTEL_TRACING_ENABLED={int(tracing)}")
    print(f"OTEL_ENDPOINT_RESOLVED={shlex.quote(endpoint)}")
    print(f"OTEL_BUNDLED={int(tracing and not endpoint)}")
    # Same condition as the chart's otelcolEnabled with metrics.collector.enabled
    # null: bundled OpenObserve and metrics on.
    print(f"OTEL_COLLECTOR={int(tracing and not endpoint and env('METRICS_ENABLED') == 'true')}")
    print(f"SERVICEMONITOR_DEPLOY={int(monitor)}")


def main(argv: list[str]) -> int:
    out = DEFAULT_OUT
    deploy_only = False
    generations_args: list[str] = []
    args = list(argv)
    try:
        require_no_retired_keys(os.environ)
    except ValueError as exc:
        die(str(exc))
    if args == ["--bundle-decisions"]:
        print_bundle_decisions()
        return 0
    while args:
        flag = args.pop(0)
        if flag == "--out" and args:
            out = args.pop(0)
        elif flag == "--without-ingest-job":
            deploy_only = True
        elif flag == "--generations-arg" and args:
            generations_args.append(args.pop(0))
        else:
            print(
                "FAIL: unknown argument: "
                f"{flag} (usage: map_values.py [--out PATH] [--without-ingest-job | --generations-arg ARG...] "
                "| --bundle-decisions)",
                file=sys.stderr,
            )
            return 1
    if deploy_only and generations_args:
        print("FAIL: --generations-arg and --without-ingest-job are exclusive", file=sys.stderr)
        return 1
    if generations_args and generations_args[0] not in ("list", "dispose-snapshots", "dispose"):
        # The module's three subcommands (issue #1373); data disposal reaches
        # the Job only through generations.sh, which stops the agent first.
        print("FAIL: the generations Job runs only list, dispose-snapshots or dispose", file=sys.stderr)
        return 1
    values = build_values(deploy_only=deploy_only, generations_args=generations_args or None)
    namespace = values.pop("_meta")["namespace"]
    header = (
        "# Generated release values (issue #448). Deployment input/evidence, "
        "not a source of truth.\n"
        "# Produced from validated operator input; airgap.env remains the owner.\n"
        f"# Namespace: {namespace}\n"
    )
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    Path(out).write_text(header + "\n".join(emit_yaml(values)) + "\n", encoding="utf-8")
    print(f"wrote {out} (namespace {namespace})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
