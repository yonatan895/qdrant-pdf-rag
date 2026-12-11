#!/usr/bin/env python3
"""Map the resolved operator environment to first-party Helm release values.

Reads the exported, already-resolved environment (common.sh owns aliases,
precedence and airgap.env loading) and the site files its keys name; it never
parses airgap.env. Emits stdlib-only deterministic YAML.
Fail-closed with "FAIL: ..." on invalid selected input; never prints secrets."""

from __future__ import annotations

import os
import re
import sys
import typing
from pathlib import Path

try:
    from scripts.airgap import tunables
    from scripts.airgap.model_config import (
        MODEL_CONFIG_KEYS,
        SIZING_ENV_KEYS,
        TOOL_RESEARCH_SOURCE_CLOSES_CALLERS,
        TOOL_RESEARCH_TOOL_SOURCES,
        JsonObject,
        agent_resources,
        embedding_overrides,
        feedback_config,
        ingest_overrides,
        ingest_resources,
        lenient_bool,
        network_policy,
        openwebui_config,
        parse_strict_bool,
        pem_certificates,
        reasoning_overrides,
        request_overrides,
        require_in_place_retired,
        require_no_retired_keys,
        require_one_follow_up_mode,
        require_research_mode_starts,
        route_timeout,
        site_eval_config,
        team_tools_config,
        tool_research_config,
        validate_model_config,
        yaml_json_string,
        zos_read_config,
    )
except ModuleNotFoundError:
    # Run as a file (python3 -I): the sibling, searched after the standard library.
    sys.path.append(str(Path(__file__).resolve().parent))
    import tunables  # type: ignore[no-redef]
    from model_config import (  # type: ignore[no-redef]  # Direct bastion-script execution.
        MODEL_CONFIG_KEYS,
        SIZING_ENV_KEYS,
        TOOL_RESEARCH_SOURCE_CLOSES_CALLERS,
        TOOL_RESEARCH_TOOL_SOURCES,
        JsonObject,
        agent_resources,
        embedding_overrides,
        feedback_config,
        ingest_overrides,
        ingest_resources,
        lenient_bool,
        network_policy,
        openwebui_config,
        parse_strict_bool,
        pem_certificates,
        reasoning_overrides,
        request_overrides,
        require_in_place_retired,
        require_no_retired_keys,
        require_one_follow_up_mode,
        require_research_mode_starts,
        route_timeout,
        site_eval_config,
        team_tools_config,
        tool_research_config,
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
    """Unset (None) follows the parent leg; an explicit value must be a boolean."""
    if raw == "":
        return None
    low = raw.lower()
    if low in ("true", "1", "yes"):
        return True
    if low in ("false", "0", "no"):
        return False
    die(f"{name} must be true/false (got {raw!r})")


def resolve_otel() -> tuple[bool, str]:
    """Effective tracing leg: unset means the bundled OpenObserve (ADR-0006), i.e.
    tracing on with an empty endpoint the chart resolves; off/none/false/0 disables."""
    raw = env("OTEL_EXPORTER_OTLP_ENDPOINT")
    if raw == "":
        return True, ""
    if raw.lower() in ("off", "none", "false", "0"):
        return False, ""
    if raw.startswith(("http://", "https://")):
        return True, raw
    die(f"OTEL_EXPORTER_OTLP_ENDPOINT must be http(s) or off/none/false/0, got {raw!r}")


def observability() -> tuple[bool, str, bool]:
    """The one owner of (tracing, endpoint, deploy ServiceMonitor): the shell stages
    `eval` it (--bundle-decisions) and the chart gets the effective booleans, never
    a default to re-derive. A monitor for a disabled leg fails before any render."""
    tracing, endpoint = resolve_otel()
    metrics = env("METRICS_ENABLED") == "true"
    monitor = optional_bool("SERVICEMONITOR_ENABLED", env("SERVICEMONITOR_ENABLED"))
    if monitor and not metrics:
        die(
            "SERVICEMONITOR_ENABLED=true requires METRICS_ENABLED=true: refusing to "
            "monitor a disabled endpoint"
        )
    # ADR-0012 D3(c) amendment: with z/OS reads on no monitoring namespace reaches
    # the agent port, so no ServiceMonitor is deployed; metrics stay on.
    zos_reads = strict_bool("ZOS_READ_ENABLED", env("ZOS_READ_ENABLED"), False)
    # The same caller paths are closed while tool research lists a tool of a source that closes
    # them, a gateway's (ADR-0017 D4); a name outside the table is refused by the mapper.
    listed = {item.strip() for item in re.split(r"[,\n]", env("TOOL_RESEARCH_TOOLS"))}
    gateway_reads = strict_bool("TOOL_RESEARCH_ENABLED", env("TOOL_RESEARCH_ENABLED"), False) and any(
        TOOL_RESEARCH_SOURCE_CLOSES_CALLERS.get(source, True)
        for source in (TOOL_RESEARCH_TOOL_SOURCES.get(name) for name in listed) if source is not None)
    return (
        tracing,
        endpoint,
        (metrics if monitor is None else monitor) and not zos_reads and not gateway_reads,
    )


def split_retire(raw: str) -> list[str]:
    """Mirror the INGEST_RETIRE_DOCS splitting in ingest.sh (shapes stay shell-owned)."""
    entries: list[str] = []
    for chunk in re.split(r"[,\n]", raw):
        entry = chunk.strip(" \t")
        if entry:
            entries.append(entry)
    return entries


def refuse_retired_values(values: dict) -> None:
    """ADR-0018: no release value may select the retired console Route or its sidecar
    (a patched mapper or a values overlay merged into this output). One fixed message."""
    if "enabled" in (values.get("route") or {}) or "oauthProxy" in (values.get("images") or {}):
        die("the release values set a retired chart value (route.enabled, images.oauthProxy.repository, "
            "images.oauthProxy.tag, images.oauthProxy.pullPolicy or images.oauthProxy.digest); no Route "
            "reaches the agent (ADR-0018): remove it")


def refuse_retired_ui_value(values: dict) -> None:
    """ADR-0018: no release value may select the removed operator console (a patched mapper
    or a values overlay merged into this output). One fixed message."""
    if "ui" in values:
        die("the release values set the retired chart value ui.enabled; the operator console was "
            "removed (ADR-0018): remove it")


def image_digest(role: str) -> dict:
    """Verified manifest digest exported as IMAGE_DIGEST_<ROLE> by the deploy/ingest
    identity check. Unset keeps the tag-only reference; a malformed value fails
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
                # Operator JSON: arbitrary keys and strings, so one JSON flow
                # mapping, never block keys built from its text.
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

    try:
        policy_enabled, policy_namespaces = network_policy(os.environ)
    except ValueError as exc:
        die(str(exc))

    try:
        feedback = feedback_config(os.environ)
    except ValueError as exc:
        die(str(exc))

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

    # ADR-0015 Splunk gateway, default off; the owner also reads the site config and CA files.
    try:
        team_tools = team_tools_config(os.environ)
    except ValueError as exc:
        die(str(exc))

    # ADR-0012 z/OS reads, default off; the owner also holds the ADR's deploy refusals.
    try:
        zos_read = zos_read_config(os.environ)
    except ValueError as exc:
        die(str(exc))

    # ADR-0017 tool-directed research, default off; after the z/OS owner, whose guards it needs.
    try:
        tool_research = tool_research_config(os.environ)
    except ValueError as exc:
        die(str(exc))

    # Scheduled site evaluation, default off: only the keys the operator set, so an unset
    # key renders nothing; a refused value stops here, before any change.
    try:
        site_eval = site_eval_config(os.environ)
    except ValueError as exc:
        die(str(exc))
    if site_eval and not deploy_only:
        # The arms reach only the CronJob, which the ingest and generations renders never hold:
        # their values carry none, so a value preflight would refuse cannot stop either step.
        site_eval.pop("arms", None)
        site_eval = site_eval or None

    # Site tunables (tunables.py): per pod, only the keys the operator set. A refused value
    # stops here in every mode; the generations Job reads none of them, so its values carry none.
    try:
        tunable_values = tunables.overrides(os.environ)
    except ValueError as exc:
        die(str(exc))
    if generations_args:
        tunable_values = {}

    # ADR-0013 research mode: a stage budget the agent would refuse to start with, against the
    # request deadline, stops here too. After the tunables, whose own refusal comes first.
    try:
        require_research_mode_starts(os.environ)
    except ValueError as exc:
        die(str(exc))

    # The Open WebUI Route's timeout: ROUTE_TIMEOUT_S, else 300 (request_overrides holds the
    # deadline below it; this call refuses a tool-research deadline that is not).
    try:
        route_timeout_s = route_timeout(os.environ)
    except ValueError as exc:
        die(str(exc))

    route_ca = ""
    # The namespace service CA is the destination CA of the Open WebUI reencrypt Route.
    if openwebui:
        ca_file = env("ROUTE_DESTINATION_CA_FILE")
        if not ca_file:
            die(
                "Open WebUI (on by default; opt out with OPENWEBUI_ENABLED=false) needs ROUTE_DESTINATION_CA_FILE "
                "pointing at the namespace service-CA bundle (Route rendering; "
                "a dry-run without Open WebUI needs no CA)"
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
    # Deploy passes --without-ingest-job so steady-state values keep ingest off even
    # with CORPUS_PVC set; generations mode never renders the ingest Job either.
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
            # The catalog authority only extends an explicit removal.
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
            # Unset embed request bounds keep the Settings defaults.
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
        # timeout; it never embeds, so the EMBED_* ingest keys stay out.
        timeout = ingest_overrides(model_config).get("qdrantIngestTimeoutSeconds")
        if timeout is not None:
            ingest_block["qdrantIngestTimeoutSeconds"] = timeout

    reasoning_model = env("LLM_MODEL_REASONING")
    reasoning_base = env("LLM_BASE_URL") if reasoning_model else ""

    try:
        # Site sizing keys AGENT_*: unset keeps the chart default.
        agent_sizing = agent_resources({name: env(name) for name in SIZING_ENV_KEYS})
    except ValueError as exc:
        die(str(exc))
    resources: dict = {"agent": agent_sizing}
    if feedback:
        # Protected unmeasured defaults, not operator keys.
        resources["feedback"] = {
            "requests": {"cpu": "50m", "memory": "64Mi"},
            "limits": {"cpu": "250m", "memory": "256Mi"},
        }

    # Bundled backend only (ADR-0006); a set endpoint is the external-collector escape
    # hatch. Tag only: pinned digests live in images.txt, enforced at pack/load and pod-image check.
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
        # Tag plus images.txt pin, and the verified registry digest when deploy checked it.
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

    # Kind has no SCC to assign a UID and the OpenObserve image runs as root, so an
    # operator may pin one non-root id; unset keeps the restricted-v2 assigned identity.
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
        "replicaCount": 3,  # rag-agent replicas; no operator key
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
        },
        "qdrantRelease": qdrant_release,
        **request_overrides(model_config),
        "models": {
            "embedding": {
                "baseUrl": embed_base,
                "model": env("EMBED_MODEL"),
                "revision": env("EMBED_MODEL_REVISION"),
                "dimension": dimension,
                # One input bound for the agent and the ingest Job.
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
        "networkPolicy": {"enabled": policy_enabled, "allowedNamespaces": policy_namespaces},
        **({"feedback": feedback} if feedback else {}),
        # Default on in the chart: an explicit opt-out must reach the render.
        "openwebui": openwebui if openwebui else {"enabled": False},
        **({"teamTools": team_tools} if team_tools else {}),
        **({"zosRead": zos_read} if zos_read else {}),
        **({"toolResearch": tool_research} if tool_research else {}),
        **({"siteEval": site_eval} if site_eval else {}),
        **({"tunables": tunable_values} if tunable_values else {}),
        "route": {
            "timeoutSeconds": route_timeout_s,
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
        # Data disposal reaches the Job only through generations.sh, which stops the agent first.
        print("FAIL: the generations Job runs only list, dispose-snapshots or dispose", file=sys.stderr)
        return 1
    values = build_values(deploy_only=deploy_only, generations_args=generations_args or None)
    refuse_retired_values(values)
    refuse_retired_ui_value(values)
    namespace = values.pop("_meta")["namespace"]
    header = (
        "# Generated release values. Deployment input/evidence, "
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
