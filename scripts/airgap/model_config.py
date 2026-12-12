"""Pure validation of resolved nonsecret model configuration for air-gap launchers.

network_policy and the *_config validators are the one owner of their rules,
shared by validate.sh (this module's main), airgap:config check
(config_tool.py) and map_values.py.
"""

from __future__ import annotations

import json
import math
import os
import re
import ssl
import sys
from collections.abc import Mapping
from fractions import Fraction
from urllib.parse import urlsplit

try:
    from scripts.airgap import tunables
except ModuleNotFoundError:
    # Run as a file (python3 -I): the sibling, searched after the standard library.
    sys.path.append(os.path.dirname(os.path.abspath(__file__)))
    import tunables  # type: ignore[no-redef]

REASONING_INTEGER_FIELDS = {
    "LLM_MAX_MODEL_LEN": ("maxModelLen", 512, 1048576),
    "LLM_RESERVED_OUTPUT_TOKENS": ("reservedOutputTokens", 128, 65536),
    "LLM_THINKING_RESERVE_TOKENS_SIMPLE": ("thinkingReserveTokensSimple", 0, 65536),
    "LLM_THINKING_RESERVE_TOKENS_COMPLEX": ("thinkingReserveTokensComplex", 0, 65536),
    # Chat history caps: prior turns kept, characters kept per prior turn.
    "CHAT_MAX_TURNS": ("chatMaxTurns", 1, 200),
    "CHAT_MAX_PRIOR_TURN_CHARS": ("chatMaxPriorTurnChars", 200, 200000),
    # Retrieval depth: hits per answer, chunks kept per manual.
    "ANSWER_HIT_LIMIT": ("answerHitLimit", 1, 100),
    "RETRIEVE_MAX_CHUNKS_PER_DOC": ("retrieveMaxChunksPerDoc", 1, 10),
    # Tokens priced per pasted image, then pasted-image limits (only the agent
    # hop reads them): config.Settings bounds.
    "LLM_IMAGE_TOKEN_RESERVE": ("imageTokenReserve", 256, 65536),
    "CHAT_IMAGE_MAX_BYTES": ("chatImageMaxBytes", 1024, 20971520),
    "CHAT_IMAGE_MAX_COUNT": ("chatImageMaxCount", 1, 8),
    "CHAT_IMAGE_MAX_PIXELS": ("chatImageMaxPixels", 4096, 33554432),
}
# Dense embed request bounds for the ingest Job: config.Settings bounds.
INGEST_INTEGER_FIELDS = {
    "EMBED_REQUEST_MAX_CHARS": ("embedRequestMaxChars", 1000, 1000000),
    "EMBED_REQUEST_MAX_INPUTS": ("embedRequestMaxInputs", 1, 256),
    # Operator bounds inside the unbounded Settings field; default 120.
    "QDRANT_INGEST_TIMEOUT_S": ("qdrantIngestTimeoutSeconds", 30, 600),
}
# Decimal seconds for the ingest Job: operator bounds inside the
# unbounded Settings float (default 60); the agent's embed timeout is not keyed.
INGEST_SECONDS_FIELDS = {
    "EMBED_TIMEOUT_S": ("embedTimeoutSeconds", 10, 600),
}
# Embedding-model input bound: operator bounds inside the Settings
# 0..1000000 (unset keeps 0 = unbounded). It decides refusal, so one value
# renders into every pod that reads it (agent + ingest).
EMBEDDING_INTEGER_FIELDS = {
    "EMBED_MAX_INPUT_CHARS": ("maxInputChars", 1000, 1000000),
}
REASONING_EFFORT_FIELDS = {
    "LLM_REASONING_EFFORT_SIMPLE": "reasoningEffortSimple",
    "LLM_REASONING_EFFORT_COMPLEX": "reasoningEffortComplex",
}
REASONING_EFFORTS = ("low", "medium", "high", "xhigh")
# Mirrors config.Settings defaults; tests pin both sides.
REASONING_EFFORT_DEFAULTS = {"LLM_REASONING_EFFORT_SIMPLE": "medium", "LLM_REASONING_EFFORT_COMPLEX": "medium",
                             "LLM_REASONING_EFFORTS": "low,medium,xhigh"}
# Model request arguments. Mirrors mainframe_rag.model_args, which the
# bastion preflight cannot import; tests pin the constants and the refusals of
# both sides in step. Empty keeps the application default.
EXTRA_BODY_KEY = "LLM_EXTRA_BODY"
EXTRA_BODY_MAX_CHARS = 4096
EXTRA_BODY_PROTECTED_KEYS = ("model", "messages", "stream", "stream_options")
EXTRA_BODY_OWNED_KEYS = {
    "max_tokens": "LLM_RESERVED_OUTPUT_TOKENS and the thinking reserves",
    "max_completion_tokens": "LLM_RESERVED_OUTPUT_TOKENS and the thinking reserves",
    "temperature": "LLM_TEMPERATURE",
    "reasoning_effort": "LLM_EFFORT_TRANSPORT and the effort settings",
}
EFFORT_TRANSPORT_KEY = "LLM_EFFORT_TRANSPORT"
EFFORT_TRANSPORTS = ("top_level", "chat_template", "none")
MODEL_ARGUMENT_ENV_KEYS = (EXTRA_BODY_KEY, EFFORT_TRANSPORT_KEY)
# Prompt-count source. Mirrors config.TOKEN_COUNT_SOURCES; a test pins both
# sides. Empty keeps the application default (auto).
TOKEN_COUNT_SOURCE_KEY = "LLM_TOKEN_COUNT_SOURCE"
TOKEN_COUNT_SOURCES = ("tokenize", "completion_usage", "auto", "estimate")
# Antecedent-anchored follow-up retrieval: optional boolean, exclusive
# with CHAT_CONDENSE_ENABLED. The refusal mirrors config.CHAT_FOLLOWUP_MODES_CONFLICT
# (a test pins both sides).
FOLLOWUP_ANCHOR_KEY = "CHAT_FOLLOWUP_ANCHOR_ENABLED"
CHAT_FOLLOWUP_MODES_CONFLICT = (
    "CHAT_CONDENSE_ENABLED and CHAT_FOLLOWUP_ANCHOR_ENABLED are mutually exclusive; enable at most one"
)
# Optional booleans; empty keeps the Settings default (coding mode, candidate
# selection and neighbour expansion on; SPL mode, pasted images and research mode off).
CODING_MODE_KEY = "ANSWER_CODING_MODE_ENABLED"
SPL_MODE_KEY = "ANSWER_SPL_MODE_ENABLED"
CHAT_IMAGES_KEY = "CHAT_IMAGES_ENABLED"
RESEARCH_MODE_KEY = "RESEARCH_MODE_ENABLED"
SELECT_KEY = "ANSWER_SELECT_ENABLED"
EXPAND_KEY = "ANSWER_EXPAND_ENABLED"
REASONING_ENV_KEYS = (*REASONING_INTEGER_FIELDS, *REASONING_EFFORT_FIELDS, "LLM_REASONING_EFFORTS", "LLM_STREAM",
                      *MODEL_ARGUMENT_ENV_KEYS, TOKEN_COUNT_SOURCE_KEY, FOLLOWUP_ANCHOR_KEY, CODING_MODE_KEY,
                      SPL_MODE_KEY, CHAT_IMAGES_KEY, RESEARCH_MODE_KEY, SELECT_KEY, EXPAND_KEY)

# Request admission and total deadline. Empty keeps the chart default
# (deadline 270; admission 4/4/30; body cap/budget 24/128 MiB); zero is an
# explicit selection. Limits match config.Settings and the chart schema. The
# route timeout (the Open WebUI Route's HAProxy timeout, chart route.timeoutSeconds) is
# ROUTE_TIMEOUT_S, 300 s while unset; a nonzero request deadline stays at least 1 s below it.
# Its range is the chart schema's: no agent deadline can use a route timeout above 3600 s
# (the request deadline's own ceiling), which would only hold a silent connection open.
ROUTE_TIMEOUT_SECONDS = 300
ROUTE_TIMEOUT_KEY = "ROUTE_TIMEOUT_S"
ROUTE_TIMEOUT_RANGE = (1, 3600)
# ADR-0017 D6's interim rule: a tool-research turn's operation deadline (its own deadline when
# set, else the request deadline) stays below 300 s until the paced slow-model check over the
# whole path; a raised route timeout alone does not lift it. TOOL_RESEARCH_SPLUNK_PACED_CHECK=true
# (the operator's record of the check) lifts it, and the route timeout's bound is then the
# deadline's (decided 2026-12-10).
OPERATION_DEADLINE_INTERIM_S = 300
REQUEST_INTEGER_FIELDS = {
    "REQUEST_DEADLINE_S": ("requestDeadlineSeconds", 0, 3600),
    "REQUEST_MAX_CONCURRENT": ("requestMaxConcurrent", 0, 1000),
    "REQUEST_QUEUE_MAX": ("requestQueueMax", 0, 1000),
    # Request-body bounds, bytes per agent replica; budget >= cap.
    "REQUEST_MAX_BODY_BYTES": ("requestMaxBodyBytes", 1048576, 268435456),
    "REQUEST_BODY_BUDGET_BYTES": ("requestBodyBudgetBytes", 1048576, 4294967296),
}
# Chart defaults (charts/mainframe-rag/values.yaml, a test pins them) that the
# budget >= cap rule compares an empty side against.
REQUEST_BODY_DEFAULTS = {"requestMaxBodyBytes": 25165824, "requestBodyBudgetBytes": 134217728}
# The chart's requestQueueWaitSeconds, which the agent gets while REQUEST_QUEUE_WAIT_S is unset.
REQUEST_QUEUE_WAIT_DEFAULT_S = 30
REQUEST_WAIT_KEY = "REQUEST_QUEUE_WAIT_S"  # chart requestQueueWaitSeconds, 0..300, decimal
REQUEST_ENV_KEYS = (*REQUEST_INTEGER_FIELDS, REQUEST_WAIT_KEY, ROUTE_TIMEOUT_KEY)

MODEL_CONFIG_KEYS = (
    "GATEWAY_BASE_URL", "EMBED_BASE_URL", "EMBED_MODEL",
    "LLM_BASE_URL", "LLM_MODEL_REASONING", "RERANK_BASE_URL",
    "CONTEXT_LLM_BASE_URL", "CONTEXT_LLM_MODEL", "CONTEXTUAL_EMBED_ENABLED",
    *REASONING_ENV_KEYS,
    *REQUEST_ENV_KEYS,
    *INGEST_INTEGER_FIELDS,
    *INGEST_SECONDS_FIELDS,
    *EMBEDDING_INTEGER_FIELDS,
)

# Operator booleans that fail closed on any non-boolean spelling. One parser
# for preflight and the values mapper (map_values.strict_bool wraps it).
OPERATOR_BOOL_KEYS = (
    "CONTEXTUAL_EMBED_ENABLED", "INGEST_ALIAS_PUBLISH",
    "INGEST_REINGEST", "INGEST_AUTHORIZE_FROM_CATALOG", "CHAT_CONDENSE_ENABLED", "LLM_STREAM", "AGENT_NETWORK_POLICY",
    "FEEDBACK_ENABLED", "OPENWEBUI_ENABLED", "CHAT_FOLLOWUP_ANCHOR_ENABLED", "ANSWER_CODING_MODE_ENABLED",
    "ANSWER_SPL_MODE_ENABLED", "OPENWEBUI_RATINGS_ENABLED", "CHAT_IMAGES_ENABLED", "RESEARCH_MODE_ENABLED",
    "ANSWER_SELECT_ENABLED", "ANSWER_EXPAND_ENABLED", "SPLUNK_GATEWAY_ENABLED", "GITLAB_GATEWAY_ENABLED",
    "ZOS_READ_ENABLED", "ZOS_READ_DRY_RUN", "ZOS_FTP_PLAIN_ACCEPTED", "TOOL_RESEARCH_ENABLED",
    "SITE_EVAL_ENABLED", "TOOL_RESEARCH_SPLUNK_PACED_CHECK",
)

# Agent ingress NetworkPolicy: default ON; the allow-list names
# extra namespaces that may reach the agent HTTP port.
NETWORK_POLICY_KEY = "AGENT_NETWORK_POLICY"
NETWORK_POLICY_NAMESPACES_KEY = "AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES"
_DNS_LABEL = re.compile(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?")


# The operator boolean keys' one reading (tunables.py, where a lifted range reads its key too).
parse_strict_bool = tunables.parse_strict_bool


# Keys earlier releases honoured and the current code ignores: any non-empty value refuses, so an
# upgrade cannot silently run with a different registry, namespace, embedding origin or tracing.
# (key, retiring commit, fixed migration text).
RETIRED_KEYS: tuple[tuple[str, str, str], ...] = (
    ("REGISTRY_INTERNAL", "547d04d", "set INTERNAL_REGISTRY and remove it"),
    ("OPENSHIFT_NAMESPACE", "547d04d", "set NAMESPACE and remove it"),
    (
        "VLLM_BASE_URL",
        "547d04d",
        ("set EMBED_BASE_URL to the old value plus /v1 (clients append /embeddings to a base "
         "that must end in /v1; do not repeat /v1), then remove it"),
    ),
    (
        "JAEGER_ENABLED",
        "d7765dc",
        "remove it; OTEL_EXPORTER_OTLP_ENDPOINT selects the collector (off disables tracing)",
    ),
    (
        "JAEGER_QUERY_URL",
        "d7765dc",
        "remove it; airgap:smoke reads TRACE_QUERY_URL, TRACE_QUERY_USER and TRACE_QUERY_PASSWORD",
    ),
    (
        "AGENT_ROUTE",
        "013b33b",
        ("remove it; no Route reaches the agent any more (ADR-0018). Check for one first "
         "(oc get route rag-agent): deploy deletes it before the release"),
    ),
    (
        "UI_ENABLED",
        "8a5e606",
        "remove it; the operator console was removed and Open WebUI is the only front end",
    ),
)


# d53595e's example pointed OTEL_EXPORTER_OTLP_ENDPOINT at the bundled Jaeger
# Service. Any set endpoint now means an external collector (no OpenObserve),
# so that value would drop every trace silently.
OTEL_ENDPOINT_KEY = "OTEL_EXPORTER_OTLP_ENDPOINT"
_RETIRED_JAEGER_HOST = re.compile(r"jaeger(\.[a-z0-9-]+\.svc(\.[a-z0-9.-]*)?)?")
_JAEGER_ENDPOINT_MESSAGE = (
    "points at the retired in-cluster Jaeger; unset it to use the bundled OpenObserve "
    "collector, or set your external collector"
)


def _points_at_retired_jaeger(raw: str) -> bool:
    candidate = raw.strip()
    if "://" not in candidate:
        return False  # not a URL: the endpoint validator refuses it with its own message
    try:
        host = urlsplit(candidate).hostname or ""
    except ValueError:
        return False
    return _RETIRED_JAEGER_HOST.fullmatch(host.lower().rstrip(".")) is not None


def require_no_retired_keys(values: Mapping[str, str]) -> None:
    """Refuse every retired key that carries a non-empty value, and a tracing
    endpoint naming the retired in-cluster Jaeger Service. One fixed message
    lists them all; values are never echoed. Empty or absent is fine."""
    lines = [
        f"  {key} (retired in {ref}): {text}"
        for key, ref, text in RETIRED_KEYS
        if values.get(key, "") != ""
    ]
    if _points_at_retired_jaeger(values.get(OTEL_ENDPOINT_KEY, "")):
        lines.append(f"  {OTEL_ENDPOINT_KEY} (retired in d7765dc): {_JAEGER_ENDPOINT_MESSAGE}")
    if lines:
        raise ValueError(
            "retired airgap.env keys are set and no longer read; apply the migration "
            "or empty/remove each key before any cluster change:\n" + "\n".join(lines)
        )


def require_in_place_retired(raw: str) -> None:
    """In-place ingest was retired: INGEST_ALIAS_PUBLISH may be unset
    or true, and an explicit false fails closed instead of being ignored."""
    if not parse_strict_bool("INGEST_ALIAS_PUBLISH", raw, True):
        raise ValueError(
            "in-place ingest was retired (#360): alias publication is the only "
            "ingest mode; unset INGEST_ALIAS_PUBLISH"
        )


def network_policy(values: Mapping[str, str]) -> tuple[bool, list[str]]:
    """(enabled, allowed namespaces) for the agent ingress NetworkPolicy. The list is comma-separated
    DNS-1123 labels (no spaces, empties or repeats); anything else, or a list with the policy
    disabled, fails closed. Diagnostics name the key, never the value."""
    enabled = parse_strict_bool(NETWORK_POLICY_KEY, values.get(NETWORK_POLICY_KEY, ""), True)
    raw = values.get(NETWORK_POLICY_NAMESPACES_KEY, "")
    names = raw.split(",") if raw != "" else []
    if any(_DNS_LABEL.fullmatch(name) is None for name in names):
        raise ValueError(
            f"{NETWORK_POLICY_NAMESPACES_KEY} must be comma-separated namespace names "
            "(lowercase DNS-1123 labels, no spaces)"
        )
    if len(set(names)) != len(names):
        raise ValueError(f"{NETWORK_POLICY_NAMESPACES_KEY} must not repeat a namespace")
    if names and not enabled:
        raise ValueError(
            f"{NETWORK_POLICY_NAMESPACES_KEY} requires {NETWORK_POLICY_KEY} to be enabled: "
            "refusing an allow-list for a policy that is not rendered"
        )
    return enabled, names


# Answer-feedback service (ADR-0005), default OFF. The enabled flag
# is a strict boolean; the secret is the operator-created Secret holding the
# bearer token; size and retention are the operator's data decisions.
FEEDBACK_DEFAULT_STORAGE_SIZE = "10Gi"
FEEDBACK_DEFAULT_RETENTION_DAYS = 180  # ADR-0005; Settings bounds 1..3650
_DNS_SUBDOMAIN = re.compile(r"[a-z0-9](?:[-a-z0-9.]*[a-z0-9])?")
_QUANTITY = re.compile(r"[1-9][0-9]*(?:Mi|Gi|Ti)")


def feedback_config(values: Mapping[str, str]) -> dict[str, object] | None:
    """The feedback service selection, or None while off. Shapes are checked whenever a key is set,
    the secret only when enabled. Enabling without the agent NetworkPolicy fails closed (the bearer
    token would be the only ingress control). Diagnostics name the key, never the value."""
    enabled = parse_strict_bool("FEEDBACK_ENABLED", values.get("FEEDBACK_ENABLED", ""), False)
    secret = values.get("FEEDBACK_SECRET", "")
    if secret and (len(secret) > 253 or _DNS_SUBDOMAIN.fullmatch(secret) is None):
        raise ValueError("FEEDBACK_SECRET must be a DNS-subdomain Secret name")
    size = values.get("FEEDBACK_STORAGE_SIZE", "") or FEEDBACK_DEFAULT_STORAGE_SIZE
    if _QUANTITY.fullmatch(size) is None:
        raise ValueError("FEEDBACK_STORAGE_SIZE must be a quantity such as 10Gi (Mi, Gi or Ti)")
    raw_days = values.get("FEEDBACK_RETENTION_DAYS", "")
    days = FEEDBACK_DEFAULT_RETENTION_DAYS
    if raw_days != "":
        if re.fullmatch(r"[0-9]+", raw_days) is None or not 1 <= int(raw_days) <= 3650:
            raise ValueError("FEEDBACK_RETENTION_DAYS must be an integer from 1 to 3650")
        days = int(raw_days)
    if not enabled:
        return None
    if not secret:
        raise ValueError("FEEDBACK_SECRET is required when FEEDBACK_ENABLED=true "
                         "(operator-created Secret with data key service-token)")
    if not parse_strict_bool(NETWORK_POLICY_KEY, values.get(NETWORK_POLICY_KEY, ""), True):
        raise ValueError(
            f"FEEDBACK_ENABLED=true requires {NETWORK_POLICY_KEY} to be enabled: the "
            "feedback store's agent-only ingress limit is the NetworkPolicy; refusing to "
            "expose it on a bearer token alone"
        )
    return {"enabled": True, "secretName": secret, "storageSize": size, "retentionDays": days}


# Scheduled site evaluation, default off: the chart's siteEval values (one CronJob and one
# claim, both rag-site-eval). Unset keeps the chart default; the load defaults are the
# maintainer's (2026-12-08), the bounds as built and awaiting his decision. Bounds match
# values.schema.json (operator_keys.py --check compares them).
SITE_EVAL_INTEGER_FIELDS = {
    "SITE_EVAL_WINDOW_MINUTES": ("windowMinutes", 30, 720),
    "SITE_EVAL_MAX_CALLS": ("maxCalls", 102, 20000),
    "SITE_EVAL_ROWS": ("rows", 48, 400),
    "SITE_EVAL_CONCURRENCY": ("concurrency", 1, 4),
    "SITE_EVAL_STOP_AFTER_FAILURES": ("stopAfterFailures", 1, 10),
}
SITE_EVAL_SECONDS_FIELDS = {
    "SITE_EVAL_PAUSE_S": ("pauseSeconds", 0, 60),
}
_HH_MM = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")


def site_eval_config(values: Mapping[str, str]) -> dict[str, object] | None:
    """The chart's siteEval values: only the keys the operator set, or None while none is
    set, so an unset key renders nothing. Every set key is checked whatever the switch says, but
    SITE_EVAL_ARMS: the arms check runs in preflight, before any render, and the value passes
    through as typed. Diagnostics name the key and its range, never the value."""
    result: dict[str, object] = {}
    if values.get("SITE_EVAL_ENABLED", "") != "":
        result["enabled"] = parse_strict_bool("SITE_EVAL_ENABLED", values["SITE_EVAL_ENABLED"], False)
    start = values.get("SITE_EVAL_START", "")
    if start != "":
        if _HH_MM.fullmatch(start) is None:
            raise ValueError("SITE_EVAL_START must be a time HH:MM from 00:00 to 23:59")
        result["start"] = start
    result.update(_bounded_integers(values, SITE_EVAL_INTEGER_FIELDS))
    for name, (field, minimum, maximum) in SITE_EVAL_SECONDS_FIELDS.items():
        raw = values.get(name, "")
        if raw == "":
            continue
        if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", raw) or not minimum <= float(raw) <= maximum:
            raise ValueError(f"{name} must be a number from {minimum} to {maximum}")
        result[field] = float(raw) if "." in raw else int(raw)
    # The night's own agent process admits REQUEST_MAX_CONCURRENT requests (0: any number);
    # wider batches would be refused, each refusal a failed call. Known here only when both
    # keys are set; the night refuses the same plan with a record.
    admitted = values.get("REQUEST_MAX_CONCURRENT", "")
    width = result.get("concurrency")
    if isinstance(width, int) and re.fullmatch(r"[0-9]{1,6}", admitted) and 0 < int(admitted) < width:
        raise ValueError("SITE_EVAL_CONCURRENCY must not exceed REQUEST_MAX_CONCURRENT when that is set")
    if values.get("SITE_EVAL_ARMS", "") != "":
        # Verbatim: the arms check runs in preflight, before any render; the night parses it.
        result["arms"] = values["SITE_EVAL_ARMS"]
    return result or None


# Optional Open WebUI docs front end (ADR-0007). Default retention 30 days; the
# chart's purge sidecar enforces it.
OPENWEBUI_DEFAULT_RETENTION_DAYS = 30
OPENWEBUI_DEFAULT_STORAGE_SIZE = "10Gi"
_HOSTNAME = re.compile(r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?(?:\.[a-z0-9](?:[-a-z0-9]*[a-z0-9])?)+")
_PROVIDER_URL = re.compile(r"https://[^\s/]+(?:/\S*)?/\.well-known/openid-configuration")
_CLAIM = re.compile(r"[A-Za-z0-9_:/.-]+")
_SCOPES = re.compile(r"[A-Za-z0-9_:/.-]+(?: [A-Za-z0-9_:/.-]+)*")
# The roles-claim value the IdP issues to every signed-in user (docs/deploy.md).
OPENWEBUI_BASELINE_ROLE = "signed-in"
# The chart's scope set (values.yaml openwebui.oidc.scopes); AD FS sites set their own.
OPENWEBUI_DEFAULT_SCOPES = "openid email profile groups offline_access"
_NAME_LIST = re.compile(r"[^,\s]+(?:,[^,\s]+)*")
_CIDR = re.compile(r"(?:[0-9]{1,3}\.){3}[0-9]{1,3}/(?:[0-9]|[12][0-9]|3[0-2])")


_PEM_BLOCK = re.compile(r"-----BEGIN ([A-Z0-9 ]+)-----\r?\n(.*?)-----END \1-----", re.DOTALL)


def pem_certificates(text: str) -> bool:
    """True when text is only PEM CERTIFICATE blocks (whitespace between) that OpenSSL all loads.
    For the IdP, Splunk gateway and z/OS FTPS CA bundles; files/openwebui/ca_trust.py applies the
    same rule to the IdP bundle in the pod."""
    blocks = list(_PEM_BLOCK.finditer(text))
    if not blocks or _PEM_BLOCK.sub("", text).strip():
        return False
    for block in blocks:
        if block.group(1) != "CERTIFICATE":
            return False
        try:
            der = ssl.PEM_cert_to_DER_cert(block.group(0) + "\n")
            ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).load_verify_locations(cadata=der)
        except (ValueError, ssl.SSLError):
            return False
    return True


def openwebui_config(values: Mapping[str, str]) -> dict[str, object] | None:
    """The Open WebUI selection as chart values, or None while off. Shapes are checked whenever a key
    is set; Secret, host, OIDC client, roles and IdP CIDRs only when enabled (at least one CIDR: IdP
    egress is NetworkPolicy ipBlocks, which cannot match DNS). Diagnostics name keys, never values."""
    enabled = parse_strict_bool("OPENWEBUI_ENABLED", values.get("OPENWEBUI_ENABLED", ""), True)
    secret = values.get("OPENWEBUI_SECRET", "")
    if secret and (len(secret) > 253 or _DNS_SUBDOMAIN.fullmatch(secret) is None):
        raise ValueError("OPENWEBUI_SECRET must be a DNS-subdomain Secret name")
    host = values.get("OPENWEBUI_HOST", "")
    if host and (len(host) > 253 or _HOSTNAME.fullmatch(host) is None):
        raise ValueError("OPENWEBUI_HOST must be a lowercase DNS host name (no scheme or path)")
    raw_days = values.get("OPENWEBUI_RETENTION_DAYS", "")
    days = OPENWEBUI_DEFAULT_RETENTION_DAYS
    if raw_days != "":
        if re.fullmatch(r"[0-9]+", raw_days) is None or not 1 <= int(raw_days) <= 3650:
            raise ValueError("OPENWEBUI_RETENTION_DAYS must be an integer from 1 to 3650")
        days = int(raw_days)
    size = values.get("OPENWEBUI_STORAGE_SIZE", "") or OPENWEBUI_DEFAULT_STORAGE_SIZE
    if _QUANTITY.fullmatch(size) is None:
        raise ValueError("OPENWEBUI_STORAGE_SIZE must be a quantity such as 10Gi (Mi, Gi or Ti)")
    provider = values.get("OPENWEBUI_OIDC_PROVIDER_URL", "")
    if provider and _PROVIDER_URL.fullmatch(provider) is None:
        raise ValueError("OPENWEBUI_OIDC_PROVIDER_URL must be the https://.../.well-known/"
                         "openid-configuration URL of the identity team's client")
    client_id = values.get("OPENWEBUI_OIDC_CLIENT_ID", "")
    if client_id and (len(client_id) > 255 or re.search(r"[\s,]", client_id)):
        raise ValueError("OPENWEBUI_OIDC_CLIENT_ID must not contain spaces or commas")
    claims = {}
    for key, default in (("OPENWEBUI_OIDC_GROUP_CLAIM", "groups"),
                         ("OPENWEBUI_OIDC_ROLES_CLAIM", "roles"),
                         ("OPENWEBUI_OIDC_EMAIL_CLAIM", "email"),
                         ("OPENWEBUI_OIDC_USERNAME_CLAIM", "name")):
        claims[key] = values.get(key, "") or default
        if _CLAIM.fullmatch(claims[key]) is None:
            raise ValueError(f"{key} must be a claim name (letters, digits, _ : / . -)")
    scopes = values.get("OPENWEBUI_OIDC_SCOPES", "") or OPENWEBUI_DEFAULT_SCOPES
    if _SCOPES.fullmatch(scopes) is None or "openid" not in scopes.split(" "):
        raise ValueError("OPENWEBUI_OIDC_SCOPES must be space-separated scope names "
                         "including openid")
    roles = {}
    for key in ("OPENWEBUI_OIDC_ALLOWED_ROLES", "OPENWEBUI_OIDC_ADMIN_ROLES"):
        roles[key] = values.get(key, "")
        if roles[key] and _NAME_LIST.fullmatch(roles[key]) is None:
            raise ValueError(f"{key} must be a comma-separated list of role names")
        # Revocation through the IdP needs a roles claim on every sign-in, so the
        # IdP issues the baseline value signed-in to every user (docs/deploy.md,
        # AD FS). It, or *, in a role list would admit every signed-in user.
        if set(roles[key].split(",")) & {"*", OPENWEBUI_BASELINE_ROLE}:
            raise ValueError(f"{key} must not contain * or {OPENWEBUI_BASELINE_ROLE} (the baseline "
                             "role every signed-in user carries)")
    cidrs = [part.strip() for part in values.get("OPENWEBUI_IDP_EGRESS_CIDRS", "").split(",")
             if part.strip()]
    for cidr in cidrs:
        if _CIDR.fullmatch(cidr) is None or any(int(o) > 255 for o in cidr.split("/")[0].split(".")):
            raise ValueError("OPENWEBUI_IDP_EGRESS_CIDRS must be comma-separated IPv4 CIDRs")
    if len(set(cidrs)) != len(cidrs):
        raise ValueError("OPENWEBUI_IDP_EGRESS_CIDRS must not repeat a CIDR")
    raw_port = values.get("OPENWEBUI_IDP_EGRESS_PORT", "") or "443"
    if re.fullmatch(r"[0-9]{1,5}", raw_port) is None or not 1 <= int(raw_port) <= 65535:
        raise ValueError("OPENWEBUI_IDP_EGRESS_PORT must be a TCP port from 1 to 65535")
    # Ratings: unset writes no chart value, so the chart follows
    # feedback.enabled; an explicit spelling is carried, false included. True needs the store
    # (the chart refuses it too).
    raw_ratings = values.get("OPENWEBUI_RATINGS_ENABLED", "")
    ratings = (None if raw_ratings == ""
               else parse_strict_bool("OPENWEBUI_RATINGS_ENABLED", raw_ratings, False))
    if ratings and not parse_strict_bool("FEEDBACK_ENABLED", values.get("FEEDBACK_ENABLED", ""), False):
        raise ValueError("OPENWEBUI_RATINGS_ENABLED=true requires FEEDBACK_ENABLED=true: Open WebUI "
                         "ratings are stored only by the agent's feedback store (ADR-0005)")
    if not enabled:
        return None
    required = {"OPENWEBUI_SECRET": secret, "OPENWEBUI_HOST": host,
                "OPENWEBUI_OIDC_PROVIDER_URL": provider, "OPENWEBUI_OIDC_CLIENT_ID": client_id,
                **roles, "OPENWEBUI_IDP_EGRESS_CIDRS": cidrs}
    missing = [key for key, value in required.items() if not value]
    if missing:
        # The service CA is not an operator input on the live path (deploy.sh
        # fetches it); map_values enforces it only for dry-run rendering.
        # One fixed message: key names only, never values.
        raise ValueError("Open WebUI is enabled by default (ADR-0008) but required inputs are "
                         f"missing: {', '.join(missing)}. Set them, or opt out with "
                         "OPENWEBUI_ENABLED=false")
    return {
        "enabled": True,
        "secretName": secret,
        "host": host,
        "retentionDays": days,
        "storageSize": size,
        "oidc": {
            "providerUrl": provider,
            "clientId": client_id,
            "groupClaim": claims["OPENWEBUI_OIDC_GROUP_CLAIM"],
            "rolesClaim": claims["OPENWEBUI_OIDC_ROLES_CLAIM"],
            "allowedRoles": roles["OPENWEBUI_OIDC_ALLOWED_ROLES"],
            "adminRoles": roles["OPENWEBUI_OIDC_ADMIN_ROLES"],
            "scopes": scopes,
            "emailClaim": claims["OPENWEBUI_OIDC_EMAIL_CLAIM"],
            "usernameClaim": claims["OPENWEBUI_OIDC_USERNAME_CLAIM"],
        },
        "idpEgress": {"cidrs": cidrs, "port": int(raw_port)},
        **({} if ratings is None else {"ratings": {"enabled": ratings}}),
    }


# Team tools (ADR-0015): the Splunk gateway behind Open WebUI, default OFF. The chart mounts the
# site config and CA at a fixed path the config must name; the gateway's start-up checks are
# repeated so a refusal stops before any cluster change, not as a crash-looping pod. Diagnostics
# name keys, never values.
SPLUNK_GATEWAY_CA_PATH = "/etc/mainframe-rag/splunk-gateway/ca-bundle.crt"
SPLUNK_TOKEN_EXCHANGE_SECRET_ENV = "SPLUNK_GATEWAY_TOKEN_EXCHANGE_SECRET"
SPLUNK_AUTH_MODES = ("oidc", "bearer")
# Gateway defaults (mainframe_rag.gateways.splunk: SplunkBackend.timeout_s and
# LIMIT_DEFAULTS["tool_timeout_s"]); the bastion cannot import them.
SPLUNK_BACKEND_TIMEOUT_DEFAULT = 50
SPLUNK_TOOL_TIMEOUT_DEFAULT = 60
# The GitLab gateway (ADR-0014), likewise default OFF, beside Splunk with its own Team model.
GITLAB_GATEWAY_CA_PATH = "/etc/mainframe-rag/gitlab-gateway/ca-bundle.crt"
GITLAB_TOKEN_EXCHANGE_SECRET_ENV = "GITLAB_GATEWAY_TOKEN_EXCHANGE_SECRET"
GITLAB_AUTH_MODES = ("oidc", "bearer")
# Gateway defaults (mainframe_rag.gateways.gitlab: GitLabBackend.max_job_log_read_s and
# mainframe_rag.gateways.common: Limits.tool_timeout_s); the bastion cannot import them.
GITLAB_JOB_LOG_READ_DEFAULT = 20
GITLAB_TOOL_TIMEOUT_DEFAULT = 30
_GROUP_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def _cidr_list(key: str, raw: str) -> list[str]:
    cidrs = [part.strip() for part in raw.split(",") if part.strip()]
    for cidr in cidrs:
        if _CIDR.fullmatch(cidr) is None or any(int(o) > 255 for o in cidr.split("/")[0].split(".")):
            raise ValueError(f"{key} must be comma-separated IPv4 CIDRs")
    if len(set(cidrs)) != len(cidrs):
        raise ValueError(f"{key} must not repeat a CIDR")
    return cidrs


def _tcp_port(key: str, raw: str, default: int) -> int:
    raw = raw or str(default)
    if re.fullmatch(r"[0-9]{1,5}", raw) is None or not 1 <= int(raw) <= 65535:
        raise ValueError(f"{key} must be a TCP port from 1 to 65535")
    return int(raw)


def _site_text(key: str, path: str) -> str:
    """A site file's exact text (bytes decoded as UTF-8; line endings kept)."""
    try:
        with open(path, "rb") as handle:
            text = handle.read().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        raise ValueError(f"{key} is unreadable (a UTF-8 text file is required)") from None
    if not text.strip():
        raise ValueError(f"{key} is blank")
    return text


def _positive_number(value: object) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value > 0)


def _splunk_gateway_config(text: str, mode: str) -> None:
    """The deploy-relevant rules of the site's gateway configuration."""
    key = "SPLUNK_GATEWAY_CONFIG_FILE"
    try:
        doc = json.loads(text, object_pairs_hook=_unique_json_object, parse_constant=_reject_json_constant)
    except (ValueError, RecursionError):
        raise ValueError(f"{key} must hold one JSON object with unique, nonempty keys") from None
    if not isinstance(doc, dict):
        raise ValueError(f"{key} must hold one JSON object with unique, nonempty keys")
    if doc.get("gateway") != "splunk":
        raise ValueError(f'{key} must set "gateway" to "splunk"')
    backend = doc.get("backend")
    if not isinstance(backend, dict) or backend.get("ca_file") != SPLUNK_GATEWAY_CA_PATH:
        raise ValueError(f"{key} backend.ca_file must be {SPLUNK_GATEWAY_CA_PATH} "
                         "(where the chart mounts SPLUNK_GATEWAY_CA_FILE)")
    limits = doc.get("limits")
    limits = {} if limits is None else limits
    if not isinstance(limits, dict):
        raise ValueError(f"{key} limits must be an object")
    tool_timeout = limits.get("tool_timeout_s", SPLUNK_TOOL_TIMEOUT_DEFAULT)
    if not _positive_number(tool_timeout):
        raise ValueError(f"{key} limits.tool_timeout_s must be a positive number")
    timeout = backend.get("timeout_s", SPLUNK_BACKEND_TIMEOUT_DEFAULT)
    if not _positive_number(timeout) or not timeout < 60 or not timeout < tool_timeout:
        raise ValueError(f"{key} backend.timeout_s must be above 0, below 60 and below "
                         f"limits.tool_timeout_s (defaults {SPLUNK_BACKEND_TIMEOUT_DEFAULT} "
                         f"and {SPLUNK_TOOL_TIMEOUT_DEFAULT})")
    if mode == "oidc" and not isinstance(doc.get("auth"), dict):
        raise ValueError(f'{key} must have an "auth" object in oidc mode (SPLUNK_GATEWAY_AUTH_MODE)')
    exchange = doc.get("token_exchange")
    if exchange is not None and (not isinstance(exchange, dict)
                                 or exchange.get("client_secret_env") != SPLUNK_TOKEN_EXCHANGE_SECRET_ENV):
        raise ValueError(f"{key} token_exchange.client_secret_env must be {SPLUNK_TOKEN_EXCHANGE_SECRET_ENV} "
                         "(the only variable the chart sets, from Secret key token-exchange-client-secret)")


def _gitlab_gateway_config(text: str, mode: str) -> None:
    """The deploy-relevant rules of the site's GitLab gateway configuration."""
    key = "GITLAB_GATEWAY_CONFIG_FILE"
    try:
        doc = json.loads(text, object_pairs_hook=_unique_json_object, parse_constant=_reject_json_constant)
    except (ValueError, RecursionError):
        raise ValueError(f"{key} must hold one JSON object with unique, nonempty keys") from None
    if not isinstance(doc, dict):
        raise ValueError(f"{key} must hold one JSON object with unique, nonempty keys")
    if doc.get("gateway") != "gitlab":
        raise ValueError(f'{key} must set "gateway" to "gitlab"')
    backend = doc.get("backend")
    if not isinstance(backend, dict) or backend.get("ca_file") != GITLAB_GATEWAY_CA_PATH:
        raise ValueError(f"{key} backend.ca_file must be {GITLAB_GATEWAY_CA_PATH} "
                         "(where the chart mounts GITLAB_GATEWAY_CA_FILE)")
    limits = doc.get("limits")
    limits = {} if limits is None else limits
    if not isinstance(limits, dict):
        raise ValueError(f"{key} limits must be an object")
    tool_timeout = limits.get("tool_timeout_s", GITLAB_TOOL_TIMEOUT_DEFAULT)
    if not _positive_number(tool_timeout):
        raise ValueError(f"{key} limits.tool_timeout_s must be a positive number")
    read_s = backend.get("max_job_log_read_s", GITLAB_JOB_LOG_READ_DEFAULT)
    if not _positive_number(read_s) or not read_s <= 120 or not read_s < tool_timeout:
        raise ValueError(f"{key} backend.max_job_log_read_s must be above 0, at most 120 and below "
                         f"limits.tool_timeout_s (defaults {GITLAB_JOB_LOG_READ_DEFAULT} "
                         f"and {GITLAB_TOOL_TIMEOUT_DEFAULT})")
    if mode == "oidc" and not isinstance(doc.get("auth"), dict):
        raise ValueError(f'{key} must have an "auth" object in oidc mode (GITLAB_GATEWAY_AUTH_MODE)')
    exchange = doc.get("token_exchange")
    if exchange is not None and (not isinstance(exchange, dict)
                                 or exchange.get("client_secret_env") != GITLAB_TOKEN_EXCHANGE_SECRET_ENV):
        raise ValueError(f"{key} token_exchange.client_secret_env must be {GITLAB_TOKEN_EXCHANGE_SECRET_ENV} "
                         "(the only variable the chart sets, from Secret key token-exchange-client-secret)")


# ADR-0014 D4 guard (b), which ADR-0015 D7 applies to the Splunk gateway; repeated by the chart
# (mainframe-rag.teamBearerGuard). In bearer mode a gateway knows no user, so who signs in to Open
# WebUI, who administers it, and the team group's grant are the only controls on who reaches its
# tools. One rule and one message family for every team gateway; each gateway has its own approved
# list, because each list records another premise (ADR-0014 E4, ADR-0015 E1). The diagnostic names
# keys, never roles or the group id.
def _bearer_guard_message(gateway: str, decision: str) -> str:
    return (f"{gateway}_GATEWAY_ENABLED=true (bearer mode) refused: every role in OPENWEBUI_OIDC_ADMIN_ROLES "
            f"must be listed in {gateway}_GATEWAY_APPROVED_ROLES, and every role in "
            "OPENWEBUI_OIDC_ALLOWED_ROLES too unless TEAM_TOOLS_GROUP_ID names the team group "
            f"({decision}); role names are not shown. Approve the roles after the premise "
            f"review, or keep {gateway}_GATEWAY_ENABLED=false")


_GITLAB_GUARD_B = _bearer_guard_message("GITLAB", "ADR-0014 D4 guard (b)")
_SPLUNK_GUARD_B = _bearer_guard_message("SPLUNK", "ADR-0015 D7, ADR-0014 D4 guard (b)")


def _approved_roles(key: str, values: Mapping[str, str]) -> list[str]:
    """A gateway's approved team roles, first spelling kept once; the shape is checked whenever set."""
    raw_roles = values.get(key, "")
    if raw_roles and _NAME_LIST.fullmatch(raw_roles) is None:
        raise ValueError(f"{key} must be a comma-separated list of role names")
    return list(dict.fromkeys(raw_roles.split(","))) if raw_roles else []


def _require_bearer_guard(values: Mapping[str, str], approved: list[str], refusal: str) -> None:
    """Both forms: every admin role is an approved team role, because an Open WebUI admin reaches a
    tool server and the Team model whatever is granted. Form 2 is the team group's grant
    (TEAM_TOOLS_GROUP_ID, shape-checked by the caller): the sign-in roles may then be wider than
    the team. Form 1, without the group, is the z/OS role guard's rule (ADR-0012 D3(b)): every
    sign-in role is approved too, and no role at all establishes nothing."""
    team_group = bool(values.get("TEAM_TOOLS_GROUP_ID", ""))
    role_keys = ("OPENWEBUI_OIDC_ADMIN_ROLES",) if team_group else (
        "OPENWEBUI_OIDC_ALLOWED_ROLES", "OPENWEBUI_OIDC_ADMIN_ROLES")
    team_only = [role.strip() for key in role_keys for role in values.get(key, "").split(",") if role.strip()]
    if (not team_group and not team_only) or any(role not in approved for role in team_only):
        raise ValueError(refusal)


def _gitlab_gateway(values: Mapping[str, str], model_cidrs: list[str]) -> dict[str, object] | None:
    """The chart's `teamTools.gitlab` values, or None while the GitLab gateway is off. The same rules as
    the Splunk gateway's below, the bearer-mode guard (b) refusal included; the Team model inputs are shared."""
    enabled = parse_strict_bool("GITLAB_GATEWAY_ENABLED", values.get("GITLAB_GATEWAY_ENABLED", ""), False)
    mode = values.get("GITLAB_GATEWAY_AUTH_MODE", "") or "oidc"
    if mode not in GITLAB_AUTH_MODES:
        raise ValueError("GITLAB_GATEWAY_AUTH_MODE must be oidc or bearer")
    secret = values.get("GITLAB_GATEWAY_SECRET", "")
    if secret and (len(secret) > 253 or _DNS_SUBDOMAIN.fullmatch(secret) is None):
        raise ValueError("GITLAB_GATEWAY_SECRET must be a DNS-subdomain Secret name")
    gitlab_cidrs = _cidr_list("GITLAB_GATEWAY_EGRESS_CIDRS", values.get("GITLAB_GATEWAY_EGRESS_CIDRS", ""))
    gitlab_port = _tcp_port("GITLAB_GATEWAY_EGRESS_PORT", values.get("GITLAB_GATEWAY_EGRESS_PORT", ""), 443)
    idp_cidrs = _cidr_list("GITLAB_GATEWAY_IDP_EGRESS_CIDRS", values.get("GITLAB_GATEWAY_IDP_EGRESS_CIDRS", ""))
    idp_port = _tcp_port("GITLAB_GATEWAY_IDP_EGRESS_PORT", values.get("GITLAB_GATEWAY_IDP_EGRESS_PORT", ""), 443)
    resources = _chart_resources(values, "GITLAB_GATEWAY")
    approved = _approved_roles("GITLAB_GATEWAY_APPROVED_ROLES", values)
    if not enabled:
        return None
    if not parse_strict_bool("OPENWEBUI_ENABLED", values.get("OPENWEBUI_ENABLED", ""), True):
        raise ValueError("GITLAB_GATEWAY_ENABLED=true requires OPENWEBUI_ENABLED=true: team tools are "
                         "reached only through Open WebUI")
    if mode == "bearer":
        _require_bearer_guard(values, approved, _GITLAB_GUARD_B)
    config_file = values.get("GITLAB_GATEWAY_CONFIG_FILE", "")
    ca_file = values.get("GITLAB_GATEWAY_CA_FILE", "")
    required: dict[str, object] = {
        "GITLAB_GATEWAY_SECRET": secret, "GITLAB_GATEWAY_CONFIG_FILE": config_file,
        "GITLAB_GATEWAY_CA_FILE": ca_file, "GITLAB_GATEWAY_EGRESS_CIDRS": gitlab_cidrs,
        "TEAM_MODEL_EGRESS_CIDRS": model_cidrs,
        "LLM_MODEL_REASONING": values.get("LLM_MODEL_REASONING", ""),
        "LLM_BASE_URL (or GATEWAY_BASE_URL)": values.get("LLM_BASE_URL", "") or values.get("GATEWAY_BASE_URL", ""),
        "GATEWAY_API_KEY_SECRET": values.get("GATEWAY_API_KEY_SECRET", ""),
    }
    if mode == "oidc":
        required["GITLAB_GATEWAY_IDP_EGRESS_CIDRS"] = idp_cidrs
    missing = [key for key, value in required.items() if not value]
    if missing:
        raise ValueError(f"GITLAB_GATEWAY_ENABLED=true ({mode} mode) but required inputs are missing: "
                         f"{', '.join(missing)}. Set them, or keep GITLAB_GATEWAY_ENABLED=false")
    config = _site_text("GITLAB_GATEWAY_CONFIG_FILE", config_file)
    _gitlab_gateway_config(config, mode)
    ca_bundle = _site_text("GITLAB_GATEWAY_CA_FILE", ca_file)
    if not pem_certificates(ca_bundle):
        raise ValueError("GITLAB_GATEWAY_CA_FILE must hold only PEM certificates that load "
                         "(-----BEGIN CERTIFICATE----- blocks, no key or other text)")
    return {
        "enabled": True,
        "authMode": mode,
        "secretName": secret,
        "config": config,
        "caBundle": ca_bundle,
        "gitlabEgress": {"cidrs": gitlab_cidrs, "port": gitlab_port},
        "idpEgress": {"cidrs": idp_cidrs, "port": idp_port},
        "resources": resources,
        # Written only when set, so a site that names no approved role writes what it did.
        **({"approvedRoles": approved} if approved else {}),
    }


def team_tools_config(values: Mapping[str, str]) -> dict[str, object] | None:
    """The chart's `teamTools` values, or None while every team gateway (Splunk, GitLab) is off.
    Shapes are checked whenever a key is set; required keys and site files only when enabled. Off
    writes nothing, so an existing deployment renders what it did; Splunk alone writes what it did
    before the GitLab gateway existed."""
    enabled = parse_strict_bool("SPLUNK_GATEWAY_ENABLED", values.get("SPLUNK_GATEWAY_ENABLED", ""), False)
    group = values.get("TEAM_TOOLS_GROUP_ID", "")
    if group and _GROUP_ID.fullmatch(group) is None:
        raise ValueError("TEAM_TOOLS_GROUP_ID must be an Open WebUI group id (a lowercase UUID)")
    mode = values.get("SPLUNK_GATEWAY_AUTH_MODE", "") or "oidc"
    if mode not in SPLUNK_AUTH_MODES:
        raise ValueError("SPLUNK_GATEWAY_AUTH_MODE must be oidc or bearer")
    secret = values.get("SPLUNK_GATEWAY_SECRET", "")
    if secret and (len(secret) > 253 or _DNS_SUBDOMAIN.fullmatch(secret) is None):
        raise ValueError("SPLUNK_GATEWAY_SECRET must be a DNS-subdomain Secret name")
    model_cidrs = _cidr_list("TEAM_MODEL_EGRESS_CIDRS", values.get("TEAM_MODEL_EGRESS_CIDRS", ""))
    model_port = _tcp_port("TEAM_MODEL_EGRESS_PORT", values.get("TEAM_MODEL_EGRESS_PORT", ""), 443)
    splunk_cidrs = _cidr_list("SPLUNK_EGRESS_CIDRS", values.get("SPLUNK_EGRESS_CIDRS", ""))
    splunk_port = _tcp_port("SPLUNK_EGRESS_PORT", values.get("SPLUNK_EGRESS_PORT", ""), 8089)
    idp_cidrs = _cidr_list("SPLUNK_GATEWAY_IDP_EGRESS_CIDRS", values.get("SPLUNK_GATEWAY_IDP_EGRESS_CIDRS", ""))
    idp_port = _tcp_port("SPLUNK_GATEWAY_IDP_EGRESS_PORT", values.get("SPLUNK_GATEWAY_IDP_EGRESS_PORT", ""), 443)
    resources = _chart_resources(values, "SPLUNK_GATEWAY")
    approved = _approved_roles("SPLUNK_GATEWAY_APPROVED_ROLES", values)
    if not enabled:
        gitlab = _gitlab_gateway(values, model_cidrs)
        if gitlab is None:
            return None
        return {"groupId": group, "model": {"egress": {"cidrs": model_cidrs, "port": model_port}}, "gitlab": gitlab}
    if not parse_strict_bool("OPENWEBUI_ENABLED", values.get("OPENWEBUI_ENABLED", ""), True):
        raise ValueError("SPLUNK_GATEWAY_ENABLED=true requires OPENWEBUI_ENABLED=true: team tools are "
                         "reached only through Open WebUI")
    if mode == "bearer":
        _require_bearer_guard(values, approved, _SPLUNK_GUARD_B)
    config_file = values.get("SPLUNK_GATEWAY_CONFIG_FILE", "")
    ca_file = values.get("SPLUNK_GATEWAY_CA_FILE", "")
    required: dict[str, object] = {
        "SPLUNK_GATEWAY_SECRET": secret, "SPLUNK_GATEWAY_CONFIG_FILE": config_file,
        "SPLUNK_GATEWAY_CA_FILE": ca_file, "SPLUNK_EGRESS_CIDRS": splunk_cidrs,
        "TEAM_MODEL_EGRESS_CIDRS": model_cidrs,
        "LLM_MODEL_REASONING": values.get("LLM_MODEL_REASONING", ""),
        "LLM_BASE_URL (or GATEWAY_BASE_URL)": values.get("LLM_BASE_URL", "") or values.get("GATEWAY_BASE_URL", ""),
        "GATEWAY_API_KEY_SECRET": values.get("GATEWAY_API_KEY_SECRET", ""),
    }
    if mode == "oidc":
        required["SPLUNK_GATEWAY_IDP_EGRESS_CIDRS"] = idp_cidrs
    missing = [key for key, value in required.items() if not value]
    if missing:
        raise ValueError(f"SPLUNK_GATEWAY_ENABLED=true ({mode} mode) but required inputs are missing: "
                         f"{', '.join(missing)}. Set them, or keep SPLUNK_GATEWAY_ENABLED=false")
    config = _site_text("SPLUNK_GATEWAY_CONFIG_FILE", config_file)
    _splunk_gateway_config(config, mode)
    ca_bundle = _site_text("SPLUNK_GATEWAY_CA_FILE", ca_file)
    if not pem_certificates(ca_bundle):
        raise ValueError("SPLUNK_GATEWAY_CA_FILE must hold only PEM certificates that load "
                         "(-----BEGIN CERTIFICATE----- blocks, no key or other text)")
    gitlab = _gitlab_gateway(values, model_cidrs)
    return {
        "groupId": group,
        "model": {"egress": {"cidrs": model_cidrs, "port": model_port}},
        "splunk": {
            "enabled": True,
            "authMode": mode,
            "secretName": secret,
            "config": config,
            "caBundle": ca_bundle,
            "splunkEgress": {"cidrs": splunk_cidrs, "port": splunk_port},
            "idpEgress": {"cidrs": idp_cidrs, "port": idp_port},
            "resources": resources,
            # Written only when set, so a site that names no approved role writes what it did.
            **({"approvedRoles": approved} if approved else {}),
        },
        **({"gitlab": gitlab} if gitlab is not None else {}),
    }


# Read-only z/OS dataset reads (pilot; ADR-0012 D3 (b)(c), D5, D7 refusals, repeated by the chart),
# default OFF; FEEDBACK_ENABLED=true is allowed (D6). The bastion cannot import the bridge, so its
# name, prefix and tool rules are repeated here (pinned in tests/test_map_values.py).
# Diagnostics name keys, never roles, dataset names, addresses or paths.
ZOS_APPROVED_TOOLS = ("dataset_read", "job_status", "jes_spool_read")
ZOS_DEFAULT_TOOLS = ("dataset_read",)
ZOS_JES_TOOLS = ("job_status", "jes_spool_read")
ZOS_TRANSPORT_MODES = ("ftps", "plain")
ZOS_DEFAULT_ENCODING = "latin-1"
ZOS_DEFAULT_AUDIT_KEY = "audit-key"
_ZOS_QUALIFIER = re.compile(r"[A-Z#$@][A-Z0-9#$@-]{0,7}")
_ZOS_MEMBER = re.compile(r"[A-Z#$@][A-Z0-9#$@]{0,7}")
_ZOS_FORBIDDEN = frozenset("'\"*?%/\\")
_ZOS_HOST = re.compile(r"[A-Za-z0-9](?:[-A-Za-z0-9.]*[A-Za-z0-9])?")
_IPV4 = re.compile(r"(?:[0-9]{1,3}\.){3}[0-9]{1,3}")
_ZOS_ENCODING = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,39}")
# A kubernetes.io/hostname label value: what the bridge's node pin matches (ZOS_BRIDGE_NODES).
_K8S_LABEL_VALUE = re.compile(r"[A-Za-z0-9](?:[-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?")
_ZOS_GUARD_C = ("z/OS reads are limited to signed-in team members (ADR-0012 D3 guard (c)); change it, "
                "or keep ZOS_READ_ENABLED=false")


def _zos_items(raw: str) -> list[str]:
    return [item.strip() for item in re.split(r"[,\n]", raw) if item.strip()]


def _zos_disallowed(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) >= 127 or ch in _ZOS_FORBIDDEN for ch in text)


def zos_dataset_allowlist(key: str, raw: str) -> list[str]:
    """Exact dataset or PDS(MEMBER) names in the bridge's canonical (upper-case)
    form, first spelling kept once. The bridge's parse_dataset_allowlist rule."""
    message = (f"{key} must hold exact dataset or PDS(MEMBER) names, comma-separated (no wildcard, quote, "
               "relative generation or blank inside a name); names are not shown")
    names: list[str] = []
    for item in _zos_items(raw):
        if _zos_disallowed(item) or " " in item:
            raise ValueError(message)
        dsn, member = item, None
        if "(" in item or ")" in item:
            if item.count("(") != 1 or item.count(")") != 1 or not item.endswith(")"):
                raise ValueError(message)
            dsn, _, rest = item.partition("(")
            member = rest[:-1].upper()
            if _ZOS_MEMBER.fullmatch(member) is None:
                raise ValueError(message)
        dsn = dsn.upper()
        qualifiers = dsn.split(".")
        if (not dsn or len(dsn) > 44 or len(qualifiers) > 22
                or any(_ZOS_QUALIFIER.fullmatch(part) is None for part in qualifiers)):
            raise ValueError(message)
        name = f"{dsn}({member})" if member else dsn
        if name not in names:
            names.append(name)
    return names


def zos_library_allowlist(key: str, raw: str) -> list[str]:
    """Exact library (partitioned dataset) names, no member, canonical upper case, first
    spelling kept once. The bridge's parse_library_allowlist rule (ADR-0012 D2 as amended)."""
    message = (f"{key} must hold exact library names, comma-separated (no member, wildcard, quote, "
               "relative generation or blank inside a name); names are not shown")
    try:
        names = zos_dataset_allowlist(key, raw)
    except ValueError:
        raise ValueError(message) from None
    if any("(" in name for name in names):
        raise ValueError(message)
    return names


def zos_jes_prefixes(key: str, raw: str) -> list[str]:
    """Exact JES jobname or owner prefixes (the bridge's parse_jes_prefixes rule)."""
    prefixes: list[str] = []
    for item in _zos_items(raw):
        upper = item.upper()
        if _zos_disallowed(item) or " " in item or _ZOS_MEMBER.fullmatch(upper) is None:
            raise ValueError(f"{key} must hold exact prefixes of 1 to 8 characters, comma-separated "
                             "(no wildcard); values are not shown")
        if upper not in prefixes:
            prefixes.append(upper)
    return prefixes


def zos_bridge_nodes(raw: str) -> list[str]:
    """Node names the bridge pod must run on (a required node affinity on kubernetes.io/hostname),
    case kept, first spelling once; empty leaves scheduling as it is."""
    nodes: list[str] = []
    for item in _zos_items(raw):
        if _K8S_LABEL_VALUE.fullmatch(item) is None:
            raise ValueError("ZOS_BRIDGE_NODES must hold node names, comma-separated, each the node's "
                             "kubernetes.io/hostname label value (1 to 63 letters, digits, '-', '_' or '.', "
                             "beginning and ending with a letter or digit); names are not shown")
        if item not in nodes:
            nodes.append(item)
    return nodes


def _ipv4(text: str) -> bool:
    return _IPV4.fullmatch(text) is not None and all(int(part) <= 255 for part in text.split("."))


def zos_read_config(values: Mapping[str, str]) -> dict[str, object] | None:
    """The chart's `zosRead` values, or None while z/OS reads are off. Shapes are checked whenever a
    key is set; required keys, the refusals and the CA file only when enabled. Off writes nothing,
    so an existing deployment renders what it did."""
    enabled = parse_strict_bool("ZOS_READ_ENABLED", values.get("ZOS_READ_ENABLED", ""), False)
    dry_run = parse_strict_bool("ZOS_READ_DRY_RUN", values.get("ZOS_READ_DRY_RUN", ""), False)
    plain_accepted = parse_strict_bool("ZOS_FTP_PLAIN_ACCEPTED", values.get("ZOS_FTP_PLAIN_ACCEPTED", ""), False)
    secret = values.get("ZOS_READ_SECRET", "")
    if secret and (len(secret) > 253 or _DNS_SUBDOMAIN.fullmatch(secret) is None):
        raise ValueError("ZOS_READ_SECRET must be a DNS-subdomain Secret name")
    audit_secret = values.get("ZOS_READ_AUDIT_SECRET", "")
    if audit_secret and (len(audit_secret) > 253 or _DNS_SUBDOMAIN.fullmatch(audit_secret) is None):
        raise ValueError("ZOS_READ_AUDIT_SECRET must be a DNS-subdomain Secret name")
    token_secret = values.get("ZOS_BRIDGE_TOKEN_SECRET", "")
    if token_secret and (len(token_secret) > 253 or _DNS_SUBDOMAIN.fullmatch(token_secret) is None):
        raise ValueError("ZOS_BRIDGE_TOKEN_SECRET must be a DNS-subdomain Secret name")
    pipe_secret = values.get("ZOS_READ_PIPE_SECRET", "")
    if pipe_secret and (len(pipe_secret) > 253 or _DNS_SUBDOMAIN.fullmatch(pipe_secret) is None):
        raise ValueError("ZOS_READ_PIPE_SECRET must be a DNS-subdomain Secret name")
    audit_key = values.get("ZOS_READ_AUDIT_SECRET_KEY", "") or ZOS_DEFAULT_AUDIT_KEY
    if len(audit_key) > 253 or re.fullmatch(r"[-._a-zA-Z0-9]+", audit_key) is None:
        raise ValueError("ZOS_READ_AUDIT_SECRET_KEY must be a Secret data key (letters, digits, '-', '_', '.')")
    raw_roles = values.get("ZOS_READ_APPROVED_ROLES", "")
    if raw_roles and _NAME_LIST.fullmatch(raw_roles) is None:
        raise ValueError("ZOS_READ_APPROVED_ROLES must be a comma-separated list of role names")
    approved = list(dict.fromkeys(raw_roles.split(","))) if raw_roles else []
    allowlist = zos_dataset_allowlist("ZOS_READ_DATASET_ALLOWLIST", values.get("ZOS_READ_DATASET_ALLOWLIST", ""))
    libraries = zos_library_allowlist("ZOS_READ_LIBRARY_ALLOWLIST", values.get("ZOS_READ_LIBRARY_ALLOWLIST", ""))
    tools_message = ("ZOS_READ_ENABLED_TOOLS must be a subset of dataset_read, job_status, jes_spool_read "
                     "(ADR-0012 D7); uss_read and any other tool stay unapproved")
    raw_tools = values.get("ZOS_READ_ENABLED_TOOLS", "")
    tools = list(dict.fromkeys(_zos_items(raw_tools))) if raw_tools else list(ZOS_DEFAULT_TOOLS)
    if not tools or any(tool not in ZOS_APPROVED_TOOLS for tool in tools):
        raise ValueError(tools_message)
    job_prefixes = zos_jes_prefixes("ZOS_READ_JES_JOBNAME_PREFIXES", values.get("ZOS_READ_JES_JOBNAME_PREFIXES", ""))
    owner_prefixes = zos_jes_prefixes("ZOS_READ_JES_OWNER_PREFIXES", values.get("ZOS_READ_JES_OWNER_PREFIXES", ""))
    host = values.get("ZOS_FTP_HOST", "")
    if host and (len(host) > 253 or _ZOS_HOST.fullmatch(host) is None):
        raise ValueError("ZOS_FTP_HOST must be a host name or an IPv4 address (no scheme, port or path)")
    port = _tcp_port("ZOS_FTP_PORT", values.get("ZOS_FTP_PORT", ""), 21)
    host_ip = values.get("ZOS_FTP_HOST_IP", "")
    if host_ip and not _ipv4(host_ip):
        raise ValueError("ZOS_FTP_HOST_IP must be one IPv4 address (no prefix length)")
    if not host_ip and _ipv4(host):
        host_ip = host
    passive: dict[str, int] = {}
    raw_passive = values.get("ZOS_FTP_PASSIVE_PORTS", "")
    if raw_passive:
        match = re.fullmatch(r"([0-9]{1,5})-([0-9]{1,5})", raw_passive)
        if match is None or not 1 <= int(match.group(1)) <= int(match.group(2)) <= 65535:
            raise ValueError("ZOS_FTP_PASSIVE_PORTS must be FIRST-LAST, two TCP ports with FIRST not above LAST "
                             "(the server's FTP.DATA PASSIVEPORTRANGE)")
        passive = {"first": int(match.group(1)), "last": int(match.group(2))}
    mode_message = ("ZOS_FTP_TRANSPORT_MODE must be ftps or plain: the operator pins the transport, with no "
                    "fallback (ADR-0012 D5)")
    mode = values.get("ZOS_FTP_TRANSPORT_MODE", "")
    if mode and mode not in ZOS_TRANSPORT_MODES:
        raise ValueError(mode_message)
    encoding = values.get("ZOS_FTP_ENCODING", "") or ZOS_DEFAULT_ENCODING
    encoding_message = "ZOS_FTP_ENCODING must be a Python text codec name such as latin-1 or utf-8"
    if _ZOS_ENCODING.fullmatch(encoding) is None:
        raise ValueError(encoding_message)
    try:
        "".encode(encoding)
    except LookupError:
        raise ValueError(encoding_message) from None
    resources = _chart_resources(values, "ZOS_BRIDGE")
    nodes = zos_bridge_nodes(values.get("ZOS_BRIDGE_NODES", ""))
    if not enabled:
        return None
    # ADR-0012 D3 guard (c): no reader outside signed-in team members. No Route reaches
    # the agent (ADR-0018: the chart renders none and deploy refuses any other).
    policy_enabled, policy_namespaces = network_policy(values)
    if not policy_enabled:
        raise ValueError(f"ZOS_READ_ENABLED=true refused with AGENT_NETWORK_POLICY=false: {_ZOS_GUARD_C}")
    if policy_namespaces:
        raise ValueError("ZOS_READ_ENABLED=true refused with AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES set: "
                         f"{_ZOS_GUARD_C}")
    # ADR-0012 D3 guard (b): every sign-in and admin role is approved (an admin
    # role alone signs a user in). The lists are the ones Open WebUI renders.
    if parse_strict_bool("OPENWEBUI_ENABLED", values.get("OPENWEBUI_ENABLED", ""), True):
        if not audit_secret:
            raise ValueError("ZOS_READ_ENABLED=true refused without ZOS_READ_AUDIT_SECRET: the docs Pipe tags every "
                             "agent call with a keyed audit tag (ADR-0012 D3(d)) and answers nothing without its "
                             "key. Create the Secret and set it, or keep ZOS_READ_ENABLED=false")
        if audit_secret == secret:
            raise ValueError("ZOS_READ_AUDIT_SECRET must not be ZOS_READ_SECRET: the Open WebUI pod must not "
                             "reference the Secret that holds the z/OS ID")
        signed_in = [role.strip() for key in ("OPENWEBUI_OIDC_ALLOWED_ROLES", "OPENWEBUI_OIDC_ADMIN_ROLES")
                     for role in values.get(key, "").split(",") if role.strip()]
        if any(role not in approved for role in signed_in):
            raise ValueError("ZOS_READ_ENABLED=true refused: every role in OPENWEBUI_OIDC_ALLOWED_ROLES and "
                             "OPENWEBUI_OIDC_ADMIN_ROLES must be listed in ZOS_READ_APPROVED_ROLES (ADR-0012 D3 "
                             "guard (b)); role names are not shown. Approve the role after the premise review, "
                             "or keep ZOS_READ_ENABLED=false")
    elif not dry_run:
        raise ValueError("ZOS_READ_ENABLED=true with OPENWEBUI_ENABLED=false is accepted only with "
                         "ZOS_READ_DRY_RUN=true: live reads need the docs Pipe's sign-in role list and audit tag "
                         "(ADR-0012 D3). Set ZOS_READ_DRY_RUN=true, or turn Open WebUI on")
    if not token_secret:
        raise ValueError("ZOS_READ_ENABLED=true refused without ZOS_BRIDGE_TOKEN_SECRET: the bridge admits only "
                         "callers with its bearer (ADR-0012 D4). Create the Secret (key bridge-token) and set it, "
                         "or keep ZOS_READ_ENABLED=false")
    if token_secret in (secret, audit_secret):
        raise ValueError("ZOS_BRIDGE_TOKEN_SECRET must differ from ZOS_READ_SECRET and ZOS_READ_AUDIT_SECRET: the "
                         "bearer has its own Secret, rotation and readers")
    # Required in a dry run too: the agent and Open WebUI both reference it.
    if not pipe_secret:
        raise ValueError("ZOS_READ_ENABLED=true refused without ZOS_READ_PIPE_SECRET: the agent reads z/OS only for "
                         "requests that carry the docs Pipe's secret (ADR-0012 D3(e), #1400). Create the Secret (key "
                         "pipe-secret) and set it, or keep ZOS_READ_ENABLED=false")
    if pipe_secret in (secret, token_secret, audit_secret):
        raise ValueError("ZOS_READ_PIPE_SECRET must differ from ZOS_READ_SECRET, ZOS_BRIDGE_TOKEN_SECRET and "
                         "ZOS_READ_AUDIT_SECRET: the Pipe secret has its own Secret, rotation and readers")
    if not mode:
        raise ValueError(mode_message)
    ca_file = values.get("ZOS_FTP_CA_FILE", "")
    # Either list admits reads; with both empty the existing message names the member list.
    required: dict[str, object] = {
        "ZOS_READ_SECRET": secret, "ZOS_READ_DATASET_ALLOWLIST": allowlist or libraries, "ZOS_FTP_HOST": host,
        "ZOS_FTP_HOST_IP": host_ip, "ZOS_FTP_PASSIVE_PORTS": passive,
    }
    if mode == "ftps":
        required["ZOS_FTP_CA_FILE"] = ca_file
    missing = [key for key, value in required.items() if not value]
    if missing:
        raise ValueError(f"ZOS_READ_ENABLED=true but required inputs are missing: {', '.join(missing)}. "
                         "Set them, or keep ZOS_READ_ENABLED=false")
    if _ipv4(host) and host != host_ip:
        raise ValueError("ZOS_FTP_HOST is an IPv4 address that differs from ZOS_FTP_HOST_IP: the bridge "
                         "reaches one z/OS host")
    if mode == "plain" and not plain_accepted:
        raise ValueError("ZOS_FTP_TRANSPORT_MODE=plain requires ZOS_FTP_PLAIN_ACCEPTED=true: the site security "
                         "owner's written acceptance of plain FTP (ADR-0012 D5)")
    ca_bundle = ""
    if mode == "ftps":
        ca_bundle = _site_text("ZOS_FTP_CA_FILE", ca_file)
        if not pem_certificates(ca_bundle):
            raise ValueError("ZOS_FTP_CA_FILE must hold only PEM certificates that load "
                             "(-----BEGIN CERTIFICATE----- blocks, no key or other text)")
    if set(tools) & set(ZOS_JES_TOOLS) and not job_prefixes and not owner_prefixes:
        raise ValueError("ZOS_READ_ENABLED_TOOLS names a JES tool but ZOS_READ_JES_JOBNAME_PREFIXES and "
                         "ZOS_READ_JES_OWNER_PREFIXES are both empty: the bridge would deny every job")
    return {
        "enabled": True,
        "dryRun": dry_run,
        "secretName": secret,
        "auditKey": {"secretName": audit_secret, "key": audit_key},
        "bridgeToken": {"secretName": token_secret},
        "pipeSecret": {"secretName": pipe_secret},
        "approvedRoles": approved,
        "datasetAllowlist": allowlist,
        "libraryAllowlist": libraries,
        "enabledTools": tools,
        "jesJobnamePrefixes": job_prefixes,
        "jesOwnerPrefixes": owner_prefixes,
        "ftp": {
            "host": host,
            "port": port,
            "hostIp": host_ip,
            "passivePorts": passive,
            "transportMode": mode,
            "plainAccepted": mode == "plain",
            "caBundle": ca_bundle,
            "encoding": encoding,
        },
        "resources": resources,
        # Written only when set, so an unpinned deployment's values stay as they were.
        **({"nodeNames": nodes} if nodes else {}),
    }


# Tool-directed research (ADR-0017 D10). The closed table of tools and their sources is the
# agent's config.TOOL_RESEARCH_TOOL_SOURCES, and its names the chart helper's catalogue. These
# scripts run on the bastion without the agent package and the chart cannot read Python, so each
# keeps a copy; tests fail when they differ. The guards below are per source, so a tool of a
# source that has them is covered by them.
TOOL_RESEARCH_TOOL_SOURCES = {"dataset_read": "zos", "manuals_search": "manuals", "splunk_search": "splunk",
                              "read_file": "gitlab", "read_job_log": "gitlab"}
TOOL_RESEARCH_TOOLS = tuple(TOOL_RESEARCH_TOOL_SOURCES)
# The tools with scenarios in the site qualification command (ADR-0017 D8, D10): a copy of
# config.TOOL_RESEARCH_QUALIFIED_TOOLS, for the same reason (a test pins the two equal).
TOOL_RESEARCH_QUALIFIED_TOOLS = ("dataset_read", "manuals_search", "splunk_search", "read_file", "read_job_log")
# Whether listing a tool of each source closes the agent's caller paths in the deploy decision
# (map_values.observability: no agent ServiceMonitor; ADR-0017 D4). The Splunk and GitLab tools
# read through a gateway as its second caller. A z/OS tool needs ZOS_READ_ENABLED=true, whose own
# rule closes them (ADR-0012 D3(c)); the manuals search is the agent's own retrieval. A source
# missing here closes them.
TOOL_RESEARCH_SOURCE_CLOSES_CALLERS = {"zos": False, "manuals": False, "splunk": True, "gitlab": True}

# splunk_search's site names (ADR-0017 D3): one operator key per SMF source of the gateway's
# fixed templates, each comma-separated name=value pairs with exactly that source's names. No
# default: an unset key offers none of that source's templates. The names are site facts, so
# a refusal names the key and the rule, never a supplied name or value.
TOOL_RESEARCH_SPLUNK_SMF_KEYS: dict[str, str] = {
    "smf30": "TOOL_RESEARCH_SPLUNK_SMF30",
    "smf14_15": "TOOL_RESEARCH_SPLUNK_SMF14_15",
    "smf62_64": "TOOL_RESEARCH_SPLUNK_SMF62_64",
}
_SMF_COMMON = ("index", "sourcetype", "retention_days", "job")
TOOL_RESEARCH_SPLUNK_SMF_NAMES: dict[str, tuple[str, ...]] = {
    "smf30": (*_SMF_COMMON, "step", "procstep", "program", "completion", "abend", "subtype"),
    "smf14_15": (*_SMF_COMMON, "dataset", "record_type"),
    "smf62_64": (*_SMF_COMMON, "dataset", "record_type"),
}
_SMF_INDEX = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,79}")
_SMF_SOURCETYPE = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_SMF_RETENTION = re.compile(r"[0-9]{1,3}")
# The gateway's data file: its `site_field_names` is the one rule for a site field name, read
# here from the checkout as the gateway reads it from its package (gateways/smf.FieldRule).
SMF_TEMPLATES_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, os.pardir, "src",
                                  "mainframe_rag", "gateways", "smf_templates.json")


def smf_field_name_ok(field: str, value: str) -> bool:
    """Whether `value` may name the SMF site field `field` under the gateway's rule."""
    try:
        with open(SMF_TEMPLATES_FILE, encoding="utf-8") as handle:
            rule = json.load(handle)["site_field_names"]
    except (OSError, ValueError, KeyError):
        raise ValueError("the Splunk gateway's SMF templates file (src/mainframe_rag/gateways/smf_templates.json) "
                         "is missing or unreadable in this checkout") from None
    if re.fullmatch(rule["pattern"], value) is None:
        return False
    lower = value.lower()
    if lower in rule["reserved"] or re.fullmatch(rule["reserved_pattern"], lower):
        return False
    return lower not in rule["template_names"] or lower == rule["own_names"].get(field)


def _smf_site_names(source: str, raw: str) -> dict[str, object] | None:
    """One SMF source's site names from its operator key, or None while it is unset."""
    if not raw.strip():
        return None
    key, wanted = TOOL_RESEARCH_SPLUNK_SMF_KEYS[source], TOOL_RESEARCH_SPLUNK_SMF_NAMES[source]
    names: dict[str, object] = {}
    for item in (part.strip() for part in raw.split(",")):
        if not item:
            continue
        name, sep, value = item.partition("=")
        name, value = name.strip(), value.strip()
        if not sep or not name or not value:
            raise ValueError(f"{key} must be comma-separated name=value pairs; the value is not shown")
        if name not in wanted:
            raise ValueError(f"{key} may name only {', '.join(wanted)}; the other name is not shown")
        if name in names:
            raise ValueError(f"{key} names one of its site names twice; the value is not shown")
        if name == "index":
            if _SMF_INDEX.fullmatch(value) is None:
                raise ValueError(f"{key} index must be 1 to 80 of A-Z, a-z, 0-9, '_' or '-', not starting with "
                                 "'-'; the value is not shown")
        elif name == "sourcetype":
            if _SMF_SOURCETYPE.fullmatch(value) is None:
                raise ValueError(f"{key} sourcetype must be 1 to 128 of A-Z, a-z, 0-9, '_', '.', ':' or '-'; "
                                 "the value is not shown")
        elif name == "retention_days":
            if _SMF_RETENTION.fullmatch(value) is None or not 1 <= int(value) <= 366:
                raise ValueError(f"{key} retention_days must be an integer from 1 to 366; the value is not shown")
            names[name] = int(value)
            continue
        elif not smf_field_name_ok(name, value):
            raise ValueError(f"{key} {name} must be a field name: a letter, then up to 63 of A-Z, a-z, 0-9 or "
                             "'_', and none of the names the Splunk gateway refuses (site_field_names in "
                             "src/mainframe_rag/gateways/smf_templates.json: search keywords, index and time "
                             "modifiers, and the templates' own names); the value is not shown")
        names[name] = value
    missing = [name for name in wanted if name not in names]
    if missing:
        raise ValueError(f"{key} must name each of {', '.join(wanted)}; missing: {', '.join(missing)}")
    return {name: names[name] for name in wanted}


TOOL_RESEARCH_SPLUNK_PACED_KEY = "TOOL_RESEARCH_SPLUNK_PACED_CHECK"
TOOL_RESEARCH_SPLUNK_D6_REFUSAL = (
    "TOOL_RESEARCH_TOOLS names splunk_search before ADR-0017 D6's precondition holds: no Splunk tool is offered "
    "before the paced check and an approved operation deadline (D10 step 5). It needs "
    "TOOL_RESEARCH_SPLUNK_PACED_CHECK=true (the operator's record that the paced check passed) and an operation "
    "deadline above 300 s and below ROUTE_TIMEOUT_S: set ROUTE_TIMEOUT_S to 302 or more and "
    "TOOL_RESEARCH_DEADLINE_S above 300 and below it, or remove splunk_search from TOOL_RESEARCH_TOOLS")


def _tool_research_splunk(values: Mapping[str, str], secret: str,
                          smf: dict[str, dict[str, object]]) -> dict[str, object]:
    """ADR-0017 D4's render guards of splunk_search, in the chart helper's order: the gateway
    is deployed, the agent has a bearer Secret of its own, at least one SMF source has its site
    names, each SMF index is one the gateway may search, and every sign-in and admin role is an
    approved role of the gateway, in either of its auth modes (the agent knows no group on the
    Docs path)."""
    if not parse_strict_bool("SPLUNK_GATEWAY_ENABLED", values.get("SPLUNK_GATEWAY_ENABLED", ""), False):
        raise ValueError("TOOL_RESEARCH_TOOLS names splunk_search without SPLUNK_GATEWAY_ENABLED=true: the tool "
                         "reads through the Splunk gateway, as its second caller (ADR-0017 D4; ADR-0015). Set "
                         "SPLUNK_GATEWAY_ENABLED=true, or remove splunk_search from TOOL_RESEARCH_TOOLS")
    # The caller paths of ADR-0012 D3 guard (c) are closed for this tool too (ADR-0017 D4).
    paths = ("the agent's callers are limited to this namespace while it can search Splunk (ADR-0017 D4; "
             "ADR-0012 D3 guard (c)); change it, or remove splunk_search from TOOL_RESEARCH_TOOLS")
    policy_enabled, policy_namespaces = network_policy(values)
    if not policy_enabled:
        raise ValueError(f"TOOL_RESEARCH_TOOLS names splunk_search with AGENT_NETWORK_POLICY=false: {paths}")
    if policy_namespaces:
        raise ValueError(f"TOOL_RESEARCH_TOOLS names splunk_search with AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES set: {paths}")
    if not secret:
        raise ValueError("TOOL_RESEARCH_TOOLS names splunk_search without TOOL_RESEARCH_SPLUNK_SECRET: the agent "
                         "calls the Splunk gateway with a bearer secret of its own, never Open WebUI's (ADR-0017 "
                         "D4). Create the Secret (key agent-secret) and set it, or remove splunk_search from "
                         "TOOL_RESEARCH_TOOLS")
    others = ("SPLUNK_GATEWAY_SECRET", "TOOL_RESEARCH_PIPE_SECRET", "TOOL_RESEARCH_AUDIT_SECRET", "ZOS_READ_SECRET",
              "ZOS_BRIDGE_TOKEN_SECRET", "ZOS_READ_PIPE_SECRET", "ZOS_READ_AUDIT_SECRET")
    if secret in [values.get(key, "") for key in others]:
        raise ValueError("TOOL_RESEARCH_SPLUNK_SECRET must differ from SPLUNK_GATEWAY_SECRET, "
                         "TOOL_RESEARCH_PIPE_SECRET, TOOL_RESEARCH_AUDIT_SECRET and every z/OS read Secret: the "
                         "agent's gateway secret has its own Secret, rotation and readers")
    if not smf:
        raise ValueError("TOOL_RESEARCH_TOOLS names splunk_search without TOOL_RESEARCH_SPLUNK_SMF30, "
                         "TOOL_RESEARCH_SPLUNK_SMF14_15 or TOOL_RESEARCH_SPLUNK_SMF62_64: the gateway's SMF "
                         "templates have no default site names (ADR-0017 D3). Set at least one, or remove "
                         "splunk_search from TOOL_RESEARCH_TOOLS")
    # The gateway searches only its allowed indexes and refuses to start with an SMF index
    # outside them (one replica: the Team model's tools would go down with it).
    try:
        doc = json.loads(_site_text("SPLUNK_GATEWAY_CONFIG_FILE", values.get("SPLUNK_GATEWAY_CONFIG_FILE", "")))
        allowed = doc["backend"]["allowed_indexes"]
    except (ValueError, KeyError, TypeError):
        allowed = []
    for source, site_names in smf.items():
        if not isinstance(allowed, list) or site_names["index"] not in allowed:
            raise ValueError(f"{TOOL_RESEARCH_SPLUNK_SMF_KEYS[source]} index must be listed in backend.allowed_indexes "
                             "of SPLUNK_GATEWAY_CONFIG_FILE: the gateway refuses to start otherwise (ADR-0015 D2); "
                             "the value is not shown")
    approved = _approved_roles("SPLUNK_GATEWAY_APPROVED_ROLES", values)
    signed_in = [role.strip() for key in ("OPENWEBUI_OIDC_ALLOWED_ROLES", "OPENWEBUI_OIDC_ADMIN_ROLES")
                 for role in values.get(key, "").split(",") if role.strip()]
    if any(role not in approved for role in signed_in):
        raise ValueError("TOOL_RESEARCH_TOOLS names splunk_search: every role in OPENWEBUI_OIDC_ALLOWED_ROLES and "
                         "OPENWEBUI_OIDC_ADMIN_ROLES must be listed in SPLUNK_GATEWAY_APPROVED_ROLES, in either "
                         "gateway auth mode (ADR-0017 D4); role names are not shown. Approve the role after the "
                         "premise review, or remove splunk_search from TOOL_RESEARCH_TOOLS")
    return {"secretName": secret, "smf": smf}


def _tool_research_gitlab(values: Mapping[str, str], secret: str) -> None:
    """ADR-0017 D4's render guards of read_file and read_job_log, in the chart helper's order:
    the agent is the GitLab gateway's second caller (ADR-0014 D4 as amended), with a bearer
    Secret of its own, closed caller paths, and every sign-in and admin role an approved role of
    the gateway, in either of its auth modes (the agent knows no group on the Docs path)."""
    remove = "or remove read_file and read_job_log from TOOL_RESEARCH_TOOLS"
    if not parse_strict_bool("GITLAB_GATEWAY_ENABLED", values.get("GITLAB_GATEWAY_ENABLED", ""), False):
        raise ValueError("TOOL_RESEARCH_TOOLS names read_file or read_job_log without GITLAB_GATEWAY_ENABLED=true: the "
                         "tools read through the GitLab gateway, as its second caller (ADR-0017 D4; ADR-0014). Set "
                         f"GITLAB_GATEWAY_ENABLED=true, {remove}")
    paths = ("the agent's callers are limited to this namespace while it can read GitLab (ADR-0017 D4; ADR-0012 D3 "
             f"guard (c)); change it, {remove}")
    policy_enabled, policy_namespaces = network_policy(values)
    if not policy_enabled:
        raise ValueError(f"TOOL_RESEARCH_TOOLS names read_file or read_job_log with AGENT_NETWORK_POLICY=false: {paths}")
    if policy_namespaces:
        raise ValueError("TOOL_RESEARCH_TOOLS names read_file or read_job_log with "
                         f"AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES set: {paths}")
    if not secret:
        raise ValueError("TOOL_RESEARCH_TOOLS names read_file or read_job_log without TOOL_RESEARCH_GITLAB_SECRET: the "
                         "agent calls the GitLab gateway with a bearer secret of its own, never Open WebUI's (ADR-0017 "
                         f"D4). Create the Secret (key agent-secret) and set it, {remove}")
    others = ("GITLAB_GATEWAY_SECRET", "TOOL_RESEARCH_SPLUNK_SECRET", "TOOL_RESEARCH_PIPE_SECRET",
              "TOOL_RESEARCH_AUDIT_SECRET", "ZOS_READ_SECRET", "ZOS_BRIDGE_TOKEN_SECRET", "ZOS_READ_PIPE_SECRET",
              "ZOS_READ_AUDIT_SECRET")
    if secret in [values.get(key, "") for key in others]:
        raise ValueError("TOOL_RESEARCH_GITLAB_SECRET must differ from GITLAB_GATEWAY_SECRET, "
                         "TOOL_RESEARCH_SPLUNK_SECRET, TOOL_RESEARCH_PIPE_SECRET, TOOL_RESEARCH_AUDIT_SECRET and every "
                         "z/OS read Secret: the agent's gateway secret has its own Secret, rotation and readers")
    allowed = [role.strip() for role in values.get("OPENWEBUI_OIDC_ALLOWED_ROLES", "").split(",") if role.strip()]
    if not allowed:
        raise ValueError("TOOL_RESEARCH_TOOLS names read_file or read_job_log without OPENWEBUI_OIDC_ALLOWED_ROLES: no "
                         "listed sign-in role establishes who reaches the tools (ADR-0017 D4; ADR-0014 D4 guard (b)). "
                         f"Set the sign-in roles, {remove}")
    approved = _approved_roles("GITLAB_GATEWAY_APPROVED_ROLES", values)
    admins = [role.strip() for role in values.get("OPENWEBUI_OIDC_ADMIN_ROLES", "").split(",") if role.strip()]
    if any(role not in approved for role in allowed + admins):
        raise ValueError("TOOL_RESEARCH_TOOLS names read_file or read_job_log: every role in "
                         "OPENWEBUI_OIDC_ALLOWED_ROLES and OPENWEBUI_OIDC_ADMIN_ROLES must be listed in "
                         "GITLAB_GATEWAY_APPROVED_ROLES, in either gateway auth mode (ADR-0017 D4; ADR-0014 D4 guard "
                         "(b), E4); role names are not shown. Approve the role after the premise review, " + remove)


# The agent's start-up rule for the mode (config.Settings._tool_research_bounds), restated:
# these scripts run on the bastion without the agent package (`python3 -I`), so they cannot
# ask it. Its numbers, by the agent's Setting names, are site tunables: `tunables.effective`
# gives each as the agent pod will hold it, the operator's value when the key is set and the
# agent's default otherwise (the registry holds the defaults, and its tests check them
# against the agent's Settings). No tool timeout is among them: the agent's rule counts none
# (at run time it cuts a call still running when the answer's reserved time begins). Tests
# drive this rule and the agent's Settings with one table.
TOOL_RESEARCH_RULE_SETTINGS = (
    "tool_research_stage_budget_s", "tool_research_answer_reserve_s", "tool_research_deadline_s")
# The chart's requestDeadlineSeconds, which the agent gets while REQUEST_DEADLINE_S is unset.
REQUEST_DEADLINE_DEFAULT_S = 270


def lenient_bool(raw: str) -> bool:
    """Operator flags without shell validation: only truthy spellings enable
    (the agent treats any non-"true" rendering as off)."""
    return raw.lower() in ("true", "1", "yes")


def _tool_research_numbers(settings: Mapping[str, float]) -> dict[str, float]:
    """The agent's defaults with `settings` in place of some, by Setting name; a name that
    is not a number of the rule is a programming error."""
    unknown = sorted(set(settings) - set(TOOL_RESEARCH_RULE_SETTINGS))
    if unknown:
        raise TypeError(f"not a number of the tool-research start-up rule: {', '.join(unknown)}")
    defaults = tunables.effective({})
    return {**{name: float(defaults[name]) for name in TOOL_RESEARCH_RULE_SETTINGS}, **settings}


def tool_research_needed_s(**settings: float) -> float:
    """Seconds the mode needs strictly below its deadline: the stage budget and the answer
    reserve, whatever tools are listed. `settings` replaces the agent's defaults, by Setting
    name."""
    use = _tool_research_numbers(settings)
    return float(use["tool_research_stage_budget_s"] + use["tool_research_answer_reserve_s"])


def tool_research_starts(request_deadline_s: float, **settings: float) -> bool:
    """Whether the agent starts with the mode on: the request deadline is set, and the seconds
    the mode needs are strictly below the mode's own deadline when one is set, else below the
    request deadline."""
    own = _tool_research_numbers(settings)["tool_research_deadline_s"]
    deadline = own if own > 0 else request_deadline_s
    return request_deadline_s > 0 and tool_research_needed_s(**settings) < deadline


def tool_research_config(values: Mapping[str, str]) -> dict[str, object] | None:
    """The chart's `toolResearch` values, or None while the mode is off (off writes nothing but
    the paced-check record, which the mode deadline's lifted range needs at every layer).
    ADR-0017 D10 refuses a tool switch without the mode switch or without its render guards
    (D4); dataset_read's guards are the z/OS read's, which `zos_read_config` owns, so call
    that owner first. A name outside the closed list is refused whatever the switch says.
    A listed tool needs the entry's own Secret, whatever the z/OS read's switch says, and
    one audit-tag key: the z/OS read's while reads are on, the entry's own otherwise.
    splunk_search's guards are the gateway's caller rules (_tool_research_splunk), and
    read_file's and read_job_log's the GitLab gateway's (_tool_research_gitlab).
    A selection the agent would refuse to start with is refused here, before any change."""
    enabled = parse_strict_bool("TOOL_RESEARCH_ENABLED", values.get("TOOL_RESEARCH_ENABLED", ""), False)
    pipe_secret = values.get("TOOL_RESEARCH_PIPE_SECRET", "")
    if pipe_secret and (len(pipe_secret) > 253 or _DNS_SUBDOMAIN.fullmatch(pipe_secret) is None):
        raise ValueError("TOOL_RESEARCH_PIPE_SECRET must be a DNS-subdomain Secret name")
    audit_secret = values.get("TOOL_RESEARCH_AUDIT_SECRET", "")
    if audit_secret and (len(audit_secret) > 253 or _DNS_SUBDOMAIN.fullmatch(audit_secret) is None):
        raise ValueError("TOOL_RESEARCH_AUDIT_SECRET must be a DNS-subdomain Secret name")
    audit_key = values.get("TOOL_RESEARCH_AUDIT_SECRET_KEY", "") or ZOS_DEFAULT_AUDIT_KEY
    if len(audit_key) > 253 or re.fullmatch(r"[-._a-zA-Z0-9]+", audit_key) is None:
        raise ValueError("TOOL_RESEARCH_AUDIT_SECRET_KEY must be a Secret data key (letters, digits, '-', '_', '.')")
    # splunk_search's inputs are checked and written whenever set; the chart renders them only
    # while the tool is listed (and refuses the listing until ADR-0017 D6's precondition holds).
    splunk_secret = values.get("TOOL_RESEARCH_SPLUNK_SECRET", "")
    paced_check = parse_strict_bool(TOOL_RESEARCH_SPLUNK_PACED_KEY, values.get(TOOL_RESEARCH_SPLUNK_PACED_KEY, ""),
                                    False)
    if splunk_secret and (len(splunk_secret) > 253 or _DNS_SUBDOMAIN.fullmatch(splunk_secret) is None):
        raise ValueError("TOOL_RESEARCH_SPLUNK_SECRET must be a DNS-subdomain Secret name")
    gitlab_secret = values.get("TOOL_RESEARCH_GITLAB_SECRET", "")
    if gitlab_secret and (len(gitlab_secret) > 253 or _DNS_SUBDOMAIN.fullmatch(gitlab_secret) is None):
        raise ValueError("TOOL_RESEARCH_GITLAB_SECRET must be a DNS-subdomain Secret name")
    smf: dict[str, dict[str, object]] = {}
    for source, smf_key in TOOL_RESEARCH_SPLUNK_SMF_KEYS.items():
        site_names = _smf_site_names(source, values.get(smf_key, ""))
        if site_names is not None:
            smf[source] = site_names
    tools = list(dict.fromkeys(_zos_items(values.get("TOOL_RESEARCH_TOOLS", ""))))
    if any(tool not in TOOL_RESEARCH_TOOL_SOURCES for tool in tools):
        raise ValueError(f"TOOL_RESEARCH_TOOLS must be a subset of {', '.join(TOOL_RESEARCH_TOOLS)} "
                         "(ADR-0017 D3); tool names are not shown")
    if tools and not enabled:
        raise ValueError("TOOL_RESEARCH_TOOLS is set while TOOL_RESEARCH_ENABLED=false: a tool switch needs the "
                         "mode switch (ADR-0017 D10). Set TOOL_RESEARCH_ENABLED=true, or clear TOOL_RESEARCH_TOOLS")
    # Each guard is its source's, so it holds for every tool of that source.
    sources = {TOOL_RESEARCH_TOOL_SOURCES[tool] for tool in tools}
    if "zos" in sources and not parse_strict_bool(
            "ZOS_READ_ENABLED", values.get("ZOS_READ_ENABLED", ""), False):
        raise ValueError("TOOL_RESEARCH_TOOLS names dataset_read without ZOS_READ_ENABLED=true: the tool's render "
                         "guards are the z/OS read's (ADR-0017 D4, D10; ADR-0012 D3). Set ZOS_READ_ENABLED=true, "
                         "or remove dataset_read from TOOL_RESEARCH_TOOLS")
    if not enabled:
        # The paced-check record lifts the mode deadline's range (tunables.py) whatever the
        # switch says, so the chart and the agent get it too: the ingest and generations
        # renders switch the mode off and keep the deadline keys.
        return {"splunk": {"pacedCheck": True}} if paced_check else None
    # The mode's own secret and one audit tag are what the agent takes a tool-research request
    # by (app.require_tool_research, live_state.tool_research_entry_tag), with z/OS reads on or
    # off. A z/OS tool is the only tool that also needs the read's own switch and guards, and
    # those are all a read in the mode needs: the refusal above is what keeps it behind them.
    if tools:
        zos_on = parse_strict_bool("ZOS_READ_ENABLED", values.get("ZOS_READ_ENABLED", ""), False)
        if not pipe_secret:
            raise ValueError("TOOL_RESEARCH_TOOLS lists a tool without TOOL_RESEARCH_PIPE_SECRET: the agent answers "
                             "a tool-research request only with the entry's own Pipe-held secret (ADR-0017 D4). "
                             "Create the Secret (key pipe-secret) and set it, or clear TOOL_RESEARCH_TOOLS")
        others = [values.get(key, "") for key in ("ZOS_READ_SECRET", "ZOS_BRIDGE_TOKEN_SECRET",
                                                 "ZOS_READ_PIPE_SECRET", "ZOS_READ_AUDIT_SECRET")]
        if pipe_secret in (*others, audit_secret):
            raise ValueError("TOOL_RESEARCH_PIPE_SECRET must differ from ZOS_READ_SECRET, ZOS_BRIDGE_TOKEN_SECRET, "
                             "ZOS_READ_PIPE_SECRET, ZOS_READ_AUDIT_SECRET and TOOL_RESEARCH_AUDIT_SECRET: the "
                             "entry's secret has its own Secret, rotation and readers")
        if zos_on:
            # One audit tag for a user on every audit line: the read's key, named again or not.
            zos_key = values.get("ZOS_READ_AUDIT_SECRET_KEY", "") or ZOS_DEFAULT_AUDIT_KEY
            if audit_secret and (audit_secret, audit_key) != (values.get("ZOS_READ_AUDIT_SECRET", ""), zos_key):
                raise ValueError("TOOL_RESEARCH_AUDIT_SECRET must be empty or name ZOS_READ_AUDIT_SECRET, with the "
                                 "same data key, while ZOS_READ_ENABLED=true: a user has one audit tag on every "
                                 "audit line (ADR-0017 D4). Clear TOOL_RESEARCH_AUDIT_SECRET, or set it and "
                                 "TOOL_RESEARCH_AUDIT_SECRET_KEY to the z/OS read's")
        elif not audit_secret and parse_strict_bool("OPENWEBUI_ENABLED", values.get("OPENWEBUI_ENABLED", ""), True):
            raise ValueError("TOOL_RESEARCH_TOOLS lists a tool without TOOL_RESEARCH_AUDIT_SECRET while "
                             "ZOS_READ_ENABLED=false: the docs Pipe tags every tool-research call with a keyed "
                             "audit tag (ADR-0017 D4) and makes no such call without its key. Create the Secret "
                             "and set it, or clear TOOL_RESEARCH_TOOLS")
    if "splunk" in sources:
        _tool_research_splunk(values, splunk_secret, smf)
    if "gitlab" in sources:
        _tool_research_gitlab(values, gitlab_secret)
    splunk = {**({"secretName": splunk_secret} if splunk_secret else {}), **({"smf": smf} if smf else {}),
              **({"pacedCheck": True} if paced_check else {})}
    # The deadline as the agent pod will get it: the operator's key, else the chart default.
    # `request_overrides` keeps its own refusals of a malformed key.
    deadline = request_overrides(values).get("requestDeadlineSeconds", REQUEST_DEADLINE_DEFAULT_S)
    # The rule's own numbers as the pod will hold them; a set key outside its range is
    # refused here with its fixed message.
    held = tunables.effective(values)
    rule = {name: float(held[name]) for name in TOOL_RESEARCH_RULE_SETTINGS}
    # Either deadline of a tool-research turn stays below the route timeout and, until the
    # paced check is recorded, below ADR-0017 D6's interim 300 s, whichever is lower; the
    # recorded check lifts the interim bound (decided 2026-12-10).
    ceiling = route_timeout(values) if paced_check else min(route_timeout(values), OPERATION_DEADLINE_INTERIM_S)
    if not paced_check and rule["tool_research_deadline_s"] <= 0 and deadline >= OPERATION_DEADLINE_INTERIM_S:
        raise ValueError(
            f"TOOL_RESEARCH_ENABLED=true needs an operation deadline below {OPERATION_DEADLINE_INTERIM_S}: with "
            "TOOL_RESEARCH_DEADLINE_S unset a tool-research turn runs under REQUEST_DEADLINE_S, and an operation "
            f"deadline of {OPERATION_DEADLINE_INTERIM_S} s or more waits for the paced slow-model check and its own "
            "approval (ADR-0017 D6). Set TOOL_RESEARCH_DEADLINE_S, lower REQUEST_DEADLINE_S, or set "
            "TOOL_RESEARCH_ENABLED=false")
    if not tool_research_starts(deadline, **rule):
        stage, reserve = rule["tool_research_stage_budget_s"], rule["tool_research_answer_reserve_s"]
        needed = tool_research_needed_s(**rule)
        own = rule["tool_research_deadline_s"]
        # The highest deadline either key takes: REQUEST_DEADLINE_S is whole seconds below the
        # ceiling, and TOOL_RESEARCH_DEADLINE_S ends at the same second. A sum that
        # reaches it fits under no deadline, so the refusal names the sum's keys instead.
        highest = ceiling - 1
        if needed >= highest:
            raise ValueError(
                "TOOL_RESEARCH_ENABLED=true needs TOOL_RESEARCH_STAGE_BUDGET_S plus TOOL_RESEARCH_ANSWER_RESERVE_S "
                f"below {highest}: the agent refuses to start unless its stage budget ({stage:g} s) plus its "
                f"answer reserve ({reserve:g} s) is strictly below the operation deadline (ADR-0017 D2, D6), and "
                f"no deadline above {highest} can be set. Lower TOOL_RESEARCH_STAGE_BUDGET_S or "
                "TOOL_RESEARCH_ANSWER_RESERVE_S, or set TOOL_RESEARCH_ENABLED=false")
        if own > 0 and deadline <= 0:
            raise ValueError(
                "TOOL_RESEARCH_ENABLED=true needs REQUEST_DEADLINE_S above 0: the agent refuses to start with the "
                "mode on and no request deadline, whatever TOOL_RESEARCH_DEADLINE_S is (ADR-0017 D2, D6). Set "
                "REQUEST_DEADLINE_S, or set TOOL_RESEARCH_ENABLED=false")
        if own > 0:
            raise ValueError(
                f"TOOL_RESEARCH_ENABLED=true needs TOOL_RESEARCH_DEADLINE_S above {needed:g}: the agent refuses "
                f"to start unless its stage budget ({stage:g} s) plus its answer reserve ({reserve:g} s) is "
                "strictly below the mode's own deadline (ADR-0017 D2, D6). Set TOOL_RESEARCH_DEADLINE_S, or set "
                "TOOL_RESEARCH_ENABLED=false")
        raise ValueError(
            f"TOOL_RESEARCH_ENABLED=true needs REQUEST_DEADLINE_S above {needed:g}: the agent "
            f"refuses to start unless its stage budget ({stage:g} s) plus its answer reserve ({reserve:g} s) is "
            f"strictly below the request deadline (ADR-0017 D2, D6), and REQUEST_DEADLINE_S stays below "
            f"{ceiling}. Set REQUEST_DEADLINE_S, or set TOOL_RESEARCH_ENABLED=false")
    # ADR-0017 D6 and D10 step 5: no Splunk tool before the paced check and an approved
    # operation deadline above 300 s. The recorded check lifts the interim bound above, so the
    # deadline then lies between 300 s and the route timeout (ROUTE_TIMEOUT_S of 302 or more).
    operation_deadline = rule["tool_research_deadline_s"] or deadline
    if "splunk" in sources and not (paced_check and operation_deadline > OPERATION_DEADLINE_INTERIM_S):
        raise ValueError(TOOL_RESEARCH_SPLUNK_D6_REFUSAL)
    if any(tool not in TOOL_RESEARCH_QUALIFIED_TOOLS for tool in tools):
        raise ValueError("TOOL_RESEARCH_TOOLS names a tool with no scenarios in the site qualification command "
                         "(ADR-0017 D8, D10): it cannot be listed until its scenarios exist; tool names are not "
                         "shown. Remove it from TOOL_RESEARCH_TOOLS")
    # A Secret reference is written only when the operator names one, so a selection
    # without one writes what it did.
    return {
        "enabled": True, "tools": tools,
        **({"pipeSecret": {"secretName": pipe_secret}} if pipe_secret else {}),
        **({"auditKey": {"secretName": audit_secret, "key": audit_key}} if audit_secret else {}),
        **({"splunk": splunk} if splunk else {}),
        **({"gitlab": {"secretName": gitlab_secret}} if gitlab_secret else {}),
    }


# The agent's start-up rule for research mode (config.Settings._research_mode_bounds, ADR-0013
# D4), restated for the same reason as the tool-research one: the stage budget plus the
# timeouts of one search must be strictly below the request deadline. The stage budget is a
# site tunable, read through `tunables.effective` as the agent pod will hold it. One search's
# timeouts are the agent's embed and Qdrant timeouts, and its rerank timeout while rerank is
# on. None of the three has an operator key for the agent pod and the chart renders none into
# it (EMBED_TIMEOUT_S reaches the ingest Job only), so the pod holds the agent's defaults:
# they are kept here by Setting name, and tests check each against the agent's Settings and
# drive this rule and the agent's Settings, built from the rendered pod, with one table.
RESEARCH_SEARCH_TIMEOUTS_S: dict[str, float] = {
    "embed_timeout_s": 60.0, "qdrant_timeout_s": 30.0, "rerank_timeout_s": 5.0}


def research_search_overrun_s(rerank_enabled: bool) -> float:
    """Seconds one search in flight may take past the stage budget (the agent's
    Settings.research_search_overrun_s): embed plus Qdrant, plus rerank while it is on."""
    overrun = RESEARCH_SEARCH_TIMEOUTS_S["embed_timeout_s"] + RESEARCH_SEARCH_TIMEOUTS_S["qdrant_timeout_s"]
    if rerank_enabled:
        overrun += RESEARCH_SEARCH_TIMEOUTS_S["rerank_timeout_s"]
    return overrun


def research_mode_starts(request_deadline_s: float, stage_budget_s: float, rerank_enabled: bool) -> bool:
    """Whether the agent starts with research mode on: the request deadline is set, and the
    stage budget plus one search's timeouts is strictly below it."""
    return request_deadline_s > 0 and stage_budget_s + research_search_overrun_s(rerank_enabled) < request_deadline_s


def require_research_mode_starts(values: Mapping[str, str]) -> None:
    """Refuse, before any change, a research-mode selection the agent would refuse to start
    with. Off (the default) checks nothing. Call it after the owners of the keys it reads
    (`request_overrides`, the tunables, the operator booleans), which keep their own refusals
    of a malformed key."""
    if not parse_strict_bool(RESEARCH_MODE_KEY, values.get(RESEARCH_MODE_KEY, ""), False):
        return
    # Each number as the agent pod will get it: the operator's key, else the chart default
    # (the deadline) or the agent's default (the stage budget); rerank as the mapper renders it.
    deadline = request_overrides(values).get("requestDeadlineSeconds", REQUEST_DEADLINE_DEFAULT_S)
    stage = float(tunables.effective(values)["research_stage_budget_s"])
    rerank = lenient_bool(values.get("RERANK_ENABLED", ""))
    if not research_mode_starts(deadline, stage, rerank):
        overrun = research_search_overrun_s(rerank)
        # With ROUTE_TIMEOUT_S set, a sum that no whole-second deadline below the route can
        # clear names the route instead; unset keeps the text below byte for byte.
        lowest = math.floor(stage + overrun) + 1
        route = route_timeout(values)
        if values.get(ROUTE_TIMEOUT_KEY, "") and lowest >= route:
            raise ValueError(
                f"{RESEARCH_MODE_KEY}=true needs ROUTE_TIMEOUT_S of at least {lowest + 1}: the agent refuses to "
                f"start unless its research stage budget ({stage:g} s) plus the timeouts of one search "
                f"({overrun:g} s) is strictly below the request deadline (ADR-0013 D4), and the request deadline "
                "stays below the route timeout. Raise ROUTE_TIMEOUT_S and REQUEST_DEADLINE_S, lower "
                f"RESEARCH_STAGE_BUDGET_S, or set {RESEARCH_MODE_KEY}=false")
        raise ValueError(
            f"{RESEARCH_MODE_KEY}=true needs REQUEST_DEADLINE_S above {stage + overrun:g}: the agent refuses to "
            f"start unless its research stage budget ({stage:g} s) plus the timeouts of one search ({overrun:g} s) "
            "is strictly below the request deadline (ADR-0013 D4), and REQUEST_DEADLINE_S stays below "
            f"{route_timeout(values)}. Set REQUEST_DEADLINE_S, or set {RESEARCH_MODE_KEY}=false")


def validate_operator_booleans(values: Mapping[str, str]) -> None:
    require_no_retired_keys(values)
    for name in OPERATOR_BOOL_KEYS:
        parse_strict_bool(name, values.get(name, ""), False)
    require_in_place_retired(values.get("INGEST_ALIAS_PUBLISH", ""))
    require_one_follow_up_mode(values)


def require_one_follow_up_mode(values: Mapping[str, str]) -> None:
    """Condensation and anchoring are exclusive arms; the pod would
    refuse the pair at startup, so preflight and the mapper refuse it first."""
    if (parse_strict_bool("CHAT_CONDENSE_ENABLED", values.get("CHAT_CONDENSE_ENABLED", ""), False)
            and parse_strict_bool(FOLLOWUP_ANCHOR_KEY, values.get(FOLLOWUP_ANCHOR_KEY, ""), False)):
        raise ValueError(CHAT_FOLLOWUP_MODES_CONFLICT)


def yaml_json_string(text: str) -> str:
    """`text` as a JSON string YAML reads back byte-exact: ASCII only, surrogate pairs in YAML's
    8-digit form (the chart's YAML reader refuses JSON's pairs) and DEL escaped; else json.dumps."""

    def pair(match: re.Match[str]) -> str:
        if match.group(1) is None:
            return match.group(0)  # an escaped backslash, kept as is
        high, low = int(match.group(1), 16), int(match.group(2), 16)
        return f"\\U{0x10000 + ((high - 0xD800) << 10) + (low - 0xDC00):08X}"

    quoted = re.sub(r"\\\\|\\u(d[89ab][0-9a-f]{2})\\u(d[c-f][0-9a-f]{2})", pair, json.dumps(text, ensure_ascii=True))
    return quoted.replace("\x7f", "\\u007f")


class JsonObject(dict):
    """An operator-supplied JSON object carried into the release values: arbitrary text, so the
    values serializer writes it as one JSON flow mapping (YAML reads JSON), not block keys."""

    def flow(self) -> str:
        """ASCII JSON with each surrogate-pair escape in YAML's 8-digit form."""

        def pair(match: re.Match[str]) -> str:
            if match.group(1) is None:
                return match.group(0)  # an escaped backslash, kept as is
            high, low = int(match.group(1), 16), int(match.group(2), 16)
            return f"\\U{0x10000 + ((high - 0xD800) << 10) + (low - 0xDC00):08X}"

        return re.sub(r"\\\\|\\u(d[89ab][0-9a-f]{2})\\u(d[c-f][0-9a-f]{2})", pair,
                      json.dumps(self, ensure_ascii=True))


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result or not key:
            raise ValueError("duplicate or empty key")
        result[key] = value
    return result


def _reject_json_constant(_name: str) -> object:
    raise ValueError("non-finite number")


def _finite_json(value: object) -> bool:
    """Finite, and integers exact through the chart: Helm reads every number
    as a 64-bit float, which would silently change a larger integer."""
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, int) and not isinstance(value, bool):
        return abs(value) <= 2**53
    if isinstance(value, dict):
        return all(_finite_json(item) for item in value.values())
    if isinstance(value, list):
        return all(_finite_json(item) for item in value)
    return True


def model_argument_overrides(values: Mapping[str, str]) -> dict[str, object]:
    """Model request arguments as chart values (empty omitted), by mainframe_rag.model_args' rules
    so a refusal stops at preflight, not pod startup. Diagnostics never echo the supplied text."""
    result: dict[str, object] = {}
    transport = values.get(EFFORT_TRANSPORT_KEY, "")
    if transport != "":
        if transport not in EFFORT_TRANSPORTS:
            raise ValueError(f"{EFFORT_TRANSPORT_KEY} must be top_level, chat_template or none")
        result["effortTransport"] = transport
    raw = values.get(EXTRA_BODY_KEY, "").strip()
    if raw != "":
        shape = (f"{EXTRA_BODY_KEY} must be one JSON object with unique, nonempty keys and finite numbers"
                 " (integers within 2^53)")
        if len(raw) > EXTRA_BODY_MAX_CHARS:
            raise ValueError(f"{EXTRA_BODY_KEY} must be at most {EXTRA_BODY_MAX_CHARS} characters")
        try:
            body = json.loads(raw, object_pairs_hook=_unique_json_object, parse_constant=_reject_json_constant)
        except (ValueError, RecursionError):
            raise ValueError(shape) from None
        if not isinstance(body, dict) or not _finite_json(body):
            raise ValueError(shape)
        try:
            # An unpaired surrogate escape cannot be sent as a request body.
            json.dumps(body, ensure_ascii=False).encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError(shape) from None
        for key in EXTRA_BODY_PROTECTED_KEYS:
            if key in body:
                raise ValueError(f"{EXTRA_BODY_KEY} must not set the protected field {key}")
        for key, owner in EXTRA_BODY_OWNED_KEYS.items():
            if key in body:
                raise ValueError(f"{EXTRA_BODY_KEY} must not set {key}; use {owner}")
        kwargs = body.get("chat_template_kwargs", {})
        if not isinstance(kwargs, dict):
            raise ValueError(f"{EXTRA_BODY_KEY} chat_template_kwargs must be a JSON object")
        if "reasoning_effort" in kwargs and transport != "none":
            raise ValueError(
                f"{EXTRA_BODY_KEY} chat_template_kwargs.reasoning_effort requires {EFFORT_TRANSPORT_KEY}=none")
        if body:
            result["extraBody"] = JsonObject(body)
    return result


def _bounded_integers(
    values: Mapping[str, str], fields: Mapping[str, tuple[str, int, int]]
) -> dict[str, object]:
    """Explicit integer selections as chart fields; empty/unset stays omitted.
    Field-only errors never echo supplied text."""
    result: dict[str, object] = {}
    for name, (field, minimum, maximum) in fields.items():
        raw = values.get(name, "")
        if raw == "":
            continue
        message = f"{name} must be an integer from {minimum} to {maximum}"
        if not re.fullmatch(r"[0-9]+", raw):
            raise ValueError(message)
        try:
            number = int(raw)
        except ValueError:
            raise ValueError(message) from None
        if not minimum <= number <= maximum:
            raise ValueError(message)
        result[field] = number
    return result


def ingest_overrides(values: Mapping[str, str]) -> dict[str, object]:
    """Explicit ingest Job selections; unset keeps the Settings
    defaults. Seconds take up to three decimals; diagnostics never echo input."""
    result = _bounded_integers(values, INGEST_INTEGER_FIELDS)
    for name, (field, minimum, maximum) in INGEST_SECONDS_FIELDS.items():
        raw = values.get(name, "")
        if raw == "":
            continue
        if not re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,3})?", raw) or not minimum <= float(raw) <= maximum:
            raise ValueError(f"{name} must be a number from {minimum} to {maximum}")
        result[field] = float(raw) if "." in raw else int(raw)
    return result


def embedding_overrides(values: Mapping[str, str]) -> dict[str, object]:
    """Explicit models.embedding selections, read by the agent and the
    ingest Job alike; unset keeps the Settings default (0 = unbounded)."""
    return _bounded_integers(values, EMBEDDING_INTEGER_FIELDS)


def reasoning_overrides(values: Mapping[str, str]) -> dict[str, object]:
    """Bound explicit app settings (limits match config.Settings) without inventing deployment
    defaults. Empty stays omitted; zero and false are explicit. Errors never echo supplied text."""
    result: dict[str, object] = model_argument_overrides(values)
    result.update(_bounded_integers(values, REASONING_INTEGER_FIELDS))
    for name, field in REASONING_EFFORT_FIELDS.items():
        raw = values.get(name, "")
        if raw == "":
            continue
        if raw not in REASONING_EFFORTS:
            raise ValueError(f"{name} must be low/medium/high/xhigh")
        result[field] = raw
    # The served template's effort domain; both efforts, explicit or default,
    # must be members so neither the default nor the complex path sends another.
    raw = values.get("LLM_REASONING_EFFORTS", "")
    parts = [part.strip() for part in (raw or REASONING_EFFORT_DEFAULTS["LLM_REASONING_EFFORTS"]).split(",")]
    if any(part not in REASONING_EFFORTS for part in parts) or len(set(parts)) != len(parts):
        raise ValueError("LLM_REASONING_EFFORTS must list distinct low/medium/high/xhigh values")
    if raw != "":
        # Canonical ascending form: whatever preflight accepts, the chart schema accepts.
        result["reasoningEfforts"] = ",".join(effort for effort in REASONING_EFFORTS if effort in parts)
    for name in REASONING_EFFORT_FIELDS:
        if (values.get(name, "") or REASONING_EFFORT_DEFAULTS[name]) not in parts:
            raise ValueError(f"{name} must be one of LLM_REASONING_EFFORTS")
    if values.get("LLM_STREAM", "") != "":
        result["stream"] = parse_strict_bool("LLM_STREAM", values["LLM_STREAM"], False)
    if values.get(FOLLOWUP_ANCHOR_KEY, "") != "":
        result["followupAnchorEnabled"] = parse_strict_bool(FOLLOWUP_ANCHOR_KEY, values[FOLLOWUP_ANCHOR_KEY], False)
    if values.get(CODING_MODE_KEY, "") != "":
        result["codingModeEnabled"] = parse_strict_bool(CODING_MODE_KEY, values[CODING_MODE_KEY], True)
    if values.get(SPL_MODE_KEY, "") != "":
        result["splModeEnabled"] = parse_strict_bool(SPL_MODE_KEY, values[SPL_MODE_KEY], False)
    if values.get(CHAT_IMAGES_KEY, "") != "":
        result["chatImagesEnabled"] = parse_strict_bool(CHAT_IMAGES_KEY, values[CHAT_IMAGES_KEY], False)
    if values.get(RESEARCH_MODE_KEY, "") != "":
        result["researchModeEnabled"] = parse_strict_bool(RESEARCH_MODE_KEY, values[RESEARCH_MODE_KEY], False)
    if values.get(SELECT_KEY, "") != "":
        result["answerSelectEnabled"] = parse_strict_bool(SELECT_KEY, values[SELECT_KEY], True)
    if values.get(EXPAND_KEY, "") != "":
        result["answerExpandEnabled"] = parse_strict_bool(EXPAND_KEY, values[EXPAND_KEY], True)
    source = values.get(TOKEN_COUNT_SOURCE_KEY, "")
    if source != "":
        if source not in TOKEN_COUNT_SOURCES:
            raise ValueError(f"{TOKEN_COUNT_SOURCE_KEY} must be tokenize, completion_usage, auto or estimate")
        result["tokenCountSource"] = source
    return result


def route_timeout(values: Mapping[str, str]) -> int:
    """The route timeout the chart will render: ROUTE_TIMEOUT_S, else 300. A set key is
    refused outside its range, and while the tool-research deadline is set at or above it
    (without the paced check every accepted value of that key is below 300, so unset needs no
    check then). Errors name the keys, never the supplied text."""
    raw = values.get(ROUTE_TIMEOUT_KEY, "")
    # With the paced check recorded (ADR-0017 D6) the key's range passes 299, so unset is checked too.
    if raw == "" and not parse_strict_bool(TOOL_RESEARCH_SPLUNK_PACED_KEY, values.get(TOOL_RESEARCH_SPLUNK_PACED_KEY, ""),
                                           False):
        return ROUTE_TIMEOUT_SECONDS
    minimum, maximum = ROUTE_TIMEOUT_RANGE
    if raw and (not re.fullmatch(r"[0-9]{1,10}", raw) or not minimum <= int(raw) <= maximum):
        raise ValueError(f"{ROUTE_TIMEOUT_KEY} must be an integer from {minimum} to {maximum}")
    route = int(raw) if raw else ROUTE_TIMEOUT_SECONDS
    if float(tunables.effective(values)["tool_research_deadline_s"]) >= route:
        raise ValueError("TOOL_RESEARCH_DEADLINE_S must be below ROUTE_TIMEOUT_S: a tool-research turn's own "
                         "deadline must end before the route cut (ADR-0017 D6). Lower TOOL_RESEARCH_DEADLINE_S, "
                         "or raise ROUTE_TIMEOUT_S")
    return route


def request_overrides(values: Mapping[str, str]) -> dict[str, int | float]:
    """Explicit request-bound selections as chart values; empty is omitted. A nonzero deadline stays
    below the route timeout so the agent's 504 fires before the route cut; with the deadline key
    unset, the chart's deadline must. Errors name the field."""
    result: dict[str, int | float] = {}
    for name, (field, minimum, maximum) in REQUEST_INTEGER_FIELDS.items():
        raw = values.get(name, "")
        if raw == "":
            continue
        if not re.fullmatch(r"[0-9]{1,10}", raw) or not minimum <= int(raw) <= maximum:
            raise ValueError(f"{name} must be an integer from {minimum} to {maximum}")
        result[field] = int(raw)
    route = route_timeout(values)
    deadline = result.get("requestDeadlineSeconds")
    if deadline is not None and deadline >= route:
        raise ValueError(f"REQUEST_DEADLINE_S must be 0 or below the {route} s route timeout")
    if deadline is None and route <= REQUEST_DEADLINE_DEFAULT_S:
        raise ValueError(f"ROUTE_TIMEOUT_S must be above {REQUEST_DEADLINE_DEFAULT_S} while REQUEST_DEADLINE_S is "
                         f"unset: the agent gets the chart's {REQUEST_DEADLINE_DEFAULT_S} s request deadline, which "
                         "must end before the route cut. Raise ROUTE_TIMEOUT_S, or set REQUEST_DEADLINE_S below it")
    body = {**REQUEST_BODY_DEFAULTS, **{k: v for k, v in result.items() if k in REQUEST_BODY_DEFAULTS}}
    if body["requestBodyBudgetBytes"] < body["requestMaxBodyBytes"]:
        raise ValueError("REQUEST_BODY_BUDGET_BYTES must be at least REQUEST_MAX_BODY_BYTES")
    raw = values.get(REQUEST_WAIT_KEY, "")
    if raw != "":
        if not re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,3})?", raw) or float(raw) > 300:
            raise ValueError(f"{REQUEST_WAIT_KEY} must be a number from 0 to 300")
        result["requestQueueWaitSeconds"] = float(raw) if "." in raw else int(raw)
    # A body waiting for budget bytes outside /v1/chat* waits the full queue wait, not
    # capped by the deadline, before its fixed 503: the route must not cut it first.
    if result.get("requestQueueWaitSeconds", REQUEST_QUEUE_WAIT_DEFAULT_S) > route:
        raise ValueError(f"{REQUEST_WAIT_KEY} must not be above ROUTE_TIMEOUT_S: a request waiting for body "
                         "bytes waits that long before its 503, which must come before the route cut. Lower "
                         f"{REQUEST_WAIT_KEY}, or raise ROUTE_TIMEOUT_S")
    return result


# Site sizing: quota-bound sites fit the release with these keys (free-form overlays stay CI-only);
# unset keeps the chart default. SIZING_DEFAULTS mirrors charts/qdrant-openshift.values.yaml and
# charts/mainframe-rag/values.yaml (a test pins both) so a lone limit or request is compared
# against the value that will render.
SIZING_DEFAULTS = {
    "QDRANT": {"requests": {"cpu": "4", "memory": "16Gi"}, "limits": {"cpu": "8", "memory": "32Gi"}},
    "INGEST": {"requests": {"cpu": "4", "memory": "8Gi"}, "limits": {"cpu": "16", "memory": "32Gi"}},
    "AGENT": {"requests": {"cpu": "250m", "memory": "512Mi"}, "limits": {"cpu": "2", "memory": "2Gi"}},
    # Splunk and GitLab gateway (teamTools.splunk/gitlab.resources) and z/OS FTP bridge
    # (zosRead.resources) containers: same rules, checked by team_tools_config and
    # zos_read_config even while the feature is off; rendered only while it is enabled.
    "SPLUNK_GATEWAY": {"requests": {"cpu": "50m", "memory": "128Mi"}, "limits": {"cpu": "500m", "memory": "512Mi"}},
    "GITLAB_GATEWAY": {"requests": {"cpu": "50m", "memory": "128Mi"}, "limits": {"cpu": "500m", "memory": "512Mi"}},
    "ZOS_BRIDGE": {"requests": {"cpu": "50m", "memory": "128Mi"}, "limits": {"cpu": "500m", "memory": "512Mi"}},
}
SIZING_PREFIXES = ("QDRANT", "INGEST", "AGENT")
QDRANT_VOLUME_KEYS = {"QDRANT_DATA_SIZE": "persistence.size", "QDRANT_SNAPSHOT_SIZE": "snapshotPersistence.size"}
SIZING_ENV_KEYS = (
    *QDRANT_VOLUME_KEYS,
    *(f"{prefix}_{res}_{kind}" for prefix in SIZING_PREFIXES for kind in ("REQUEST", "LIMIT") for res in ("CPU", "MEMORY")),
)
_CPU_QUANTITY = re.compile(r"(?:[0-9]+(?:\.[0-9]{1,3})?|[0-9]+m)")
_BYTE_QUANTITY = re.compile(r"[0-9]+(?:\.[0-9]+)?(?:Ki|Mi|Gi|Ti)")
_BINARY_UNITS = {"Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "Ti": 2**40}


def _quantity(name: str, raw: str, cpu: bool) -> Fraction:
    """A positive CPU or byte quantity as an exact number; the message never echoes the value."""
    if cpu:
        if _CPU_QUANTITY.fullmatch(raw):
            number = Fraction(raw[:-1]) / 1000 if raw.endswith("m") else Fraction(raw)
            if number > 0:
                return number
        raise ValueError(f"{name} must be a positive CPU quantity (whole or decimal cores, or millicores with an m suffix)")
    if _BYTE_QUANTITY.fullmatch(raw):
        number = Fraction(raw[:-2]) * _BINARY_UNITS[raw[-2:]]
        if number > 0:
            return number
    raise ValueError(f"{name} must be a positive quantity with a unit (Ki, Mi, Gi or Ti)")


def sizing_resources(values: Mapping[str, str], prefix: str) -> dict[str, dict[str, str]]:
    """The explicitly selected requests/limits of one workload (`QDRANT`,
    `INGEST` or `AGENT`), validated against each other and the chart default of any side
    left unset. Unset keys are omitted."""
    chosen: dict[str, dict[str, str]] = {"requests": {}, "limits": {}}
    quantities: dict[tuple[str, str], Fraction] = {}
    for section, kind in (("requests", "REQUEST"), ("limits", "LIMIT")):
        for field, res in (("cpu", "CPU"), ("memory", "MEMORY")):
            name = f"{prefix}_{res}_{kind}"
            raw = values.get(name, "")
            if raw != "":
                chosen[section][field] = raw
            quantities[(section, field)] = _quantity(
                name, raw or SIZING_DEFAULTS[prefix][section][field], field == "cpu")
    for field, res in (("cpu", "CPU"), ("memory", "MEMORY")):
        if quantities[("limits", field)] < quantities[("requests", field)]:
            raise ValueError(f"{prefix}_{res}_LIMIT must not be below {prefix}_{res}_REQUEST")
    return {section: fields for section, fields in chosen.items() if fields}


def qdrant_sizing(values: Mapping[str, str]) -> list[str]:
    """`helm key=value` assignments for the Qdrant release, in a fixed order."""
    result = []
    for name, helm_key in QDRANT_VOLUME_KEYS.items():
        raw = values.get(name, "")
        if raw != "":
            _quantity(name, raw, False)
            result.append(f"{helm_key}={raw}")
    for section, fields in sizing_resources(values, "QDRANT").items():
        result.extend(f"resources.{section}.{field}={raw}" for field, raw in fields.items())
    return result


def _chart_resources(values: Mapping[str, str], prefix: str) -> dict[str, dict[str, str]]:
    merged = {section: dict(fields) for section, fields in SIZING_DEFAULTS[prefix].items()}
    for section, fields in sizing_resources(values, prefix).items():
        merged[section].update(fields)
    return merged


def ingest_resources(values: Mapping[str, str]) -> dict[str, dict[str, str]]:
    """The chart's `ingest.resources` with the selected sizes applied over the defaults."""
    return _chart_resources(values, "INGEST")


def agent_resources(values: Mapping[str, str]) -> dict[str, dict[str, str]]:
    """The chart's `resources.agent` (the agent container) with the selected sizes
    applied over the defaults."""
    return _chart_resources(values, "AGENT")


def validate_model_config(values: Mapping[str, str]) -> None:
    reasoning_overrides(values)
    request_overrides(values)
    ingest_overrides(values)
    embedding_overrides(values)
    for name in MODEL_CONFIG_KEYS:
        if name.endswith("BASE_URL"):
            value = values.get(name, "")
            if value and not value.startswith(("http://", "https://")):
                raise ValueError(f"{name} must begin with http:// or https://")
    for name in ("EMBED_MODEL", "EMBED_BASE_URL"):
        if not values.get(name):
            raise ValueError(f"{name} is required for deploy/ingest (see airgap.env.example)")
    if values.get("LLM_MODEL_REASONING") and not values.get("LLM_BASE_URL"):
        raise ValueError("LLM_BASE_URL is required when LLM_MODEL_REASONING is set")
    if parse_strict_bool("CONTEXTUAL_EMBED_ENABLED", values.get("CONTEXTUAL_EMBED_ENABLED", ""), False):
        for name in ("CONTEXT_LLM_BASE_URL", "CONTEXT_LLM_MODEL"):
            if not values.get(name):
                raise ValueError(f"{name} is required when CONTEXTUAL_EMBED_ENABLED is set")


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    try:
        if args == ["--retired-keys"]:
            require_no_retired_keys(os.environ)
            # Every stage makes this call first, so a site tunable named on the task
            # command line is refused here too, before the stage does anything.
            tunables.refuse_task_variables(os.environ.get(tunables.TASK_VARIABLES_ENV, ""))
            return 0
        if args == ["--qdrant-sizing"]:
            require_no_retired_keys(os.environ)
            print("\n".join(qdrant_sizing(os.environ)))
            return 0
            return 0
        validate_operator_booleans(os.environ)
        network_policy(os.environ)
        feedback_config(os.environ)
        openwebui_config(os.environ)
        team_tools_config(os.environ)
        zos_read_config(os.environ)
        tool_research_config(os.environ)
        site_eval_config(os.environ)
        # Site tunables (tunables.py): each set key against its own range.
        tunables.overrides(os.environ)
        validate_model_config(os.environ)
        # After the owners of the keys it reads, so each keeps its own refusal.
        require_research_mode_starts(os.environ)
        qdrant_sizing(os.environ)
        ingest_resources(os.environ)
        agent_resources(os.environ)
    except ValueError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
