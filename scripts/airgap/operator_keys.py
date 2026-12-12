#!/usr/bin/env python3
"""Single-source registry of air-gap operator configuration keys.

Strictly stdlib-only (`python3 -I`-safe): runs on the air-gap bastion without
third-party packages or `mainframe_rag` imports.

Owns the canonical key metadata for every operator key and generates/checks:
- `OPERATOR_ENV_KEYS` in `scripts/airgap/common.sh`
- `TASK_OP_KEYS` and `TASK_<KEY>` bridge lines in `taskfiles/airgap.yml`
- key coverage and section headers in `airgap.env.example`
- key coverage in `tests/fixtures/extension-surface.json`

This file stays the one registry of operator keys; scripts/airgap/tunables.py is where a
new tunable is declared, and each declaration becomes an entry of this one registry
(OPERATOR_KEYS below). `--write` rewrites what a tunable entry generates: the key list in
common.sh, the airgap.env.example block and the chart schema subtree. The Task bridge
does not carry tunables, so `--write` never touches taskfiles/.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

try:
    from scripts.airgap import model_config as _model_config
    from scripts.airgap import tunables as _tunables
    from scripts.airgap.model_config import RETIRED_KEYS
except ModuleNotFoundError:
    # Run as a file (`python3 -I`): search sibling after stdlib.
    sys.path.append(str(Path(__file__).resolve().parent))
    import model_config as _model_config  # type: ignore[no-redef]
    import tunables as _tunables  # type: ignore[no-redef]
    from model_config import RETIRED_KEYS  # type: ignore[no-redef]

# The preflight bounds tables (model_config) that must carry the registry range.
PREFLIGHT_BOUNDS_TABLES = (
    "REASONING_INTEGER_FIELDS", "REQUEST_INTEGER_FIELDS", "INGEST_INTEGER_FIELDS",
    "INGEST_SECONDS_FIELDS", "EMBEDDING_INTEGER_FIELDS", "SITE_EVAL_INTEGER_FIELDS",
    "SITE_EVAL_SECONDS_FIELDS",
)

KeyType = Literal["bool", "int", "float", "enum", "str", "path", "secret-ref"]
KEY_TYPES: tuple[KeyType, ...] = ("bool", "int", "float", "enum", "str", "path", "secret-ref")

VALID_SURFACES: frozenset[str] = frozenset({
    "shell_snapshot",  # scripts/airgap/common.sh OPERATOR_ENV_KEYS
    "task_bridge",     # taskfiles/airgap.yml TASK_OP_KEYS + TASK_<KEY>
    "example",         # airgap.env.example
    "preflight",       # scripts/airgap/validate.sh / common.sh / model_config.py / stage scripts
    "mapper",          # scripts/airgap/map_values.py (with helm_path)
    "chart_env",       # charts/mainframe-rag/templates/*.yaml (with chart_env var names)
    "qdrant_helm",     # charts/qdrant-*.tgz --set-string in deploy.sh / model_config.py --qdrant-sizing
    "tunable",         # scripts/airgap/tunables.py: refusal, chart values, schema and pod env from the entry
})

# Plaintext gateway keys refused in airgap.env.
FORBIDDEN_ENV_FILE_KEYS: tuple[str, ...] = (
    "LLM_API_KEY",
    "EMBED_API_KEY",
    "RERANK_API_KEY",
    "CONTEXT_LLM_API_KEY",
)

# Honored from the caller's process environment only, never from airgap.env.
PROCESS_ENV_ONLY_KEYS: tuple[str, ...] = (
    "CI_REHEARSAL",
    "AIRGAP_UNVERIFIED_CHECKOUT",
    "GAP_PROMOTE_IDENTITY",
    "GAP_REHEARSAL_INSTALLED_WORKSPACE",
    "GAP_REHEARSAL_KUBE_CONTEXT",
)


def ci_only_example_keys(root: Path) -> tuple[str, ...]:
    """GitLab CI/CD variable names shown indented in `airgap.env.example` prose
    ('not from this file') and never consumed by scripts/airgap/."""
    example = root / "airgap.env.example"
    if not example.is_file():
        return ()
    return tuple(sorted(set(re.findall(r"(?m)^#[ \t]{2,}(CI_[A-Z0-9_]+)=", example.read_text(encoding="utf-8")))))


@dataclass(frozen=True)
class OperatorKey:
    name: str
    section: str
    key_type: KeyType
    default: str | int | float | bool | None
    description: str
    surfaces: frozenset[str]
    helm_path: str | None = None
    chart_env: tuple[str, ...] = ()
    min_value: int | float | None = None
    max_value: int | float | None = None
    allowed_values: tuple[str, ...] = ()
    required: bool = False
    deprecated: str | None = None
    ci_rehearsal_only: bool = False
    sensitive: bool = False


_BASE = frozenset({"shell_snapshot", "task_bridge"})
_EX = _BASE | frozenset({"example"})
_EX_PRE = _EX | frozenset({"preflight"})
_EX_MAP = _EX_PRE | frozenset({"mapper"})
_EX_CHART = _EX_MAP | frozenset({"chart_env"})
_EX_QDRANT = _EX_PRE | frozenset({"qdrant_helm"})

_SEC_REGISTRY = "Internal registry (push from air-gap, pulled in-cluster)"
_SEC_ANCHORS = "Release trust anchors (docs/deploy.md section 4)"
_SEC_CLUSTER = "Target namespace / cluster"
_SEC_IMAGES = "Images (pack side pins these; see images.txt for the Qdrant pin)"
_SEC_INFERENCE = "Platform inference through LiteLLM (this repo does not host models)"
_SEC_RERANK = "Optional cross-encoder reranker (default off)"
_SEC_GW_KEY = "Gateway API key (LiteLLM, all model legs)"
_SEC_CONTEXT = "Optional ingest: contextual retrieval prefixes (default off)"
_SEC_TRACING = "Tracing (ON by default)"
_SEC_CHAT = "Chat and retrieval behavior"
_SEC_METRICS = "Optional metrics (default off)"
_SEC_NETPOL = "Agent ingress NetworkPolicy (default ON)"
_SEC_FEEDBACK = "Answer-feedback service (ADR-0005, default OFF)"
_SEC_OWUI = "Open WebUI docs front end (ADR-0007, default ON)"
_SEC_TEAM = "Team tools: Splunk gateway (ADR-0015)"
_SEC_TEAM_GITLAB = "Team tools: GitLab gateway (ADR-0014)"
_SEC_ZOS = "Read-only z/OS dataset reads for the Docs chat (pilot; ADR-0012, default OFF)"
_SEC_TOOL_RESEARCH = "Tool-directed research for the Docs chat (ADR-0017, default OFF)"
_SEC_SITE_EVAL = "Scheduled site evaluation (default OFF)"
_SEC_INGEST = "Optional ingest (sh scripts/tools/run-task.sh airgap:ingest)"
_SEC_POLICY = "Collection distribution policy"
_SEC_FORBID = "Forbid list (scripts refuse these)"
_SEC_GW_CA = "Gateway TLS trust bundle"
_SEC_CLI = "CLI / stage controls"
_SEC_PACK = "Bundle packing and transfer"
_SEC_SMOKE = "Smoke and trace verification"

SECTIONS: tuple[str, ...] = (
    _SEC_REGISTRY,
    _SEC_ANCHORS,
    _SEC_CLUSTER,
    _SEC_IMAGES,
    _SEC_INFERENCE,
    _SEC_RERANK,
    _SEC_GW_KEY,
    _SEC_CONTEXT,
    _SEC_TRACING,
    _SEC_CHAT,
    _SEC_METRICS,
    _SEC_NETPOL,
    _SEC_FEEDBACK,
    _SEC_OWUI,
    _SEC_TEAM,
    _SEC_TEAM_GITLAB,
    _SEC_ZOS,
    _SEC_TOOL_RESEARCH,
    _SEC_SITE_EVAL,
    _SEC_INGEST,
    _SEC_POLICY,
    _SEC_FORBID,
    _SEC_GW_CA,
    _SEC_CLI,
    _SEC_PACK,
    _SEC_SMOKE,
    _tunables.SECTION,
)

OPERATOR_KEYS: tuple[OperatorKey, ...] = (
    # --- Internal registry ---
    OperatorKey(
        "INTERNAL_REGISTRY", _SEC_REGISTRY, "str", None,
        "Internal container registry host[/path] pushed by load and pulled in-cluster.",
        _EX_MAP | frozenset({"qdrant_helm"}),
        helm_path="images.agent.repository", required=True,
    ),
    OperatorKey(
        "SKOPEO_ARGS", _SEC_REGISTRY, "str", "",
        "Optional extra skopeo flags (e.g. --dest-cert-dir, --dest-authfile, --tmpdir).",
        _EX_PRE,
    ),
    OperatorKey(
        "INSECURE_REGISTRY", _SEC_REGISTRY, "bool", False,
        "Allow insecure TLS on skopeo copy (--src/dest-tls-verify=false).",
        _EX_PRE,
    ),

    # --- Release trust anchors ---
    OperatorKey(
        "SNEAKERNET_TRUSTED_PUB", _SEC_ANCHORS, "path", "",
        "Plain public-key file outside checkout/bundle verifying upstream release bundles.",
        _EX_PRE,
    ),
    OperatorKey(
        "SNEAKERNET_GAP_TRUSTED_PUB", _SEC_ANCHORS, "path", "",
        "Plain public-key file outside checkout/bundle verifying gap release bundles.",
        _EX_PRE,
    ),

    # --- Target namespace / cluster ---
    OperatorKey(
        "NAMESPACE", _SEC_CLUSTER, "str", "mainframe-rag",
        "Target OpenShift/Kubernetes namespace (DNS-1123 label, max 63 chars).",
        _EX_PRE, required=True,
    ),
    OperatorKey(
        "QDRANT_RELEASE", _SEC_CLUSTER, "str", "qdrant",
        "Qdrant Helm release name, Service name, and apikey Secret prefix.",
        _EX_MAP, helm_path="qdrantRelease",
    ),
    OperatorKey(
        "STORAGE_CLASS", _SEC_CLUSTER, "str", None,
        "RWO block StorageClass for Qdrant, OpenObserve, ingest-work, feedback and Open WebUI (NFS refused).",
        _EX_MAP | frozenset({"qdrant_helm"}),
        helm_path="storage.className", required=True,
    ),
    OperatorKey(
        "SNAPSHOT_STORAGE_CLASS", _SEC_CLUSTER, "str", "",
        "Optional RWO block StorageClass for Qdrant snapshots (defaults to STORAGE_CLASS; NFS refused).",
        _EX_QDRANT,
    ),
    OperatorKey(
        "PULL_SECRET", _SEC_CLUSTER, "secret-ref", "",
        "Optional Kubernetes imagePullSecret name if the namespace cannot pull anonymously.",
        _EX_MAP | frozenset({"qdrant_helm"}), helm_path="pullSecret.name",
    ),
    OperatorKey(
        "QDRANT_EXTRA_VALUES", _SEC_CLUSTER, "path", "",
        "CI-rehearsal-only extra Helm -f values file for Qdrant (requires CI_REHEARSAL=1).",
        _EX_PRE, ci_rehearsal_only=True,
    ),
    OperatorKey(
        "QDRANT_STORAGE_SIZE", _SEC_CLUSTER, "str", "",
        "Rehearsal shorthand overriding both Qdrant data and snapshot PVC sizes (empty = 500Gi).",
        _EX_QDRANT,
    ),
    OperatorKey(
        "QDRANT_DATA_SIZE", _SEC_CLUSTER, "str", "500Gi",
        "Site sizing override for Qdrant data PVC (Ki/Mi/Gi/Ti; immutable after StatefulSet creation).",
        _EX_QDRANT,
    ),
    OperatorKey(
        "QDRANT_SNAPSHOT_SIZE", _SEC_CLUSTER, "str", "500Gi",
        "Site sizing override for Qdrant snapshot PVC (Ki/Mi/Gi/Ti; immutable after StatefulSet creation).",
        _EX_QDRANT,
    ),
    OperatorKey(
        "QDRANT_CPU_REQUEST", _SEC_CLUSTER, "str", "4",
        "Site sizing override for Qdrant container CPU request.",
        _EX_QDRANT,
    ),
    OperatorKey(
        "QDRANT_MEMORY_REQUEST", _SEC_CLUSTER, "str", "16Gi",
        "Site sizing override for Qdrant container memory request.",
        _EX_QDRANT,
    ),
    OperatorKey(
        "QDRANT_CPU_LIMIT", _SEC_CLUSTER, "str", "8",
        "Site sizing override for Qdrant container CPU limit (must be >= request).",
        _EX_QDRANT,
    ),
    OperatorKey(
        "QDRANT_MEMORY_LIMIT", _SEC_CLUSTER, "str", "32Gi",
        "Site sizing override for Qdrant container memory limit (must be >= request).",
        _EX_QDRANT,
    ),
    OperatorKey(
        "INGEST_CPU_REQUEST", _SEC_CLUSTER, "str", "4",
        "Site sizing override for ingest Job CPU request.",
        _EX_MAP, helm_path="ingest.resources.requests.cpu",
    ),
    OperatorKey(
        "INGEST_MEMORY_REQUEST", _SEC_CLUSTER, "str", "8Gi",
        "Site sizing override for ingest Job memory request.",
        _EX_MAP, helm_path="ingest.resources.requests.memory",
    ),
    OperatorKey(
        "INGEST_CPU_LIMIT", _SEC_CLUSTER, "str", "16",
        "Site sizing override for ingest Job CPU limit (must be >= request).",
        _EX_MAP, helm_path="ingest.resources.limits.cpu",
    ),
    OperatorKey(
        "INGEST_MEMORY_LIMIT", _SEC_CLUSTER, "str", "32Gi",
        "Site sizing override for ingest Job memory limit (must be >= request).",
        _EX_MAP, helm_path="ingest.resources.limits.memory",
    ),
    OperatorKey(
        "AGENT_CPU_REQUEST", _SEC_CLUSTER, "str", "250m",
        "Site sizing override for the agent container CPU request.",
        _EX_MAP, helm_path="resources.agent.requests.cpu",
    ),
    OperatorKey(
        "AGENT_MEMORY_REQUEST", _SEC_CLUSTER, "str", "512Mi",
        "Site sizing override for the agent container memory request.",
        _EX_MAP, helm_path="resources.agent.requests.memory",
    ),
    OperatorKey(
        "AGENT_CPU_LIMIT", _SEC_CLUSTER, "str", "2",
        "Site sizing override for the agent container CPU limit (must be >= request).",
        _EX_MAP, helm_path="resources.agent.limits.cpu",
    ),
    OperatorKey(
        "AGENT_MEMORY_LIMIT", _SEC_CLUSTER, "str", "2Gi",
        "Site sizing override for the agent container memory limit (must be >= request).",
        _EX_MAP, helm_path="resources.agent.limits.memory",
    ),

    # --- Images ---
    OperatorKey(
        "IMAGE_SHA", _SEC_IMAGES, "str", "",
        "Full 40-hex packed git SHA used as agent/ingest image tag (defaults to git rev-parse HEAD).",
        _EX_CHART, helm_path="images.agent.tag", chart_env=("IMAGE_SHA",),
    ),
    OperatorKey(
        "QDRANT_IMAGE", _SEC_IMAGES, "str", "docker.io/qdrant/qdrant:v1.19.2-unprivileged",
        "Pinned unprivileged Qdrant image reference (must match images.txt).",
        _EX_QDRANT,
    ),
    OperatorKey(
        "QDRANT_TAG", _SEC_IMAGES, "str", "",
        "Optional Qdrant chart image tag override (rehearsal only; empty derives from QDRANT_IMAGE).",
        _EX_QDRANT,
    ),

    # --- Platform inference through LiteLLM ---
    OperatorKey(
        "GATEWAY_BASE_URL", _SEC_INFERENCE, "str", "",
        "Shared LiteLLM/vLLM OpenAI-compatible API base URL ending in /v1.",
        _EX_PRE,
    ),
    OperatorKey(
        "EMBED_BASE_URL", _SEC_INFERENCE, "str", "",
        "Embedding endpoint base URL (defaults to GATEWAY_BASE_URL).",
        _EX_CHART, helm_path="models.embedding.baseUrl", chart_env=("EMBED_BASE_URL",),
    ),
    OperatorKey(
        "EMBED_MODEL", _SEC_INFERENCE, "str", None,
        "Platform embedding model alias served at EMBED_BASE_URL.",
        _EX_CHART, helm_path="models.embedding.model", chart_env=("EMBED_MODEL",), required=True,
    ),
    OperatorKey(
        "DENSE_DIM", _SEC_INFERENCE, "int", None,
        "Dense embedding vector dimension matching EMBED_MODEL output.",
        _EX_CHART, helm_path="models.embedding.dimension", chart_env=("DENSE_DIM",),
        min_value=1, required=True,
    ),
    OperatorKey(
        "EMBED_MODEL_REVISION", _SEC_INFERENCE, "str", None,
        "Non-blank immutable embedding model/config revision attesting deployed weights.",
        _EX_CHART, helm_path="models.embedding.revision", chart_env=("EMBED_MODEL_REVISION",), required=True,
    ),
    OperatorKey(
        "EMBED_MAX_INPUT_CHARS", _SEC_INFERENCE, "int", 0,
        "Largest dense embed input in characters, refused before the call by the agent and ingest (1000..1000000; unset = unbounded).",
        _EX_CHART, helm_path="models.embedding.maxInputChars",
        chart_env=("EMBED_MAX_INPUT_CHARS",), min_value=1000, max_value=1000000,
    ),
    OperatorKey(
        "LLM_BASE_URL", _SEC_INFERENCE, "str", "",
        "Reasoning LLM endpoint base URL (defaults to GATEWAY_BASE_URL).",
        _EX_CHART, helm_path="models.reasoning.baseUrl", chart_env=("LLM_BASE_URL",),
    ),
    OperatorKey(
        "LLM_MODEL_REASONING", _SEC_INFERENCE, "str", "",
        "Designated reasoning model alias (empty keeps answers/chat disabled).",
        _EX_CHART, helm_path="models.reasoning.model", chart_env=("LLM_MODEL_REASONING",),
    ),
    OperatorKey(
        "GATEWAY_PROBE_MAX_TOKENS", _SEC_INFERENCE, "int", 16,
        "Max tokens used by pipeline.sh gateway readiness probe (1..4096).",
        _EX_PRE, min_value=1, max_value=4096,
    ),
    OperatorKey(
        "LLM_MAX_MODEL_LEN", _SEC_INFERENCE, "int", 262144,
        "Served reasoning model context window in tokens (512..1048576).",
        _EX_CHART, helm_path="models.reasoning.maxModelLen", chart_env=("LLM_MAX_MODEL_LEN",),
        min_value=512, max_value=1048576,
    ),
    OperatorKey(
        "LLM_RESERVED_OUTPUT_TOKENS", _SEC_INFERENCE, "int", 2560,
        "Output token budget reserved for final answers (128..65536).",
        _EX_CHART, helm_path="models.reasoning.reservedOutputTokens",
        chart_env=("LLM_RESERVED_OUTPUT_TOKENS",), min_value=128, max_value=65536,
    ),
    OperatorKey(
        "LLM_THINKING_RESERVE_TOKENS_SIMPLE", _SEC_INFERENCE, "int", 8192,
        "Thinking-token reserve for simple prompts (0..65536).",
        _EX_CHART, helm_path="models.reasoning.thinkingReserveTokensSimple",
        chart_env=("LLM_THINKING_RESERVE_TOKENS_SIMPLE",), min_value=0, max_value=65536,
    ),
    OperatorKey(
        "LLM_THINKING_RESERVE_TOKENS_COMPLEX", _SEC_INFERENCE, "int", 8192,
        "Thinking-token reserve for complex prompts (0..65536).",
        _EX_CHART, helm_path="models.reasoning.thinkingReserveTokensComplex",
        chart_env=("LLM_THINKING_RESERVE_TOKENS_COMPLEX",), min_value=0, max_value=65536,
    ),
    OperatorKey(
        "LLM_REASONING_EFFORT_SIMPLE", _SEC_INFERENCE, "enum", "medium",
        "Reasoning effort for simple prompts (must be listed in LLM_REASONING_EFFORTS).",
        _EX_CHART, helm_path="models.reasoning.reasoningEffortSimple",
        chart_env=("LLM_REASONING_EFFORT_SIMPLE",), allowed_values=("low", "medium", "high", "xhigh"),
    ),
    OperatorKey(
        "LLM_REASONING_EFFORT_COMPLEX", _SEC_INFERENCE, "enum", "medium",
        "Reasoning effort for complex prompts (must be listed in LLM_REASONING_EFFORTS).",
        _EX_CHART, helm_path="models.reasoning.reasoningEffortComplex",
        chart_env=("LLM_REASONING_EFFORT_COMPLEX",), allowed_values=("low", "medium", "high", "xhigh"),
    ),
    OperatorKey(
        "LLM_REASONING_EFFORTS", _SEC_INFERENCE, "str", "low,medium,xhigh",
        "Comma-separated ascending subset of low/medium/high/xhigh accepted by the served template.",
        _EX_CHART, helm_path="models.reasoning.reasoningEfforts",
        chart_env=("LLM_REASONING_EFFORTS",),
    ),
    OperatorKey(
        "LLM_STREAM", _SEC_INFERENCE, "bool", False,
        "Enable streaming responses from the reasoning LLM.",
        _EX_CHART, helm_path="models.reasoning.stream", chart_env=("LLM_STREAM",),
    ),
    OperatorKey(
        "LLM_EXTRA_BODY", _SEC_INFERENCE, "str", "",
        "Optional JSON object merged into every chat completion request (max 4096 chars).",
        _EX_CHART, helm_path="models.reasoning.extraBody", chart_env=("LLM_EXTRA_BODY",),
    ),
    OperatorKey(
        "LLM_EFFORT_TRANSPORT", _SEC_INFERENCE, "enum", "top_level",
        "Where reasoning_effort is placed in chat requests (top_level, chat_template, or none).",
        _EX_CHART, helm_path="models.reasoning.effortTransport",
        chart_env=("LLM_EFFORT_TRANSPORT",), allowed_values=("top_level", "chat_template", "none"),
    ),
    OperatorKey(
        "LLM_TOKEN_COUNT_SOURCE", _SEC_INFERENCE, "enum", "auto",
        "Source for prompt token counting (auto, tokenize, completion_usage, or estimate).",
        _EX_CHART, helm_path="models.reasoning.tokenCountSource",
        chart_env=("LLM_TOKEN_COUNT_SOURCE",), allowed_values=("tokenize", "completion_usage", "auto", "estimate"),
    ),
    OperatorKey(
        "REQUEST_DEADLINE_S", _SEC_INFERENCE, "int", 270,
        "Total per-request agent deadline in seconds (0 disables; nonzero must be < ROUTE_TIMEOUT_S, 300 s unset).",
        _EX_CHART, helm_path="requestDeadlineSeconds", chart_env=("REQUEST_DEADLINE_S",),
        min_value=0, max_value=3600,
    ),
    OperatorKey(
        "REQUEST_MAX_CONCURRENT", _SEC_INFERENCE, "int", 4,
        "Max concurrent answer/chat requests per agent replica (0..1000; 0 = unlimited).",
        _EX_CHART, helm_path="requestMaxConcurrent", chart_env=("REQUEST_MAX_CONCURRENT",),
        min_value=0, max_value=1000,
    ),
    OperatorKey(
        "REQUEST_QUEUE_MAX", _SEC_INFERENCE, "int", 4,
        "Max queued answer/chat requests per agent replica (0..1000).",
        _EX_CHART, helm_path="requestQueueMax", chart_env=("REQUEST_QUEUE_MAX",),
        min_value=0, max_value=1000,
    ),
    OperatorKey(
        "REQUEST_QUEUE_WAIT_S", _SEC_INFERENCE, "float", 30.0,
        "Max seconds a queued request may wait before 503 (0..300; > 0 while concurrency > 0).",
        _EX_CHART, helm_path="requestQueueWaitSeconds", chart_env=("REQUEST_QUEUE_WAIT_S",),
        min_value=0.0, max_value=300.0,
    ),
    OperatorKey(
        "ROUTE_TIMEOUT_S", _SEC_INFERENCE, "int", 300,
        "Open WebUI Route timeout in seconds (1..3600; above the request deadline; the proxy's 600 s follows above 600).",
        _EX_MAP, helm_path="route.timeoutSeconds",
        min_value=1, max_value=3600,
    ),
    OperatorKey(
        "REQUEST_MAX_BODY_BYTES", _SEC_INFERENCE, "int", 25165824,
        "Largest request body in bytes per agent replica; larger is refused with 413 before parsing (1 MiB..256 MiB).",
        _EX_CHART, helm_path="requestMaxBodyBytes", chart_env=("REQUEST_MAX_BODY_BYTES",),
        min_value=1048576, max_value=268435456,
    ),
    OperatorKey(
        "REQUEST_BODY_BUDGET_BYTES", _SEC_INFERENCE, "int", 134217728,
        "Sum of request bodies in flight per agent replica; excess waits, then 503 (1 MiB..4 GiB; >= REQUEST_MAX_BODY_BYTES).",
        _EX_CHART, helm_path="requestBodyBudgetBytes", chart_env=("REQUEST_BODY_BUDGET_BYTES",),
        min_value=1048576, max_value=4294967296,
    ),

    # --- Optional cross-encoder reranker ---
    OperatorKey(
        "RERANK_ENABLED", _SEC_RERANK, "bool", False,
        "Enable cross-encoder reranking over retrieved candidates.",
        _EX_CHART, helm_path="models.rerank.enabled", chart_env=("RERANK_ENABLED",),
    ),
    OperatorKey(
        "RERANK_BASE_URL", _SEC_RERANK, "str", "",
        "Reranker endpoint base URL (defaults to GATEWAY_BASE_URL, then EMBED_BASE_URL fallback).",
        _EX_CHART, helm_path="models.rerank.baseUrl", chart_env=("RERANK_BASE_URL",),
    ),
    OperatorKey(
        "RERANK_MODEL", _SEC_RERANK, "str", "BAAI/bge-reranker-v2-m3",
        "Cross-encoder reranker model identifier.",
        _EX_CHART, helm_path="models.rerank.model", chart_env=("RERANK_MODEL",),
    ),
    OperatorKey(
        "RERANK_ENDPOINT_ORDER", _SEC_RERANK, "enum", "score_first",
        "Endpoint probe order for reranking (score_first or rerank_first).",
        _EX_CHART, helm_path="models.rerank.endpointOrder", chart_env=("RERANK_ENDPOINT_ORDER",),
        allowed_values=("score_first", "rerank_first"),
    ),

    # --- Gateway API key ---
    OperatorKey(
        "GATEWAY_API_KEY_SECRET", _SEC_GW_KEY, "secret-ref", "",
        "Operator-created Kubernetes Secret name holding LiteLLM gateway virtual keys.",
        _EX_MAP, helm_path="gateway.apiKeySecretName",
    ),
    OperatorKey(
        "GATEWAY_API_KEY_SECRET_KEY", _SEC_GW_KEY, "secret-ref", "",
        "Shared data-key name inside GATEWAY_API_KEY_SECRET (empty keeps legacy per-leg keys).",
        _EX_MAP, helm_path="gateway.apiKeySecretKey",
    ),

    # --- Optional ingest: contextual retrieval prefixes ---
    OperatorKey(
        "CONTEXTUAL_EMBED_ENABLED", _SEC_CONTEXT, "bool", False,
        "Generate per-chunk contextual retrieval prefixes during ingest (changes dense vectors).",
        _EX_CHART, helm_path="ingest.contextualEnabled", chart_env=("CONTEXTUAL_EMBED_ENABLED",),
    ),
    OperatorKey(
        "CONTEXT_LLM_BASE_URL", _SEC_CONTEXT, "str", "",
        "Base URL for contextual prefix LLM (defaults to GATEWAY_BASE_URL).",
        _EX_CHART, helm_path="ingest.contextLlmBaseUrl", chart_env=("CONTEXT_LLM_BASE_URL",),
    ),
    OperatorKey(
        "CONTEXT_LLM_MODEL", _SEC_CONTEXT, "str", "",
        "Model alias for contextual prefix generation (required when CONTEXTUAL_EMBED_ENABLED=true).",
        _EX_CHART, helm_path="ingest.contextLlmModel", chart_env=("CONTEXT_LLM_MODEL",),
    ),

    # --- Tracing ---
    OperatorKey(
        "OTEL_EXPORTER_OTLP_ENDPOINT", _SEC_TRACING, "str", "",
        "OTLP trace collector URL, empty for bundled OpenObserve, or off/none/false/0 to disable.",
        _EX_CHART, helm_path="tracing.endpoint", chart_env=("OTEL_EXPORTER_OTLP_ENDPOINT",),
    ),
    OperatorKey(
        "OPENOBSERVE_RUN_AS_ID", _SEC_TRACING, "int", None,
        "Non-root UID/GID/fsGroup for bundled OpenObserve on plain Kubernetes (Kind only; 1..65535).",
        _EX_MAP, helm_path="openobserve.runAsId", min_value=1, max_value=65535,
    ),
    OperatorKey(
        "OTEL_DEPLOYMENT_ENVIRONMENT", _SEC_TRACING, "str", "",
        "OpenTelemetry deployment.environment resource attribute on emitted spans.",
        _EX_CHART, helm_path="tracing.deploymentEnvironment",
        chart_env=("OTEL_DEPLOYMENT_ENVIRONMENT",),
    ),
    OperatorKey(
        "OTEL_SERVICE_NAME", _SEC_TRACING, "str", "",
        "Optional OpenTelemetry service.name override (empty keeps per-process defaults).",
        _EX_CHART, helm_path="tracing.serviceName", chart_env=("OTEL_SERVICE_NAME",),
    ),

    # --- Chat and retrieval behavior ---
    OperatorKey(
        "CHAT_CONDENSE_ENABLED", _SEC_CHAT, "bool", False,
        "Rewrite follow-up chat questions via reasoning model (mutually exclusive with CHAT_FOLLOWUP_ANCHOR_ENABLED).",
        _EX_CHART, helm_path="models.reasoning.condenseEnabled",
        chart_env=("CHAT_CONDENSE_ENABLED",),
    ),
    OperatorKey(
        "CHAT_MAX_TURNS", _SEC_CHAT, "int", 10,
        "Maximum prior chat messages kept in prompt history (1..200).",
        _EX_CHART, helm_path="models.reasoning.chatMaxTurns",
        chart_env=("CHAT_MAX_TURNS",), min_value=1, max_value=200,
    ),
    OperatorKey(
        "CHAT_MAX_PRIOR_TURN_CHARS", _SEC_CHAT, "int", 4000,
        "Maximum characters kept per prior chat message (200..200000).",
        _EX_CHART, helm_path="models.reasoning.chatMaxPriorTurnChars",
        chart_env=("CHAT_MAX_PRIOR_TURN_CHARS",), min_value=200, max_value=200000,
    ),
    OperatorKey(
        "ANSWER_HIT_LIMIT", _SEC_CHAT, "int", 16,
        "Retrieved hits packed per answer/chat request (1..100).",
        _EX_CHART, helm_path="models.reasoning.answerHitLimit",
        chart_env=("ANSWER_HIT_LIMIT",), min_value=1, max_value=100,
    ),
    OperatorKey(
        "RETRIEVE_MAX_CHUNKS_PER_DOC", _SEC_CHAT, "int", 5,
        "Maximum chunks kept per manual across all retrieval endpoints (1..10).",
        _EX_CHART, helm_path="models.reasoning.retrieveMaxChunksPerDoc",
        chart_env=("RETRIEVE_MAX_CHUNKS_PER_DOC",), min_value=1, max_value=10,
    ),
    OperatorKey(
        "ANSWER_SELECT_ENABLED", _SEC_CHAT, "bool", True,
        "Candidate selection: one lowest-effort reasoning call picks the packed hits from a wider retrieval.",
        _EX_CHART, helm_path="models.reasoning.answerSelectEnabled",
        chart_env=("ANSWER_SELECT_ENABLED",),
    ),
    OperatorKey(
        "ANSWER_EXPAND_ENABLED", _SEC_CHAT, "bool", True,
        "Neighbour expansion: append reading-order neighbours of packed hits (within two pages).",
        _EX_CHART, helm_path="models.reasoning.answerExpandEnabled",
        chart_env=("ANSWER_EXPAND_ENABLED",),
    ),
    OperatorKey(
        "CHAT_FOLLOWUP_ANCHOR_ENABLED", _SEC_CHAT, "bool", True,
        "Anchor identifier-free follow-ups with previous user message (mutually exclusive with CHAT_CONDENSE_ENABLED).",
        _EX_CHART, helm_path="models.reasoning.followupAnchorEnabled",
        chart_env=("CHAT_FOLLOWUP_ANCHOR_ENABLED",),
    ),
    OperatorKey(
        "ANSWER_CODING_MODE_ENABLED", _SEC_CHAT, "bool", True,
        "Route mainframe coding requests (JCL/REXX/HLASM/C) to the complex coding prompt.",
        _EX_CHART, helm_path="models.reasoning.codingModeEnabled",
        chart_env=("ANSWER_CODING_MODE_ENABLED",),
    ),
    OperatorKey(
        "ANSWER_SPL_MODE_ENABLED", _SEC_CHAT, "bool", False,
        "Route Splunk SPL requests and pasted Splunk results over z/OS data to the complex SPL prompt.",
        _EX_CHART, helm_path="models.reasoning.splModeEnabled",
        chart_env=("ANSWER_SPL_MODE_ENABLED",),
    ),
    OperatorKey(
        "CHAT_IMAGES_ENABLED", _SEC_CHAT, "bool", False,
        "Enable pasted images in Open WebUI temporary chats (requires --probe-image pass).",
        _EX_CHART, helm_path="models.reasoning.chatImagesEnabled",
        chart_env=("CHAT_IMAGES_ENABLED",),
    ),
    OperatorKey(
        "RESEARCH_MODE_ENABLED", _SEC_CHAT, "bool", False,
        "Research mode (ADR-0013): the agent switch and the docs Pipe's research entry, one value.",
        _EX_CHART, helm_path="models.reasoning.researchModeEnabled",
        chart_env=("RESEARCH_MODE_ENABLED", "RAG_RESEARCH_MODE"),
    ),
    OperatorKey(
        "LLM_IMAGE_TOKEN_RESERVE", _SEC_CHAT, "int", 6144,
        "Prompt tokens reserved per pasted chat image (256..65536).",
        _EX_CHART, helm_path="models.reasoning.imageTokenReserve",
        chart_env=("LLM_IMAGE_TOKEN_RESERVE",), min_value=256, max_value=65536,
    ),
    OperatorKey(
        "CHAT_IMAGE_MAX_BYTES", _SEC_CHAT, "int", 5242880,
        "Decoded bytes per pasted image at the agent (1024..20971520; browser and Pipe caps stay 5 MiB).",
        _EX_CHART, helm_path="models.reasoning.chatImageMaxBytes",
        chart_env=("CHAT_IMAGE_MAX_BYTES",), min_value=1024, max_value=20971520,
    ),
    OperatorKey(
        "CHAT_IMAGE_MAX_COUNT", _SEC_CHAT, "int", 3,
        "Pasted images per message at the agent (1..8; browser and Pipe caps stay 3).",
        _EX_CHART, helm_path="models.reasoning.chatImageMaxCount",
        chart_env=("CHAT_IMAGE_MAX_COUNT",), min_value=1, max_value=8,
    ),
    OperatorKey(
        "CHAT_IMAGE_MAX_PIXELS", _SEC_CHAT, "int", 4194304,
        "Pixels per pasted image at the agent (4096..33554432; the browser downscales to 2048 px).",
        _EX_CHART, helm_path="models.reasoning.chatImageMaxPixels",
        chart_env=("CHAT_IMAGE_MAX_PIXELS",), min_value=4096, max_value=33554432,
    ),

    # --- Optional metrics ---
    OperatorKey(
        "METRICS_ENABLED", _SEC_METRICS, "bool", False,
        "Serve Prometheus /metrics on agent and enable UWM ServiceMonitor by default.",
        _EX_CHART, helm_path="metrics.enabled", chart_env=("METRICS_ENABLED",),
    ),
    OperatorKey(
        "SERVICEMONITOR_ENABLED", _SEC_METRICS, "bool", None,
        "Decouple ServiceMonitor rendering from METRICS_ENABLED (unset follows METRICS_ENABLED).",
        _EX_MAP, helm_path="metrics.serviceMonitor.enabled",
    ),

    # --- Agent ingress NetworkPolicy ---
    OperatorKey(
        "AGENT_NETWORK_POLICY", _SEC_NETPOL, "bool", True,
        "Render rag-agent-ingress NetworkPolicy restricting HTTP 8080 to approved namespaces.",
        _EX_MAP, helm_path="networkPolicy.enabled",
    ),
    OperatorKey(
        "AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES", _SEC_NETPOL, "str", "",
        "Comma-separated DNS-1123 namespace names additionally allowed to reach agent port 8080.",
        _EX_MAP, helm_path="networkPolicy.allowedNamespaces",
    ),

    # --- Answer-feedback service ---
    OperatorKey(
        "FEEDBACK_ENABLED", _SEC_FEEDBACK, "bool", False,
        "Deploy the rag-feedback StatefulSet for answer feedback (requires AGENT_NETWORK_POLICY=true).",
        _EX_CHART, helm_path="feedback.enabled", chart_env=("FEEDBACK_ENABLED",),
    ),
    OperatorKey(
        "FEEDBACK_SECRET", _SEC_FEEDBACK, "secret-ref", "",
        "Operator-created Kubernetes Secret name with data key service-token for rag-feedback.",
        _EX_MAP, helm_path="feedback.secretName",
    ),
    OperatorKey(
        "FEEDBACK_STORAGE_SIZE", _SEC_FEEDBACK, "str", "10Gi",
        "RWO PVC size for rag-feedback-data (Mi/Gi/Ti).",
        _EX_MAP, helm_path="feedback.storageSize",
    ),
    OperatorKey(
        "FEEDBACK_RETENTION_DAYS", _SEC_FEEDBACK, "int", 180,
        "Days before expired feedback records are purged (1..3650).",
        _EX_CHART, helm_path="feedback.retentionDays", chart_env=("FEEDBACK_RETENTION_DAYS",),
        min_value=1, max_value=3650,
    ),

    # --- Open WebUI docs front end ---
    OperatorKey(
        "OPENWEBUI_ENABLED", _SEC_OWUI, "bool", True,
        "Deploy the Open WebUI docs front end (default on per ADR-0008; false opts out).",
        _EX_MAP, helm_path="openwebui.enabled",
    ),
    OperatorKey(
        "OPENWEBUI_SECRET", _SEC_OWUI, "secret-ref", "",
        "Operator-created Kubernetes Secret name with webui-secret-key and oidc-client-secret.",
        _EX_MAP, helm_path="openwebui.secretName",
    ),
    OperatorKey(
        "OPENWEBUI_HOST", _SEC_OWUI, "str", "",
        "Lowercase DNS hostname for the rag-openwebui reencrypt Route (no scheme/path).",
        _EX_MAP, helm_path="openwebui.host",
    ),
    OperatorKey(
        "OPENWEBUI_OIDC_PROVIDER_URL", _SEC_OWUI, "str", "",
        "HTTPS OIDC discovery URL ending in /.well-known/openid-configuration.",
        _EX_CHART, helm_path="openwebui.oidc.providerUrl", chart_env=("OPENID_PROVIDER_URL",),
    ),
    OperatorKey(
        "OPENWEBUI_OIDC_CLIENT_ID", _SEC_OWUI, "str", "",
        "OIDC client identifier registered with the site identity provider.",
        _EX_CHART, helm_path="openwebui.oidc.clientId", chart_env=("OAUTH_CLIENT_ID",),
    ),
    OperatorKey(
        "OPENWEBUI_OIDC_GROUP_CLAIM", _SEC_OWUI, "str", "groups",
        "ID-token claim carrying group names.",
        _EX_CHART, helm_path="openwebui.oidc.groupClaim", chart_env=("OAUTH_GROUP_CLAIM",),
    ),
    OperatorKey(
        "OPENWEBUI_OIDC_ROLES_CLAIM", _SEC_OWUI, "str", "roles",
        "ID-token claim carrying role names.",
        _EX_CHART, helm_path="openwebui.oidc.rolesClaim", chart_env=("OAUTH_ROLES_CLAIM",),
    ),
    OperatorKey(
        "OPENWEBUI_OIDC_ALLOWED_ROLES", _SEC_OWUI, "str", "",
        "Comma-separated roles allowed to sign in to Open WebUI (must not contain * or signed-in).",
        _EX_CHART, helm_path="openwebui.oidc.allowedRoles", chart_env=("OAUTH_ALLOWED_ROLES",),
    ),
    OperatorKey(
        "OPENWEBUI_OIDC_ADMIN_ROLES", _SEC_OWUI, "str", "",
        "Comma-separated roles granted Open WebUI admin access (must not contain * or signed-in).",
        _EX_CHART, helm_path="openwebui.oidc.adminRoles", chart_env=("OAUTH_ADMIN_ROLES",),
    ),
    OperatorKey(
        "OPENWEBUI_OIDC_SCOPES", _SEC_OWUI, "str", "openid email profile groups offline_access",
        "Space-separated OIDC scopes requested at sign-in (must include openid).",
        _EX_CHART, helm_path="openwebui.oidc.scopes", chart_env=("OAUTH_SCOPES",),
    ),
    OperatorKey(
        "OPENWEBUI_OIDC_EMAIL_CLAIM", _SEC_OWUI, "str", "email",
        "ID-token claim carrying the user email address.",
        _EX_CHART, helm_path="openwebui.oidc.emailClaim", chart_env=("OAUTH_EMAIL_CLAIM",),
    ),
    OperatorKey(
        "OPENWEBUI_OIDC_USERNAME_CLAIM", _SEC_OWUI, "str", "name",
        "ID-token claim carrying the user display name.",
        _EX_CHART, helm_path="openwebui.oidc.usernameClaim", chart_env=("OAUTH_USERNAME_CLAIM",),
    ),
    OperatorKey(
        "OPENWEBUI_IDP_EGRESS_CIDRS", _SEC_OWUI, "str", "",
        "Comma-separated IPv4 CIDRs permitted in rag-openwebui egress NetworkPolicy for the IdP.",
        _EX_MAP, helm_path="openwebui.idpEgress.cidrs",
    ),
    OperatorKey(
        "OPENWEBUI_IDP_EGRESS_PORT", _SEC_OWUI, "int", 443,
        "TCP port for Open WebUI IdP back-channel egress (1..65535).",
        _EX_MAP, helm_path="openwebui.idpEgress.port", min_value=1, max_value=65535,
    ),
    OperatorKey(
        "OPENWEBUI_IDP_CA_FILE", _SEC_OWUI, "path", "",
        "Optional PEM CA certificate bundle path for an enterprise IdP TLS certificate.",
        _EX_MAP, helm_path="openwebui.oidc.caBundle",
    ),
    OperatorKey(
        "OPENWEBUI_RETENTION_DAYS", _SEC_OWUI, "int", 30,
        "Chat retention window enforced by the Open WebUI purge sidecar (1..3650).",
        _EX_MAP, helm_path="openwebui.retentionDays", min_value=1, max_value=3650,
    ),
    OperatorKey(
        "OPENWEBUI_RATINGS_ENABLED", _SEC_OWUI, "bool", None,
        "Enable thumbs up/down answer ratings in Open WebUI (unset follows FEEDBACK_ENABLED).",
        _EX_MAP, helm_path="openwebui.ratings.enabled",
    ),
    OperatorKey(
        "OPENWEBUI_STORAGE_SIZE", _SEC_OWUI, "str", "10Gi",
        "RWO PVC size for rag-openwebui-data (Mi/Gi/Ti).",
        _EX_MAP, helm_path="openwebui.storageSize",
    ),

    # --- Team tools: Splunk gateway (default OFF) ---
    OperatorKey(
        "TEAM_TOOLS_GROUP_ID", _SEC_TEAM, "str", "",
        "Open WebUI group id (lowercase UUID) granted read on every team tool server (empty: admins only).",
        _EX_MAP, helm_path="teamTools.groupId",
    ),
    OperatorKey(
        "TEAM_MODEL_EGRESS_CIDRS", _SEC_TEAM, "str", "",
        "Comma-separated IPv4 CIDRs of the LiteLLM endpoint for Open WebUI's team model egress (required when enabled).",
        _EX_MAP, helm_path="teamTools.model.egress.cidrs",
    ),
    OperatorKey(
        "TEAM_MODEL_EGRESS_PORT", _SEC_TEAM, "int", 443,
        "TCP port of the LiteLLM endpoint for Open WebUI's team model egress (1..65535).",
        _EX_MAP, helm_path="teamTools.model.egress.port", min_value=1, max_value=65535,
    ),
    OperatorKey(
        "SPLUNK_GATEWAY_ENABLED", _SEC_TEAM, "bool", False,
        "Deploy the Splunk gateway as an Open WebUI team tool (requires OPENWEBUI_ENABLED=true).",
        _EX_MAP, helm_path="teamTools.splunk.enabled",
    ),
    OperatorKey(
        "SPLUNK_GATEWAY_AUTH_MODE", _SEC_TEAM, "enum", "oidc",
        "How Open WebUI callers authenticate to the gateway: oidc (user tokens) or bearer (ADR-0015 B2).",
        _EX_MAP, helm_path="teamTools.splunk.authMode", allowed_values=("oidc", "bearer"),
    ),
    OperatorKey(
        "SPLUNK_GATEWAY_SECRET", _SEC_TEAM, "secret-ref", "",
        "Operator-created Secret name: splunk-mcp-token, bearer-secret (bearer), token-exchange-client-secret (optional).",
        _EX_MAP, helm_path="teamTools.splunk.secretName",
    ),
    OperatorKey(
        "SPLUNK_GATEWAY_APPROVED_ROLES", _SEC_TEAM, "str", "",
        "Comma-separated team roles approved for bearer mode: every Open WebUI admin role, and every "
        "sign-in role unless TEAM_TOOLS_GROUP_ID is set.",
        _EX_MAP, helm_path="teamTools.splunk.approvedRoles",
    ),
    OperatorKey(
        "SPLUNK_GATEWAY_CONFIG_FILE", _SEC_TEAM, "path", "",
        "Site gateway configuration JSON file (never committed); its content becomes the gateway ConfigMap.",
        _EX_MAP, helm_path="teamTools.splunk.config",
    ),
    OperatorKey(
        "SPLUNK_GATEWAY_CA_FILE", _SEC_TEAM, "path", "",
        "PEM file of the CA that issued the Splunk management-port certificate (never committed).",
        _EX_MAP, helm_path="teamTools.splunk.caBundle",
    ),
    OperatorKey(
        "SPLUNK_EGRESS_CIDRS", _SEC_TEAM, "str", "",
        "Comma-separated IPv4 CIDRs of the Splunk management port for the gateway egress (required when enabled).",
        _EX_MAP, helm_path="teamTools.splunk.splunkEgress.cidrs",
    ),
    OperatorKey(
        "SPLUNK_EGRESS_PORT", _SEC_TEAM, "int", 8089,
        "TCP port of the Splunk management port for the gateway egress (1..65535).",
        _EX_MAP, helm_path="teamTools.splunk.splunkEgress.port", min_value=1, max_value=65535,
    ),
    OperatorKey(
        "SPLUNK_GATEWAY_IDP_EGRESS_CIDRS", _SEC_TEAM, "str", "",
        "Comma-separated IPv4 CIDRs of the IdP (JWKS, token exchange) for the gateway egress (required in oidc mode).",
        _EX_MAP, helm_path="teamTools.splunk.idpEgress.cidrs",
    ),
    OperatorKey(
        "SPLUNK_GATEWAY_IDP_EGRESS_PORT", _SEC_TEAM, "int", 443,
        "TCP port of the IdP for the gateway egress in oidc mode (1..65535).",
        _EX_MAP, helm_path="teamTools.splunk.idpEgress.port", min_value=1, max_value=65535,
    ),
    OperatorKey(
        "SPLUNK_GATEWAY_CPU_REQUEST", _SEC_TEAM, "str", "50m",
        "Site sizing override for the gateway container CPU request.",
        _EX_MAP, helm_path="teamTools.splunk.resources.requests.cpu",
    ),
    OperatorKey(
        "SPLUNK_GATEWAY_MEMORY_REQUEST", _SEC_TEAM, "str", "128Mi",
        "Site sizing override for the gateway container memory request.",
        _EX_MAP, helm_path="teamTools.splunk.resources.requests.memory",
    ),
    OperatorKey(
        "SPLUNK_GATEWAY_CPU_LIMIT", _SEC_TEAM, "str", "500m",
        "Site sizing override for the gateway container CPU limit (must be >= request).",
        _EX_MAP, helm_path="teamTools.splunk.resources.limits.cpu",
    ),
    OperatorKey(
        "SPLUNK_GATEWAY_MEMORY_LIMIT", _SEC_TEAM, "str", "512Mi",
        "Site sizing override for the gateway container memory limit (must be >= request).",
        _EX_MAP, helm_path="teamTools.splunk.resources.limits.memory",
    ),

    # --- Team tools: GitLab gateway (default OFF; shares the Team model keys above) ---
    OperatorKey(
        "GITLAB_GATEWAY_ENABLED", _SEC_TEAM_GITLAB, "bool", False,
        "Deploy the read-only GitLab gateway as an Open WebUI team tool (requires OPENWEBUI_ENABLED=true).",
        _EX_MAP, helm_path="teamTools.gitlab.enabled",
    ),
    OperatorKey(
        "GITLAB_GATEWAY_AUTH_MODE", _SEC_TEAM_GITLAB, "enum", "oidc",
        "How Open WebUI callers authenticate to the gateway: oidc (user tokens) or bearer (ADR-0014 B1).",
        _EX_MAP, helm_path="teamTools.gitlab.authMode", allowed_values=("oidc", "bearer"),
    ),
    OperatorKey(
        "GITLAB_GATEWAY_SECRET", _SEC_TEAM_GITLAB, "secret-ref", "",
        "Operator-created Secret name: gitlab-token, bearer-secret (bearer), token-exchange-client-secret (optional).",
        _EX_MAP, helm_path="teamTools.gitlab.secretName",
    ),
    OperatorKey(
        "GITLAB_GATEWAY_APPROVED_ROLES", _SEC_TEAM_GITLAB, "str", "",
        "Comma-separated team roles approved for bearer mode: every Open WebUI admin role, and every "
        "sign-in role unless TEAM_TOOLS_GROUP_ID is set.",
        _EX_MAP, helm_path="teamTools.gitlab.approvedRoles",
    ),
    OperatorKey(
        "GITLAB_GATEWAY_CONFIG_FILE", _SEC_TEAM_GITLAB, "path", "",
        "Site gateway configuration JSON file (never committed); its content becomes the gateway ConfigMap.",
        _EX_MAP, helm_path="teamTools.gitlab.config",
    ),
    OperatorKey(
        "GITLAB_GATEWAY_CA_FILE", _SEC_TEAM_GITLAB, "path", "",
        "PEM file of the CA that issued the GitLab HTTPS certificate (never committed).",
        _EX_MAP, helm_path="teamTools.gitlab.caBundle",
    ),
    OperatorKey(
        "GITLAB_GATEWAY_EGRESS_CIDRS", _SEC_TEAM_GITLAB, "str", "",
        "Comma-separated IPv4 CIDRs of the GitLab HTTPS endpoint for the gateway egress (required when enabled).",
        _EX_MAP, helm_path="teamTools.gitlab.gitlabEgress.cidrs",
    ),
    OperatorKey(
        "GITLAB_GATEWAY_EGRESS_PORT", _SEC_TEAM_GITLAB, "int", 443,
        "TCP port of the GitLab HTTPS endpoint for the gateway egress (1..65535).",
        _EX_MAP, helm_path="teamTools.gitlab.gitlabEgress.port", min_value=1, max_value=65535,
    ),
    OperatorKey(
        "GITLAB_GATEWAY_IDP_EGRESS_CIDRS", _SEC_TEAM_GITLAB, "str", "",
        "Comma-separated IPv4 CIDRs of the IdP (JWKS, token exchange) for the gateway egress (required in oidc mode).",
        _EX_MAP, helm_path="teamTools.gitlab.idpEgress.cidrs",
    ),
    OperatorKey(
        "GITLAB_GATEWAY_IDP_EGRESS_PORT", _SEC_TEAM_GITLAB, "int", 443,
        "TCP port of the IdP for the gateway egress in oidc mode (1..65535).",
        _EX_MAP, helm_path="teamTools.gitlab.idpEgress.port", min_value=1, max_value=65535,
    ),
    OperatorKey(
        "GITLAB_GATEWAY_CPU_REQUEST", _SEC_TEAM_GITLAB, "str", "50m",
        "Site sizing override for the gateway container CPU request.",
        _EX_MAP, helm_path="teamTools.gitlab.resources.requests.cpu",
    ),
    OperatorKey(
        "GITLAB_GATEWAY_MEMORY_REQUEST", _SEC_TEAM_GITLAB, "str", "128Mi",
        "Site sizing override for the gateway container memory request.",
        _EX_MAP, helm_path="teamTools.gitlab.resources.requests.memory",
    ),
    OperatorKey(
        "GITLAB_GATEWAY_CPU_LIMIT", _SEC_TEAM_GITLAB, "str", "500m",
        "Site sizing override for the gateway container CPU limit (must be >= request).",
        _EX_MAP, helm_path="teamTools.gitlab.resources.limits.cpu",
    ),
    OperatorKey(
        "GITLAB_GATEWAY_MEMORY_LIMIT", _SEC_TEAM_GITLAB, "str", "512Mi",
        "Site sizing override for the gateway container memory limit (must be >= request).",
        _EX_MAP, helm_path="teamTools.gitlab.resources.limits.memory",
    ),

    # --- Read-only z/OS dataset reads (pilot, default OFF) ---
    OperatorKey(
        "ZOS_READ_ENABLED", _SEC_ZOS, "bool", False,
        "Deploy the read-only z/OS FTP bridge rag-mcp-ftp and wire the agent's Docs-path reads (ADR-0012).",
        _EX_MAP, helm_path="zosRead.enabled",
    ),
    OperatorKey(
        "ZOS_READ_DRY_RUN", _SEC_ZOS, "bool", False,
        "The agent plans z/OS reads and logs them but never calls the bridge (ADR-0012 D8 dry run).",
        _EX_MAP, helm_path="zosRead.dryRun",
    ),
    OperatorKey(
        "ZOS_READ_SECRET", _SEC_ZOS, "secret-ref", "",
        "Operator-created Secret name: ftp-user and ftp-password (the dedicated READ-only ID).",
        _EX_MAP, helm_path="zosRead.secretName",
    ),
    OperatorKey(
        "ZOS_BRIDGE_TOKEN_SECRET", _SEC_ZOS, "secret-ref", "",
        "Operator-created Secret with data key bridge-token (the bearer the agent presents to the bridge), separate from ZOS_READ_SECRET.",
        _EX_MAP, helm_path="zosRead.bridgeToken.secretName",
    ),
    OperatorKey(
        "ZOS_READ_PIPE_SECRET", _SEC_ZOS, "secret-ref", "",
        "Operator-created Secret with data key pipe-secret (the docs Pipe's secret; the agent reads only for requests carrying it), read by the agent and Open WebUI.",
        _EX_MAP, helm_path="zosRead.pipeSecret.secretName",
    ),
    OperatorKey(
        "ZOS_READ_AUDIT_SECRET", _SEC_ZOS, "secret-ref", "",
        "Operator-created Secret holding the docs Pipe's z/OS audit-tag key (required with Open WebUI on).",
        _EX_MAP, helm_path="zosRead.auditKey.secretName",
    ),
    OperatorKey(
        "ZOS_READ_AUDIT_SECRET_KEY", _SEC_ZOS, "str", "audit-key",
        "Data key of the audit-tag key in ZOS_READ_AUDIT_SECRET (at least 32 random bytes).",
        _EX_MAP, helm_path="zosRead.auditKey.key",
    ),
    OperatorKey(
        "ZOS_READ_APPROVED_ROLES", _SEC_ZOS, "str", "",
        "Comma-separated roles approved for z/OS reads; every Open WebUI sign-in and admin role must be listed.",
        _EX_MAP, helm_path="zosRead.approvedRoles",
    ),
    OperatorKey(
        "ZOS_READ_DATASET_ALLOWLIST", _SEC_ZOS, "str", "",
        "Comma-separated exact dataset or PDS(MEMBER) names the bridge may read (this or ZOS_READ_LIBRARY_ALLOWLIST is required when enabled).",
        _EX_MAP, helm_path="zosRead.datasetAllowlist",
    ),
    OperatorKey(
        "ZOS_READ_LIBRARY_ALLOWLIST", _SEC_ZOS, "str", "",
        "Comma-separated exact library (partitioned dataset) names; each admits a read of any one named member, never the bare library, a listing or a wildcard (ADR-0012 D2).",
        _EX_MAP, helm_path="zosRead.libraryAllowlist",
    ),
    OperatorKey(
        "ZOS_READ_ENABLED_TOOLS", _SEC_ZOS, "str", "dataset_read",
        "Bridge tools, a subset of dataset_read, job_status, jes_spool_read (ADR-0012 D7).",
        _EX_MAP, helm_path="zosRead.enabledTools",
    ),
    OperatorKey(
        "ZOS_READ_JES_JOBNAME_PREFIXES", _SEC_ZOS, "str", "",
        "Comma-separated JES jobname prefixes for the opt-in JES tools.",
        _EX_MAP, helm_path="zosRead.jesJobnamePrefixes",
    ),
    OperatorKey(
        "ZOS_READ_JES_OWNER_PREFIXES", _SEC_ZOS, "str", "",
        "Comma-separated JES owner prefixes for the opt-in JES tools.",
        _EX_MAP, helm_path="zosRead.jesOwnerPrefixes",
    ),
    OperatorKey(
        "ZOS_FTP_HOST", _SEC_ZOS, "str", "",
        "z/OS FTP host name or IPv4 address the bridge connects to (required when enabled).",
        _EX_MAP, helm_path="zosRead.ftp.host",
    ),
    OperatorKey(
        "ZOS_FTP_HOST_IP", _SEC_ZOS, "str", "",
        "The one IPv4 address of the z/OS host for the bridge egress rule (defaults to an IPv4 ZOS_FTP_HOST).",
        _EX_MAP, helm_path="zosRead.ftp.hostIp",
    ),
    OperatorKey(
        "ZOS_FTP_PORT", _SEC_ZOS, "int", 21,
        "z/OS FTP control port (1..65535).",
        _EX_MAP, helm_path="zosRead.ftp.port", min_value=1, max_value=65535,
    ),
    OperatorKey(
        "ZOS_FTP_PASSIVE_PORTS", _SEC_ZOS, "str", "",
        "FIRST-LAST, the server's FTP.DATA PASSIVEPORTRANGE for the bridge egress (required when enabled).",
        _EX_MAP, helm_path="zosRead.ftp.passivePorts",
    ),
    OperatorKey(
        "ZOS_FTP_TRANSPORT_MODE", _SEC_ZOS, "enum", "",
        "Pinned transport, ftps (verified, fail closed) or plain (owner-accepted); no default, no fallback.",
        _EX_MAP, helm_path="zosRead.ftp.transportMode", allowed_values=("ftps", "plain"),
    ),
    OperatorKey(
        "ZOS_FTP_PLAIN_ACCEPTED", _SEC_ZOS, "bool", False,
        "true records the site security owner's written acceptance of plain FTP (required for plain).",
        _EX_MAP, helm_path="zosRead.ftp.plainAccepted",
    ),
    OperatorKey(
        "ZOS_FTP_CA_FILE", _SEC_ZOS, "path", "",
        "PEM file of the site CA that verifies the z/OS FTPS server (ftps mode; never committed).",
        _EX_MAP, helm_path="zosRead.ftp.caBundle",
    ),
    OperatorKey(
        "ZOS_FTP_ENCODING", _SEC_ZOS, "str", "latin-1",
        "Python codec for text-mode FTP output (the server's SBDATACONN network page).",
        _EX_MAP, helm_path="zosRead.ftp.encoding",
    ),
    OperatorKey(
        "ZOS_BRIDGE_CPU_REQUEST", _SEC_ZOS, "str", "50m",
        "Site sizing override for the bridge container CPU request.",
        _EX_MAP, helm_path="zosRead.resources.requests.cpu",
    ),
    OperatorKey(
        "ZOS_BRIDGE_MEMORY_REQUEST", _SEC_ZOS, "str", "128Mi",
        "Site sizing override for the bridge container memory request.",
        _EX_MAP, helm_path="zosRead.resources.requests.memory",
    ),
    OperatorKey(
        "ZOS_BRIDGE_CPU_LIMIT", _SEC_ZOS, "str", "500m",
        "Site sizing override for the bridge container CPU limit (must be >= request).",
        _EX_MAP, helm_path="zosRead.resources.limits.cpu",
    ),
    OperatorKey(
        "ZOS_BRIDGE_MEMORY_LIMIT", _SEC_ZOS, "str", "512Mi",
        "Site sizing override for the bridge container memory limit (must be >= request).",
        _EX_MAP, helm_path="zosRead.resources.limits.memory",
    ),
    OperatorKey(
        "ZOS_BRIDGE_NODES", _SEC_ZOS, "str", "",
        "Optional comma-separated node names (kubernetes.io/hostname values) the bridge pod must run on, so "
        "the site permits a few node addresses; empty keeps today's scheduling.",
        _EX_MAP, helm_path="zosRead.nodeNames",
    ),

    # --- Tool-directed research (default OFF) ---
    OperatorKey(
        "TOOL_RESEARCH_ENABLED", _SEC_TOOL_RESEARCH, "bool", False,
        "Tool-directed research (ADR-0017): the agent's mode switch; with a tool listed, the docs Pipe's entry.",
        _EX_CHART, helm_path="toolResearch.enabled",
        chart_env=("TOOL_RESEARCH_ENABLED", "RAG_TOOL_RESEARCH"),
    ),
    OperatorKey(
        "TOOL_RESEARCH_TOOLS", _SEC_TOOL_RESEARCH, "str", "",
        "Comma-separated tool switches for the mode, a subset of dataset_read, manuals_search, splunk_search, read_file, "
        "read_job_log (ADR-0017 D10).",
        _EX_CHART, helm_path="toolResearch.tools", chart_env=("TOOL_RESEARCH_TOOLS",),
    ),
    OperatorKey(
        "TOOL_RESEARCH_PIPE_SECRET", _SEC_TOOL_RESEARCH, "secret-ref", "",
        "Operator-created Secret with data key pipe-secret (the tool-research entry's own secret; required with a tool listed), read by the agent and Open WebUI.",
        _EX_MAP, helm_path="toolResearch.pipeSecret.secretName",
    ),
    OperatorKey(
        "TOOL_RESEARCH_AUDIT_SECRET", _SEC_TOOL_RESEARCH, "secret-ref", "",
        "Operator-created Secret holding the docs Pipe's audit-tag key for the entry: required with a tool listed while z/OS reads are off; with them on, empty or the z/OS read's.",
        _EX_MAP, helm_path="toolResearch.auditKey.secretName",
    ),
    OperatorKey(
        "TOOL_RESEARCH_AUDIT_SECRET_KEY", _SEC_TOOL_RESEARCH, "str", "audit-key",
        "Data key of the audit-tag key in TOOL_RESEARCH_AUDIT_SECRET (at least 32 random bytes).",
        _EX_MAP, helm_path="toolResearch.auditKey.key",
    ),
    # splunk_search (ADR-0017 D4): the agent as the Splunk gateway's second caller, and the site
    # names of the gateway's fixed SMF templates. No default: unset, a source's templates are
    # not offered; the names are site facts, so no refusal shows them.
    OperatorKey(
        "TOOL_RESEARCH_SPLUNK_SECRET", _SEC_TOOL_RESEARCH, "secret-ref", "",
        "Operator-created Secret with data key agent-secret (the agent's own bearer to the Splunk gateway; "
        "required with splunk_search listed), read by the agent and the gateway; never SPLUNK_GATEWAY_SECRET.",
        _EX_MAP, helm_path="toolResearch.splunk.secretName",
    ),
    OperatorKey(
        "TOOL_RESEARCH_SPLUNK_SMF30", _SEC_TOOL_RESEARCH, "str", "",
        "Site names of the SMF 30 records for splunk_search, comma-separated name=value: index, sourcetype, "
        "retention_days, job, step, procstep, program, completion, abend, subtype (unset: no SMF 30 templates).",
        _EX_MAP, helm_path="toolResearch.splunk.smf.smf30",
    ),
    OperatorKey(
        "TOOL_RESEARCH_SPLUNK_SMF14_15", _SEC_TOOL_RESEARCH, "str", "",
        "Site names of the SMF 14 and 15 records for splunk_search, comma-separated name=value: index, "
        "sourcetype, retention_days, job, dataset, record_type (unset: no SMF 14/15 templates).",
        _EX_MAP, helm_path="toolResearch.splunk.smf.smf14_15",
    ),
    OperatorKey(
        "TOOL_RESEARCH_SPLUNK_SMF62_64", _SEC_TOOL_RESEARCH, "str", "",
        "Site names of the SMF 62 and 64 records for splunk_search, comma-separated name=value: index, "
        "sourcetype, retention_days, job, dataset, record_type (unset: no SMF 62/64 templates).",
        _EX_MAP, helm_path="toolResearch.splunk.smf.smf62_64",
    ),
    OperatorKey(
        "TOOL_RESEARCH_SPLUNK_PACED_CHECK", _SEC_TOOL_RESEARCH, "bool", False,
        "The operator's record that ADR-0017 D6's paced check passed at this site (\"no Splunk tool is offered "
        "before that check\": a paced stream with keepalives outlives the site router's idle limit, recorded "
        "with the qualification receipt, D8). It lifts D6's interim bound: TOOL_RESEARCH_DEADLINE_S then takes 1 "
        "to 3599 and the operation deadline must stay below ROUTE_TIMEOUT_S. splunk_search also needs that "
        "deadline above 300 s: set ROUTE_TIMEOUT_S to 302 or more and TOOL_RESEARCH_DEADLINE_S above 300 and "
        "below it (docs/agent.md, paced lift).",
        _EX_MAP, helm_path="toolResearch.splunk.pacedCheck",
    ),
    # read_file and read_job_log (ADR-0017 D4): the agent as the GitLab gateway's second caller.
    OperatorKey(
        "TOOL_RESEARCH_GITLAB_SECRET", _SEC_TOOL_RESEARCH, "secret-ref", "",
        "Operator-created Secret name holding the agent's own bearer for the GitLab gateway (key agent-secret, at "
        "least 32 characters; required with read_file or read_job_log listed), read by the agent and the gateway; "
        "never GITLAB_GATEWAY_SECRET.",
        _EX_MAP, helm_path="toolResearch.gitlab.secretName",
    ),

    # --- Scheduled site evaluation (default OFF) ---
    # The load defaults (start 01:30, a 240-minute window, 600 calls, a 2 s pause, one call at a
    # time, the stop after three failed calls in a row) are the maintainer's (2026-12-08), each a
    # site key; the bounds, the 102 floor and the row count are as built and await his decision.
    OperatorKey(
        "SITE_EVAL_ENABLED", _SEC_SITE_EVAL, "bool", False,
        "Render the CronJob and the kept 1Gi claim rag-site-eval: each night the agent image measures "
        "itself at the site (never calls the serving agent). false removes the CronJob and keeps the claim.",
        _EX_MAP, helm_path="siteEval.enabled",
    ),
    OperatorKey(
        "SITE_EVAL_START", _SEC_SITE_EVAL, "str", "01:30",
        "Daily start HH:MM (00:00..23:59) on the cluster's CronJob clock.",
        _EX_MAP, helm_path="siteEval.start",
    ),
    OperatorKey(
        "SITE_EVAL_WINDOW_MINUTES", _SEC_SITE_EVAL, "int", 240,
        "Minutes from the scheduled start after which no generator call or answer starts and the "
        "night's agent process is killed (30..720). A late or replaced pod gets only the rest of it.",
        _EX_CHART, helm_path="siteEval.windowMinutes", chart_env=("SITE_EVAL_WINDOW_MINUTES",),
        min_value=30, max_value=720,
    ),
    OperatorKey(
        "SITE_EVAL_MAX_CALLS", _SEC_SITE_EVAL, "int", 600,
        "Model calls one night may make, summed over every pod of that night (102..20000). Exact "
        "when prompts fit: a prompt the agent must trim adds one uncounted 1-token count request per "
        "trim round, up to the agent's own round limit.",
        _EX_CHART, helm_path="siteEval.maxCalls", chart_env=("SITE_EVAL_MAX_CALLS",),
        min_value=102, max_value=20000,
    ),
    OperatorKey(
        "SITE_EVAL_PAUSE_S", _SEC_SITE_EVAL, "float", 2,
        "Seconds a call slot waits after each generator call and each answer (0..60).",
        _EX_CHART, helm_path="siteEval.pauseSeconds", chart_env=("SITE_EVAL_PAUSE_S",),
        min_value=0, max_value=60,
    ),
    OperatorKey(
        "SITE_EVAL_ROWS", _SEC_SITE_EVAL, "int", 200,
        "Generated questions per comparison (48..400).",
        _EX_CHART, helm_path="siteEval.rows", chart_env=("SITE_EVAL_ROWS",),
        min_value=48, max_value=400,
    ),
    OperatorKey(
        "SITE_EVAL_CONCURRENCY", _SEC_SITE_EVAL, "int", 1,
        "Answers in flight at once (1..4), never more than the stop allows, each followed by the pause "
        "and charged against the ceiling before it is asked; question generation stays one call at "
        "a time. Refused above REQUEST_MAX_CONCURRENT when that is set.",
        _EX_CHART, helm_path="siteEval.concurrency", chart_env=("SITE_EVAL_CONCURRENCY",),
        min_value=1, max_value=4,
    ),
    OperatorKey(
        "SITE_EVAL_STOP_AFTER_FAILURES", _SEC_SITE_EVAL, "int", 3,
        "Failed calls in a row (each generator call and each answer counts one, every step alike) "
        "that end the night as endpoint_pressure; no more are started (1..10).",
        _EX_CHART, helm_path="siteEval.stopAfterFailures", chart_env=("SITE_EVAL_STOP_AFTER_FAILURES",),
        min_value=1, max_value=10,
    ),
    # The release list the night runs when this is "default" (site_arms.DEFAULT_ARMS) is proposed
    # and awaits the maintainer's decision.
    OperatorKey(
        "SITE_EVAL_ARMS", _SEC_SITE_EVAL, "str", "",
        "Arms the night compares with the serving configuration, one per comparison, in order: "
        "KEY:value pairs joined by '+', arms joined by ',' (letters, digits and _ : + , only, "
        "so sh reads the value as one word however it is quoted). Unset or none: no arm; "
        "default: the release list (proposed). Keys from "
        "the allow-list in src/mainframe_rag/eval/site_arms.py, each value in its key's range "
        "and not the serving value.",
        _EX_CHART, helm_path="siteEval.arms", chart_env=("SITE_EVAL_ARMS",),
    ),

    # --- Optional ingest ---
    OperatorKey(
        "CORPUS_PVC", _SEC_INGEST, "str", "",
        "Caller-supplied corpus PVC name mounted read-only at /corpus during ingest.",
        _EX_MAP, helm_path="ingest.corpusPVC",
    ),
    OperatorKey(
        "INGEST_WORKERS", _SEC_INGEST, "int", 4,
        "CPU worker count for parallel PDF ingest.",
        _EX_CHART, helm_path="ingest.workers", chart_env=("INGEST_WORKERS",), min_value=1,
    ),
    OperatorKey(
        "EMBED_REQUEST_MAX_CHARS", _SEC_INGEST, "int", 48000,
        "Total input characters per dense embed request during ingest (1000..1000000).",
        _EX_CHART, helm_path="ingest.embedRequestMaxChars",
        chart_env=("EMBED_REQUEST_MAX_CHARS",), min_value=1000, max_value=1000000,
    ),
    OperatorKey(
        "EMBED_REQUEST_MAX_INPUTS", _SEC_INGEST, "int", 16,
        "Inputs per dense embed request during ingest (1..256).",
        _EX_CHART, helm_path="ingest.embedRequestMaxInputs",
        chart_env=("EMBED_REQUEST_MAX_INPUTS",), min_value=1, max_value=256,
    ),
    OperatorKey(
        "EMBED_TIMEOUT_S", _SEC_INGEST, "float", 60.0,
        "Read timeout in seconds of each dense embed request during ingest (10..600; the agent's is not keyed).",
        _EX_CHART, helm_path="ingest.embedTimeoutSeconds",
        chart_env=("EMBED_TIMEOUT_S",), min_value=10.0, max_value=600.0,
    ),
    OperatorKey(
        "QDRANT_INGEST_TIMEOUT_S", _SEC_INGEST, "int", 120,
        "Timeout in seconds of the ingest and generations Jobs' Qdrant client calls (30..600).",
        _EX_CHART, helm_path="ingest.qdrantIngestTimeoutSeconds",
        chart_env=("QDRANT_INGEST_TIMEOUT_S",), min_value=30, max_value=600,
    ),
    OperatorKey(
        "INGEST_TIMEOUT", _SEC_INGEST, "int", 3600,
        "Seconds ingest.sh waits for job/ingest completion.",
        _EX_PRE, min_value=1,
    ),
    OperatorKey(
        "INGEST_WORK_SIZE", _SEC_INGEST, "str", "100Gi",
        "Size of the ingest-work scratch PVC (empty = 100Gi).",
        _EX_MAP, helm_path="ingest.workSize",
    ),
    OperatorKey(
        "INGEST_REINGEST", _SEC_INGEST, "bool", False,
        "Force full rebuild/repair ingest (--reingest).",
        _EX_MAP, helm_path="ingest.reingest",
    ),
    OperatorKey(
        "INGEST_RETIRE_DOCS", _SEC_INGEST, "str", "",
        "Comma- or newline-separated DOCID[@SOURCEREV] entries approved for removal.",
        _EX_MAP, helm_path="ingest.retireDocs",
    ),
    OperatorKey(
        "INGEST_AUTHORIZE_FROM_CATALOG", _SEC_INGEST, "bool", False,
        "Approve retirement of live-published revisions when inventory was lost (requires INGEST_RETIRE_DOCS).",
        _EX_MAP, helm_path="ingest.authorizeFromCatalog",
    ),
    OperatorKey(
        "INGEST_ALIAS_PUBLISH", _SEC_INGEST, "bool", True,
        "Deprecated alias-publication switch (in-place ingest was retired; unset or true only).",
        _BASE | frozenset({"preflight"}),
        deprecated="in-place ingest was retired (#360); alias publication is always on — remove INGEST_ALIAS_PUBLISH",
    ),
    OperatorKey(
        "INGEST_EXTRA_PATCH", _SEC_INGEST, "path", "",
        "CI-rehearsal-only strategic-merge resource patch for job/ingest (requires CI_REHEARSAL=1).",
        _BASE | frozenset({"preflight"}), ci_rehearsal_only=True,
    ),

    # --- Collection distribution policy ---
    OperatorKey(
        "QDRANT_SHARD_NUMBER", _SEC_POLICY, "int", 6,
        "Logical Qdrant shard count for corpus and completion collections (preset 6).",
        _EX_CHART, helm_path="ingest.collectionPolicy.shardNumber",
        chart_env=("QDRANT_SHARD_NUMBER",), min_value=1,
    ),
    OperatorKey(
        "QDRANT_REPLICATION_FACTOR", _SEC_POLICY, "int", 3,
        "Qdrant shard replication factor (preset 3).",
        _EX_CHART, helm_path="ingest.collectionPolicy.replicationFactor",
        chart_env=("QDRANT_REPLICATION_FACTOR",), min_value=1,
    ),
    OperatorKey(
        "QDRANT_WRITE_CONSISTENCY_FACTOR", _SEC_POLICY, "int", 2,
        "Required Qdrant write acknowledgements (preset 2; must be <= QDRANT_REPLICATION_FACTOR).",
        _EX_CHART, helm_path="ingest.collectionPolicy.writeConsistencyFactor",
        chart_env=("QDRANT_WRITE_CONSISTENCY_FACTOR",), min_value=1,
    ),
    OperatorKey(
        "QDRANT_PEER_URLS", _SEC_POLICY, "str", "",
        "Comma-separated direct per-pod Qdrant REST URLs for RF>1 placement verification.",
        _EX_CHART, helm_path="ingest.peerUrls", chart_env=("QDRANT_PEER_URLS",),
    ),

    # --- Forbid list ---
    OperatorKey(
        "EMBED_MODE", _SEC_FORBID, "enum", "vllm",
        "Embedding mode; hash is CI/dev only and always refused in air-gap manifests.",
        _EX_PRE, allowed_values=("vllm",),
    ),

    # --- Gateway TLS trust bundle ---
    OperatorKey(
        "GATEWAY_CA_CONFIGMAP", _SEC_GW_CA, "str", "",
        "Optional ConfigMap name in NAMESPACE holding key ca-bundle.crt for gateway TLS trust.",
        _EX_MAP, helm_path="gateway.caConfigMapName",
    ),

    # --- CLI / stage controls ---
    OperatorKey(
        "AIRGAP_ENV", _SEC_CLI, "path", "",
        "Explicit path to operator env file (must be a readable regular file when set; default ./airgap.env).",
        _BASE | frozenset({"preflight"}),
    ),
    OperatorKey(
        "AIRGAP_DRYRUN", _SEC_CLI, "bool", False,
        "Preview/render-only interlock (1/true/yes previews without cluster mutation; 0/false/no runs live).",
        _BASE | frozenset({"preflight"}),
    ),
    OperatorKey(
        "KC", _SEC_CLI, "str", "",
        "Kubernetes CLI override (defaults to kubectl if present, else oc).",
        _BASE | frozenset({"preflight"}),
    ),

    # --- Bundle packing and transfer ---
    OperatorKey(
        "AIRGAP_APP_REGISTRY", _SEC_PACK, "str", "",
        "Source app image registry override for pack.sh (defaults to ghcr.io/<GHCR_OWNER>).",
        _BASE | frozenset({"preflight"}),
    ),
    OperatorKey(
        "GHCR_OWNER", _SEC_PACK, "str", "",
        "GitHub Container Registry owner for pack.sh (inferred from git origin when unset).",
        _BASE | frozenset({"preflight"}),
    ),
    OperatorKey(
        "AIRGAP_TASK_ARCHIVE", _SEC_PACK, "path", "",
        "Local path to pinned Task archive used by pack.sh instead of downloading.",
        _BASE | frozenset({"preflight"}),
    ),
    OperatorKey(
        "SNEAKERNET_SIGNING_KEY", _SEC_PACK, "path", "",
        "PEM private signing key path used by pack.sh on the connected pack host.",
        _BASE | frozenset({"preflight"}),
    ),
    OperatorKey(
        "SNEAKERNET_KEY_TRUSTED", _SEC_PACK, "bool", False,
        "Mark pack.sh bundle MANIFEST signed: true when using a production-custody signing key.",
        _BASE | frozenset({"preflight"}),
    ),
    OperatorKey(
        "AIRGAP_BUNDLE_DIR", _SEC_PACK, "path", "",
        "Directory holding unpacked bundle artifacts for load.sh (default ./dist or ..).",
        _BASE | frozenset({"preflight"}),
    ),
    OperatorKey(
        "AIRGAP_WORKSPACE", _SEC_PACK, "path", "qdrant-pdf-rag",
        "Target directory cloned from repo.bundle by bootstrap.sh.",
        _BASE | frozenset({"preflight"}),
    ),

    # --- Smoke and trace verification ---
    OperatorKey(
        "QUERY", _SEC_SMOKE, "str", "IEA500I operator message",
        "Literal search query sent by smoke.sh against /v1/search.",
        _BASE | frozenset({"preflight"}),
    ),
    OperatorKey(
        "TRACE_QUERY_URL", _SEC_SMOKE, "str", "",
        "Trace backend query URL for smoke.sh (defaults to http://openobserve:5080 when bundled).",
        _BASE | frozenset({"preflight"}),
    ),
    OperatorKey(
        "TRACE_QUERY_USER", _SEC_SMOKE, "str", "",
        "Trace backend query username for smoke.sh (read from openobserve-credentials Secret when bundled).",
        _BASE | frozenset({"preflight"}),
    ),
    OperatorKey(
        "TRACE_QUERY_PASSWORD", _SEC_SMOKE, "str", "",
        "Trace backend query password for smoke.sh (read from Secret when bundled; never printed).",
        _BASE | frozenset({"preflight"}), sensitive=True,
    ),
    OperatorKey(
        "TRACE_TIMEOUT", _SEC_SMOKE, "int", 60,
        "Seconds smoke.sh waits for a v1.search trace span to land in OpenObserve.",
        _BASE | frozenset({"preflight"}), min_value=1,
    ),
)

# Each tunable declared in scripts/airgap/tunables.py is an entry of this registry, built
# from its declaration alone. It is set in the operator file or the environment; the Task
# bridge does not carry it. A default outside the operator range is shown as unset.
OPERATOR_KEYS += tuple(
    OperatorKey(
        tunable.name, _tunables.SECTION, tunable.kind,  # type: ignore[arg-type]
        None if tunable.unset_means else tunable.default, tunable.description,
        frozenset({"shell_snapshot", "example", "preflight", "tunable"}),
        min_value=tunable.minimum, max_value=tunable.maximum, allowed_values=tunable.choices,
    )
    for tunable in _tunables.TUNABLES
)

OPERATOR_KEYS_BY_NAME: dict[str, OperatorKey] = {entry.name: entry for entry in OPERATOR_KEYS}
if len(OPERATOR_KEYS_BY_NAME) != len(OPERATOR_KEYS):
    raise RuntimeError("an operator key is declared twice (operator_keys.py and tunables.py hold one list)")


def operator_env_keys() -> tuple[str, ...]:
    """Sorted canonical OPERATOR_ENV_KEYS list for `scripts/airgap/common.sh`."""
    return tuple(sorted(entry.name for entry in OPERATOR_KEYS if "shell_snapshot" in entry.surfaces))


def retired_key_names() -> tuple[str, ...]:
    """Sorted canonical retired key names (from `model_config.RETIRED_KEYS`)."""
    return tuple(sorted(key for key, _, _ in RETIRED_KEYS))


def task_bridge_keys() -> tuple[str, ...]:
    """Sorted canonical TASK_OP_KEYS list for `taskfiles/airgap.yml` (operator + retired keys)."""
    names = {entry.name for entry in OPERATOR_KEYS if "task_bridge" in entry.surfaces}
    names.update(retired_key_names())
    return tuple(sorted(names))


def example_keys() -> tuple[str, ...]:
    """Sorted operator keys documented in `airgap.env.example`."""
    return tuple(sorted(entry.name for entry in OPERATOR_KEYS if "example" in entry.surfaces))


def render_operator_env_keys_line() -> str:
    """Exact `OPERATOR_ENV_KEYS="..."` assignment line for `scripts/airgap/common.sh`."""
    return f'OPERATOR_ENV_KEYS="{" ".join(operator_env_keys())}"'


def render_taskfile_bridge() -> str:
    """Exact `env: &operator_env` block for `taskfiles/airgap.yml` (mechanical Verifier diff)."""
    keys = task_bridge_keys()
    lines = [
        "    env: &operator_env",
        f'      TASK_OP_KEYS: "{" ".join(keys)}"',
    ]
    for key in keys:
        lines.append(f"      TASK_{key}: '{{{{.{key}}}}}'")
    return "\n".join(lines)


def check_sync(root: Path) -> list[str]:
    """Verify every declared surface matches this registry. Returns list of drift findings."""
    findings: list[str] = []

    # 1. common.sh OPERATOR_ENV_KEYS
    common_path = root / "scripts" / "airgap" / "common.sh"
    common_text = common_path.read_text(encoding="utf-8")
    m_common = re.search(r'^OPERATOR_ENV_KEYS="([^"]+)"', common_text, re.MULTILINE)
    if not m_common:
        findings.append("scripts/airgap/common.sh: missing OPERATOR_ENV_KEYS assignment")
    else:
        have = m_common.group(1).split()
        want = list(operator_env_keys())
        if have != want:
            missing = sorted(set(want) - set(have))
            extra = sorted(set(have) - set(want))
            if missing or extra:
                findings.append(f"scripts/airgap/common.sh: OPERATOR_ENV_KEYS mismatch (missing={missing}, extra={extra})")
            else:
                findings.append("scripts/airgap/common.sh: OPERATOR_ENV_KEYS is not in canonical sorted order")

    # 1b. common.sh _RETIRED_ENV_KEYS must equal model_config.RETIRED_KEYS: a drift would silently
    # stop file-only retired settings from being exported (and refused).
    m_retired = re.search(r'^_RETIRED_ENV_KEYS="([^"]+)"', common_text, re.MULTILINE)
    if not m_retired:
        findings.append("scripts/airgap/common.sh: missing _RETIRED_ENV_KEYS assignment")
    else:
        have_retired = m_retired.group(1).split()
        want_retired = list(retired_key_names())
        if sorted(have_retired) != want_retired:
            missing_retired = sorted(set(want_retired) - set(have_retired))
            extra_retired = sorted(set(have_retired) - set(want_retired))
            findings.append(
                "scripts/airgap/common.sh: _RETIRED_ENV_KEYS mismatch "
                f"(missing={missing_retired}, extra={extra_retired})"
            )

    # 2. taskfiles/airgap.yml bridge block
    taskfile_path = root / "taskfiles" / "airgap.yml"
    taskfile_text = taskfile_path.read_text(encoding="utf-8")
    expected_block = render_taskfile_bridge()
    if expected_block not in taskfile_text:
        findings.append(
            "taskfiles/airgap.yml: operator_env bridge block does not match `operator_keys.py --taskfile-bridge`"
        )

    # 3. airgap.env.example keys and section headers
    example_path = root / "airgap.env.example"
    example_text = example_path.read_text(encoding="utf-8")
    have_example = set(re.findall(r"(?m)^#?[ \t]*([A-Z][A-Z0-9_]*)=.*", example_text))
    want_example = set(example_keys()) | set(ci_only_example_keys(root))
    if have_example != want_example:
        missing = sorted(want_example - have_example)
        extra = sorted(have_example - want_example)
        findings.append(f"airgap.env.example: key mismatch (missing={missing}, extra={extra})")
    have_sections = set(re.findall(r"(?m)^# --- (.+?) ---$", example_text))
    for entry in OPERATOR_KEYS:
        if "example" in entry.surfaces and entry.section not in have_sections:
            findings.append(f"airgap.env.example: missing section header '# --- {entry.section} ---' for {entry.name}")

    # 4. tests/fixtures/extension-surface.json
    ext_path = root / "tests" / "fixtures" / "extension-surface.json"
    if ext_path.is_file():
        ext = json.loads(ext_path.read_text(encoding="utf-8"))
        have_ext = set(ext.get("current", {}).get("airgap_env_keys", []))
        if have_ext != want_example:
            missing = sorted(want_example - have_ext)
            extra = sorted(have_ext - want_example)
            findings.append(
                f"tests/fixtures/extension-surface.json: airgap_env_keys mismatch (missing={missing}, extra={extra})"
                " (run scripts/extension_surface.py --write)"
            )
        have_ret = set(ext.get("current", {}).get("retired_env_keys", []))
        want_ret = set(retired_key_names())
        if have_ret != want_ret:
            findings.append(
                f"tests/fixtures/extension-surface.json: retired_env_keys mismatch "
                f"(missing={sorted(want_ret - have_ret)}, extra={sorted(have_ret - want_ret)})"
            )

    # 5. Bounds: the chart schema and the preflight tables carry the
    # registry range of every bounded key, so a drifted minimum fails here.
    schema_path = root / "charts" / "mainframe-rag" / "values.schema.json"
    if schema_path.is_file():
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        for entry in OPERATOR_KEYS:
            if entry.helm_path is None or (entry.min_value is None and entry.max_value is None):
                continue
            node: object = schema
            for part in entry.helm_path.split("."):
                node = node.get("properties", {}).get(part) if isinstance(node, dict) else None
            if not isinstance(node, dict):
                findings.append(f"values.schema.json: no schema for {entry.helm_path} ({entry.name})")
            elif (node.get("minimum"), node.get("maximum")) != (entry.min_value, entry.max_value):
                findings.append(
                    f"values.schema.json: {entry.helm_path} range {(node.get('minimum'), node.get('maximum'))}"
                    f" != registry {(entry.min_value, entry.max_value)} ({entry.name})"
                )
    for table in PREFLIGHT_BOUNDS_TABLES:
        for name, (field, minimum, maximum) in getattr(_model_config, table).items():
            key = OPERATOR_KEYS_BY_NAME.get(name)
            if key is None:
                findings.append(f"model_config.{table}: {name} is not a registry key")
            elif (minimum, maximum) != (key.min_value, key.max_value) or not (
                key.helm_path or ""
            ).endswith("." + field) and key.helm_path != field:
                findings.append(
                    f"model_config.{table}: {name} ({field}, {minimum}..{maximum}) != registry"
                    f" ({key.helm_path}, {key.min_value}..{key.max_value})"
                )

    # 6. Tunables: the example block and the chart schema subtree are generated.
    # Both generators, in the order to run them: the fixture is read from what --write gives.
    regenerate = " (run operator_keys.py --write, then scripts/extension_surface.py --write)"
    if _tunables.example_block() not in example_text:
        findings.append("airgap.env.example: the site tunables block differs from scripts/airgap/tunables.py"
                        + regenerate)
    if schema_path.is_file() and schema.get("properties", {}).get("tunables") != _tunables.schema():
        findings.append("values.schema.json: the tunables subtree differs from scripts/airgap/tunables.py"
                        + regenerate)
    return findings


def write_generated(root: Path) -> None:
    """Rewrite every generated region a tunable entry owns. The Task bridge is not one."""
    def replace(path: Path, pattern: str, text: str) -> None:
        old = path.read_text(encoding="utf-8")
        new, count = re.subn(pattern, lambda _match: text, old, count=1, flags=re.MULTILINE | re.DOTALL)
        if count != 1:
            raise SystemExit(f"FAIL: {path.relative_to(root)}: generated region not found")
        if new != old:
            path.write_text(new, encoding="utf-8")

    replace(root / "scripts" / "airgap" / "common.sh", r'^OPERATOR_ENV_KEYS="[^"]+"', render_operator_env_keys_line())
    replace(root / "airgap.env.example",
            re.escape(_tunables.EXAMPLE_BEGIN) + r".*?" + re.escape(_tunables.EXAMPLE_END), _tunables.example_block())
    replace(root / "charts" / "mainframe-rag" / "values.schema.json", r'^    "tunables": [^\n]*$', _tunables.schema_line())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Air-gap operator configuration key registry.")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--operator-env-keys", action="store_true", help="Print canonical common.sh OPERATOR_ENV_KEYS line.")
    group.add_argument("--taskfile-bridge", action="store_true", help="Print canonical taskfiles/airgap.yml operator_env block.")
    group.add_argument("--check", action="store_true", help="Verify all surfaces match the registry.")
    group.add_argument("--write", action="store_true",
                       help="Rewrite the regions generated from scripts/airgap/tunables.py (not the Task bridge).")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2], help="Repository root.")
    args = parser.parse_args(argv)

    if args.operator_env_keys:
        print(render_operator_env_keys_line())
        return 0
    if args.taskfile_bridge:
        print(render_taskfile_bridge())
        return 0
    if args.write:
        write_generated(args.root)
        return 0
    if args.check:
        findings = check_sync(args.root)
        if findings:
            for item in findings:
                print(f"FAIL: {item}", file=sys.stderr)
            return 1
        print(f"OK: {len(OPERATOR_KEYS)} operator keys in sync across all surfaces")
        return 0
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
