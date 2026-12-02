#!/bin/sh
# Shared plumbing for scripts/airgap/*.sh (issue #15).
# POSIX sh, set -eu. Sources airgap.env when present, resolves defaults,
# and fail-closes on the product's hard rules. No Python packaging, no npx.

set -eu

REPO_ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
cd "$REPO_ROOT"

# Explicit environment wins over the env file. Snapshot every documented
# operator key that is already (non-empty) set, source the file, then restore
# the snapshot over whatever the file assigned — so `VAR=x sh scripts/tools/run-task.sh airgap:load`
# beats a stale key in airgap.env instead of being silently overridden by it.
# Empty stays unset, matching the ${VAR:-default} idiom used everywhere below.
OPERATOR_ENV_KEYS="AGENT_CPU_LIMIT AGENT_CPU_REQUEST AGENT_MEMORY_LIMIT AGENT_MEMORY_REQUEST AGENT_NETWORK_POLICY AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES AGENT_ROUTE AIRGAP_APP_REGISTRY AIRGAP_BUNDLE_DIR AIRGAP_DRYRUN AIRGAP_ENV AIRGAP_TASK_ARCHIVE AIRGAP_WORKSPACE ANSWER_CODING_MODE_ENABLED ANSWER_EXPAND_ENABLED ANSWER_HIT_LIMIT ANSWER_SELECT_ENABLED ANSWER_SPL_MODE_ENABLED CHAT_CONDENSE_ENABLED CHAT_FOLLOWUP_ANCHOR_ENABLED CHAT_IMAGES_ENABLED CHAT_IMAGE_MAX_BYTES CHAT_IMAGE_MAX_COUNT CHAT_IMAGE_MAX_PIXELS CHAT_MAX_PRIOR_TURN_CHARS CHAT_MAX_TURNS CONTEXTUAL_EMBED_ENABLED CONTEXT_LLM_BASE_URL CONTEXT_LLM_MODEL CORPUS_PVC DENSE_DIM EMBED_BASE_URL EMBED_MODE EMBED_MODEL EMBED_MODEL_REVISION EMBED_REQUEST_MAX_CHARS EMBED_REQUEST_MAX_INPUTS FEEDBACK_ENABLED FEEDBACK_RETENTION_DAYS FEEDBACK_SECRET FEEDBACK_STORAGE_SIZE GATEWAY_API_KEY_SECRET GATEWAY_API_KEY_SECRET_KEY GATEWAY_BASE_URL GATEWAY_CA_CONFIGMAP GATEWAY_PROBE_MAX_TOKENS GHCR_OWNER IMAGE_SHA INGEST_ALIAS_PUBLISH INGEST_AUTHORIZE_FROM_CATALOG INGEST_CPU_LIMIT INGEST_CPU_REQUEST INGEST_EXTRA_PATCH INGEST_MEMORY_LIMIT INGEST_MEMORY_REQUEST INGEST_REINGEST INGEST_RETIRE_DOCS INGEST_TIMEOUT INGEST_WORKERS INGEST_WORK_SIZE INSECURE_REGISTRY INTERNAL_REGISTRY KC LLM_BASE_URL LLM_EFFORT_TRANSPORT LLM_EXTRA_BODY LLM_IMAGE_TOKEN_RESERVE LLM_MAX_MODEL_LEN LLM_MODEL_REASONING LLM_REASONING_EFFORTS LLM_REASONING_EFFORT_COMPLEX LLM_REASONING_EFFORT_SIMPLE LLM_RESERVED_OUTPUT_TOKENS LLM_STREAM LLM_THINKING_RESERVE_TOKENS_COMPLEX LLM_THINKING_RESERVE_TOKENS_SIMPLE LLM_TOKEN_COUNT_SOURCE METRICS_ENABLED NAMESPACE OPENOBSERVE_RUN_AS_ID OPENWEBUI_ENABLED OPENWEBUI_HOST OPENWEBUI_IDP_CA_FILE OPENWEBUI_IDP_EGRESS_CIDRS OPENWEBUI_IDP_EGRESS_PORT OPENWEBUI_OIDC_ADMIN_ROLES OPENWEBUI_OIDC_ALLOWED_ROLES OPENWEBUI_OIDC_CLIENT_ID OPENWEBUI_OIDC_EMAIL_CLAIM OPENWEBUI_OIDC_GROUP_CLAIM OPENWEBUI_OIDC_PROVIDER_URL OPENWEBUI_OIDC_ROLES_CLAIM OPENWEBUI_OIDC_SCOPES OPENWEBUI_OIDC_USERNAME_CLAIM OPENWEBUI_RATINGS_ENABLED OPENWEBUI_RETENTION_DAYS OPENWEBUI_SECRET OPENWEBUI_STORAGE_SIZE OTEL_DEPLOYMENT_ENVIRONMENT OTEL_EXPORTER_OTLP_ENDPOINT OTEL_SERVICE_NAME PULL_SECRET QDRANT_CPU_LIMIT QDRANT_CPU_REQUEST QDRANT_DATA_SIZE QDRANT_EXTRA_VALUES QDRANT_IMAGE QDRANT_MEMORY_LIMIT QDRANT_MEMORY_REQUEST QDRANT_PEER_URLS QDRANT_RELEASE QDRANT_REPLICATION_FACTOR QDRANT_SHARD_NUMBER QDRANT_SNAPSHOT_SIZE QDRANT_STORAGE_SIZE QDRANT_TAG QDRANT_WRITE_CONSISTENCY_FACTOR QUERY REQUEST_BODY_BUDGET_BYTES REQUEST_DEADLINE_S REQUEST_MAX_BODY_BYTES REQUEST_MAX_CONCURRENT REQUEST_QUEUE_MAX REQUEST_QUEUE_WAIT_S RERANK_BASE_URL RERANK_ENABLED RERANK_ENDPOINT_ORDER RERANK_MODEL RETRIEVE_MAX_CHUNKS_PER_DOC SERVICEMONITOR_ENABLED SKOPEO_ARGS SNAPSHOT_STORAGE_CLASS SNEAKERNET_GAP_TRUSTED_PUB SNEAKERNET_KEY_TRUSTED SNEAKERNET_SIGNING_KEY SNEAKERNET_TRUSTED_PUB SPLUNK_EGRESS_CIDRS SPLUNK_EGRESS_PORT SPLUNK_GATEWAY_AUTH_MODE SPLUNK_GATEWAY_CA_FILE SPLUNK_GATEWAY_CONFIG_FILE SPLUNK_GATEWAY_CPU_LIMIT SPLUNK_GATEWAY_CPU_REQUEST SPLUNK_GATEWAY_ENABLED SPLUNK_GATEWAY_IDP_EGRESS_CIDRS SPLUNK_GATEWAY_IDP_EGRESS_PORT SPLUNK_GATEWAY_MEMORY_LIMIT SPLUNK_GATEWAY_MEMORY_REQUEST SPLUNK_GATEWAY_SECRET STORAGE_CLASS TEAM_MODEL_EGRESS_CIDRS TEAM_MODEL_EGRESS_PORT TEAM_TOOLS_GROUP_ID TRACE_QUERY_PASSWORD TRACE_QUERY_URL TRACE_QUERY_USER TRACE_TIMEOUT UI_ENABLED ZOS_BRIDGE_CPU_LIMIT ZOS_BRIDGE_CPU_REQUEST ZOS_BRIDGE_MEMORY_LIMIT ZOS_BRIDGE_MEMORY_REQUEST ZOS_BRIDGE_TOKEN_SECRET ZOS_FTP_CA_FILE ZOS_FTP_ENCODING ZOS_FTP_HOST ZOS_FTP_HOST_IP ZOS_FTP_PASSIVE_PORTS ZOS_FTP_PLAIN_ACCEPTED ZOS_FTP_PORT ZOS_FTP_TRANSPORT_MODE ZOS_READ_APPROVED_ROLES ZOS_READ_AUDIT_SECRET ZOS_READ_AUDIT_SECRET_KEY ZOS_READ_DATASET_ALLOWLIST ZOS_READ_DRY_RUN ZOS_READ_ENABLED ZOS_READ_ENABLED_TOOLS ZOS_READ_JES_JOBNAME_PREFIXES ZOS_READ_JES_OWNER_PREFIXES ZOS_READ_SECRET"
_OPERATOR_ENV_KEYS="$OPERATOR_ENV_KEYS"
_RETIRED_ENV_KEYS="JAEGER_ENABLED JAEGER_QUERY_URL OPENSHIFT_NAMESPACE REGISTRY_INTERNAL VLLM_BASE_URL"
# CI_REHEARSAL (#1014) is honored from the process environment only: the
# operator file travels to the air gap and must never opt itself in.
# readonly BEFORE sourcing: an operator-file assignment to it aborts the shell
# instead of forging the opt-in (the capture cannot be overwritten or unset).
readonly _CI_REHEARSAL_PROCESS_ENV="${CI_REHEARSAL:-}"
# AIRGAP_UNVERIFIED_CHECKOUT (#1118 F1, check_checkout_sha) is the same kind of
# connected-only opt-out: process environment only, never the operator file.
readonly _AIRGAP_UNVERIFIED_CHECKOUT_PROCESS_ENV="${AIRGAP_UNVERIFIED_CHECKOUT:-}"
# The gap release stage (#1338, check_gap_release_stage) is declared the same
# way: process environment only, so an operator file a rehearsal workspace was
# written from can never declare a promotion or name the installed workspace.
readonly _GAP_PROMOTE_IDENTITY_PROCESS_ENV="${GAP_PROMOTE_IDENTITY:-}"
readonly _GAP_REHEARSAL_INSTALLED_WORKSPACE_PROCESS_ENV="${GAP_REHEARSAL_INSTALLED_WORKSPACE:-}"
readonly _GAP_REHEARSAL_KUBE_CONTEXT_PROCESS_ENV="${GAP_REHEARSAL_KUBE_CONTEXT:-}"
_cli_saved_keys=""
for _k in $OPERATOR_ENV_KEYS; do
    eval "_is_set=\${$_k:+set}"
    if [ -n "$_is_set" ]; then
        eval "_cli_saved_${_k}=\${$_k}"
        _cli_saved_keys="${_cli_saved_keys:+$_cli_saved_keys }$_k"
    fi
done
unset _k _is_set

# Production collection distribution preset (issue #360): the checked-in
# target topology (6 shards / RF 3 / W 2; scripts/airgap/collection-policy.env).
# Lowest precedence by construction — it loads before the operator env file,
# while explicit caller values were snapshotted above and are restored after.
# A tree without the fragment (hermetic fixtures, one-node lanes) must select
# its own complete policy explicitly.
if [ -f scripts/airgap/collection-policy.env ]; then
    # shellcheck disable=SC1091
    . scripts/airgap/collection-policy.env
fi

die() {
    echo "FAIL: $*" >&2
    exit 1
}

# Issue #1016: the operator file is sourced, so `export`/`readonly`/`declare`
# lines run too. Scan its text before sourcing (any assignment prefix, even
# chained after `;`/`&&`) and compare the key values after sourcing (any
# syntax, including eval). Fixed message; the value is never printed.
_GATEWAY_KEY_VARS="LLM_API_KEY EMBED_API_KEY RERANK_API_KEY CONTEXT_LLM_API_KEY"
_plaintext_key_die() {
    die "plaintext gateway virtual key in $1 — keys live only in the cluster Secret named by GATEWAY_API_KEY_SECRET (see airgap.env.example); delete the plaintext assignment"
}
_scan_env_file_keys() {
    [ -s "$1" ] || return 0
    _alt='LLM_API_KEY|EMBED_API_KEY|RERANK_API_KEY|CONTEXT_LLM_API_KEY'
    if grep -Eq "(^|[;&|({[:space:]])(${_alt})\+?=[^[:space:]]" "$1" 2>/dev/null; then
        # `KEY=` / `KEY=""` are empty assignments, not keys.
        if grep -E "(^|[;&|({[:space:]])(${_alt})\+?=" "$1" | grep -Ev "^[[:space:]]*#" |
            grep -Evq "(${_alt})\+?=(\"\"|'')?([[:space:]]*(#.*)?)?\$"; then
            _plaintext_key_die "$1"
        fi
    fi
    unset _alt
}
for _k in $_GATEWAY_KEY_VARS; do
    eval "_pre_set_${_k}=\${$_k+set}; _pre_val_${_k}=\${$_k:-}"
done
# Issue #1070: Open WebUI role lists may hold domain-qualified group names
# (DOMAIN\group). Sourcing the file removes a backslash outside single quotes
# (DOMAIN\group becomes DOMAINgroup, which matches nobody), and the result
# cannot be told apart from a bare name afterwards, so the text is checked
# before sourcing. A role line with a backslash must be one single-quoted
# value. Fixed message; the value is never printed.
_scan_env_file_roles() {
    [ -s "$1" ] || return 0
    _rk='OPENWEBUI_OIDC_(ALLOWED|ADMIN)_ROLES'
    if grep -E "(^|[;&|({[:space:]])${_rk}\+?=" "$1" | grep -Ev "^[[:space:]]*#" |
        grep -F '\' |
        grep -Evq "^[[:space:]]*(export[[:space:]]+)?${_rk}='[^']*'[[:space:]]*(#.*)?\$"; then
        die "OPENWEBUI_OIDC_ALLOWED_ROLES or OPENWEBUI_OIDC_ADMIN_ROLES in $1 has a backslash outside single quotes; sh removes it when sourcing the file (DOMAIN\\group would become DOMAINgroup). Single-quote the whole value, for example OPENWEBUI_OIDC_ADMIN_ROLES='DOMAIN\\docs-admins'"
    fi
    unset _rk
}
_check_sourced_keys() {
    for _k in $_GATEWAY_KEY_VARS; do
        eval "_now=\${$_k:-}; _was=\${_pre_val_${_k}}"
        if [ -n "$_now" ] && [ "$_now" != "$_was" ]; then
            _plaintext_key_die "$1"
        fi
    done
    unset _now _was
}

_AIRGAP_ENV_FILE=""
if [ -n "${AIRGAP_ENV:-}" ]; then
    # Issue #478: an explicitly selected file must load or fail closed
    # before any mutation. A missing/unreadable selection must never
    # silently become an environment/default-only run. Relative paths
    # resolve from the repository root (common.sh cds there above); the
    # diagnostic names the path only, never file contents. Unset stays
    # optional: default ./airgap.env when present, else environment-only.
    if [ -f "$AIRGAP_ENV" ] && [ -r "$AIRGAP_ENV" ]; then
        _AIRGAP_ENV_FILE="$AIRGAP_ENV"
        _scan_env_file_keys "$AIRGAP_ENV"
        _scan_env_file_roles "$AIRGAP_ENV"
        # shellcheck disable=SC1091
        . "$AIRGAP_ENV"
        _check_sourced_keys "$AIRGAP_ENV"
    else
        die "AIRGAP_ENV selects '$AIRGAP_ENV' but it is not a readable regular file (fix the path or unset AIRGAP_ENV to use airgap.env/environment-only)"
    fi
elif [ -f airgap.env ]; then
    _AIRGAP_ENV_FILE="airgap.env"
    _scan_env_file_keys airgap.env
    _scan_env_file_roles airgap.env
    # shellcheck disable=SC1091
    . ./airgap.env
    _check_sourced_keys airgap.env
fi

_AIRGAP_ENV_CLI_KEYS="$_cli_saved_keys"
for _k in $_cli_saved_keys; do
    eval "${_k}=\${_cli_saved_${_k}}"
    eval "unset _cli_saved_${_k}"
done
unset _k _cli_saved_keys OPERATOR_ENV_KEYS
CI_REHEARSAL=$_CI_REHEARSAL_PROCESS_ENV
AIRGAP_UNVERIFIED_CHECKOUT=$_AIRGAP_UNVERIFIED_CHECKOUT_PROCESS_ENV
# The gap release stage declarations (#1338) get their process-environment
# values back too, and only those stay exported: pipeline.sh sources this file
# and then starts each stage as a child, so an `export GAP_...=` line in
# airgap.env would otherwise reach every stage's process environment and
# declare the stage (#1340 review B1). An airgap.env value is ignored; an
# operator-file readonly on one of them is refused (it cannot be ignored).
for _k in GAP_PROMOTE_IDENTITY GAP_REHEARSAL_INSTALLED_WORKSPACE GAP_REHEARSAL_KUBE_CONTEXT; do
    ( unset "$_k" ) 2>/dev/null ||
        die "$_k is read-only after loading the operator env file — the gap release stage is declared in the process environment only; delete that line from airgap.env"
    eval "_v=\${_${_k}_PROCESS_ENV}"
    if [ -n "$_v" ]; then
        eval "${_k}=\$_v; export ${_k}"
    else
        unset "$_k"
    fi
done
unset _k _v
# Set only by check_manifest_chain, from the origin it authenticated.
unset VERIFIED_RELEASE_ORIGIN
# Set only by check_gap_release_stage for a declared promotion (#1344).
unset _GAP_PROMOTION_DECLARED _GAP_PROMOTION_TEXT

# Export every non-empty key in _OPERATOR_ENV_KEYS (and any non-empty retired
# key so child validators refuse it) without hand-maintained export lists
# (#1284). CI_REHEARSAL and AIRGAP_UNVERIFIED_CHECKOUT stay process-env-only.
export_operator_env() {
    for _eoe_k in $_OPERATOR_ENV_KEYS $_RETIRED_ENV_KEYS; do
        eval "_eoe_v=\${$_eoe_k:-}"
        if [ -n "$_eoe_v" ]; then
            eval "export $_eoe_k"
        fi
    done
    unset _eoe_k _eoe_v
}

# Issue #1015: AIRGAP_DRYRUN is a safety interlock, so it is normalized once,
# here, and every stage compares the normalized "1"/"0". Documented spellings
# only (true/yes/1 = preview, false/no/0/unset = live); anything else, such as
# " 1", "1\n" or "on", is refused before any stage rather than run live.
case "${AIRGAP_DRYRUN:-}" in
    "") AIRGAP_DRYRUN=0 ;;
    1|[Tt][Rr][Uu][Ee]|[Yy][Ee][Ss]) AIRGAP_DRYRUN=1 ;;
    0|[Ff][Aa][Ll][Ss][Ee]|[Nn][Oo]) AIRGAP_DRYRUN=0 ;;
    *) die "AIRGAP_DRYRUN must be one of 1/true/yes (preview) or 0/false/no (live); refusing to guess" ;;
esac
export AIRGAP_DRYRUN

# Issue #1014: CI-rehearsal overrides change a manifest after (or outside) the
# release checks, so the release path refuses them unless the caller's process
# environment opts in with CI_REHEARSAL=1 (disposable lab only, never the air
# gap). $1 = the override's variable name; the optional $2 names the airgap.env
# keys that replace it (#1070).
require_ci_rehearsal() {
    [ "${CI_REHEARSAL:-}" = "1" ] ||
        die "$1 is a CI-rehearsal override and is refused on the release path (set CI_REHEARSAL=1 in the process environment only in a disposable lab, never in the air gap)${2:+; a site sets $2 in airgap.env instead}"
}

# Site sizing keys (#1070 R2) that replace the CI-only overlays.
QDRANT_SIZING_KEYS="QDRANT_DATA_SIZE QDRANT_SNAPSHOT_SIZE QDRANT_CPU_REQUEST QDRANT_MEMORY_REQUEST QDRANT_CPU_LIMIT QDRANT_MEMORY_LIMIT"
INGEST_SIZING_KEYS="INGEST_CPU_REQUEST INGEST_MEMORY_REQUEST INGEST_CPU_LIMIT INGEST_MEMORY_LIMIT"

require_env() {
    # Collect every missing key before failing, so one run tells the
    # operator everything to fill in — not one variable per attempt.
    _missing=""
    for key in "$@"; do
        eval "val=\${$key:-}"
        [ -n "$val" ] || _missing="${_missing:+$_missing }$key"
    done
    [ -z "$_missing" ] || die "required variables unset: $_missing (copy airgap.env.example to airgap.env and edit it)"
}

# Issue #391 F1: vllm embedding mode refuses a blank attestation at ingest
# preflight and agent startup, so whitespace-only values fail here (before
# any cluster mutation) with the same rule for validate/deploy/ingest.
require_embed_revision() {
    case "${EMBED_MODEL_REVISION:-}" in
        *[![:space:]]*) ;;
        *) die "EMBED_MODEL_REVISION must be a non-blank immutable model/config revision for ${EMBED_MODEL:-?} (a gateway alias is mutable and a dimension is not an identity)" ;;
    esac
}

# Collection distribution policy (issue #360): one complete tuple or a
# fail-closed refusal. Positive integers only; a write-consistency factor
# above the replication factor can never be satisfied. $1 = "required"
# (the air-gap mutation path demands a complete policy) or "optional"
# (read-only callers may run without a selected policy).
validate_collection_policy() {
    _mode=${1:-required}
    _missing=""
    for _key in QDRANT_SHARD_NUMBER QDRANT_REPLICATION_FACTOR QDRANT_WRITE_CONSISTENCY_FACTOR; do
        eval "_val=\${$_key:-}"
        if [ -z "$_val" ]; then
            _missing="${_missing:+$_missing }$_key"
            continue
        fi
        case "$_val" in
            *[!0-9]*) die "$_key must be a positive integer (got '$_val')" ;;
        esac
        if [ "$_val" -lt 1 ] 2>/dev/null; then
            die "$_key must be a positive integer (got '$_val')"
        fi
    done
    if [ -n "$_missing" ]; then
        if [ "$_mode" = "optional" ]; then
            unset _key _val _missing
            return 0
        fi
        die "collection distribution policy is incomplete (missing: $_missing) — select all three of QDRANT_SHARD_NUMBER/QDRANT_REPLICATION_FACTOR/QDRANT_WRITE_CONSISTENCY_FACTOR (production preset: 6/3/2 in scripts/airgap/collection-policy.env; one-node rehearsal: 1/1/1 explicitly); see airgap.env.example"
    fi
    if [ "${QDRANT_WRITE_CONSISTENCY_FACTOR}" -gt "${QDRANT_REPLICATION_FACTOR}" ]; then
        die "QDRANT_WRITE_CONSISTENCY_FACTOR=${QDRANT_WRITE_CONSISTENCY_FACTOR} exceeds QDRANT_REPLICATION_FACTOR=${QDRANT_REPLICATION_FACTOR}: writes could never acknowledge"
    fi
    unset _key _val _missing
}

# Strict boolean parser for operator flags (issue #391 maintenance modes):
# unset/empty keeps the default, explicit true/1/yes and false/0/no are
# accepted, anything else fails closed before a manifest is rendered.
# Prints true|false; called in a substitution, so a die() aborts the caller
# under set -e. $1 = variable name, $2 = default (true|false).
bool_flag() {
    eval "_raw=\${$1:-}"
    case "$_raw" in
        "") _val=$2 ;;
        [Tt][Rr][Uu][Ee]|1|[Yy][Ee][Ss]) _val=true ;;
        [Ff][Aa][Ll][Ss][Ee]|0|[Nn][Oo]) _val=false ;;
        *) die "$1 must be true/false (got '$_raw')" ;;
    esac
    unset _raw
    printf '%s' "$_val"
}

# Issue #1070: keys an earlier release honoured and this one ignores refuse
# with a fixed migration message (table: model_config.RETIRED_KEYS). Values
# are never printed; the check runs before any cluster, registry or file change.
refuse_retired_keys() {
    command -v python3 >/dev/null 2>&1 || die "python3 is required for the retired-key check"
    export REGISTRY_INTERNAL OPENSHIFT_NAMESPACE VLLM_BASE_URL JAEGER_ENABLED JAEGER_QUERY_URL OTEL_EXPORTER_OTLP_ENDPOINT
    python3 -I scripts/airgap/model_config.py --retired-keys || exit 1
}

# Product rules that every air-gap step enforces (AGENTS.md).
enforce_product_rules() {
    refuse_retired_keys
    [ "${EMBED_MODE:-}" != "hash" ] || die "EMBED_MODE=hash is CI/dev only; air-gap uses the in-cluster vLLM endpoint"
    refuse_plaintext_gateway_keys
}

# Gateway virtual keys must arrive via an operator-created Secret
# (GATEWAY_API_KEY_SECRET + secretKeyRef), never as plaintext in the env
# file: the file travels on sneakernet media and lingers on bastions, while
# the new Settings knobs (PR1) would happily send a leaked value as a
# Bearer header. Scans the same file the sourcing above selected; commented
# lines and empty assignments are not keys. Plaintext keys stay usable for
# local `sh scripts/tools/run-task.sh local:ask` via process env — they just can never enter manifests.
refuse_plaintext_gateway_keys() {
    _env_file=""
    if [ -n "${AIRGAP_ENV:-}" ]; then
        [ -f "$AIRGAP_ENV" ] && _env_file="$AIRGAP_ENV"
    elif [ -f airgap.env ]; then
        _env_file="airgap.env"
    fi
    if [ -n "$_env_file" ]; then
        _scan_env_file_keys "$_env_file"
    fi
    unset _env_file
}

# Secret names land inside sed replacements and k8s manifests: restrict to
# the DNS-subdomain charset so neither the render nor the apply can break
# (a sed-active char like & would silently rewrite the manifest).
# $1 = value, $2 = variable name for the error. Empty is allowed (opt-in).
check_secret_name() {
    case "$1" in
        "") ;;
        *[!a-z0-9.-]*) die "$2 must be a DNS-subdomain name (lowercase alphanumerics, '-', '.'), got '$1'" ;;
    esac
}

# Observability decisions (issues #83, #529 OBS-2, #568): one owner for
# deploy / validate / smoke / ingest and the chart values — the values mapper
# (scripts/airgap/map_values.py observability()). Sets OTEL_ENDPOINT_RESOLVED
# (empty = the bundled OpenObserve, or tracing off), OTEL_TRACING_ENABLED, OTEL_BUNDLED
# (1 = tracing on with the chart-rendered OpenObserve and otelcol; 0 = off or an
# external OTLP endpoint) and SERVICEMONITOR_DEPLOY (1/0); invalid or contradictory operator input fails
# before any manifest is rendered. The same function renders the chart's
# explicit booleans, so the shell gates and the release can never disagree.
resolve_observability() {
    command -v python3 >/dev/null 2>&1 || die "python3 is required for observability decisions"
    export OTEL_EXPORTER_OTLP_ENDPOINT SERVICEMONITOR_ENABLED METRICS_ENABLED
    _decisions=$(python3 -I scripts/airgap/map_values.py --bundle-decisions) ||
        die "observability configuration refused (see the message above)"
    eval "$_decisions"
    unset _decisions
    export OTEL_ENDPOINT_RESOLVED OTEL_TRACING_ENABLED OTEL_BUNDLED OTEL_COLLECTOR SERVICEMONITOR_DEPLOY
}

# Trace-arrival query settings for airgap:smoke (ADR-0006, #956). With tracing
# on, the in-cluster OpenObserve query URL is the default and the credentials
# are read from the operator-created openobserve-credentials Secret at call
# time (never printed, never placed on a command line). Explicit
# TRACE_QUERY_URL/TRACE_QUERY_USER/TRACE_QUERY_PASSWORD win. Needs $KC.
_read_oo_secret_key() {
    _oo_b64=$($KC -n "$NAMESPACE" get secret openobserve-credentials \
        -o "jsonpath={.data['$1']}" 2>/dev/null) || return 1
    [ -n "$_oo_b64" ] || return 1
    printf '%s' "$_oo_b64" | base64 -d 2>/dev/null
}
resolve_trace_query() {
    [ "${OTEL_TRACING_ENABLED:-0}" = "1" ] || return 0
    # External collector: there is no bundled OpenObserve to default to, so the
    # operator's values pass through unchanged and smoke refuses empty ones with
    # its own fixed messages.
    if [ "${OTEL_BUNDLED:-1}" != "1" ]; then
        export TRACE_QUERY_URL TRACE_QUERY_USER TRACE_QUERY_PASSWORD
        return 0
    fi
    # Bundled backend: empty counts as unset (the task runner exports every
    # operator key, empty when not given); a non-empty operator value wins.
    TRACE_QUERY_URL=${TRACE_QUERY_URL:-http://openobserve:5080}
    export TRACE_QUERY_URL
    [ "${AIRGAP_DRYRUN:-0}" != "1" ] || return 0
    if [ -z "${TRACE_QUERY_USER:-}" ] || [ -z "${TRACE_QUERY_PASSWORD:-}" ]; then
        TRACE_QUERY_USER=$(_read_oo_secret_key root-user-email) &&
            TRACE_QUERY_PASSWORD=$(_read_oo_secret_key root-user-password) ||
            die "E_OPENOBSERVE_CREDENTIALS: cannot read root-user-email and root-user-password from Secret openobserve-credentials"
    fi
    export TRACE_QUERY_USER TRACE_QUERY_PASSWORD
}

resolve_aliases() {
    INTERNAL_REGISTRY=${INTERNAL_REGISTRY:-}
    NAMESPACE=${NAMESPACE:-mainframe-rag}
    QDRANT_RELEASE=${QDRANT_RELEASE:-qdrant}
    IMAGE_SHA=${IMAGE_SHA:-}
    if [ -z "$IMAGE_SHA" ]; then
        if git rev-parse HEAD >/dev/null 2>&1; then
            IMAGE_SHA=$(git rev-parse HEAD)  # full SHA: must equal the GHCR tag
        fi
    fi
    # Operation-specific URLs win over the shared gateway API base (which
    # already includes /v1).
    case "${GATEWAY_BASE_URL:-}" in
        ""|http://*|https://*) ;;
        *) die "GATEWAY_BASE_URL must begin with http:// or https://" ;;
    esac
    EMBED_BASE_URL=${EMBED_BASE_URL:-${GATEWAY_BASE_URL:-}}
    LLM_BASE_URL=${LLM_BASE_URL:-${GATEWAY_BASE_URL:-}}
    RERANK_BASE_URL=${RERANK_BASE_URL:-${GATEWAY_BASE_URL:-}}
    CONTEXT_LLM_BASE_URL=${CONTEXT_LLM_BASE_URL:-${GATEWAY_BASE_URL:-}}
    case "${GATEWAY_API_KEY_SECRET_KEY:-}" in
        "") ;;
        *[!A-Za-z0-9._-]*) die "GATEWAY_API_KEY_SECRET_KEY must be a Kubernetes Secret data key" ;;
        *)
            [ "${#GATEWAY_API_KEY_SECRET_KEY}" -le 253 ] || die "GATEWAY_API_KEY_SECRET_KEY is too long"
            [ -n "${GATEWAY_API_KEY_SECRET:-}" ] || die "GATEWAY_API_KEY_SECRET_KEY requires GATEWAY_API_KEY_SECRET"
            ;;
    esac
}

validate_model_config() {
    command -v python3 >/dev/null 2>&1 || die "python3 is required for model configuration validation"
    export_operator_env
    python3 -I scripts/airgap/model_config.py
}

# Qdrant data scratch and snapshots live on block storage; NFS is refused for
# both the data class and the snapshot class (the latter defaults to the former).
refuse_nfs_storage() {
    case "${STORAGE_CLASS:-}" in
        *[Nn][Ff][Ss]*)
            die "STORAGE_CLASS='${STORAGE_CLASS}' looks like NFS — Qdrant-adjacent volumes require RWO block storage"
            ;;
    esac
    case "${SNAPSHOT_STORAGE_CLASS:-}" in
        *[Nn][Ff][Ss]*)
            die "SNAPSHOT_STORAGE_CLASS='${SNAPSHOT_STORAGE_CLASS}' looks like NFS — Qdrant snapshot volumes require RWO block storage"
            ;;
    esac
}

# Issue #1017: operator strings that become Helm values must each be exactly
# one value. Strict syntax checks run before any render, so a comma, brace,
# space or '=' can never split into a second chart value. $1 = variable name,
# $2 = ERE it must fully match, $3 = what it must be (for the message). Empty
# is skipped here (required-ness is require_env's job).
check_value_syntax() {
    eval "_cv=\${$1:-}"
    [ -z "$_cv" ] && { unset _cv; return 0; }
    if [ "${#_cv}" -gt 253 ] || ! printf '%s\n' "$_cv" | grep -Eq "^($2)\$" ||
        [ "$(printf '%s\n' "$_cv" | wc -l)" -ne 1 ]; then
        unset _cv
        die "$1 must be $3"
    fi
    unset _cv
}

validate_helm_inputs() {
    _dns='[a-z0-9]([-a-z0-9.]*[a-z0-9])?'
    check_value_syntax STORAGE_CLASS "$_dns" "a DNS-1123 name (lowercase alphanumerics, '-', '.')"
    check_value_syntax SNAPSHOT_STORAGE_CLASS "$_dns" "a DNS-1123 name (lowercase alphanumerics, '-', '.')"
    check_value_syntax QDRANT_RELEASE '[a-z0-9]([-a-z0-9]*[a-z0-9])?' "a DNS-1123 label (lowercase alphanumerics, '-')"
    check_value_syntax QDRANT_TAG '[A-Za-z0-9_][A-Za-z0-9._-]{0,127}' "an image tag (letters, digits, '_', '.', '-')"
    check_value_syntax QDRANT_STORAGE_SIZE '[1-9][0-9]*(\.[0-9]+)?(Ki|Mi|Gi|Ti)' "a positive quantity with a unit (Ki, Mi, Gi or Ti), such as 100Gi"
    check_value_syntax INTERNAL_REGISTRY '[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?(:[0-9]{1,5})?(/[a-z0-9]+([._-][a-z0-9]+)*)*' "host[:port][/path] with no spaces, commas or '='"
    unset _dns
    # Site sizing (#1070 R2): refuse a malformed quantity or a limit below its
    # request here, before any cluster change; the same check prints the
    # assignments deploy.sh passes to the Qdrant release.
    # shellcheck disable=SC2086
    export $QDRANT_SIZING_KEYS
    python3 -I scripts/airgap/model_config.py --qdrant-sizing >/dev/null || exit 1
}

# kubectl preferred, oc fallback — same choice in deploy/ingest/validate/smoke.
kc() {
    if command -v kubectl >/dev/null 2>&1; then echo kubectl; else echo oc; fi
}

# Packed MANIFEST lookup: dist/ (bootstrap copy) or ../ (unpack next to clone).
find_manifest() {
    if [ -f dist/MANIFEST.txt ]; then
        echo "dist/MANIFEST.txt"
    elif [ -f ../MANIFEST.txt ]; then
        echo "../MANIFEST.txt"
    fi
}

# Strict IMAGE_SHA cross-check for deploy/ingest (silent on success, skipped
# in dry-run). Uses $MANIFEST + $IMAGE_SHA. Validate.sh keeps its own
# notice/verbose variant, load.sh checks $ARTDIR/MANIFEST.txt instead.
check_manifest_sha() {
    if [ -n "${MANIFEST:-}" ] && [ "${AIRGAP_DRYRUN:-0}" != "1" ]; then
        packed_sha=$(awk '/^sha: /{print $2}' "$MANIFEST")
        [ "$IMAGE_SHA" = "$packed_sha" ] || \
            die "IMAGE_SHA=$IMAGE_SHA does not match the packed MANIFEST sha ($packed_sha) — wrong SHA for this sneakernet bundle"
    fi
}

# Bundle evidence next to a missing MANIFEST (issue #414). dist/SHA256SUMS is
# what bootstrap leaves in the workspace, so its presence alone counts. The
# parent directory is the documented "unpack next to the clone" layout
# (find_manifest, load.sh), but an unrelated ../SHA256SUMS must not turn
# connected development into a refusal: ../SHA256SUMS counts only when it
# names MANIFEST.txt as a member, as every packed bundle's list does.
# Counting evidence only ever makes the guard refuse, never pass.
has_bundle_evidence() {
    [ -f dist/SHA256SUMS ] && return 0
    [ -f ../SHA256SUMS ] && awk '$2 == "MANIFEST.txt" { f=1 } END { exit !f }' ../SHA256SUMS
}

# Release trust anchors (#1118 F1, F2): origin-tagged pairs <origin>:<variable>.
# A packed MANIFEST declares its release origin in one signed line
# (`origin: upstream` from pack.sh, `origin: gap` from the gap pack, F6), and
# only the anchor named for that origin may vouch for it: the gap key can never
# pass a bundle off as upstream, nor the upstream key one as gap. The anchors
# are operator-held files outside every workspace and bundle (/work/anchors on
# the bastion, ADR-0009 §8). Names, not paths: a path may hold spaces and is
# never printed here.
RELEASE_TRUST_ANCHOR_VARS="upstream:SNEAKERNET_TRUSTED_PUB gap:SNEAKERNET_GAP_TRUSTED_PUB"

# $1 = release origin; prints its anchor variable name.
release_anchor_var() {
    for _rav_pair in $RELEASE_TRUST_ANCHOR_VARS; do
        if [ "${_rav_pair%%:*}" = "$1" ]; then
            echo "${_rav_pair#*:}"; unset _rav_pair; return 0
        fi
    done
    unset _rav_pair
    return 1
}

# $1 = MANIFEST; prints its release origin (upstream or gap). Exactly one line
# may start with `origin:`, and it must be `origin: upstream` or `origin: gap`
# byte for byte. Status 1: no origin line (or no MANIFEST); 2: a repeated,
# malformed or unknown one.
manifest_origin() {
    [ -f "$1" ] || return 1
    _mo_line=$(awk '/^origin:/ { n++; v = $0 } END { if (n == 0) exit 1; if (n > 1) exit 2; print v }' "$1") || return $?
    case "$_mo_line" in
        "origin: upstream") echo upstream ;;
        "origin: gap") echo gap ;;
        *) unset _mo_line; return 2 ;;
    esac
    unset _mo_line
}

# $1 = a file path; prints its absolute path with every directory link resolved.
_physical_path() {
    case "$1" in
        */*) _pp_dir=${1%/*}; [ -n "$_pp_dir" ] || _pp_dir=/ ;;
        *) _pp_dir=. ;;
    esac
    _pp_dir=$(cd -P -- "$_pp_dir" && pwd -P) || return 1
    printf '%s/%s\n' "${_pp_dir%/}" "${1##*/}"
    unset _pp_dir
}

# Every configured anchor (#1118 F2), checked on each use and never cached:
# a readable regular file, not a link, outside the executing checkout and
# outside the bundle directory $1 (an anchor is never supplied by the artifact
# it verifies, G5), and no two anchors hold the same key (G4). Fixed messages
# naming variables only.
check_release_anchors() {
    _ra_root=$(cd -P -- "$REPO_ROOT" && pwd -P)
    _ra_bundle=$(cd -P -- "$1" && pwd -P)
    _ra_ids=""
    for _ra_pair in $RELEASE_TRUST_ANCHOR_VARS; do
        _ra_var=${_ra_pair#*:}
        eval "_ra_path=\${$_ra_var:-}"
        [ -n "$_ra_path" ] || continue
        { [ -f "$_ra_path" ] && [ -r "$_ra_path" ]; } || \
            die "release trust anchor $_ra_var is not a readable file — point it at the release signing public key obtained out of band (docs/release-verification.md)"
        [ ! -L "$_ra_path" ] || \
            die "release trust anchor $_ra_var is a link — point it at the plain key file itself, outside the checkout and the bundle (/work/anchors on the bastion)"
        _ra_real=$(_physical_path "$_ra_path") || \
            die "release trust anchor $_ra_var is not a readable file — point it at the release signing public key obtained out of band (docs/release-verification.md)"
        case "$_ra_real" in
            "$_ra_root"/*|"$_ra_bundle"/*)
                die "release trust anchor $_ra_var lies inside the executing checkout or the bundle it would verify — an anchor never comes from the artifact it vouches for; keep it outside both (/work/anchors on the bastion)" ;;
        esac
        # Key identity, not bytes: the same key re-encoded is the same key.
        _ra_id=$({ openssl pkey -pubin -in "$_ra_path" -outform DER 2>/dev/null || cat -- "$_ra_path"; } | sha256sum | awk '{print $1}')
        for _ra_prev in $_ra_ids; do
            [ "${_ra_prev%%:*}" != "$_ra_id" ] || \
                die "release trust anchors ${_ra_prev#*:} and $_ra_var hold the same key — the upstream and gap release keys must differ, or a gap release could pass as upstream; fix the anchor files"
        done
        _ra_ids="$_ra_ids $_ra_id:$_ra_var"
    done
    unset _ra_root _ra_bundle _ra_ids _ra_pair _ra_var _ra_path _ra_real _ra_id _ra_prev
}

# $1 = bundle directory, $2 = its declared origin. Validates every configured
# anchor, then requires the anchor for that origin and a bundled key equal to
# it byte for byte. Prints the anchor path for the caller's signature check.
_pin_bundle_key() {
    check_release_anchors "$1"
    _pk_var=$(release_anchor_var "$2") || die "unknown release origin — refusing to guess"
    eval "_pk_path=\${$_pk_var:-}"
    [ -n "$_pk_path" ] || \
        die "no release trust anchor is configured for the bundle's origin ($2) — set $_pk_var to the $2 release signing public key obtained out of band (docs/release-verification.md); trust on first use never establishes a release"
    cmp -s "$_pk_path" "$1/sneakernet-signing.pub" || \
        die "bundle pubkey does not match $_pk_var, the release trust anchor for the bundle's origin ($2) — untrusted bundle; use the signed release bundle or fix the anchor"
    printf '%s\n' "$_pk_path"
    unset _pk_var _pk_path
}

# $1 = bundle directory (SHA256SUMS, SHA256SUMS.sig, sneakernet-signing.pub),
# $2 = the origin its MANIFEST declares. Succeeds when the anchor for that
# origin is configured, the bundled key equals it byte for byte, and the
# signature over SHA256SUMS verifies with it. Fixed messages.
verify_release_anchor() {
    _anchor_path=$(_pin_bundle_key "$1" "$2") || exit 1
    openssl dgst -sha256 -verify "$_anchor_path" -signature "$1/SHA256SUMS.sig" "$1/SHA256SUMS" >/dev/null 2>&1 || \
        die "SHA256SUMS signature verification failed for the packed MANIFEST — do not trust this bundle; rerun bootstrap.sh from the signed bundle"
    unset _anchor_path
}

# $1 = MANIFEST, $2 = verified origin (upstream or gap).
# GH#1207 Rev 2 §3e (F6): gap metadata lines (gap_base, gap_issue, gap_tag,
# gap_tree) must all appear exactly once with valid syntax when origin is gap,
# and none may appear when origin is upstream. Fixed messages only.
check_manifest_gap_fields() {
    awk -v origin="$2" '
        /^gap_(base|issue|tag|tree):/ {
            k = substr($0, 1, index($0, ":") - 1)
            c[k]++
            if (substr($0, length(k) + 1, 2) != ": ") bad = 1
            v[k] = substr($0, length(k) + 3)
        }
        END {
            if (origin == "upstream") {
                if (c["gap_base"] || c["gap_issue"] || c["gap_tag"] || c["gap_tree"]) exit 1
                exit 0
            }
            if (origin == "gap") {
                if (bad) exit 1
                if (c["gap_base"] != 1 || c["gap_issue"] != 1 || c["gap_tag"] != 1 || c["gap_tree"] != 1) exit 1
                if (length(v["gap_base"]) != 40 || v["gap_base"] !~ /^[0-9a-f]+$/) exit 1
                if (length(v["gap_tree"]) != 40 || v["gap_tree"] !~ /^[0-9a-f]+$/) exit 1
                if (v["gap_issue"] !~ /^GL#[0-9]+$/) exit 1
                if (v["gap_tag"] !~ /^[A-Za-z0-9._\/-]+$/) exit 1
                exit 0
            }
            exit 0
        }
    ' "$1" || {
        if [ "$2" = upstream ]; then
            die "packed MANIFEST declares origin: upstream but carries gap release metadata (gap_base/gap_issue/gap_tag/gap_tree) — do not trust this bundle"
        fi
        die "packed MANIFEST declares origin: gap but is missing or has malformed gap metadata (gap_base, gap_issue, gap_tag and gap_tree are each required once) — use a bundle packed by release.sh"
    }
}

# $1 = MANIFEST, $2 = guard mode (verified or unverified). Sets _rro_origin
# to the MANIFEST's release origin under the guard's rules: a missing origin
# line is refused, or read as upstream with a notice under the connected
# opt-out only; a repeated, malformed or unknown one is refused. Shared by
# check_manifest_chain and the dry-run read in check_gap_release_stage, so a
# preview refuses exactly what the real run refuses (#1340 review N2).
read_release_origin() {
    _rro_rc=0
    _rro_origin=$(manifest_origin "$1") || _rro_rc=$?
    if [ "$_rro_rc" -eq 1 ] && [ "$2" = unverified ]; then
        _rro_origin=upstream
        echo "Notice: packed MANIFEST declares no release origin — read as upstream (AIRGAP_UNVERIFIED_CHECKOUT=1, connected rehearsal only)" >&2
    elif [ "$_rro_rc" -eq 1 ]; then
        die "packed MANIFEST declares no release origin (origin: upstream or origin: gap) — it was not packed by a release this checkout's guard knows; use a signed bundle packed by this release"
    elif [ "$_rro_rc" -ne 0 ]; then
        die "packed MANIFEST declares its release origin more than once or with an unknown value — exactly one line, origin: upstream or origin: gap, is accepted; use the signed bundle's MANIFEST.txt"
    fi
    unset _rro_rc
}

# Signature and checksum chain for the MANIFEST the guard is about to trust
# (issue #414): the guard may not read a bare file. $1 = MANIFEST path; its
# directory must hold SHA256SUMS, SHA256SUMS.sig and sneakernet-signing.pub.
# $3 = the origins this caller accepts (default "upstream gap"). In order:
#   1. SHA256SUMS must list MANIFEST.txt exactly once with the file's actual
#      sha256 (first, so an edited origin line is reported as an edit, never
#      as an origin mismatch);
#   2. the MANIFEST declares exactly one known origin (#1118 F2, G6) that the
#      caller accepts;
#   3. the signature over SHA256SUMS verifies against the anchor for that
#      origin (verify_release_anchor, #1118 F1/F2), which authenticates the
#      origin line itself.
# Only under the connected opt-out ($2 = unverified) is a missing anchor trust
# on first use, like load.sh, and a missing origin read as upstream with a
# notice; a configured anchor still pins the key for the origin. Image
# archives are load.sh's job (sha256sum -c); only the cheap MANIFEST link is
# rechecked here. Fixed messages: no file names or contents.
check_manifest_chain() {
    _chain_dir=$(dirname -- "$1")
    for _chain_f in SHA256SUMS SHA256SUMS.sig sneakernet-signing.pub; do
        [ -f "$_chain_dir/$_chain_f" ] || \
            die "packed MANIFEST is not backed by a signed bundle (SHA256SUMS, SHA256SUMS.sig and sneakernet-signing.pub must sit next to it) — rerun bootstrap.sh from the signed bundle; an unsigned MANIFEST never establishes a release"
    done
    command -v openssl >/dev/null 2>&1 || die "openssl is required to verify the bundle signature"
    _chain_want=$(awk '$2 == "MANIFEST.txt" { n++; h=$1 } END { if (n == 1) print h }' "$_chain_dir/SHA256SUMS")
    _chain_have=$(sha256sum "$1" | awk '{print $1}')
    { [ -n "$_chain_want" ] && [ "$_chain_want" = "$_chain_have" ]; } || \
        die "packed MANIFEST does not match its signed checksum entry (edited, or not listed exactly once) — rerun bootstrap.sh from the signed bundle"
    read_release_origin "$1" "${2:-}"
    _chain_origin=$_rro_origin
    case " ${3:-upstream gap} " in
        *" $_chain_origin "*) ;;
        *) die "the bundle's release origin ($_chain_origin) is not accepted here (accepted: ${3:-upstream gap}) — do not use this bundle for this step" ;;
    esac
    if [ "${2:-}" = unverified ]; then
        check_trusted_pub "$_chain_dir" "$_chain_origin"
        (cd "$_chain_dir" && openssl dgst -sha256 -verify sneakernet-signing.pub -signature SHA256SUMS.sig SHA256SUMS >/dev/null 2>&1) \
            || die "SHA256SUMS signature verification failed for the packed MANIFEST — do not trust this bundle; rerun bootstrap.sh from the signed bundle"
    else
        verify_release_anchor "$_chain_dir" "$_chain_origin"
    fi
    check_manifest_gap_fields "$1" "$_chain_origin"
    # The origin this chain authenticated, for check_gap_release_stage (#1338).
    VERIFIED_RELEASE_ORIGIN=$_chain_origin
    unset _chain_dir _chain_f _chain_want _chain_have _chain_rc _chain_origin
}

# The release guard's git reads (#1149 N1), for that command only: the
# repository and work tree are pinned to the executing checkout ($REPO_ROOT,
# also overriding a core.worktree setting), and the caller's variables that
# would redirect git are removed (repository, work tree, index, object store,
# namespace, config). GIT_NO_REPLACE_OBJECTS=1 ignores refs/replace/, which
# would substitute an edited commit for the release sha. The rest of the stage
# keeps its environment.
_guard_git() {
    env -u GIT_DIR -u GIT_WORK_TREE -u GIT_INDEX_FILE -u GIT_OBJECT_DIRECTORY \
        -u GIT_ALTERNATE_OBJECT_DIRECTORIES -u GIT_COMMON_DIR -u GIT_NAMESPACE \
        -u GIT_CONFIG -u GIT_CONFIG_PARAMETERS -u GIT_CONFIG_COUNT \
        -u GIT_CONFIG_GLOBAL -u GIT_CONFIG_SYSTEM -u GIT_CONFIG_NOSYSTEM \
        GIT_NO_REPLACE_OBJECTS=1 git -C "$REPO_ROOT" --work-tree="$REPO_ROOT" "$@"
}

# Executing-checkout identity for deploy/ingest/validate/load/retire_legacy
# (issue #414, #1118 F1). Outside dry-run the checkout must be a verified signed release:
# a packed MANIFEST whose SHA256SUMS signature verifies against a configured
# release trust anchor (check_manifest_chain), a git HEAD equal to its sha, and
# no tracked staged/unstaged change against it (an edited script or chart at
# the matching HEAD would otherwise run under the release claim). Index flags
# that hide edits from `git diff` (assume-unchanged, skip-worktree incl. sparse
# checkout) on any tracked file are refused too. Untracked files (airgap.env,
# dist/, generated output) are operator-owned and stay allowed. An explicitly
# set IMAGE_SHA alone never establishes which code executes. Everything else
# is refused with a fixed message: no MANIFEST, bundle evidence without a
# MANIFEST, no anchor, an unverifiable or sha-less MANIFEST, or a checkout git
# cannot resolve. Two cases keep running with a "not release-verified" notice
# on stderr: dry-run (preview mutates nothing) and the connected opt-out
# AIRGAP_UNVERIFIED_CHECKOUT=1, accepted only with CI_REHEARSAL=1 in the
# process environment. The opt-out keeps the pre-F1 rules: no MANIFEST runs
# with the notice, and a missing anchor is trust on first use; a present
# MANIFEST is still checked against HEAD and the tree. It is for connected
# developers and the connected CI and Kind lanes, never the air gap. The
# refusals never print file names or contents. Silent on success.
check_checkout_sha() {
    if [ "${AIRGAP_DRYRUN:-0}" = "1" ]; then
        echo "Notice: dry-run — checkout not release-verified" >&2; return 0
    fi
    _checkout_mode=verified
    case "${AIRGAP_UNVERIFIED_CHECKOUT:-}" in
        ""|0) ;;
        1)
            [ "${CI_REHEARSAL:-}" = "1" ] || \
                die "AIRGAP_UNVERIFIED_CHECKOUT=1 is refused without CI_REHEARSAL=1 in the process environment — the unverified-checkout opt-out is for connected development and the connected CI and Kind lanes only, never the air gap; run from a verified signed release instead"
            _checkout_mode=unverified ;;
        *) die "AIRGAP_UNVERIFIED_CHECKOUT must be 1 (connected opt-out, with CI_REHEARSAL=1) or unset; refusing to guess" ;;
    esac
    if [ -z "${MANIFEST:-}" ] || [ ! -f "$MANIFEST" ]; then
        if has_bundle_evidence; then
            die "bundle evidence (SHA256SUMS) is present but no packed MANIFEST.txt is readable — rerun bootstrap.sh from the signed bundle to restore dist/MANIFEST.txt; overriding IMAGE_SHA alone never establishes a release"
        fi
        [ "$_checkout_mode" = unverified ] || \
            die "checkout is not a verified signed release (no packed MANIFEST) — run from the checkout that bootstrap.sh creates from the signed bundle, with SNEAKERNET_TRUSTED_PUB set; only a connected developer or CI lane may set AIRGAP_UNVERIFIED_CHECKOUT=1 with CI_REHEARSAL=1 instead"
        echo "Notice: no packed MANIFEST — checkout not release-verified (AIRGAP_UNVERIFIED_CHECKOUT=1, connected rehearsal only)" >&2; return 0
    fi
    check_manifest_chain "$MANIFEST" "$_checkout_mode"
    # Every git read below goes through _guard_git (#1149 N1). Grafts
    # (.git/info/grafts) rewrite parents only, never a commit's tree, so they
    # cannot hide a change here.
    packed_sha=$(awk '/^sha: /{print $2}' "$MANIFEST")
    [ -n "$packed_sha" ] || \
        die "packed MANIFEST names no sha — cannot establish the release; use the signed bundle's MANIFEST.txt"
    checkout_sha=$(_guard_git rev-parse HEAD 2>/dev/null) || checkout_sha=""
    [ -n "$checkout_sha" ] || \
        die "executing checkout identity cannot be resolved (no usable git checkout here) while a packed MANIFEST names a sha — run from the approved bundle checkout; overriding IMAGE_SHA alone never changes which code executes"
    [ "$checkout_sha" = "$packed_sha" ] || \
        die "executing checkout HEAD does not match the packed MANIFEST sha — run from the approved bundle checkout (git rev-parse HEAD and the MANIFEST sha: line must agree); overriding IMAGE_SHA alone never changes which code executes"
    _diff_rc=0
    _guard_git diff --quiet HEAD -- >/dev/null 2>&1 || _diff_rc=$?
    [ "$_diff_rc" -eq 0 ] || \
        die "executing checkout has tracked changes against the packed MANIFEST sha — restore them (git diff HEAD lists them; operator settings belong in the untracked airgap.env) before running a release"
    # `git diff` trusts the index: assume-unchanged / skip-worktree files are
    # never compared. Tags: H = normal; lowercase = assume-unchanged; S/s =
    # skip-worktree. Anything but a plain "H " (or an unreadable index) fails.
    _flags=$(_guard_git ls-files -v -- ':/' 2>/dev/null) || \
        die "executing checkout index cannot be read — cannot prove no tracked file is hidden from the change check"
    printf '%s\n' "$_flags" | awk 'NF && substr($0, 1, 2) != "H " { bad=1 } END { exit bad }' || \
        die "executing checkout hides tracked files from change detection (assume-unchanged, skip-worktree or sparse checkout) — clear the flags (git update-index --no-assume-unchanged / --no-skip-worktree; git ls-files -v marks them) before running a release"
    unset _flags
}

# The gap release stage (#1338; #1207 Rev 2 §3h, D6). Called by every stage
# that writes to the cluster or the registry (load, deploy, ingest,
# retire_legacy) right after check_checkout_sha, before any such write. $1 =
# the packed MANIFEST that guard read. A bundle that is not origin: gap
# returns at once: upstream and unpacked runs are unchanged. The origin is the
# one check_manifest_chain authenticated; in dry-run (nothing authenticated,
# nothing mutated) a present MANIFEST's own origin line is read with the same
# rules (a missing or malformed one is refused, as in the real run), which can
# only add a refusal. A gap bundle runs only in a stage the process environment
# declares, or as a promotion deploy.sh recorded in this workspace (marker below):
#   - GAP_PROMOTE_IDENTITY: promotion (runbook step 8) of exactly the bundle
#     whose signed SHA256SUMS has this sha256, the record's release identity;
#   - GAP_REHEARSAL_INSTALLED_WORKSPACE and GAP_REHEARSAL_KUBE_CONTEXT: a
#     rehearsal (step 7). This workspace's release.py (rehearse-guard) resolves
#     this workspace and the installed one with their own common.sh from their
#     own airgap.env, judges them with rehearse-check's refusals, and requires
#     this stage's NAMESPACE, INTERNAL_REGISTRY and KC to equal this
#     workspace's resolution (no environment override).
# Neither, both, or an identity naming another bundle is refused. Fixed
# messages; the STOP line before a rehearsal refusal names the reason.
#
# The promotion marker (#1344): deploy.sh records a declared promotion in
# _GAP_PROMOTION_MARKER only after its rollout of that promotion completes
# (record_gap_promotion, its last step; #1361 review B2). No other stage, no
# failed or abandoned promotion deploy and no dry-run writes or refreshes it,
# so the later stages and a rollback from that workspace need no export only
# once the bundle has actually gone live from it. With nothing declared, a
# present marker counts as that promotion only when its bytes equal what the
# promotion would write here and now (_gap_promotion_text): this bundle's
# release identity (its SHA256SUMS, whose signature check_manifest_chain
# verified against the configured anchor before this function runs; in dry-run
# nothing is verified), this workspace's physical path and directory inode,
# and this stage's NAMESPACE and INTERNAL_REGISTRY. A copy at another path is
# refused on the path. The inode is a best-effort extra check only: a
# filesystem may reuse it after a workspace is removed and restored at the same
# path, so what holds is that only the bundle and target recorded at that path
# can pass. Anything else is refused, naming the first field that differs,
# never a value. A declaration always wins: the marker is not read when one is
# made, so it never turns a declared rehearsal into a promotion. It is not an
# attestation: whoever can write the workspace can write the right bytes. That
# is an explicit, documented exception (docs/deploy.md §4, maintainer decision
# on #1361): /work writers are the live-namespace rights holders; it lapses if
# /work write access ever widens.
_GAP_PROMOTION_MARKER=dist/gap-promotion.txt  # relative to $REPO_ROOT

# $1 = release identity. Prints the marker this promotion writes here, without
# its final newline (the caller adds exactly one).
_gap_promotion_text() {
    _gpt_ws=$(cd -P -- "$REPO_ROOT" && pwd -P) || return 1
    _gpt_ino=$(ls -di -- "$_gpt_ws" | awk 'NR == 1 { print $1 }') || return 1
    case "$_gpt_ino" in ""|*[!0-9]*) return 1 ;; esac
    printf 'gap_promotion: 1\nrelease_identity: %s\nworkspace: %s\nworkspace_inode: %s\nnamespace: %s\ninternal_registry: %s' \
        "$1" "$_gpt_ws" "$_gpt_ino" "${NAMESPACE:-}" "${INTERNAL_REGISTRY:-}"
    unset _gpt_ws _gpt_ino
}

# $1 = the marker text. Atomic and idempotent (temporary file, then rename
# over the marker in the same directory, which also replaces a symlink to a
# file rather than writing through it). Returns non-zero when it cannot write,
# including when a directory (or a link to one) sits at the marker path: mv
# would move the file into it and the marker would still not exist.
_record_gap_promotion() {
    _rgp_path="$REPO_ROOT/$_GAP_PROMOTION_MARKER"
    _rgp_tmp="$_rgp_path.tmp.$$"
    _rgp_rc=0
    [ ! -d "$_rgp_path" ] || { unset _rgp_path _rgp_tmp _rgp_rc; return 1; }
    { mkdir -p "$(dirname -- "$_rgp_path")" &&
        printf '%s\n' "$1" > "$_rgp_tmp" &&
        mv -f "$_rgp_tmp" "$_rgp_path"; } 2>/dev/null || { _rgp_rc=1; rm -f "$_rgp_tmp"; }
    unset _rgp_path _rgp_tmp
    return "$_rgp_rc"
}

# deploy.sh's last step: record the promotion this run declared, now that its
# rollout has completed. A no-op unless check_gap_release_stage accepted a
# GAP_PROMOTE_IDENTITY declaration in this process, and in dry-run. The marker
# text was taken when the stage was judged, so it names that target.
record_gap_promotion() {
    [ -n "${_GAP_PROMOTION_DECLARED:-}" ] || return 0
    [ "${AIRGAP_DRYRUN:-0}" != "1" ] || return 0
    if [ -n "${_GAP_PROMOTION_TEXT:-}" ] && _record_gap_promotion "$_GAP_PROMOTION_TEXT"; then
        echo "==> Gap release promotion recorded in $_GAP_PROMOTION_MARKER: later stages from this workspace run without GAP_PROMOTE_IDENTITY while its bundle, path and target stay the same"
    else
        echo "WARNING: the promotion deploy completed, but $_GAP_PROMOTION_MARKER could not be written; later stages from this workspace still need GAP_PROMOTE_IDENTITY" >&2
    fi
}

# $1 = this bundle's release identity. Returns when the marker holds; refuses
# otherwise with the first field that differs (file, format or a field name).
_check_gap_promotion_marker() {
    _cgm_path="$REPO_ROOT/$_GAP_PROMOTION_MARKER"
    _cgm_field=file
    if [ -f "$_cgm_path" ] && [ ! -L "$_cgm_path" ]; then
        _cgm_want=$(_gap_promotion_text "$1") ||
            die "cannot check the gap promotion marker: this workspace's physical path or directory inode cannot be read; nothing was changed"
        if printf '%s\n' "$_cgm_want" | cmp -s - "$_cgm_path"; then
            unset _cgm_path _cgm_field _cgm_want
            return 0
        fi
        # The first line that differs names its field; a marker whose lines
        # all match but that is longer or shorter is "format".
        _cgm_field=$(printf '%s\n' "$_cgm_want" | awk '
            NR == FNR { want[FNR] = $0; key[FNR] = substr($0, 1, index($0, ":") - 1); n = FNR; next }
            bad == "" && FNR <= n && $0 != want[FNR] { bad = key[FNR] }
            END { print (bad == "" ? "format" : bad) }' - "$_cgm_path")
    fi
    die "the gap promotion marker ($_GAP_PROMOTION_MARKER) does not hold here ($_cgm_field differs) — it holds only for the workspace, signed bundle and target it was recorded for, so a copied or moved workspace, an edited marker, another bundle or another NAMESPACE or INTERNAL_REGISTRY is refused; declare the stage in the process environment (GAP_PROMOTE_IDENTITY to promote this bundle again, the two GAP_REHEARSAL_* variables to rehearse it); nothing was changed"
}

check_gap_release_stage() {
    if [ "${AIRGAP_DRYRUN:-0}" = "1" ]; then
        # A present MANIFEST's origin line is read with the real run's rules
        # (read_release_origin); no MANIFEST previews an unpacked checkout.
        _grs_origin=""
        if [ -f "$1" ]; then
            _grs_mode=verified
            if [ "${AIRGAP_UNVERIFIED_CHECKOUT:-}" = 1 ] && [ "${CI_REHEARSAL:-}" = 1 ]; then
                _grs_mode=unverified
            fi
            read_release_origin "$1" "$_grs_mode"
            _grs_origin=$_rro_origin
            unset _grs_mode
        fi
    else
        _grs_origin=${VERIFIED_RELEASE_ORIGIN:-}
    fi
    if [ "$_grs_origin" != gap ]; then
        unset _grs_origin
        return 0
    fi
    _grs_rehearsal="$_GAP_REHEARSAL_INSTALLED_WORKSPACE_PROCESS_ENV$_GAP_REHEARSAL_KUBE_CONTEXT_PROCESS_ENV"
    _grs_identity=$(sha256sum "$(dirname -- "$1")/SHA256SUMS" 2>/dev/null | awk '{print $1}') || _grs_identity=""
    if [ -n "$_GAP_PROMOTE_IDENTITY_PROCESS_ENV" ]; then
        [ -z "$_grs_rehearsal" ] ||
            die "the process environment declares both a rehearsal and a promotion of this gap release — export only GAP_PROMOTE_IDENTITY to promote, or only the two GAP_REHEARSAL_* variables to rehearse; nothing was changed"
        { [ -n "$_grs_identity" ] && [ "$_grs_identity" = "$_GAP_PROMOTE_IDENTITY_PROCESS_ENV" ]; } ||
            die "GAP_PROMOTE_IDENTITY is not this bundle's release identity (the sha256 of its signed SHA256SUMS, as the gap release record states) — promote only the rehearsed bundle; nothing was changed"
        echo "==> Gap release promotion: release identity $_grs_identity (the record must show its rehearsal passed)"
        # Recorded only by deploy.sh once its rollout completes (record_gap_promotion).
        _GAP_PROMOTION_DECLARED=1
        _GAP_PROMOTION_TEXT=$(_gap_promotion_text "$_grs_identity") || _GAP_PROMOTION_TEXT=""
        unset _grs_origin _grs_rehearsal _grs_identity
        return 0
    fi
    # Nothing declared and a promotion recorded in this workspace (#1344).
    if [ -z "$_grs_rehearsal" ] && { [ -e "$REPO_ROOT/$_GAP_PROMOTION_MARKER" ] || [ -L "$REPO_ROOT/$_GAP_PROMOTION_MARKER" ]; }; then
        [ -n "$_grs_identity" ] ||
            die "this gap release's SHA256SUMS cannot be read, so the gap promotion marker cannot be checked; nothing was changed"
        _check_gap_promotion_marker "$_grs_identity"
        echo "==> Gap release promotion: release identity $_grs_identity (recorded at promotion in $_GAP_PROMOTION_MARKER)"
        unset _grs_origin _grs_rehearsal _grs_identity
        return 0
    fi
    { [ -n "$_GAP_REHEARSAL_INSTALLED_WORKSPACE_PROCESS_ENV" ] && [ -n "$_GAP_REHEARSAL_KUBE_CONTEXT_PROCESS_ENV" ]; } ||
        die "this checkout is a gap release (origin: gap): it runs only as a declared rehearsal or promotion — export GAP_REHEARSAL_INSTALLED_WORKSPACE and GAP_REHEARSAL_KUBE_CONTEXT to rehearse it, or GAP_PROMOTE_IDENTITY to promote it (docs/runbooks/gap-release.md steps 7 and 8); nothing was changed"
    python3 -I "$REPO_ROOT/scripts/gap/release.py" --repo-root "$REPO_ROOT" rehearse-guard \
        --installed-workspace "$_GAP_REHEARSAL_INSTALLED_WORKSPACE_PROCESS_ENV" \
        --kube-context "$_GAP_REHEARSAL_KUBE_CONTEXT_PROCESS_ENV" \
        --candidate-manifest "$1" --namespace "${NAMESPACE:-}" --registry "${INTERNAL_REGISTRY:-}" \
        --kc "${KC:-$(kc)}" --operator-keys "$_OPERATOR_ENV_KEYS $_RETIRED_ENV_KEYS" ||
        die "gap release rehearsal refused (the STOP line above names the reason); nothing was changed"
    unset _grs_origin _grs_rehearsal _grs_identity
}

# Pack-host twin of the checkout guard (#1030): fixed messages, no file names.
check_pack_tree_clean() {
    _msg="pack tree is not the clean checked-out commit"
    _rc=0
    git diff --quiet HEAD -- >/dev/null 2>&1 || _rc=$?
    [ "$_rc" -eq 0 ] || die "$_msg: tracked changes (git status lists them) — commit or restore them; the bundle records HEAD, not the working tree"
    _flags=$(git ls-files -v -- ':/' 2>/dev/null) || die "$_msg: the index cannot be read"
    printf '%s\n' "$_flags" | awk 'NF && substr($0, 1, 2) != "H " { bad=1 } END { exit bad }' ||
        die "$_msg: tracked files are hidden from change detection (assume-unchanged, skip-worktree or sparse checkout)"
    unset _msg _rc _flags
}

# oc/kubectl must exist unless previewing (deploy/ingest only; validate and
# load enforce their own tool rules).
require_kc() {
    [ "${AIRGAP_DRYRUN:-0}" = "1" ] || command -v oc >/dev/null 2>&1 || command -v kubectl >/dev/null 2>&1 || die "oc or kubectl is required on the air-gap bastion (or set AIRGAP_DRYRUN=1 to preview)"
}

# Issue #1070 (R1): the stored Qdrant layout, read before any cluster change.
# The logical collection name is fixed by the chart (ingest-job.yaml) and the
# agent default. scripts/airgap/legacy_layout.py owns the rule; it runs inside
# the running agent pod (the Qdrant image has no Python or HTTP client) over
# `exec -i`: stdin carries one key line (empty = the pod's own read-only
# serving key), then the program. No key reaches argv, the environment or output.
LEGACY_COLLECTION=mainframe_manuals
LAYOUT_RUNBOOK="docs/install_and_ops.md#upgrade-from-a-legacy-flat-collection-issue-1070"
LAYOUT_BOOT='import sys;k=sys.stdin.readline().rstrip("\n");s=sys.stdin.read();sys.argv[0]="legacy_layout.py";exec(compile(s,"legacy_layout.py","exec"),{"__name__":"__main__","QDRANT_KEY_FROM_STDIN":k})'
# Resource names of the vendored Qdrant chart (`qdrant.fullname`): the release
# name alone when it contains "qdrant" (the default `qdrant` and the site's
# release), else `<release>-qdrant`. Its StatefulSet, Service, pods and Secret
# all derive from it.
qdrant_fullname() {
    case "$QDRANT_RELEASE" in
        *qdrant*) printf '%s' "$QDRANT_RELEASE" ;;
        *) printf '%s-qdrant' "$QDRANT_RELEASE" ;;
    esac
}
layout_exec() {
    cat - scripts/airgap/legacy_layout.py |
        $KC -n "$NAMESPACE" exec -i deploy/rag-agent -- python3 -c "$LAYOUT_BOOT" "$@"
}
# Fail closed before any change: a fresh install (no Qdrant StatefulSet) and an
# alias-published, build-bound corpus pass; the d53595e plain collection, an
# unbound publication, and anything unreadable refuse. Client text is not echoed.
check_stored_layout() {
    if [ "${AIRGAP_DRYRUN:-0}" = "1" ]; then
        echo "==> [dryrun] stored Qdrant layout check skipped (reads the cluster)"
        return 0
    fi
    _sts=$($KC -n "$NAMESPACE" get "statefulset/$(qdrant_fullname)" --ignore-not-found -o name 2>/dev/null) ||
        die "E_LAYOUT_UNVERIFIED: cannot verify the stored Qdrant layout: statefulset/$(qdrant_fullname) in namespace $NAMESPACE is unreadable. Nothing was changed."
    if [ -z "$_sts" ]; then
        # Fresh only when no Helm release exists either (the same rule as the
        # volume-size check, #1113): a release without its StatefulSet refuses.
        _rel=$($KC -n "$NAMESPACE" get secret -l "owner=helm,name=$QDRANT_RELEASE" -o name 2>/dev/null) ||
            die "E_LAYOUT_UNVERIFIED: cannot verify the stored Qdrant layout: the Helm release records in namespace $NAMESPACE are unreadable. Nothing was changed."
        [ -z "$_rel" ] ||
            die "E_LAYOUT_UNVERIFIED: the Qdrant release exists but its StatefulSet was not found; cannot verify the stored layout. Nothing was changed."
        echo "==> Stored layout: no Qdrant release $QDRANT_RELEASE yet (fresh install)"
        unset _sts _rel
        return 0
    fi
    _layout=$(printf '\n' | layout_exec check --collection "$LEGACY_COLLECTION" 2>/dev/null |
        sed -n 's/^LAYOUT //p' | tail -n 1) || _layout=""
    case "$_layout" in
        empty) echo "==> Stored layout: no corpus collection yet" ;;
        ok) echo "==> Stored layout: $LEGACY_COLLECTION is an alias with a build-bound publication" ;;
        flat_legacy)
            die "E_LEGACY_COLLECTION: $LEGACY_COLLECTION is a plain collection without an alias (the layout of release d53595e), which this release cannot serve or ingest. Nothing was changed. Upgrade in a maintenance window: sh scripts/airgap/retire_legacy.sh --stage copy --confirm $LEGACY_COLLECTION (before the window), then --stage retire, deploy and a full ingest ($LAYOUT_RUNBOOK)." ;;
        rolled_back)
            die "E_ROLLED_BACK: alias $LEGACY_COLLECTION points at the kept d53595e copy (a rollback is in place). Nothing was changed. To upgrade again: sh scripts/airgap/retire_legacy.sh --stage retire --confirm $LEGACY_COLLECTION (removes the alias), then deploy and a full ingest ($LAYOUT_RUNBOOK)." ;;
        unbound_alias)
            die "E_UNBOUND_PUBLICATION: alias $LEGACY_COLLECTION points at a publication without a build binding, which this release refuses. Nothing was changed. See $LAYOUT_RUNBOOK." ;;
        *)
            die "E_LAYOUT_UNVERIFIED: cannot verify the stored Qdrant layout: Qdrant $QDRANT_RELEASE exists but no running rag-agent pod could read it. Nothing was changed. See $LAYOUT_RUNBOOK." ;;
    esac
    unset _sts _layout
}

# Fail closed on leftover __PLACEHOLDER__s. $1 = file, $2 = label for the message.
fail_on_placeholders() {
    if grep -Eq "__[A-Z][A-Z0-9_]*__" "$1"; then
        die "unsubstituted placeholder left in rendered $2 manifest (check airgap.env)"
    fi
}

# Issue #366: the serving agent is read-only. Its rendered QDRANT_API_KEY
# must reference the chart's `read-only-api-key` data key — never the
# full-access `api-key`. Secret names only; values are never printed.
# $1 = rendered agent manifest, $2 = label for the message.
check_agent_qdrant_key() {
    _qdrant_block=$(grep -A8 -- "- name: QDRANT_API_KEY" "$1" || true)
    if ! printf '%s\n' "$_qdrant_block" | grep -Eq '^[[:space:]]*key: read-only-api-key$'; then
        unset _qdrant_block
        die "rendered $2 manifest must wire QDRANT_API_KEY to secretKeyRef key read-only-api-key (issue #366)"
    fi
    if printf '%s\n' "$_qdrant_block" | grep -Eq '^[[:space:]]*key: api-key$'; then
        unset _qdrant_block
        die "rendered $2 manifest wires QDRANT_API_KEY to the full-access key (issue #366: serving must use read-only-api-key)"
    fi
    unset _qdrant_block
}

# Issue #366 mirror: ingestion owns corpus mutation, so the rendered ingest
# Job must keep the full-access `api-key` data key. $1 = file, $2 = label.
check_ingest_qdrant_key() {
    _qdrant_block=$(grep -A8 -- "- name: QDRANT_API_KEY" "$1" || true)
    if ! printf '%s\n' "$_qdrant_block" | grep -Eq '^[[:space:]]*key: api-key$'; then
        unset _qdrant_block
        die "rendered $2 manifest must wire QDRANT_API_KEY to secretKeyRef key api-key (ingest owns corpus mutation)"
    fi
    if printf '%s\n' "$_qdrant_block" | grep -Eq '^[[:space:]]*key: read-only-api-key$'; then
        unset _qdrant_block
        die "rendered $2 manifest wires a read-only Qdrant key into the ingest path (issue #366: ingest must keep api-key)"
    fi
    unset _qdrant_block
}

# Third-party image pin from images.txt (name column); digest applies when
# recorded. $1 = needle (e.g. qdrant, jaeger). Used by pack.sh only.
pin_from_images_txt() {
    _pin_needle=$1
    _pin_ref=""
    _pin_digest=""
    while IFS= read -r line; do
        case "$line" in
            \#*|"") continue ;;
            *"$_pin_needle"*)
                _pin_ref=$(echo "$line" | awk '{print $1}')
                _pin_d=$(echo "$line" | awk '{print $2}')
                [ "$_pin_d" != "sha256:PENDING" ] && _pin_digest=$_pin_d
                break
                ;;
        esac
    done < images.txt
    [ -n "$_pin_ref" ] || die "no $_pin_needle image pin found in images.txt"
    if [ -n "$_pin_digest" ]; then
        # Digest-only form: tag+digest combined is not a valid reference
        # (skopeo and docker builds reject it).
        _pin_leaf=${_pin_ref##*/}
        case "$_pin_leaf" in
            *:* ) _pin_ref="${_pin_ref%:*}@${_pin_digest}" ;;
            * ) _pin_ref="${_pin_ref}@${_pin_digest}" ;;
        esac
    fi
    echo "$_pin_ref"
}

# True (0) only when images.txt records a real digest for the needle; the
# documented sha256:PENDING placeholder must never be treated as pinned.
pin_recorded() {
    _pin_needle=$1
    while IFS= read -r line; do
        case "$line" in
            \#*|"") continue ;;
            *"$_pin_needle"*)
                _pin_d=$(echo "$line" | awk '{print $2}')
                case "$_pin_d" in
                    ""|sha256:PENDING) return 1 ;;
                    *) return 0 ;;
                esac
                ;;
        esac
    done < images.txt
    return 1
}

# Trust anchor (optional, strict): when any release trust anchor is
# configured (RELEASE_TRUST_ANCHOR_VARS), the bundle is refused unless its
# bundled pub equals the anchor for the origin its MANIFEST declares, byte for
# byte (#1118 F2). Without any anchor, signature verification is TOFU: it
# binds the members together but cannot prove which key signed. $1 = artifact
# dir; $2 = the origin when the caller has read it already. Otherwise it is
# read here, a missing one as upstream: load.sh calls this before its own
# signature check and then runs the strict guard (check_checkout_sha), which
# refuses a missing origin outside the connected opt-out. (bootstrap.sh
# carries an inline twin: it verifies before any clone exists to source this
# file from.)
check_trusted_pub() {
    _tp_any=""
    for _tp_pair in $RELEASE_TRUST_ANCHOR_VARS; do
        eval "_tp_any=\${_tp_any}\${${_tp_pair#*:}:-}"
    done
    if [ -n "$_tp_any" ]; then
        _tp_origin=${2:-}
        if [ -z "$_tp_origin" ]; then
            _tp_rc=0
            _tp_origin=$(manifest_origin "$1/MANIFEST.txt") || _tp_rc=$?
            case "$_tp_rc" in
                0) ;;
                1) _tp_origin=upstream ;;
                *) die "packed MANIFEST declares its release origin more than once or with an unknown value — exactly one line, origin: upstream or origin: gap, is accepted; use the signed bundle's MANIFEST.txt" ;;
            esac
        fi
        _pin_bundle_key "$1" "$_tp_origin" >/dev/null || exit 1
    fi
    unset _tp_any _tp_pair _tp_origin _tp_rc
}

# Run a command, or only print it under AIRGAP_DRYRUN=1.
run() {
    if [ "${AIRGAP_DRYRUN:-0}" = "1" ]; then
        echo "[dryrun] $*"
    else
        "$@"
    fi
}

next_step() {
    echo ""
    echo "Next: $*"
}

check_gateway_ca() {
    [ -n "${GATEWAY_CA_CONFIGMAP:-}" ] || return 0
    check_secret_name "$GATEWAY_CA_CONFIGMAP" GATEWAY_CA_CONFIGMAP
    [ "${AIRGAP_DRYRUN:-0}" != "1" ] || return 0
    _ca_bundle="$("$KC" -n "$NAMESPACE" get configmap "$GATEWAY_CA_CONFIGMAP" \
        -o 'jsonpath={.data.ca-bundle\.crt}')" || die "gateway CA ConfigMap is unavailable"
    [ -n "$_ca_bundle" ] || die "gateway CA ConfigMap must contain nonempty ca-bundle.crt"
    unset _ca_bundle
}

# One generated-values boundary for deployment and explicit ingestion. The
# caller has resolved/validated airgap.env; only declared non-secret inputs
# are exported to the mapper, never shell-templated into Kubernetes YAML.
map_app_values() {
    command -v python3 >/dev/null 2>&1 || die "python3 is required for Helm release values"
    command -v helm >/dev/null 2>&1 || die "helm is required on the air-gap bastion"
    _helm_version=$(helm version --short) || die "cannot determine Helm version"
    case "$_helm_version" in
        v4.*) ;;
        *) die "Helm 4 is required; use the checksum-pinned 4.3.0 client" ;;
    esac
    export_operator_env
    export OTEL_ENDPOINT_RESOLVED OTEL_TRACING_ENABLED ROUTE_DESTINATION_CA_FILE
    if [ -n "${GATEWAY_API_KEY_SECRET:-}" ]; then
        echo "==> Gateway keys wired via Secret references"
    else
        echo "==> Gateway keys off: keyless model endpoints"
    fi
    python3 -I scripts/airgap/map_values.py "$@"
}

# Check required referenced keys without emitting their values. Selected
# manifests reference all per-container keys, including dormant model legs.
require_secret_keys() {
    [ "${AIRGAP_DRYRUN:-0}" != "1" ] || return 0
    _secret_name=$1
    shift
    [ -n "$_secret_name" ] || return 0
    for _secret_key in "$@"; do
        _key_present=$($KC -n "$NAMESPACE" get secret "$_secret_name" \
            -o "go-template={{if index .data \"$_secret_key\"}}present{{end}}") || die "required Secret cannot be read"
        [ "$_key_present" = present ] || die "required Secret key is missing or empty: $_secret_key"
    done
}

# Shared-key deployments reference one data key from every model leg. The
# default keeps the original per-leg references, including dormant legs.
require_gateway_secret_keys() {
    if [ -n "${GATEWAY_API_KEY_SECRET_KEY:-}" ]; then
        require_secret_keys "${GATEWAY_API_KEY_SECRET:-}" "$GATEWAY_API_KEY_SECRET_KEY"
    else
        require_secret_keys "${GATEWAY_API_KEY_SECRET:-}" "$@"
    fi
}

# ---- Optional console Route (ADR-0004, issue #373) --------------------------
# The Route is the only external ingress and must always be OAuth-protected.
# validate.sh and deploy.sh share these checks so preflight and deploy cannot
# disagree. Nothing here prints Secret or certificate material.

# Strict AGENT_ROUTE: an invalid spelling fails before mutation instead of
# silently selecting Route-off (which would retire an existing Route).
resolve_agent_route() {
    AGENT_ROUTE=$(bool_flag AGENT_ROUTE false)
    export AGENT_ROUTE
}

# Agent ingress NetworkPolicy (issue #373), default ON. Strict boolean; the
# namespace allow-list is validated by model_config.network_policy (one owner).
resolve_network_policy() {
    AGENT_NETWORK_POLICY=$(bool_flag AGENT_NETWORK_POLICY true)
    export AGENT_NETWORK_POLICY
}

# One-line operator-facing statement of the policy selection. Names no values
# beyond the operator's own non-secret namespace list.
describe_network_policy() {
    if [ "$AGENT_NETWORK_POLICY" = "true" ]; then
        printf '%s' "rag-agent-ingress: agent HTTP 8080 only from this namespace, monitoring (METRICS_ENABLED) and AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES (${AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES:-none}); OAuth 8443 from the router (AGENT_ROUTE)"
    else
        printf '%s' "off (AGENT_NETWORK_POLICY=false): agent HTTP 8080 is reachable from every namespace unless the site restricts it"
    fi
}

# Answer-feedback service (issue #804, ADR-0005), default OFF. Strict boolean;
# the rest of the selection (Secret name, size, retention, the NetworkPolicy
# requirement) is validated by model_config.feedback_config (one owner), run by
# validate_model_config (validate.sh) and map_values.py (deploy.sh), before any
# mutation. The Secret's value is never read; only its key is checked.
resolve_feedback() {
    FEEDBACK_ENABLED=$(bool_flag FEEDBACK_ENABLED false)
    export FEEDBACK_ENABLED
    [ "$FEEDBACK_ENABLED" != "true" ] || check_secret_name "${FEEDBACK_SECRET:-}" FEEDBACK_SECRET
}

describe_feedback() {
    if [ "$FEEDBACK_ENABLED" = "true" ]; then
        printf '%s' "on: StatefulSet rag-feedback (1 replica), kept RWO claim rag-feedback-data (${FEEDBACK_STORAGE_SIZE:-10Gi}), retention ${FEEDBACK_RETENTION_DAYS:-180} days, token from Secret ${FEEDBACK_SECRET} (key service-token), reached by agent pods only (rag-feedback-ingress)"
    else
        printf '%s' "off (FEEDBACK_ENABLED=false); a retained rag-feedback-data claim is not purged while off"
    fi
}

# Issue #1074 (ADR-0007): the Open WebUI docs front end, default ON (ADR-0008); OPENWEBUI_ENABLED=false opts out.
# Shapes and required keys are validated by map_values.py (openwebui_config)
# before any mutation; this only selects the stages and the Secret name.
resolve_openwebui() {
    OPENWEBUI_ENABLED=$(bool_flag OPENWEBUI_ENABLED true)
    export OPENWEBUI_ENABLED
    [ "$OPENWEBUI_ENABLED" != "true" ] || check_secret_name "${OPENWEBUI_SECRET:-}" OPENWEBUI_SECRET
}

describe_openwebui() {
    if [ "$OPENWEBUI_ENABLED" = "true" ]; then
        printf '%s' "on: Deployment rag-openwebui (1 replica), Route rag-openwebui on ${OPENWEBUI_HOST:-?} (OIDC sign-in, reencrypt), kept RWO claim rag-openwebui-data, chat retention ${OPENWEBUI_RETENTION_DAYS:-30} days (chat-purge sidecar), Secret ${OPENWEBUI_SECRET}; egress only to the agent, DNS and OPENWEBUI_IDP_EGRESS_CIDRS"
    else
        printf '%s' "off (OPENWEBUI_ENABLED=false); a retained rag-openwebui-data claim keeps its chats and is not purged while off"
    fi
}

# Issue #1077 (ADR-0015): team tools, the Splunk gateway behind Open WebUI,
# default OFF. Shapes, required keys and the site's gateway config and Splunk
# CA files are validated by model_config.team_tools_config (one owner), run by
# validate_model_config (validate.sh) and map_values.py (deploy.sh) before any
# mutation; this only selects the stages, the auth mode and the Secret name.
# SPLUNK_GATEWAY_ENABLED=false is the rollback: the release prunes the
# gateway's Deployment, Service, ConfigMap and NetworkPolicy (none holds data).
resolve_splunk_gateway() {
    SPLUNK_GATEWAY_ENABLED=$(bool_flag SPLUNK_GATEWAY_ENABLED false)
    export SPLUNK_GATEWAY_ENABLED
    [ "$SPLUNK_GATEWAY_ENABLED" = "true" ] || return 0
    case "${SPLUNK_GATEWAY_AUTH_MODE:-oidc}" in
        oidc|bearer) ;;
        *) die "SPLUNK_GATEWAY_AUTH_MODE must be oidc or bearer" ;;
    esac
    check_secret_name "${SPLUNK_GATEWAY_SECRET:-}" SPLUNK_GATEWAY_SECRET
}

describe_splunk_gateway() {
    if [ "$SPLUNK_GATEWAY_ENABLED" = "true" ]; then
        _sg_idp=""
        [ "${SPLUNK_GATEWAY_AUTH_MODE:-oidc}" != "oidc" ] || _sg_idp=" and SPLUNK_GATEWAY_IDP_EGRESS_CIDRS"
        printf '%s' "on: Deployment rag-splunk-gateway (1 replica, agent image), ${SPLUNK_GATEWAY_AUTH_MODE:-oidc} mode, Secret ${SPLUNK_GATEWAY_SECRET:-?}; reached only from Open WebUI (tool server for TEAM_TOOLS_GROUP_ID ${TEAM_TOOLS_GROUP_ID:-unset: admins only}); egress only to DNS, SPLUNK_EGRESS_CIDRS$_sg_idp"
        unset _sg_idp
    else
        printf '%s' "off (SPLUNK_GATEWAY_ENABLED=false)"
    fi
}

# The operator-created Secrets the gateway and Open WebUI's team model
# connection read, checked before any mutation. Key presence only, except the
# bearer secret's shape: Open WebUI places it in a JSON string (its tool-server
# connection), so it must be at least 32 characters of A-Z a-z 0-9 _ -. Its
# bytes go from the client to the check on a pipe, never into argv, a file or
# output; a trailing newline or any other byte refuses.
require_splunk_gateway_secrets() {
    [ "${SPLUNK_GATEWAY_ENABLED:-false}" = "true" ] || return 0
    if [ "${SPLUNK_GATEWAY_AUTH_MODE:-oidc}" = "bearer" ]; then
        require_secret_keys "${SPLUNK_GATEWAY_SECRET:-}" splunk-mcp-token bearer-secret
    else
        require_secret_keys "${SPLUNK_GATEWAY_SECRET:-}" splunk-mcp-token
    fi
    # Open WebUI's own LiteLLM key for the team model (teamTools.model.apiKeySecretKey),
    # always, never the shared GATEWAY_API_KEY_SECRET_KEY (ADR-0010 TD3; #1374 decision).
    if [ "${AIRGAP_DRYRUN:-0}" != "1" ] && [ -n "${GATEWAY_API_KEY_SECRET:-}" ]; then
        _own_key=$($KC -n "$NAMESPACE" get secret "$GATEWAY_API_KEY_SECRET" \
            -o "go-template={{if index .data \"openwebui-llm-api-key\"}}present{{end}}") || die "required Secret cannot be read"
        [ "$_own_key" = present ] || die "E_TEAM_MODEL_KEY: SPLUNK_GATEWAY_ENABLED=true needs Open WebUI's own LiteLLM key, data key openwebui-llm-api-key in Secret $GATEWAY_API_KEY_SECRET (ADR-0010 TD3); the shared GATEWAY_API_KEY_SECRET_KEY is never used for the Team model. Add it, or keep SPLUNK_GATEWAY_ENABLED=false (docs/deploy.md#splunk-gateway-deploy, step 4)"
        unset _own_key
    fi
    [ "${SPLUNK_GATEWAY_AUTH_MODE:-oidc}" = "bearer" ] || return 0
    [ "${AIRGAP_DRYRUN:-0}" != "1" ] || return 0
    [ -n "${SPLUNK_GATEWAY_SECRET:-}" ] || return 0
    if ! $KC -n "$NAMESPACE" get secret "$SPLUNK_GATEWAY_SECRET" -o "jsonpath={.data['bearer-secret']}" 2>/dev/null |
        base64 -d 2>/dev/null |
        python3 -I -c 'import re, sys; sys.exit(re.fullmatch(rb"[A-Za-z0-9_-]{32,}", sys.stdin.buffer.read()) is None)'; then
        die "E_SPLUNK_GATEWAY_BEARER_SECRET: Secret $SPLUNK_GATEWAY_SECRET key bearer-secret must be at least 32 characters, each A-Z, a-z, 0-9, '_' or '-' (no newline); the value is not shown"
    fi
}

# Issue #1294 (ADR-0012): read-only z/OS dataset reads, the FTP bridge
# rag-mcp-ftp, default OFF. Shapes, required keys, the site CA file and the
# deploy refusals (approved roles, AGENT_ROUTE, AGENT_NETWORK_POLICY, extra
# namespaces, pinned transport) are owned by model_config.zos_read_config, run
# by validate_model_config (validate.sh) and map_values.py (deploy.sh) before
# any mutation; this only selects the stages and the Secret name.
# ZOS_READ_ENABLED=false is the rollback: the release prunes the bridge's
# Deployment, Service, NetworkPolicy and CA ConfigMap (none holds data).
resolve_zos_read() {
    ZOS_READ_ENABLED=$(bool_flag ZOS_READ_ENABLED false)
    export ZOS_READ_ENABLED
    [ "$ZOS_READ_ENABLED" = "true" ] || return 0
    check_secret_name "${ZOS_READ_SECRET:-}" ZOS_READ_SECRET
    check_secret_name "${ZOS_READ_AUDIT_SECRET:-}" ZOS_READ_AUDIT_SECRET
    check_secret_name "${ZOS_BRIDGE_TOKEN_SECRET:-}" ZOS_BRIDGE_TOKEN_SECRET
}

# Review of #1399 (N1): a misspelt z/OS key (ZOS_READ_DRYRUN for
# ZOS_READ_DRY_RUN) would silently leave its default, which can turn a planned
# dry run into live reads. Any ZOS_* name assigned in airgap.env, or any
# ZOS_READ_*, ZOS_FTP_* or ZOS_BRIDGE_* name in the environment (the key
# families; other ZOS_* variables of the shell are not ours), that is not an
# operator key refuses, before any mutation, whether reads are on or off. Key
# names only; values are never read or shown.
refuse_unknown_zos_keys() {
    _uz_out=$(python3 -I - "${_AIRGAP_ENV_FILE:-}" "$_OPERATOR_ENV_KEYS" <<'PY'
import difflib, os, re, sys
path, known = sys.argv[1], set(sys.argv[2].split())
names = {k for k in os.environ if k.startswith(("ZOS_READ_", "ZOS_FTP_", "ZOS_BRIDGE_"))}
if path and os.path.isfile(path):
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            m = re.match(r"\s*(?:export\s+)?(ZOS_[A-Za-z0-9_]*)\s*=", line)
            if m:
                names.add(m.group(1))
bad = sorted(names - known)
for name in bad:
    hint = difflib.get_close_matches(name, sorted(k for k in known if k.startswith("ZOS_")), n=1, cutoff=0.6)
    print(f"unknown key {name}" + (f" (did you mean {hint[0]}?)" if hint else ""))
sys.exit(1 if bad else 0)
PY
) || die "E_ZOS_UNKNOWN_KEY: $(printf '%s' "$_uz_out" | tr '\n' ';' | sed 's/;$//'): z/OS read keys must be exact, so a typo never leaves a dry run or a guard at its default (see airgap.env.example)"
    unset _uz_out
}

describe_zos_read() {
    if [ "$ZOS_READ_ENABLED" = "true" ]; then
        _zr_dry=""
        [ "$(bool_flag ZOS_READ_DRY_RUN false)" != "true" ] || _zr_dry=", DRY RUN (the agent plans reads, never calls)"
        printf '%s' "on: Deployment rag-mcp-ftp (1 replica, agent image), ${ZOS_FTP_TRANSPORT_MODE:-?} transport, tools ${ZOS_READ_ENABLED_TOOLS:-dataset_read}, Secret ${ZOS_READ_SECRET:-?}$_zr_dry; reached only from agent pods; egress only to DNS and ZOS_FTP_HOST_IP on ZOS_FTP_PORT and ZOS_FTP_PASSIVE_PORTS"
        # ADR-0012 D3(c) amendment (maintainer decision 2026-11-28, PR #1399).
        [ "${METRICS_ENABLED:-false}" != "true" ] ||
            printf '%s' ". Notice: the platform (UWM) scrape of the agent is disabled while z/OS reads are on: no ServiceMonitor rag-agent and no monitoring-namespace ingress to the agent port; /metrics stays on for in-namespace scrapes (the bundled collector)"
        unset _zr_dry
    else
        printf '%s' "off (ZOS_READ_ENABLED=false)"
    fi
}

# The operator-created Secret the bridge and the agent read, checked before
# any mutation: key presence only, except the bearer's shape (at least 32
# characters of A-Z a-z 0-9 _ -, so a short or multi-line value never becomes
# the bridge's only caller check). Its bytes go from the client to the check
# on a pipe, never into argv, a file or output.
require_zos_read_secrets() {
    [ "${ZOS_READ_ENABLED:-false}" = "true" ] || return 0
    require_secret_keys "${ZOS_READ_SECRET:-}" ftp-user ftp-password
    require_secret_keys "${ZOS_BRIDGE_TOKEN_SECRET:-}" bridge-token
    # The docs Pipe's audit-tag key (ADR-0012 D3(d)), in its own Secret, while
    # Open WebUI runs the Pipe: presence only (the Pipe enforces 32 bytes).
    [ "${OPENWEBUI_ENABLED:-true}" != "true" ] ||
        require_secret_keys "${ZOS_READ_AUDIT_SECRET:-}" "${ZOS_READ_AUDIT_SECRET_KEY:-audit-key}"
    [ "${AIRGAP_DRYRUN:-0}" != "1" ] || return 0
    [ -n "${ZOS_BRIDGE_TOKEN_SECRET:-}" ] || return 0
    if ! $KC -n "$NAMESPACE" get secret "$ZOS_BRIDGE_TOKEN_SECRET" -o "jsonpath={.data['bridge-token']}" 2>/dev/null |
        base64 -d 2>/dev/null |
        python3 -I -c 'import re, sys; sys.exit(re.fullmatch(rb"[A-Za-z0-9_-]{32,}", sys.stdin.buffer.read()) is None)'; then
        die "E_ZOS_BRIDGE_TOKEN: Secret $ZOS_BRIDGE_TOKEN_SECRET key bridge-token must be at least 32 characters, each A-Z, a-z, 0-9, '_' or '-' (no newline); the value is not shown"
    fi
}

# oauth-proxy supply-chain pin: a recorded digest, the same ref/tag the chart
# renders, and (when a packed MANIFEST is reachable) a bundle that carries
# exactly that pin. Static: needs no cluster. $MANIFEST is set by the caller.
require_oauth_pin() {
    pin_recorded oauth-proxy || die "AGENT_ROUTE=true needs the oauth-proxy digest recorded in images.txt (currently sha256:PENDING); record it on the connected host and repack"
    _oauth_src=$(awk '$1 !~ /^#/ && $1 ~ /oauth-proxy/ {print $1; exit}' images.txt)
    _chart_values=charts/mainframe-rag/values.yaml
    _chart_repo=$(awk '/^[[:space:]]*oauthProxy:/{f=1;next} f&&/^[[:space:]]*repository:/{print $2;exit} f&&/^[^[:space:]]/{exit}' "$_chart_values" | tr -d "\"'")
    _chart_tag=$(awk '/^[[:space:]]*oauthProxy:/{f=1;next} f&&/^[[:space:]]*tag:/{print $2;exit} f&&/^[^[:space:]]/{exit}' "$_chart_values" | tr -d "\"'")
    case "$_oauth_src" in
        *"/$_chart_repo:$_chart_tag") ;;
        *) die "images.txt oauth-proxy pin ($_oauth_src) does not match the chart's images.oauthProxy repository/tag ($_chart_repo:$_chart_tag); change both together" ;;
    esac
    if [ -n "${MANIFEST:-}" ]; then
        _packed_ref=$(awk -F': ' '$1 == "oauth_proxy" {print $2}' "$MANIFEST")
        [ -n "$_packed_ref" ] || die "packed MANIFEST has no oauth_proxy entry: the bundle was packed without the oauth-proxy image; record the pin and repack before AGENT_ROUTE=true"
        [ "$_packed_ref" = "$(pin_from_images_txt oauth-proxy)" ] || die "packed MANIFEST oauth_proxy pin differs from images.txt: wrong bundle for this checkout"
    fi
    unset _oauth_src _chart_values _chart_repo _chart_tag _packed_ref
}

# Operator-created cookie Secret: the data key must exist and be nonempty.
# (Its byte length is enforced by the oauth-proxy container itself at start;
# the rollout wait surfaces a rejected value without this script reading it.)
require_oauth_cookie_secret() {
    require_secret_keys rag-agent-oauth-cookie cookie-secret
}

# Optional docs front end (ADR-0007, #1074): the hardened Open WebUI pin must
# be recorded (not sha256:PENDING, #1073), name the chart's images.openwebui
# repository/tag, and (with a packed MANIFEST) be the pin the bundle carries.
require_openwebui_pin() {
    pin_recorded qdrant-pdf-rag-openwebui || die "OPENWEBUI_ENABLED=true needs the Open WebUI digest recorded in images.txt (currently sha256:PENDING, pending #1073 qualification); record it on the connected host and repack, or opt out with OPENWEBUI_ENABLED=false"
    _owui_src=$(awk '$1 !~ /^#/ && $1 ~ /qdrant-pdf-rag-openwebui/ {print $1; exit}' images.txt)
    _chart_values=charts/mainframe-rag/values.yaml
    # images.openwebui (indented), not the top-level openwebui settings block.
    _chart_repo=$(awk '/^[[:space:]]+openwebui:/{f=1;next} f&&/^[[:space:]]*repository:/{print $2;exit} f&&/^[^[:space:]]/{exit}' "$_chart_values" | tr -d "\"'")
    _chart_tag=$(awk '/^[[:space:]]+openwebui:/{f=1;next} f&&/^[[:space:]]*tag:/{print $2;exit} f&&/^[^[:space:]]/{exit}' "$_chart_values" | tr -d "\"'")
    case "$_owui_src" in
        *"/$_chart_repo:$_chart_tag") ;;
        *) die "OPENWEBUI_ENABLED=true needs the images.txt Open WebUI pin ($_owui_src) to match the chart's images.openwebui repository/tag ($_chart_repo:$_chart_tag); change both together" ;;
    esac
    if [ -n "${MANIFEST:-}" ]; then
        _packed_ref=$(awk -F': ' '$1 == "openwebui" {print $2}' "$MANIFEST")
        [ -n "$_packed_ref" ] || die "OPENWEBUI_ENABLED=true needs an openwebui entry in the packed MANIFEST: the bundle was packed without the Open WebUI image; record the pin and repack"
        [ "$_packed_ref" = "$(pin_from_images_txt qdrant-pdf-rag-openwebui)" ] || die "OPENWEBUI_ENABLED=true needs the packed MANIFEST openwebui pin to equal images.txt: wrong bundle for this checkout"
    fi
    # ADR-0007 E1: the pod's allow-list proxy is a second image of the same
    # front end; it gets the same three checks.
    pin_recorded nginx-unprivileged || die "OPENWEBUI_ENABLED=true needs the allow-list proxy digest (nginx-unprivileged) recorded in images.txt (ADR-0007 E1); record it on the connected host and repack"
    _proxy_src=$(awk '$1 !~ /^#/ && $1 ~ /nginx-unprivileged/ {print $1; exit}' images.txt)
    _proxy_repo=$(awk '/^[[:space:]]+openwebuiProxy:/{f=1;next} f&&/^[[:space:]]*repository:/{print $2;exit} f&&/^[^[:space:]]/{exit}' "$_chart_values" | tr -d "\"'")
    _proxy_tag=$(awk '/^[[:space:]]+openwebuiProxy:/{f=1;next} f&&/^[[:space:]]*tag:/{print $2;exit} f&&/^[^[:space:]]/{exit}' "$_chart_values" | tr -d "\"'")
    case "$_proxy_src" in
        *"/$_proxy_repo:$_proxy_tag") ;;
        *) die "OPENWEBUI_ENABLED=true needs the images.txt allow-list proxy pin ($_proxy_src) to match the chart's images.openwebuiProxy repository/tag ($_proxy_repo:$_proxy_tag); change both together" ;;
    esac
    if [ -n "${MANIFEST:-}" ]; then
        _packed_proxy=$(awk -F': ' '$1 == "openwebui_proxy" {print $2}' "$MANIFEST")
        [ -n "$_packed_proxy" ] || die "OPENWEBUI_ENABLED=true needs an openwebui_proxy entry in the packed MANIFEST: the bundle was packed without the allow-list proxy image; repack"
        [ "$_packed_proxy" = "$(pin_from_images_txt nginx-unprivileged)" ] || die "OPENWEBUI_ENABLED=true needs the packed MANIFEST openwebui_proxy pin to equal images.txt: wrong bundle for this checkout"
    fi
    unset _owui_src _chart_values _chart_repo _chart_tag _packed_ref _proxy_src _proxy_repo _proxy_tag _packed_proxy
}

# Namespace service CA (public) as the Route destinationCACertificate.
# $1 = output file. Empty or non-PEM content fails closed.
fetch_route_destination_ca() {
    $KC -n "$NAMESPACE" get configmap openshift-service-ca.crt \
        -o 'jsonpath={.data.service-ca\.crt}' > "$1" || die "cannot read namespace service CA (ConfigMap openshift-service-ca.crt)"
    grep -q -- '-----BEGIN CERTIFICATE-----' "$1" || die "namespace service CA (ConfigMap openshift-service-ca.crt key service-ca.crt) is empty or not a PEM certificate bundle"
}

# Pre-mutation Route inventory. $1 = enabled|disabled. Lists every Route in
# the namespace (read-only) and refuses a Route other than the chart-owned
# rag-agent one that backs the agent or Qdrant Services. Sets
# OWNED_ROUTE_PRESENT=1 when the owned Route already exists; when $2 supplies
# the service CA, also sets OWNED_ROUTE_INCOMPATIBLE for retirement. A deployer that
# cannot list Routes cannot prove the absence of a public path: fail closed.
# Issue #1074: rag-openwebui is always protected (only its own owned Route may
# back it). With OPENWEBUI_ENABLED=true and $3 = the service CA file, an owned
# rag-openwebui Route that differs from its contract sets
# OPENWEBUI_ROUTE_INCOMPATIBLE=1 for retirement before the release.
check_route_exposure() {
    OWNED_ROUTE_PRESENT=0
    OWNED_ROUTE_INCOMPATIBLE=0
    OPENWEBUI_ROUTE_INCOMPATIBLE=0
    [ "${AIRGAP_DRYRUN:-0}" != "1" ] || return 0
    _route_apis=$($KC api-resources -o name) || die "cannot discover the Route API"
    if ! printf '%s\n' "$_route_apis" | grep -qx 'routes.route.openshift.io'; then
        [ "$1" != enabled ] || die "AGENT_ROUTE=true but this cluster does not serve routes.route.openshift.io (OpenShift required)"
        [ "${OPENWEBUI_ENABLED:-false}" != "true" ] || die "OPENWEBUI_ENABLED=true but this cluster does not serve routes.route.openshift.io (OpenShift required)"
        return 0
    fi
    _route_json=$($KC -n "$NAMESPACE" get routes.route.openshift.io -o json) || die "cannot list Routes in namespace '$NAMESPACE'; without it the absence of an unauthenticated public path cannot be proven (grant namespace-scoped list on routes, not cluster-admin)"
    if [ "${OPENWEBUI_ENABLED:-false}" = "true" ] && [ -n "${3:-}" ]; then
        _route_owui="--openwebui=enabled:$3:${OPENWEBUI_HOST:-}"
    elif [ "${OPENWEBUI_ENABLED:-false}" = "true" ]; then
        _route_owui="--openwebui=enabled"
    else
        _route_owui="--openwebui=disabled"
    fi
    if [ "$1" = enabled ] && [ -n "${2:-}" ]; then
        _route_out=$(printf '%s' "$_route_json" | python3 -I scripts/airgap/check_route_exposure.py "$_route_owui" classify "$NAMESPACE" "$2" "$QDRANT_RELEASE" "${QDRANT_RELEASE}-headless" rag-feedback) || exit 1
    else
        _route_out=$(printf '%s' "$_route_json" | python3 -I scripts/airgap/check_route_exposure.py "$_route_owui" inventory "$NAMESPACE" "$1" "$QDRANT_RELEASE" "${QDRANT_RELEASE}-headless" rag-feedback) || exit 1
    fi
    case "$_route_out" in
        *owned-route-incompatible*) OWNED_ROUTE_PRESENT=1; OWNED_ROUTE_INCOMPATIBLE=1 ;;
        *owned-route-present*) OWNED_ROUTE_PRESENT=1 ;;
    esac
    case "$_route_out" in
        *openwebui-route-incompatible*) OPENWEBUI_ROUTE_INCOMPATIBLE=1 ;;
    esac
    unset _route_apis _route_json _route_out _route_owui
}

# After release, remove a readable owned OAuth-contract mismatch and fail.
# Unknown exposure/ownership fails without claiming verification or deleting
# an operator object. $1 = file holding the generated destination CA.
verify_agent_route() {
    [ "${AIRGAP_DRYRUN:-0}" != "1" ] || return 0
    _route_json=$($KC -n "$NAMESPACE" get route.route.openshift.io/rag-agent -o json) || die "Route rag-agent cannot be read after the release; exposure state is unknown and console exposure is NOT verified"
    printf '%s' "$_route_json" | python3 -I scripts/airgap/check_app_ownership.py "$NAMESPACE" ||
        die "Route rag-agent ownership is not established; cannot safely remove it and console exposure is NOT verified"
    if ! printf '%s' "$_route_json" | python3 -I scripts/airgap/check_route_exposure.py verify "$NAMESPACE" "$1"; then
        $KC -n "$NAMESPACE" delete route.route.openshift.io/rag-agent --ignore-not-found >/dev/null 2>&1 ||
            die "Route rag-agent is not the OAuth contract AND could not be deleted: run '$KC -n $NAMESPACE delete route rag-agent' now"
        die "Route rag-agent did not converge to the OAuth reencrypt contract; it was deleted so no unauthenticated console stays exposed. Fix the cause and re-run airgap:deploy"
    fi
    unset _route_json
    echo "==> Route rag-agent verified: Service rag-agent port oauth, reencrypt, HTTP redirected, destination CA matches"
}

# Issue #1074: after the release, the live rag-openwebui Route must be its
# reencrypt contract on OPENWEBUI_HOST. A readable owned mismatch is deleted
# and fails; unknown state fails without claiming verification.
verify_openwebui_route() {
    [ "${AIRGAP_DRYRUN:-0}" != "1" ] || return 0
    _route_json=$($KC -n "$NAMESPACE" get route.route.openshift.io/rag-openwebui -o json) || die "Route rag-openwebui cannot be read after the release; front-end exposure is NOT verified"
    printf '%s' "$_route_json" | python3 -I scripts/airgap/check_app_ownership.py "$NAMESPACE" ||
        die "Route rag-openwebui ownership is not established; cannot safely remove it and front-end exposure is NOT verified"
    if ! printf '%s' "$_route_json" | python3 -I scripts/airgap/check_route_exposure.py verify-openwebui "$NAMESPACE" "$1" "${OPENWEBUI_HOST:-}"; then
        $KC -n "$NAMESPACE" delete route.route.openshift.io/rag-openwebui --ignore-not-found >/dev/null 2>&1 ||
            die "Route rag-openwebui is not its contract AND could not be deleted: run '$KC -n $NAMESPACE delete route rag-openwebui' now"
        die "Route rag-openwebui did not converge to its reencrypt contract; it was deleted. Fix the cause and re-run airgap:deploy"
    fi
    unset _route_json
    echo "==> Route rag-openwebui verified: Service rag-openwebui port https, reencrypt, HTTP redirected, host and destination CA match"
}

# The rag-openwebui pod mounts the Pipe, the shared prompts and their
# installers from the rag-openwebui-pipe ConfigMap and does not roll when that
# ConfigMap changes. After an upgrade the kubelet keeps serving the previous
# release's files until its next sync (51 s in the 2026-11-15 rehearsal), so
# wait until every mounted file the deploy installs from hashes to this
# release's file before running any installer: the installers are among them
# (#1252). The kubelet swaps the whole projection at once, so a release that
# changes only prompts.json is waited for too (#1259 review B1).
# $1 = repository docs Pipe sha256.
wait_openwebui_pipe_mount() {
    _want=$1
    for _f in charts/mainframe-rag/files/openwebui/provision_pipe.py \
              charts/mainframe-rag/files/openwebui/prompts.json \
              charts/mainframe-rag/files/openwebui/provision_prompts.py; do
        _h=$(sha256sum "$_f" | awk '{print $1}')
        [ "${#_h}" -eq 64 ] || die "cannot hash the repository file $_f"
        _want="$_want
$_h"
    done
    _wait=${AIRGAP_TEST_PIPE_MOUNT_WAIT_S:-180}  # test-only overrides
    _poll=${AIRGAP_TEST_PIPE_MOUNT_POLL_S:-3}
    case "$_wait$_poll" in *[!0-9]*|'') die "pipe mount wait overrides must be whole seconds" ;; esac
    [ "$_poll" -ge 1 ] || _poll=1
    _hash_py='import hashlib, sys
for name in ("docs_pipe.py", "provision_pipe.py", "prompts.json", "provision_prompts.py"):
    try:
        with open(sys.argv[1] + "/" + name, "rb") as f:
            print("mfr-pipe-sha", hashlib.sha256(f.read()).hexdigest())
    except OSError:
        print("mfr-pipe-sha unreadable")'
    _start=$(date +%s)
    _said=""
    _read=""
    _err=""
    while :; do
        # One capture of both streams: the hashes are the tagged lines, so a
        # client warning on stderr cannot spoil a successful read. A failed
        # exec keeps its output: kubectl's error (the command carries no key).
        if _out=$($KC -n "$NAMESPACE" exec deploy/rag-openwebui -c openwebui -- \
            python3 -I -c "$_hash_py" /opt/mainframe-rag/openwebui 2>&1); then
            _read=1
            _seen=$(printf '%s\n' "$_out" | sed -n 's/^mfr-pipe-sha //p')
        else
            _err=$(printf '%s\n' "$_out" | tail -n 3 | tr '\n' ' ')
            _seen=""
        fi
        [ "$_seen" != "$_want" ] || break
        _waited=$(( $(date +%s) - _start ))
        if [ "$_waited" -ge "$_wait" ]; then
            [ -n "$_read" ] ||
                die "the docs Pipe files could not be read in the Open WebUI pod within $_wait s; nothing was installed. Fix what kubectl reports, then re-run airgap:deploy. kubectl: ${_err:-no output}"
            die "the Open WebUI pod still mounts docs Pipe or shared-prompt files that differ from this release after $_wait s; nothing was installed. Wait a minute, then re-run airgap:deploy"
        fi
        [ -n "$_said" ] || { echo "==> waiting for the Open WebUI pod to see the new docs Pipe (ConfigMap mounts refresh about once a minute; up to $_wait s)"; _said=1; }
        sleep "$_poll"
    done
    unset _f _h _want _wait _poll _hash_py _start _said _seen _waited _read _err _out
}

# Issue #1074 (ADR-0007 V2): install the repository docs Pipe through the
# hash-checked installer inside the Open WebUI pod. The admin API key comes
# from the operator Secret (optional key admin-api-key) and reaches the pod on
# stdin only. Without the key the first admin has not been set up yet: say so
# and leave the front end without its model (no silent success).
provision_openwebui_pipe() {
    [ "${AIRGAP_DRYRUN:-0}" != "1" ] || { echo "[dryrun] docs Pipe would be installed into Open WebUI"; return 0; }
    _pipe_sha=$(sha256sum charts/mainframe-rag/files/openwebui/docs_pipe.py | awk '{print $1}') ||
        die "cannot hash the repository docs Pipe"
    _key_b64=$($KC -n "$NAMESPACE" get secret "$OPENWEBUI_SECRET" -o "jsonpath={.data['admin-api-key']}" 2>/dev/null) || _key_b64=""
    if [ -z "$_key_b64" ]; then
        echo "==> Notice: docs Pipe NOT installed: Secret $OPENWEBUI_SECRET has no admin-api-key yet. Sign in once as an IdP admin (OPENWEBUI_OIDC_ADMIN_ROLES), create an API key, add it to the Secret as admin-api-key and re-run airgap:deploy (docs/deploy.md). Until then Open WebUI offers no model."
        unset _pipe_sha _key_b64
        return 0
    fi
    wait_openwebui_pipe_mount "$_pipe_sha"
    printf '%s' "$_key_b64" | base64 -d 2>/dev/null |
        $KC -n "$NAMESPACE" exec -i deploy/rag-openwebui -c openwebui -- \
            python3 /opt/mainframe-rag/openwebui/provision_pipe.py "$_pipe_sha" ||
        die "docs Pipe was not installed into Open WebUI (see the installer refusal above); the front end has no verified model"
    unset _pipe_sha _key_b64
}

# Issue #1255: converge Open WebUI's shared prompt templates (the chat `/`
# commands) to the repository file through the hash-checked installer inside the
# pod, after the Pipe. Same admin key, on stdin only. The installer and
# prompts.json ride ConfigMap rag-openwebui-pipe, whose mount can trail the
# release (#1252): provision_openwebui_pipe has already waited for this
# release's projection of both (wait_openwebui_pipe_mount). The installer
# still refuses a mounted copy that is not this release's, and an absent one
# fails the exec; either way nothing is changed and a re-run converges.
provision_openwebui_prompts() {
    [ "${AIRGAP_DRYRUN:-0}" != "1" ] || { echo "[dryrun] shared prompts would be converged in Open WebUI"; return 0; }
    _prompts_sha=$(sha256sum charts/mainframe-rag/files/openwebui/prompts.json | awk '{print $1}') ||
        die "cannot hash the repository shared prompts"
    _prompts_inst_sha=$(sha256sum charts/mainframe-rag/files/openwebui/provision_prompts.py | awk '{print $1}') ||
        die "cannot hash the repository shared-prompt installer"
    _key_b64=$($KC -n "$NAMESPACE" get secret "$OPENWEBUI_SECRET" -o "jsonpath={.data['admin-api-key']}" 2>/dev/null) || _key_b64=""
    if [ -z "$_key_b64" ]; then
        echo "==> Notice: shared prompts NOT provisioned: Secret $OPENWEBUI_SECRET has no admin-api-key yet (see the docs Pipe notice above)."
        unset _prompts_sha _prompts_inst_sha _key_b64
        return 0
    fi
    printf '%s' "$_key_b64" | base64 -d 2>/dev/null |
        $KC -n "$NAMESPACE" exec -i deploy/rag-openwebui -c openwebui -- \
            python3 /opt/mainframe-rag/openwebui/provision_prompts.py "$_prompts_sha" "$_prompts_inst_sha" ||
        die "shared prompts were not provisioned in Open WebUI (see the installer refusal above; a mounted file that trails the release clears within a minute): re-run airgap:deploy"
    unset _prompts_sha _prompts_inst_sha _key_b64
}

# --- Issue #1301: the read-only release preflight ----------------------------
# airgap:deploy runs these functions before its first cluster change, and
# airgap:validate runs the same ones, so validate refuses what deploy's
# preflight refuses, with the same message. They read the workspace and the
# cluster and write files only under the work directory they are given:
# deploy passes dist (its release evidence and later inputs), validate a
# temporary directory it removes on exit. tests/test_airgap_validate_sh.py
# derives deploy's preflight from deploy.sh and fails on a check validate
# does not reach.

require_qdrant_values_file() {
    [ -f charts/qdrant-openshift.values.yaml ] && [ -r charts/qdrant-openshift.values.yaml ] ||
        die "required Qdrant values file is missing or unreadable: charts/qdrant-openshift.values.yaml"
}

# The full 40-hex form is refused by map_values.py, the owner of the render
# inputs (preflight_render), with its own fixed text.
require_image_sha() {
    case "$IMAGE_SHA" in
        ""|HEAD) die "IMAGE_SHA must be the packed git SHA (see dist/MANIFEST.txt)" ;;
    esac
}

# Exactly one vendored Qdrant chart (issue #272): never pick one of several.
# Sets CHART.
select_qdrant_chart() {
    CHART=""
    _chart_count=0
    for _c in charts/qdrant-*.tgz; do
        [ -f "$_c" ] || continue
        CHART=$_c
        _chart_count=$((_chart_count + 1))
    done
    [ "$_chart_count" -eq 1 ] || die "exactly one vendored Qdrant chart is required (charts/qdrant-*.tgz); found $_chart_count"
    # A packed MANIFEST binds the chart bytes: the same release gate as the SHA
    # checks (skipped in dry-run, which mutates nothing).
    if [ -n "${MANIFEST:-}" ] && [ "${AIRGAP_DRYRUN:-0}" != "1" ]; then
        _chart_packed=$(awk '/^chart_sha256: /{print $2}' "$MANIFEST")
        [ -n "$_chart_packed" ] || die "packed MANIFEST ($MANIFEST) has no chart_sha256 — cannot verify the vendored Qdrant chart"
        _chart_actual=$(sha256sum "$CHART" | awk '{print $1}')
        [ "$_chart_actual" = "$_chart_packed" ] || die "vendored Qdrant chart $CHART does not match the packed MANIFEST chart_sha256 — wrong or altered chart for this sneakernet bundle"
        echo "==> Qdrant chart $CHART verified against packed MANIFEST"
    else
        echo "==> Notice: Qdrant chart $CHART is not release-verified (dry-run or no packed MANIFEST)"
    fi
    unset _c _chart_count _chart_packed _chart_actual
}

# The Qdrant release inputs every later step reads, defaulted and validated
# before any cluster change. Sets SNAPSHOT_STORAGE_CLASS, QDRANT_TAG,
# QDRANT_STORAGE_SIZE and QDRANT_EXTRA_VALUES.
resolve_qdrant_release_inputs() {
    SNAPSHOT_STORAGE_CLASS=${SNAPSHOT_STORAGE_CLASS:-$STORAGE_CLASS}
    # Chart appends "-unprivileged" to the tag when useUnprivilegedImage=true;
    # values.yaml pins v1.19.2 — set it explicitly so it always matches load.sh.
    # Strip a "-unprivileged" suffix from the pin: the chart re-adds it itself.
    QDRANT_TAG=${QDRANT_TAG:-$(echo "${QDRANT_IMAGE:-docker.io/qdrant/qdrant:v1.19.2-unprivileged}" | sed "s/.*://; s/-unprivileged\$//")}
    validate_helm_inputs
    # CI-rehearsal knobs (never set in the air gap): shrink PVCs / resources for
    # the lab run WITHOUT touching the prod values in git. Empty = git values.
    QDRANT_STORAGE_SIZE=${QDRANT_STORAGE_SIZE:-}
    QDRANT_EXTRA_VALUES=${QDRANT_EXTRA_VALUES:-}
}

# Cluster inputs read before the render: the gateway CA, the Splunk gateway
# and z/OS bridge Secrets, the console cookie Secret, and the namespace
# service CA (the destination CA of both reencrypt Routes, console and Open
# WebUI), saved as $1/namespace-service-ca.crt for the render.
preflight_cluster_inputs() {
    check_gateway_ca
    # Splunk gateway Secrets (#1077): key presence and the bearer secret's shape,
    # read-only and before the render (a missing key would otherwise surface as
    # CreateContainerConfigError after the release).
    require_splunk_gateway_secrets
    # z/OS bridge Secret (#1294): key presence and the bearer's shape, read-only
    # and before the render.
    require_zos_read_secrets
    mkdir -p "$1"
    if [ "$AGENT_ROUTE" = "true" ] && [ "${AIRGAP_DRYRUN:-0}" != "1" ]; then
        require_oauth_cookie_secret
    fi
    if { [ "$AGENT_ROUTE" = "true" ] || [ "$OPENWEBUI_ENABLED" = "true" ]; } && [ "${AIRGAP_DRYRUN:-0}" != "1" ]; then
        ROUTE_DESTINATION_CA_FILE=$1/namespace-service-ca.crt
        fetch_route_destination_ca "$ROUTE_DESTINATION_CA_FILE"
    fi
}

# The application release values (map_values.py owns their refusals: IMAGE_SHA,
# OPENWEBUI_IDP_CA_FILE, the Open WebUI, Splunk and z/OS selections), helm
# lint, and the render checks. Writes $1/mainframe-rag-release-values.yaml,
# $1/app-helm-render/ and $1/agent-rendered.yaml.
preflight_render() {
    map_app_values --out "$1/mainframe-rag-release-values.yaml" --without-ingest-job
    helm lint charts/mainframe-rag -f "$1/mainframe-rag-release-values.yaml"
    # Clear only this stage's generated render directory; disabled templates
    # must not leave stale evidence from an earlier invocation.
    rm -rf "$1/app-helm-render"
    helm template mainframe-rag charts/mainframe-rag -f "$1/mainframe-rag-release-values.yaml" \
        --namespace "$NAMESPACE" --output-dir "$1/app-helm-render"
    cat "$1"/app-helm-render/mainframe-rag/templates/*.yaml > "$1/agent-rendered.yaml"
    fail_on_placeholders "$1/agent-rendered.yaml" agent
    check_agent_qdrant_key "$1/agent-rendered.yaml" agent
}

# Operator-created OpenObserve credentials (ADR-0006, #956), checked before any
# mutation. Only presence of keys is read; values are never printed.
require_openobserve_credentials() {
    [ "$OTEL_BUNDLED" = "1" ] && [ "${AIRGAP_DRYRUN:-0}" != "1" ] || return 0
    for _oo_key in root-user-email root-user-password otlp-headers metrics-auth; do
        _oo_present=$($KC -n "$NAMESPACE" get secret openobserve-credentials \
            -o "go-template={{if index .data \"$_oo_key\"}}present{{end}}" 2>/dev/null) || _oo_present=""
        [ "$_oo_present" = present ] ||
            die "E_OPENOBSERVE_CREDENTIALS: Secret openobserve-credentials must exist with non-empty keys root-user-email, root-user-password, otlp-headers and metrics-auth"
    done
    # OpenObserve v1.1.2 panics at startup on a weak root password (8-128
    # characters with a lowercase, an uppercase, a digit and a special
    # character), which would crash-loop the rollout. The value stays in a shell
    # variable and reaches the checks on stdin, never argv or output.
    _oo_pw=$(_read_oo_secret_key root-user-password) || _oo_pw=""
    # Characters, not bytes (dash counts bytes in ${#var}): drop UTF-8
    # continuation bytes, locale-independent.
    _oo_len=$(printf '%s' "$_oo_pw" | LC_ALL=C tr -d '\200-\277' | wc -c)
    _oo_len=$((_oo_len + 0))
    if [ "$_oo_len" -lt 8 ] || [ "$_oo_len" -gt 128 ] ||
        ! printf '%s' "$_oo_pw" | LC_ALL=C grep -q '[a-z]' ||
        ! printf '%s' "$_oo_pw" | LC_ALL=C grep -q '[A-Z]' ||
        ! printf '%s' "$_oo_pw" | LC_ALL=C grep -q '[0-9]' ||
        ! printf '%s' "$_oo_pw" | LC_ALL=C grep -q '[^A-Za-z0-9]'; then
        unset _oo_pw _oo_len
        die "E_OPENOBSERVE_WEAK_PASSWORD: Secret openobserve-credentials key root-user-password must be 8-128 characters with a lowercase letter, an uppercase letter, a digit and a special character"
    fi
    unset _oo_pw _oo_len _oo_key _oo_present
}

# Issue #1070 R2 (read-only, before any change): a StatefulSet's volume claim
# templates are immutable, so the sizes this run would render must equal the
# existing StatefulSet's. Writes $1/qdrant-size-probe.yaml and
# $1/qdrant-live-statefulset.json.
check_qdrant_volume_sizes() {
    [ "${AIRGAP_DRYRUN:-0}" != "1" ] || return 0
    _qv_dir=$1
    set -- -n "$NAMESPACE" -f charts/qdrant-openshift.values.yaml
    if [ -n "$QDRANT_STORAGE_SIZE" ]; then
        set -- "$@" --set-string "persistence.size=$QDRANT_STORAGE_SIZE" \
            --set-string "snapshotPersistence.size=$QDRANT_STORAGE_SIZE"
    fi
    for _assignment in $(python3 scripts/airgap/model_config.py --qdrant-sizing); do
        set -- "$@" --set-string "$_assignment"
    done
    [ -z "$QDRANT_EXTRA_VALUES" ] || set -- "$@" -f "$QDRANT_EXTRA_VALUES"
    helm template "$QDRANT_RELEASE" "$CHART" "$@" > "$_qv_dir/qdrant-size-probe.yaml" ||
        die "cannot render the Qdrant release for the volume size check"
    # The StatefulSet's name comes from the render (the chart's fullname logic).
    _sts=$(python3 scripts/airgap/check_qdrant_volumes.py --name < "$_qv_dir/qdrant-size-probe.yaml") ||
        die "cannot determine the Qdrant StatefulSet name from the render"
    _live=$($KC -n "$NAMESPACE" get statefulset "$_sts" -o json --ignore-not-found) ||
        die "cannot read the existing Qdrant StatefulSet"
    if [ -z "$_live" ]; then
        # No StatefulSet is fine only on a fresh install: an existing Helm release
        # without it must never pass silently.
        _rel=$($KC -n "$NAMESPACE" get secret -l "owner=helm,name=$QDRANT_RELEASE" -o name) ||
            die "cannot check for an existing Qdrant release"
        [ -z "$_rel" ] || die "the Qdrant release exists but its StatefulSet was not found; refusing to guess its volume sizes"
    fi
    printf '%s' "$_live" > "$_qv_dir/qdrant-live-statefulset.json"
    python3 scripts/airgap/check_qdrant_volumes.py "$_qv_dir/qdrant-live-statefulset.json" < "$_qv_dir/qdrant-size-probe.yaml" ||
        die "requested Qdrant volume sizes differ from the existing StatefulSet"
    unset _live _assignment _sts _rel _qv_dir
}

# Cluster state read after the render: the Secret keys the release references,
# the OpenObserve credentials, ownership of every object the render lists and
# of the disabled legacy inventory, Route exposure, the CI-rehearsal Qdrant
# overlay, the stored Qdrant layout and the Qdrant volume sizes. Reads
# $1/agent-rendered.yaml; writes $1/app-*.json (deploy deletes what
# $1/app-disabled-cleanup.json lists only after its rollouts succeed).
preflight_cluster_state() {
    _pf_dir=$1
    require_gateway_secret_keys llm-api-key embed-api-key rerank-api-key
    require_openobserve_credentials
    require_secret_keys "${PULL_SECRET:-}" .dockerconfigjson
    # Operator-created, never rendered: the bearer token both the service and the
    # agent read. Checked before any mutation (a missing key would otherwise show
    # as CreateContainerConfigError after the release).
    [ "$FEEDBACK_ENABLED" != "true" ] || require_secret_keys "$FEEDBACK_SECRET" service-token
    # Open WebUI (#1074): the session-signing key and the OIDC client secret are
    # operator-created; presence only, values never read here.
    [ "$OPENWEBUI_ENABLED" != "true" ] || require_secret_keys "$OPENWEBUI_SECRET" webui-secret-key oidc-client-secret
    # Only first-party objects listed by this render may be adopted. Never take
    # resources belonging to a different release/controller. All deployments
    # in the owned namespace must be serialized by the operator.
    if [ "${AIRGAP_DRYRUN:-0}" != "1" ]; then
        $KC -n "$NAMESPACE" get -f "$_pf_dir/agent-rendered.yaml" --ignore-not-found -o json > "$_pf_dir/app-existing.json"
        python3 scripts/airgap/check_app_ownership.py "$NAMESPACE" < "$_pf_dir/app-existing.json"

        # Objects omitted from the first Helm release never enter its history.
        # Discover supported optional APIs, then inspect only the fixed legacy
        # inventory selected for removal. Failed discovery/reads stop deployment.
        _app_apis=$($KC api-resources -o name) || die "cannot discover optional application APIs"
        set --
        # Jaeger is retired (ADR-0006, #956): a leftover from an earlier release is
        # removed through the validated cleanup inventory (PVCs are never members).
        set -- "$@" deployment.apps/jaeger service/jaeger configmap/jaeger-config
        if [ "$AGENT_ROUTE" != "true" ]; then
            set -- "$@" serviceaccount/rag-agent
            if printf '%s\n' "$_app_apis" | grep -qx 'routes.route.openshift.io'; then
                set -- "$@" route.route.openshift.io/rag-agent
            fi
        fi
        if [ "$#" -gt 0 ]; then
            $KC -n "$NAMESPACE" get "$@" --ignore-not-found -o json > "$_pf_dir/app-disabled-existing.json"
        else
            printf '%s\n' '{"apiVersion":"v1","kind":"List","items":[]}' > "$_pf_dir/app-disabled-existing.json"
        fi
        # Issue #680: OpenShift's namespace admin role has no monitoring.coreos.com
        # rights, so read the ServiceMonitor alone. A Forbidden read is a notice:
        # the object is metrics-only (never an exposure path, unlike the Route) and
        # this identity could not remove one anyway. Any other failure still stops.
        # The client's text is not echoed (it can carry identities).
        if [ "$SERVICEMONITOR_DEPLOY" != "1" ] &&
            printf '%s\n' "$_app_apis" | grep -qx 'servicemonitors.monitoring.coreos.com'; then
            if _sm_err=$($KC -n "$NAMESPACE" get servicemonitor.monitoring.coreos.com/rag-agent \
                --ignore-not-found -o json 2>&1 >"$_pf_dir/app-disabled-servicemonitor.json"); then
                python3 - "$_pf_dir/app-disabled-existing.json" "$_pf_dir/app-disabled-servicemonitor.json" \
                    > "$_pf_dir/app-disabled-merged.json" <<'PY' || die "cannot merge disabled application resources"
import json, sys
items = []
for path in sys.argv[1:]:
    with open(path) as f:
        raw = f.read()
    if raw.strip():
        doc = json.loads(raw)
        items += doc.get('items', []) if doc.get('kind') == 'List' else [doc]
json.dump({'apiVersion': 'v1', 'kind': 'List', 'items': items}, sys.stdout)
PY
                mv "$_pf_dir/app-disabled-merged.json" "$_pf_dir/app-disabled-existing.json"
            else
                case "$_sm_err" in
                    *"(Forbidden)"*)
                        echo "==> Notice: this identity may not read ServiceMonitors (Forbidden); a leftover ServiceMonitor rag-agent from an earlier metrics-enabled release is NOT checked or removed. Remove it with a monitoring-capable identity if one exists." ;;
                    *) die "cannot read disabled ServiceMonitor rag-agent (unexpected client error)" ;;
                esac
            fi
            unset _sm_err
        fi
        python3 scripts/airgap/check_app_ownership.py "$NAMESPACE" --disabled \
            < "$_pf_dir/app-disabled-existing.json" > "$_pf_dir/app-disabled-cleanup.json"

        # Issue #373: no Route other than the OAuth-protected rag-agent Route may
        # reach the unauthenticated agent HTTP port or Qdrant, whatever the
        # AGENT_ROUTE selection. Refused here, before any mutation.
        # #1074: rag-openwebui is protected the same way; only its own Route may
        # back it, and with the front end on an incompatible owned Route is retired.
        if [ "$AGENT_ROUTE" = "true" ]; then
            check_route_exposure enabled "$ROUTE_DESTINATION_CA_FILE" "${ROUTE_DESTINATION_CA_FILE:-}"
        else
            check_route_exposure disabled "" "${ROUTE_DESTINATION_CA_FILE:-}"
        fi
        unset _app_apis
    fi

    if [ -n "$QDRANT_EXTRA_VALUES" ]; then
        require_ci_rehearsal QDRANT_EXTRA_VALUES "$QDRANT_SIZING_KEYS"
        [ -f "$QDRANT_EXTRA_VALUES" ] || die "QDRANT_EXTRA_VALUES file not found: $QDRANT_EXTRA_VALUES"
    fi

    # Issue #1070 (R1): the stored Qdrant layout must be one this release can
    # serve, read before the first cluster change (namespace, Route deletes,
    # both helm upgrades). A d53595e plain collection refuses here with the
    # maintenance-window steps instead of failing at the agent rollout after
    # Qdrant and the application were already upgraded.
    check_stored_layout

    # Kept separate from the layout preflight above.
    check_qdrant_volume_sizes "$_pf_dir"
    unset _pf_dir
}
