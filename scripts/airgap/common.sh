#!/bin/sh
# Shared plumbing sourced by scripts/airgap/*.sh (POSIX sh, set -eu): loads the
# operator env file, resolves defaults and fails closed on the product's hard rules.

set -eu

REPO_ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
cd "$REPO_ROOT"

# Explicit (non-empty) environment beats the env file: snapshot operator keys,
# source the file, restore. Empty counts as unset, matching ${VAR:-default}.
OPERATOR_ENV_KEYS="AGENT_CPU_LIMIT AGENT_CPU_REQUEST AGENT_MEMORY_LIMIT AGENT_MEMORY_REQUEST AGENT_NETWORK_POLICY AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES AIRGAP_APP_REGISTRY AIRGAP_BUNDLE_DIR AIRGAP_DRYRUN AIRGAP_ENV AIRGAP_TASK_ARCHIVE AIRGAP_WORKSPACE ANSWER_CODING_MODE_ENABLED ANSWER_CURRENCY_LINE_ENABLED ANSWER_EXPAND_BUDGET ANSWER_EXPAND_ENABLED ANSWER_EXPAND_PER_HIT ANSWER_HIT_LIMIT ANSWER_SELECT_CANDIDATES ANSWER_SELECT_ENABLED ANSWER_SELECT_TIMEOUT_S ANSWER_SPL_MODE_ENABLED ANSWER_WINDOW_BUDGET ANSWER_WINDOW_ENABLED ANSWER_WINDOW_HITS ANSWER_WINDOW_PER_SIDE CHAT_CONDENSE_ENABLED CHAT_FOLLOWUP_ANCHOR_ENABLED CHAT_IMAGES_ENABLED CHAT_IMAGE_MAX_BYTES CHAT_IMAGE_MAX_COUNT CHAT_IMAGE_MAX_PIXELS CHAT_MAX_PRIOR_TURN_CHARS CHAT_MAX_TURNS CHAT_STREAM_PROGRESS_ENABLED CONTEXTUAL_EMBED_ENABLED CONTEXT_LLM_BASE_URL CONTEXT_LLM_MODEL CORPUS_PVC DENSE_DIM DENSE_QUANTIZATION EMBED_BASE_URL EMBED_MAX_INPUT_CHARS EMBED_MODE EMBED_MODEL EMBED_MODEL_REVISION EMBED_REQUEST_MAX_CHARS EMBED_REQUEST_MAX_INPUTS EMBED_REQUEST_STREAMS EMBED_TIMEOUT_S FEEDBACK_ENABLED FEEDBACK_RETENTION_DAYS FEEDBACK_SECRET FEEDBACK_STORAGE_SIZE GATEWAY_API_KEY_SECRET GATEWAY_API_KEY_SECRET_KEY GATEWAY_BASE_URL GATEWAY_CA_CONFIGMAP GATEWAY_PROBE_MAX_TOKENS GHCR_OWNER GITLAB_GATEWAY_APPROVED_ROLES GITLAB_GATEWAY_AUTH_MODE GITLAB_GATEWAY_CA_FILE GITLAB_GATEWAY_CONFIG_FILE GITLAB_GATEWAY_CPU_LIMIT GITLAB_GATEWAY_CPU_REQUEST GITLAB_GATEWAY_EGRESS_CIDRS GITLAB_GATEWAY_EGRESS_PORT GITLAB_GATEWAY_ENABLED GITLAB_GATEWAY_IDP_EGRESS_CIDRS GITLAB_GATEWAY_IDP_EGRESS_PORT GITLAB_GATEWAY_MEMORY_LIMIT GITLAB_GATEWAY_MEMORY_REQUEST GITLAB_GATEWAY_SECRET HTTP_CONNECT_RETRIES IDENTIFIER_LOOKUPS_BUDGET_S IDENTIFIER_LOOKUPS_CONCURRENCY IDENTIFIER_LOOKUPS_ENABLED IDENTIFIER_LOOKUPS_MAX IDENTIFIER_LOOKUPS_PACKED_EXCERPTS IMAGE_SHA INGEST_ALIAS_PUBLISH INGEST_AUTHORIZE_FROM_CATALOG INGEST_CPU_LIMIT INGEST_CPU_REQUEST INGEST_DENSE_REUSE INGEST_EXTRA_PATCH INGEST_HOLD_BEFORE_SWITCH INGEST_MAX_TEXT_BYTES INGEST_MAX_TEXT_LINE_CHARS INGEST_MEMORY_LIMIT INGEST_MEMORY_REQUEST INGEST_REINGEST INGEST_RETIRE_DOCS INGEST_TEXT_MD_ENABLED INGEST_TEXT_PHRASE_INDEX_ENABLED INGEST_TEXT_TXT_ENABLED INGEST_TIMEOUT INGEST_WORKERS INGEST_WORK_SIZE INSECURE_REGISTRY INTERNAL_REGISTRY KC LLM_BASE_URL LLM_EFFORT_TRANSPORT LLM_EXTRA_BODY LLM_IMAGE_TOKEN_RESERVE LLM_MAX_MODEL_LEN LLM_MODEL_REASONING LLM_REASONING_EFFORTS LLM_REASONING_EFFORT_COMPLEX LLM_REASONING_EFFORT_SIMPLE LLM_RESERVED_OUTPUT_TOKENS LLM_STREAM LLM_THINKING_RESERVE_TOKENS_COMPLEX LLM_THINKING_RESERVE_TOKENS_SIMPLE LLM_TOKEN_COUNT_SOURCE METRICS_ENABLED NAMESPACE NAME_SWEEP_ENABLED NAME_SWEEP_MAX_CHUNKS NAME_SWEEP_MAX_PAGES NAME_SWEEP_TIMEOUT_S OPENOBSERVE_RUN_AS_ID OPENWEBUI_ENABLED OPENWEBUI_HOST OPENWEBUI_IDP_CA_FILE OPENWEBUI_IDP_EGRESS_CIDRS OPENWEBUI_IDP_EGRESS_PORT OPENWEBUI_OIDC_ADMIN_ROLES OPENWEBUI_OIDC_ALLOWED_ROLES OPENWEBUI_OIDC_CLIENT_ID OPENWEBUI_OIDC_EMAIL_CLAIM OPENWEBUI_OIDC_GROUP_CLAIM OPENWEBUI_OIDC_PROVIDER_URL OPENWEBUI_OIDC_ROLES_CLAIM OPENWEBUI_OIDC_SCOPES OPENWEBUI_OIDC_USERNAME_CLAIM OPENWEBUI_RATINGS_ENABLED OPENWEBUI_RETENTION_DAYS OPENWEBUI_SECRET OPENWEBUI_STORAGE_SIZE OTEL_DEPLOYMENT_ENVIRONMENT OTEL_EXPORTER_OTLP_ENDPOINT OTEL_SERVICE_NAME PULL_SECRET QDRANT_CPU_LIMIT QDRANT_CPU_REQUEST QDRANT_DATA_SIZE QDRANT_EXTRA_VALUES QDRANT_IMAGE QDRANT_INGEST_TIMEOUT_S QDRANT_MEMORY_LIMIT QDRANT_MEMORY_REQUEST QDRANT_PEER_URLS QDRANT_RELEASE QDRANT_REPLICATION_FACTOR QDRANT_SHARD_NUMBER QDRANT_SNAPSHOT_SIZE QDRANT_STORAGE_SIZE QDRANT_TAG QDRANT_WRITE_CONSISTENCY_FACTOR QUERY QUERY_HEBREW_MARKERS_ENABLED QUERY_HEBREW_PREFIXES QUERY_HEBREW_PREFIX_VARIANTS_ENABLED QUERY_HEBREW_TRAP_SCREEN_ENABLED QUERY_HEBREW_VARIANT_MAX_TERMS READ_WHOLE_BUDGET_S READ_WHOLE_COMPANIONS READ_WHOLE_ENABLED READ_WHOLE_LIBRARIES READ_WHOLE_MAX_CHUNKS READ_WHOLE_MAX_DOCUMENTS READ_WHOLE_PAGE_SIZE READ_WHOLE_TOKEN_BUDGET REQUEST_BODY_BUDGET_BYTES REQUEST_DEADLINE_S REQUEST_MAX_BODY_BYTES REQUEST_MAX_CONCURRENT REQUEST_QUEUE_MAX REQUEST_QUEUE_WAIT_S RERANK_BASE_URL RERANK_ENABLED RERANK_ENDPOINT_ORDER RERANK_MODEL RESEARCH_MAX_PACKED_EXCERPTS RESEARCH_MAX_ROUNDS RESEARCH_MAX_SEARCHES RESEARCH_MODE_ENABLED RESEARCH_PLAN_EXCERPT_CHARS RESEARCH_PLAN_MAX_EXCERPTS RESEARCH_PLAN_MAX_TOKENS RESEARCH_SELECT_ENABLED RESEARCH_STAGE_BUDGET_S RETRIEVE_MAX_CHUNKS_PER_DOC RETRIEVE_NAME_PHRASE_ENABLED RETRIEVE_NAME_PHRASE_TIMEOUT_MS ROUTE_TIMEOUT_S SERVICEMONITOR_ENABLED SITE_EVAL_ARMS SITE_EVAL_CONCURRENCY SITE_EVAL_ENABLED SITE_EVAL_MAX_CALLS SITE_EVAL_PAUSE_S SITE_EVAL_ROWS SITE_EVAL_START SITE_EVAL_STOP_AFTER_FAILURES SITE_EVAL_WINDOW_MINUTES SKOPEO_ARGS SNAPSHOT_STORAGE_CLASS SNEAKERNET_GAP_TRUSTED_PUB SNEAKERNET_KEY_TRUSTED SNEAKERNET_SIGNING_KEY SNEAKERNET_TRUSTED_PUB SPLUNK_EGRESS_CIDRS SPLUNK_EGRESS_PORT SPLUNK_GATEWAY_APPROVED_ROLES SPLUNK_GATEWAY_AUTH_MODE SPLUNK_GATEWAY_CA_FILE SPLUNK_GATEWAY_CONFIG_FILE SPLUNK_GATEWAY_CPU_LIMIT SPLUNK_GATEWAY_CPU_REQUEST SPLUNK_GATEWAY_ENABLED SPLUNK_GATEWAY_IDP_EGRESS_CIDRS SPLUNK_GATEWAY_IDP_EGRESS_PORT SPLUNK_GATEWAY_MEMORY_LIMIT SPLUNK_GATEWAY_MEMORY_REQUEST SPLUNK_GATEWAY_SECRET STATE_OF_PLAY_ENABLED STATE_OF_PLAY_MAX_TOKENS STATE_OF_PLAY_ZOS_STRIP_ENABLED STORAGE_CLASS TEAM_MODEL_EGRESS_CIDRS TEAM_MODEL_EGRESS_PORT TEAM_TOOLS_GROUP_ID TOOL_RESEARCH_ANSWER_RESERVE_S TOOL_RESEARCH_AUDIT_SECRET TOOL_RESEARCH_AUDIT_SECRET_KEY TOOL_RESEARCH_DEADLINE_S TOOL_RESEARCH_ENABLED TOOL_RESEARCH_GITLAB_SECRET TOOL_RESEARCH_GITLAB_TIMEOUT_S TOOL_RESEARCH_MAX_GITLAB_CALLS TOOL_RESEARCH_MAX_SEARCHES TOOL_RESEARCH_MAX_SPLUNK_CALLS TOOL_RESEARCH_MAX_STEPS TOOL_RESEARCH_MAX_ZOS_CALLS TOOL_RESEARCH_PIPE_SECRET TOOL_RESEARCH_PLAN_MAX_TOKENS TOOL_RESEARCH_SPLUNK_PACED_CHECK TOOL_RESEARCH_SPLUNK_SECRET TOOL_RESEARCH_SPLUNK_SMF14_15 TOOL_RESEARCH_SPLUNK_SMF30 TOOL_RESEARCH_SPLUNK_SMF62_64 TOOL_RESEARCH_SPLUNK_TIMEOUT_S TOOL_RESEARCH_STAGE_BUDGET_S TOOL_RESEARCH_TOOLS TRACE_QUERY_PASSWORD TRACE_QUERY_URL TRACE_QUERY_USER TRACE_TIMEOUT ZOS_BRIDGE_CPU_LIMIT ZOS_BRIDGE_CPU_REQUEST ZOS_BRIDGE_MEMORY_LIMIT ZOS_BRIDGE_MEMORY_REQUEST ZOS_BRIDGE_NODES ZOS_BRIDGE_TOKEN_SECRET ZOS_FTP_CA_FILE ZOS_FTP_ENCODING ZOS_FTP_HOST ZOS_FTP_HOST_IP ZOS_FTP_PASSIVE_PORTS ZOS_FTP_PLAIN_ACCEPTED ZOS_FTP_PORT ZOS_FTP_TRANSPORT_MODE ZOS_READ_APPROVED_ROLES ZOS_READ_AUDIT_SECRET ZOS_READ_AUDIT_SECRET_KEY ZOS_READ_DATASET_ALLOWLIST ZOS_READ_DRY_RUN ZOS_READ_ENABLED ZOS_READ_ENABLED_TOOLS ZOS_READ_JES_JOBNAME_PREFIXES ZOS_READ_JES_OWNER_PREFIXES ZOS_READ_LIBRARY_ALLOWLIST ZOS_READ_PIPE_SECRET ZOS_READ_SECRET ZOWE_MCP_TIMEOUT_S"
_OPERATOR_ENV_KEYS="$OPERATOR_ENV_KEYS"
_RETIRED_ENV_KEYS="AGENT_ROUTE JAEGER_ENABLED JAEGER_QUERY_URL OPENSHIFT_NAMESPACE REGISTRY_INTERNAL UI_ENABLED VLLM_BASE_URL"
# Process-env-only opt-ins (CI_REHEARSAL, AIRGAP_UNVERIFIED_CHECKOUT, gap stage
# declarations): the operator file travels to the gap and is copied between
# workspaces, so their process values are captured readonly here and restored
# after sourcing; the file's own assignments are discarded (a readonly GAP_* is refused).
readonly _CI_REHEARSAL_PROCESS_ENV="${CI_REHEARSAL:-}"
readonly _AIRGAP_UNVERIFIED_CHECKOUT_PROCESS_ENV="${AIRGAP_UNVERIFIED_CHECKOUT:-}"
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

# Production collection policy preset, lowest precedence (loads before the env
# file; explicit values are restored after). Trees without it must set a policy.
if [ -f scripts/airgap/collection-policy.env ]; then
    # shellcheck disable=SC1091
    . scripts/airgap/collection-policy.env
fi

die() {
    echo "FAIL: $*" >&2
    exit 1
}

# The operator file is sourced (export/readonly/declare lines run too): its text
# is scanned first (any assignment prefix, even after ;/&&) and key values are
# compared after (any syntax, incl. eval). Fixed message; values never printed.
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
# Sourcing drops a backslash outside single quotes (DOMAIN\group becomes
# DOMAINgroup, matching nobody), so a role line with a backslash must be one
# single-quoted value. The value is never printed.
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
# The four z/OS name lists must reach the bridge exactly as written, but sourcing
# rewrites a value ("$", a backslash, quotes, a continued line) and a value may come
# from eval, read or another sourced file. So it is not the text that is scanned:
# after sourcing, each list key the file left non-empty must have exactly one
# assignment line, [blanks][export ]KEY=<literal>, the literal being unquoted text
# without blanks, one single-quoted or one double-quoted string, followed by the
# line end or by blanks and an optional # comment (a CRLF ending is a line end); and
# the literal's text, quotes removed and nothing else interpreted, must equal the
# sourced value byte for byte. A key the process environment set is the
# environment's, not the file's. No value is printed.
_ZOS_NAME_LIST_KEYS="ZOS_READ_DATASET_ALLOWLIST ZOS_READ_LIBRARY_ALLOWLIST ZOS_READ_JES_JOBNAME_PREFIXES ZOS_READ_JES_OWNER_PREFIXES"
_check_sourced_zos_names() {
    _zcr=$(printf '\r')
    _zq="'"
    for _zk in $_ZOS_NAME_LIST_KEYS; do
        case " $_cli_saved_keys " in *" $_zk "*) continue ;; esac
        eval "_zv=\${$_zk:-}"
        [ -n "$_zv" ] || continue
        _zre="^[[:space:]]*(export[[:space:]]+)?${_zk}="
        _zlit=""
        _zcrlf=""
        if [ "$(grep -cE "$_zre" "$1" || true)" = 1 ]; then
            _zr=$(grep -E "$_zre" "$1" | sed -E "s/${_zre}//")
            case $_zr in *"$_zcr") _zr=${_zr%"$_zcr"}; _zcrlf=1 ;; esac
            _zlit=$(printf '%s\n' "$_zr" | sed -nE \
                -e "s/^${_zq}([^${_zq}]*)${_zq}([[:space:]]+(#.*)?)?\$/\1/p" -e t \
                -e "s/^\"([^\"]*)\"([[:space:]]+(#.*)?)?\$/\1/p" -e t \
                -e "s/^([^[:space:]${_zq}\"]+)([[:space:]]+(#.*)?)?\$/\1/p")
        fi
        if [ -z "$_zlit" ] || { [ "$_zlit" != "$_zv" ] && { [ -z "$_zcrlf" ] || [ "$_zlit$_zcr" != "$_zv" ]; }; }; then
            die "${_zk} in $1 must be written once, on one line, as one literal that sh keeps unchanged (single-quoted when it contains \"\$\": sh turns A\$#B into A0B), for example ${_zk}='A\$#B'"
        fi
    done
    unset _zcr _zq _zk _zv _zre _zlit _zcrlf _zr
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
    # An explicit AIRGAP_ENV must load or fail closed before any mutation
    # (relative = repo root). Unset: ./airgap.env when present, else env only.
    if [ -f "$AIRGAP_ENV" ] && [ -r "$AIRGAP_ENV" ]; then
        _AIRGAP_ENV_FILE="$AIRGAP_ENV"
        _scan_env_file_keys "$AIRGAP_ENV"
        _scan_env_file_roles "$AIRGAP_ENV"
        # shellcheck disable=SC1091
        . "$AIRGAP_ENV"
        _check_sourced_keys "$AIRGAP_ENV"
        _check_sourced_zos_names "$AIRGAP_ENV"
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
    _check_sourced_zos_names airgap.env
fi

_AIRGAP_ENV_CLI_KEYS="$_cli_saved_keys"
for _k in $_cli_saved_keys; do
    eval "${_k}=\${_cli_saved_${_k}}"
    eval "unset _cli_saved_${_k}"
done
unset _k _cli_saved_keys OPERATOR_ENV_KEYS
CI_REHEARSAL=$_CI_REHEARSAL_PROCESS_ENV
AIRGAP_UNVERIFIED_CHECKOUT=$_AIRGAP_UNVERIFIED_CHECKOUT_PROCESS_ENV
# Gap stage declarations: only process-env values survive and stay exported
# (stages run as children, so `export GAP_...=` in airgap.env would declare
# one); a readonly one in the operator file is refused.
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
# Set only by check_gap_release_stage for a declared promotion.
unset _GAP_PROMOTION_DECLARED _GAP_PROMOTION_TEXT

# Export non-empty operator keys and retired keys (so child validators refuse
# them); CI_REHEARSAL and AIRGAP_UNVERIFIED_CHECKOUT stay process-env-only.
export_operator_env() {
    for _eoe_k in $_OPERATOR_ENV_KEYS $_RETIRED_ENV_KEYS; do
        eval "_eoe_v=\${$_eoe_k:-}"
        if [ -n "$_eoe_v" ]; then
            eval "export $_eoe_k"
        fi
    done
    unset _eoe_k _eoe_v
}

# AIRGAP_DRYRUN is a safety interlock, normalized once to 1/0; any other
# spelling (" 1", "1\n", "on") is refused rather than run live.
case "${AIRGAP_DRYRUN:-}" in
    "") AIRGAP_DRYRUN=0 ;;
    1|[Tt][Rr][Uu][Ee]|[Yy][Ee][Ss]) AIRGAP_DRYRUN=1 ;;
    0|[Ff][Aa][Ll][Ss][Ee]|[Nn][Oo]) AIRGAP_DRYRUN=0 ;;
    *) die "AIRGAP_DRYRUN must be one of 1/true/yes (preview) or 0/false/no (live); refusing to guess" ;;
esac
export AIRGAP_DRYRUN

# CI-rehearsal overrides bypass the release checks: refused unless the process
# env sets CI_REHEARSAL=1. $1 = override variable; $2 = site keys to use instead.
require_ci_rehearsal() {
    [ "${CI_REHEARSAL:-}" = "1" ] ||
        die "$1 is a CI-rehearsal override and is refused on the release path (set CI_REHEARSAL=1 in the process environment only in a disposable lab, never in the air gap)${2:+; a site sets $2 in airgap.env instead}"
}

QDRANT_SIZING_KEYS="QDRANT_DATA_SIZE QDRANT_SNAPSHOT_SIZE QDRANT_CPU_REQUEST QDRANT_MEMORY_REQUEST QDRANT_CPU_LIMIT QDRANT_MEMORY_LIMIT"
INGEST_SIZING_KEYS="INGEST_CPU_REQUEST INGEST_MEMORY_REQUEST INGEST_CPU_LIMIT INGEST_MEMORY_LIMIT"

require_env() {
    _missing=""
    for key in "$@"; do
        eval "val=\${$key:-}"
        [ -n "$val" ] || _missing="${_missing:+$_missing }$key"
    done
    [ -z "$_missing" ] || die "required variables unset: $_missing (copy airgap.env.example to airgap.env and edit it)"
}

# vllm embedding mode refuses a blank attestation at ingest preflight and
# agent startup; whitespace-only fails here first, before any mutation.
require_embed_revision() {
    case "${EMBED_MODEL_REVISION:-}" in
        *[![:space:]]*) ;;
        *) die "EMBED_MODEL_REVISION must be a non-blank immutable model/config revision for ${EMBED_MODEL:-?} (a gateway alias is mutable and a dimension is not an identity)" ;;
    esac
}

# One complete tuple of positive integers; write consistency above replication
# is unsatisfiable. $1 = required (mutation path) or optional (read-only callers).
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

# Strict boolean: empty = $2, true/1/yes or false/0/no, else die before render.
# Prints true|false; the die in a substitution aborts the caller under set -e.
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

# Retired keys refuse with a fixed migration message (model_config.RETIRED_KEYS)
# before any change. Values are never printed. The same call refuses a site tunable given
# as KEY=value on the task command line, which the Task bridge would drop without a word:
# the runner wrapper exports the names it saw (RUN_TASK_VARIABLE_NAMES), never a value.
refuse_retired_keys() {
    command -v python3 >/dev/null 2>&1 || die "python3 is required for the retired-key check"
    export REGISTRY_INTERNAL OPENSHIFT_NAMESPACE VLLM_BASE_URL JAEGER_ENABLED JAEGER_QUERY_URL AGENT_ROUTE UI_ENABLED OTEL_EXPORTER_OTLP_ENDPOINT
    python3 -I -B scripts/airgap/model_config.py --retired-keys || exit 1
}

enforce_product_rules() {
    refuse_retired_keys
    [ "${EMBED_MODE:-}" != "hash" ] || die "EMBED_MODE=hash is CI/dev only; air-gap uses the in-cluster vLLM endpoint"
    refuse_plaintext_gateway_keys
}

# Gateway keys reach manifests only via an operator Secret, never as plaintext
# in the env file (it travels on sneakernet media and lingers on bastions).
# Process-env keys stay usable for local runs; they never enter manifests.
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

# Secret names land in sed replacements and manifests: DNS-subdomain charset
# only (a sed `&` would rewrite the manifest). $1 = value, $2 = name; empty ok.
check_secret_name() {
    case "$1" in
        "") ;;
        *[!a-z0-9.-]*) die "$2 must be a DNS-subdomain name (lowercase alphanumerics, '-', '.'), got '$1'" ;;
    esac
}

# map_values.py observability() owns these decisions, so shell gates and chart
# agree. Sets OTEL_ENDPOINT_RESOLVED (empty = bundled or off), OTEL_TRACING_ENABLED,
# OTEL_BUNDLED (1 = chart OpenObserve), OTEL_COLLECTOR (1 = bundled and METRICS_ENABLED),
# SERVICEMONITOR_DEPLOY (1/0).
resolve_observability() {
    command -v python3 >/dev/null 2>&1 || die "python3 is required for observability decisions"
    export OTEL_EXPORTER_OTLP_ENDPOINT SERVICEMONITOR_ENABLED METRICS_ENABLED
    _decisions=$(python3 -I -B scripts/airgap/map_values.py --bundle-decisions) ||
        die "observability configuration refused (see the message above)"
    eval "$_decisions"
    unset _decisions
    export OTEL_ENDPOINT_RESOLVED OTEL_TRACING_ENABLED OTEL_BUNDLED OTEL_COLLECTOR SERVICEMONITOR_DEPLOY
}

# Trace query for airgap:smoke (ADR-0006): bundled tracing defaults to in-cluster
# OpenObserve, credentials read from Secret openobserve-credentials at call time
# (never printed or on argv, not read in dry-run); an explicit TRACE_QUERY_URL wins,
# explicit credentials only as a user and password pair. Needs $KC.
_read_oo_secret_key() {
    _oo_b64=$($KC -n "$NAMESPACE" get secret openobserve-credentials \
        -o "jsonpath={.data['$1']}" 2>/dev/null) || return 1
    [ -n "$_oo_b64" ] || return 1
    printf '%s' "$_oo_b64" | base64 -d 2>/dev/null
}
resolve_trace_query() {
    [ "${OTEL_TRACING_ENABLED:-0}" = "1" ] || return 0
    # External collector: no default; smoke refuses empty values itself.
    if [ "${OTEL_BUNDLED:-1}" != "1" ]; then
        export TRACE_QUERY_URL TRACE_QUERY_USER TRACE_QUERY_PASSWORD
        return 0
    fi
    # Empty counts as unset (the task runner exports every operator key).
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
    # Per-operation URLs win over the shared base (which already includes /v1).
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
    python3 -I -B scripts/airgap/model_config.py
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

# Helm-bound operator strings must fully match ERE $2, so a comma, brace, space
# or '=' cannot split into a second value. $1 = variable, $3 = description.
# Empty is skipped (require_env's job).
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
    # Malformed sizing or limit < request fails before any cluster change.
    # shellcheck disable=SC2086
    export $QDRANT_SIZING_KEYS
    python3 -I -B scripts/airgap/model_config.py --qdrant-sizing >/dev/null || exit 1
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

# The one reader of MANIFEST.txt and SHA256SUMS (release_facts.py lists the
# questions; docs/deploy.md §4). Prints the answer. Status 3: the fact or entry
# is absent; any other failure: the file is refused. It prints no message and a
# caller never reads the file another way: each prints its own fixed line.
release_fact() {
    python3 -I "$REPO_ROOT/scripts/airgap/release_facts.py" "$@"
}

# IMAGE_SHA must equal the packed MANIFEST sha (deploy/ingest/generations; silent
# on success, skipped without $MANIFEST or in dry-run). An empty IMAGE_SHA never
# matches, whatever the MANIFEST names. validate.sh and load.sh keep their own variants.
check_manifest_sha() {
    if [ -n "${MANIFEST:-}" ] && [ "${AIRGAP_DRYRUN:-0}" != "1" ]; then
        packed_sha=$(release_fact fact "$MANIFEST" sha) || packed_sha=""
        { [ -n "${IMAGE_SHA:-}" ] && [ "$IMAGE_SHA" = "$packed_sha" ]; } || \
            die "IMAGE_SHA=${IMAGE_SHA:-} does not match the packed MANIFEST sha ($packed_sha) — wrong SHA for this sneakernet bundle"
    fi
}

# Bundle evidence next to a missing MANIFEST: dist/SHA256SUMS alone, or
# ../SHA256SUMS only when it lists MANIFEST.txt (a refused entry is still
# evidence). Evidence only makes the guard refuse.
has_bundle_evidence() {
    [ -f dist/SHA256SUMS ] && return 0
    [ -f ../SHA256SUMS ] || return 1
    _hbe_rc=0
    release_fact checksum ../SHA256SUMS MANIFEST.txt >/dev/null || _hbe_rc=$?
    [ "$_hbe_rc" -ne 3 ]
}

# Release trust anchors as <origin>:<variable>. Only the anchor for the origin
# a MANIFEST's signed `origin:` line declares may vouch for it, so neither key
# passes as the other origin. Anchors live outside workspaces and bundles
# (ADR-0009 §8); variable names, since a path is never printed.
RELEASE_TRUST_ANCHOR_VARS="upstream:SNEAKERNET_TRUSTED_PUB gap:SNEAKERNET_GAP_TRUSTED_PUB"

release_anchor_var() {
    for _rav_pair in $RELEASE_TRUST_ANCHOR_VARS; do
        if [ "${_rav_pair%%:*}" = "$1" ]; then
            echo "${_rav_pair#*:}"; unset _rav_pair; return 0
        fi
    done
    unset _rav_pair
    return 1
}

# $1 = MANIFEST; prints its origin. Exactly one `origin: upstream|gap` line,
# byte for byte. Status 1: none (or no MANIFEST); 2: repeated, malformed, unknown.
manifest_origin() {
    [ -f "$1" ] || return 1
    _mo_rc=0
    release_fact origin "$1" || _mo_rc=$?
    case "$_mo_rc" in
        0) ;;
        3) unset _mo_rc; return 1 ;;
        *) unset _mo_rc; return 2 ;;
    esac
    unset _mo_rc
}

_physical_path() {
    case "$1" in
        */*) _pp_dir=${1%/*}; [ -n "$_pp_dir" ] || _pp_dir=/ ;;
        *) _pp_dir=. ;;
    esac
    _pp_dir=$(cd -P -- "$_pp_dir" && pwd -P) || return 1
    printf '%s/%s\n' "${_pp_dir%/}" "${1##*/}"
    unset _pp_dir
}

# Every configured anchor, checked each use (never cached): a readable regular
# non-link file outside the checkout and bundle dir $1 (never from the artifact
# it verifies); no two hold the same key. Messages name variables only.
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

# $1 = bundle dir, $2 = origin. Validates anchors, requires that origin's anchor
# to equal the bundled key byte for byte; prints the anchor path.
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

# $1 = bundle dir, $2 = declared origin: its anchor is configured, equals the
# bundled key and verifies the SHA256SUMS signature. Fixed messages.
verify_release_anchor() {
    _anchor_path=$(_pin_bundle_key "$1" "$2") || exit 1
    openssl dgst -sha256 -verify "$_anchor_path" -signature "$1/SHA256SUMS.sig" "$1/SHA256SUMS" >/dev/null 2>&1 || \
        die "SHA256SUMS signature verification failed for the packed MANIFEST — do not trust this bundle; rerun bootstrap.sh from the signed bundle"
    unset _anchor_path
}

# $1 = MANIFEST, $2 = verified origin. gap: gap_base, gap_issue, gap_tag and
# gap_tree each exactly once and valid; upstream: none. Fixed messages.
check_manifest_gap_fields() {
    release_fact gap-fields "$1" "$2" >/dev/null || {
        if [ "$2" = upstream ]; then
            die "packed MANIFEST declares origin: upstream but carries gap release metadata (gap_base/gap_issue/gap_tag/gap_tree) — do not trust this bundle"
        fi
        die "packed MANIFEST declares origin: gap but is missing or has malformed gap metadata (gap_base, gap_issue, gap_tag and gap_tree are each required once) — use a bundle packed by release.sh"
    }
}

# $1 = MANIFEST, $2 = verified|unverified; sets _rro_origin. A missing origin
# is refused (upstream with a notice only under the connected opt-out). Shared
# with the dry-run read, so a preview refuses what the real run refuses.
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

# Signature/checksum chain for the trusted MANIFEST (docs/deploy.md §4). $1 =
# MANIFEST (SHA256SUMS, .sig, sneakernet-signing.pub beside it), $2 = guard mode,
# $3 = accepted origins (default "upstream gap"). Checksum first, so an edited
# origin reads as an edit; the signature then authenticates the origin line.
check_manifest_chain() {
    _chain_dir=$(dirname -- "$1")
    for _chain_f in SHA256SUMS SHA256SUMS.sig sneakernet-signing.pub; do
        [ -f "$_chain_dir/$_chain_f" ] || \
            die "packed MANIFEST is not backed by a signed bundle (SHA256SUMS, SHA256SUMS.sig and sneakernet-signing.pub must sit next to it) — rerun bootstrap.sh from the signed bundle; an unsigned MANIFEST never establishes a release"
    done
    command -v openssl >/dev/null 2>&1 || die "openssl is required to verify the bundle signature"
    _chain_want=$(release_fact checksum "$_chain_dir/SHA256SUMS" MANIFEST.txt) || _chain_want=""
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
    VERIFIED_RELEASE_ORIGIN=$_chain_origin
    unset _chain_dir _chain_f _chain_want _chain_have _chain_rc _chain_origin
}

# The release guard's git reads only: pinned to the executing checkout (also
# core.worktree), redirecting GIT_* vars removed; GIT_NO_REPLACE_OBJECTS=1 so
# refs/replace/ cannot substitute an edited commit for the release sha.
_guard_git() {
    env -u GIT_DIR -u GIT_WORK_TREE -u GIT_INDEX_FILE -u GIT_OBJECT_DIRECTORY \
        -u GIT_ALTERNATE_OBJECT_DIRECTORIES -u GIT_COMMON_DIR -u GIT_NAMESPACE \
        -u GIT_CONFIG -u GIT_CONFIG_PARAMETERS -u GIT_CONFIG_COUNT \
        -u GIT_CONFIG_GLOBAL -u GIT_CONFIG_SYSTEM -u GIT_CONFIG_NOSYSTEM \
        GIT_NO_REPLACE_OBJECTS=1 git -C "$REPO_ROOT" --work-tree="$REPO_ROOT" "$@"
}

# Executing-checkout identity (docs/deploy.md §4): outside dry-run, a verified
# packed MANIFEST, HEAD at its sha and no tracked change, incl. index-flag-hidden
# files (an edited script would run under the release claim). IMAGE_SHA alone
# proves nothing. Dry-run only prints a notice. The connected opt-out (with
# CI_REHEARSAL=1) skips verification only without a MANIFEST; with one, the chain
# (anchor optional), HEAD and tree checks still run.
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
    # Grafts rewrite parents only, never a tree, so they cannot hide a change.
    packed_sha=$(release_fact fact "$MANIFEST" sha) || packed_sha=""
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
    # `git diff` trusts the index, which skips assume-unchanged/skip-worktree
    # files: every ls-files -v tag must be "H " (or the index is unreadable: fail).
    _flags=$(_guard_git ls-files -v -- ':/' 2>/dev/null) || \
        die "executing checkout index cannot be read — cannot prove no tracked file is hidden from the change check"
    printf '%s\n' "$_flags" | awk 'NF && substr($0, 1, 2) != "H " { bad=1 } END { exit bad }' || \
        die "executing checkout hides tracked files from change detection (assume-unchanged, skip-worktree or sparse checkout) — clear the flags (git update-index --no-assume-unchanged / --no-skip-worktree; git ls-files -v marks them) before running a release"
    unset _flags
}

# Gap release stage (docs/deploy.md §4, "Gap release stage"): after
# check_checkout_sha, before any cluster/registry write. A gap bundle runs only
# under exactly one process-env declaration (GAP_PROMOTE_IDENTITY, or both
# GAP_REHEARSAL_* vars) or, with none, a byte-exact promotion marker; a
# declaration always wins and the marker is then not read. The marker lets later
# stages and a rollback run undeclared; it is not an attestation (accepted
# exception, lapses if /work write access widens).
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

# $1 = marker text. Atomic and idempotent: temp file, rename in the same dir
# (replaces a symlink, never writes through it). Fails when a directory or a
# link to one sits at the path (mv would move the file into it).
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

# deploy.sh's last step, after rollout: record the promotion this process
# declared (no-op otherwise and in dry-run); text taken when the stage was judged.
record_gap_promotion() {
    [ -n "${_GAP_PROMOTION_DECLARED:-}" ] || return 0
    [ "${AIRGAP_DRYRUN:-0}" != "1" ] || return 0
    if [ -n "${_GAP_PROMOTION_TEXT:-}" ] && _record_gap_promotion "$_GAP_PROMOTION_TEXT"; then
        echo "==> Gap release promotion recorded in $_GAP_PROMOTION_MARKER: later stages from this workspace run without GAP_PROMOTE_IDENTITY while its bundle, path and target stay the same"
    else
        echo "WARNING: the promotion deploy completed, but $_GAP_PROMOTION_MARKER could not be written; later stages from this workspace still need GAP_PROMOTE_IDENTITY" >&2
    fi
}

# $1 = release identity; refuses with the first differing field (or file/format).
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
        _GAP_PROMOTION_DECLARED=1
        _GAP_PROMOTION_TEXT=$(_gap_promotion_text "$_grs_identity") || _GAP_PROMOTION_TEXT=""
        unset _grs_origin _grs_rehearsal _grs_identity
        return 0
    fi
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

# Pack-host twin of the checkout guard: fixed messages, no file names.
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

# Stored Qdrant layout, read before any cluster change (collection name fixed
# by the chart). legacy_layout.py owns the rule and runs in the agent pod (the
# Qdrant image has no Python or HTTP client) via `exec -i`: stdin carries one key
# line (empty = the pod's read-only key), then the program; no key in argv/env/output.
LEGACY_COLLECTION=mainframe_manuals
LAYOUT_RUNBOOK="docs/install_and_ops.md#upgrade-from-a-legacy-flat-collection-issue-1070"
# Upgrade across an extraction-rules change: build first, then deploy (pipeline.sh).
REEMBED_RUNBOOK="docs/install_and_ops.md#upgrade-across-a-rules-change"
# The remedy for a plain collection, or a rollback to its kept copy: the stages
# that migrated it are retired (docs/adr/0021-retire-flat-collection-migration.md).
FLAT_MIGRATION="This release cannot migrate it: the last release with the flat-collection migration (airgap:retire-legacy --stage copy, then --stage retire) is 5bdf0ece; run it from that release's workspace by its runbook, then upgrade from there ($LAYOUT_RUNBOOK)."
# The ingest Job's own deadline (charts/mainframe-rag/templates/ingest-job.yaml
# activeDeadlineSeconds): a launcher that gives up sooner leaves a Job that can
# switch the alias with no deploy behind it.
INGEST_JOB_DEADLINE_S=86400
LAYOUT_BOOT='import sys;k=sys.stdin.readline().rstrip("\n");s=sys.stdin.read();sys.argv[0]="legacy_layout.py";exec(compile(s,"legacy_layout.py","exec"),{"__name__":"__main__","QDRANT_KEY_FROM_STDIN":k})'
# Vendored Qdrant chart `qdrant.fullname`: the release name when it contains
# "qdrant", else <release>-qdrant; StatefulSet, Service, pods and Secret use it.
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
# unbound publication, a generation without a readable manifest, and anything
# unreadable refuse. A generation built under other extraction rules is not
# refused here (validate must still pass for the re-embed): it sets
# STORED_RULES_CHANGED=1 and LIVE_GENERATION, and the caller decides
# (refuse_rules_change). Client text is not echoed.
check_stored_layout() {
    STORED_RULES_CHANGED=0
    LIVE_GENERATION=""
    FORWARD_GENERATIONS=""
    if [ "${AIRGAP_DRYRUN:-0}" = "1" ]; then
        echo "==> [dryrun] stored Qdrant layout check skipped (reads the cluster)"
        return 0
    fi
    _sts=$($KC -n "$NAMESPACE" get "statefulset/$(qdrant_fullname)" --ignore-not-found -o name 2>/dev/null) ||
        die "E_LAYOUT_UNVERIFIED: cannot verify the stored Qdrant layout: statefulset/$(qdrant_fullname) in namespace $NAMESPACE is unreadable. Nothing was changed."
    if [ -z "$_sts" ]; then
        # Fresh only when no Helm release exists either (as in the volume-size
        # check): a release without its StatefulSet refuses.
        _rel=$($KC -n "$NAMESPACE" get secret -l "owner=helm,name=$QDRANT_RELEASE" -o name 2>/dev/null) ||
            die "E_LAYOUT_UNVERIFIED: cannot verify the stored Qdrant layout: the Helm release records in namespace $NAMESPACE are unreadable. Nothing was changed."
        [ -z "$_rel" ] ||
            die "E_LAYOUT_UNVERIFIED: the Qdrant release exists but its StatefulSet was not found; cannot verify the stored layout. Nothing was changed."
        echo "==> Stored layout: no Qdrant release $QDRANT_RELEASE yet (fresh install)"
        unset _sts _rel
        return 0
    fi
    _rules=$(release_rules_version 2>/dev/null) || _rules=""  # preflight.sh
    printf '%s\n' "$_rules" | grep -Eqx '[0-9a-f]{16}' ||
        die "E_LAYOUT_UNVERIFIED: cannot read this release's extraction-rules version from src/mainframe_rag/ingest/rules_version.py in this checkout. Nothing was changed."
    _check=$(printf '\n' | layout_exec check --collection "$LEGACY_COLLECTION" --rules "$_rules" 2>/dev/null) || _check=""
    _layout=$(printf '%s\n' "$_check" | sed -n 's/^LAYOUT //p' | tail -n 1)
    case "$_layout" in
        empty) echo "==> Stored layout: no corpus collection yet" ;;
        ok) echo "==> Stored layout: $LEGACY_COLLECTION is an alias with a build-bound publication" ;;
        rules_changed)
            LIVE_GENERATION=$(printf '%s\n' "$_check" | sed -n 's/^LIVE \([A-Za-z0-9_][A-Za-z0-9_.-]*\) [0-9a-f]*$/\1/p' | tail -n 1)
            [ -n "$LIVE_GENERATION" ] ||
                die "E_LAYOUT_UNVERIFIED: cannot verify the stored Qdrant layout: the live generation was not named. Nothing was changed. See $REEMBED_RUNBOOK."
            FORWARD_GENERATIONS=$(printf '%s\n' "$_check" | sed -n 's/^FORWARD \([A-Za-z0-9_][A-Za-z0-9_.-]*\)$/\1/p' | tr '\n' ' ' | sed 's/ *$//')
            STORED_RULES_CHANGED=1
            if [ -n "$FORWARD_GENERATIONS" ]; then
                echo "==> Stored layout: $LEGACY_COLLECTION is an alias with a build-bound publication, built under other extraction rules than this release's ($_rules): this release's agent refuses it. This release's generations that served before are kept ($FORWARD_GENERATIONS): point the alias forward to one, with nothing embedded; airgap:deploy and airgap:pipeline refuse and build nothing until then ($REEMBED_RUNBOOK)"
            else
                echo "==> Stored layout: $LEGACY_COLLECTION is an alias with a build-bound publication, built under other extraction rules than this release's ($_rules): this release's agent refuses it until the new generation is built. airgap:pipeline builds it before the deploy when INGEST_REINGEST=true; airgap:deploy alone refuses ($REEMBED_RUNBOOK)"
            fi ;;
        no_contract)
            die "E_NO_CONTRACT: alias $LEGACY_COLLECTION points at a generation without a readable representation manifest, which no agent serves. Nothing was changed. See $REEMBED_RUNBOOK." ;;
        flat_legacy)
            die "E_LEGACY_COLLECTION: $LEGACY_COLLECTION is a plain collection without an alias (the layout of release d53595e), which this release cannot serve or ingest. Nothing was changed. $FLAT_MIGRATION" ;;
        rolled_back)
            die "E_ROLLED_BACK: alias $LEGACY_COLLECTION points at the kept d53595e copy (a rollback is in place). Nothing was changed. $FLAT_MIGRATION" ;;
        unbound_alias)
            die "E_UNBOUND_PUBLICATION: alias $LEGACY_COLLECTION points at a publication without a build binding, which this release refuses. Nothing was changed. See $LAYOUT_RUNBOOK." ;;
        *)
            die "E_LAYOUT_UNVERIFIED: cannot verify the stored Qdrant layout: Qdrant $QDRANT_RELEASE exists but no running rag-agent pod could read it. Nothing was changed. See $LAYOUT_RUNBOOK." ;;
    esac
    unset _sts _layout _rules _check
}

# Deploy's answer to STORED_RULES_CHANGED, before any cluster change: this
# release's agent would refuse the live generation and the rollout would stall
# while the earlier release's pods keep answering. After going back, when this
# release's own published generations are kept (FORWARD_GENERATIONS), the
# refusal names the forward re-point and records nothing, so pipeline.sh stops
# with it and builds nothing. Otherwise it records the live generation in
# $1/stored-rules-changed for pipeline.sh, which then builds first.
refuse_rules_change() {
    rm -f "$1/stored-rules-changed"
    [ "${STORED_RULES_CHANGED:-0}" = "1" ] || return 0
    case "${FORWARD_GENERATIONS:-}" in
        "") ;;
        *" "*)
            die "E_RULES_CHANGED: the live generation $LIVE_GENERATION was built under other extraction rules, which this release's agent refuses, so this deploy would stall at its rollout. Nothing was changed. Generations of this release served before and are kept: $FORWARD_GENERATIONS. Point the alias forward to the one to serve (sh scripts/airgap/generations.sh list lists them; DENSE_QUANTIZATION must then name the chosen one's form), with nothing embedded: sh scripts/airgap/retire_legacy.sh --rollback --confirm $LEGACY_COLLECTION --to <generation>, then run sh scripts/tools/run-task.sh airgap:deploy again. Remove INGEST_REINGEST from airgap.env if it is still set: an ingest with it while this generation is not live re-embeds the whole corpus into another generation ($REEMBED_RUNBOOK)." ;;
        *)
            die "E_RULES_CHANGED: the live generation $LIVE_GENERATION was built under other extraction rules, which this release's agent refuses, so this deploy would stall at its rollout. Nothing was changed. This release's generation $FORWARD_GENERATIONS served before and is kept: point the alias forward to it, with nothing embedded: sh scripts/airgap/retire_legacy.sh --rollback --confirm $LEGACY_COLLECTION --to $FORWARD_GENERATIONS, then run sh scripts/tools/run-task.sh airgap:deploy again. Remove INGEST_REINGEST from airgap.env if it is still set: an ingest with it while this generation is not live re-embeds the whole corpus into a third generation ($REEMBED_RUNBOOK)." ;;
    esac
    printf '%s\n' "$LIVE_GENERATION" > "$1/stored-rules-changed"
    die "E_RULES_CHANGED: the live generation $LIVE_GENERATION was built under other extraction rules, which this release's agent refuses, so this deploy would stall at its rollout. Nothing was changed. Build the new generation first while the current release keeps answering: set INGEST_REINGEST=true, CORPUS_PVC and INGEST_TIMEOUT=$INGEST_JOB_DEADLINE_S in airgap.env, then run sh scripts/tools/run-task.sh airgap:pipeline ($REEMBED_RUNBOOK)."
}

fail_on_placeholders() {
    if grep -Eq "__[A-Z][A-Z0-9_]*__" "$1"; then
        die "unsubstituted placeholder left in rendered $2 manifest (check airgap.env)"
    fi
}

# The serving agent is read-only: its QDRANT_API_KEY must reference
# `read-only-api-key`, never `api-key`. $1 = rendered manifest, $2 = label.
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

# Ingestion owns corpus mutation: the ingest Job must keep the full-access
# `api-key`. $1 = file, $2 = label.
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

# Third-party pin from images.txt (digest when recorded). $1 = needle. pack.sh and
# the Open WebUI pin checks.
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
        # Digest-only: skopeo and docker builds reject tag+digest.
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

# Optional strict anchor: when any is configured, the bundled pub must equal
# its MANIFEST origin's anchor byte for byte; else TOFU (binds the members,
# cannot prove the signer). $1 = artifact dir; $2 = origin, else read here
# (missing = upstream; check_checkout_sha refuses that later outside the connected opt-out). bootstrap.sh
# keeps an inline twin: it verifies before any clone exists.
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

# One generated-values boundary (deploy, ingest, generations): the mapper reads only
# declared non-secret inputs; nothing is shell-templated into Kubernetes YAML.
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
    python3 -I -B scripts/airgap/map_values.py "$@"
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

# Shared-key deployments reference one data key from every model leg;
# otherwise each leg's own key, dormant legs included.
require_gateway_secret_keys() {
    if [ -n "${GATEWAY_API_KEY_SECRET_KEY:-}" ]; then
        require_secret_keys "${GATEWAY_API_KEY_SECRET:-}" "$GATEWAY_API_KEY_SECRET_KEY"
    else
        require_secret_keys "${GATEWAY_API_KEY_SECRET:-}" "$@"
    fi
}

# Agent ingress NetworkPolicy, default ON (allow-list: model_config.network_policy).
resolve_network_policy() {
    AGENT_NETWORK_POLICY=$(bool_flag AGENT_NETWORK_POLICY true)
    export AGENT_NETWORK_POLICY
}

describe_network_policy() {
    if [ "$AGENT_NETWORK_POLICY" = "true" ]; then
        printf '%s' "rag-agent-ingress: agent HTTP 8080 only from this namespace, monitoring (METRICS_ENABLED) and AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES (${AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES:-none})"
    else
        printf '%s' "off (AGENT_NETWORK_POLICY=false): agent HTTP 8080 is reachable from every namespace unless the site restricts it"
    fi
}

# Answer-feedback service (ADR-0005), default OFF; model_config.feedback_config
# validates the rest before mutation. Only the Secret's key is checked, never its value.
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

# Open WebUI (ADR-0007), default ON (ADR-0008); map_values.py validates the
# rest before mutation. This only selects the stages and the Secret name.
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

# Splunk gateway team tools (ADR-0015), default OFF; model_config.team_tools_config
# validates the rest before mutation. SPLUNK_GATEWAY_ENABLED=false is the
# rollback: the release prunes the gateway's objects (none holds data).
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

# Gateway and team-model Secrets, before mutation: key presence plus the bearer
# secret's shape (Open WebUI puts it in a JSON string: >=32 of A-Z a-z 0-9 _ -,
# no newline). Its bytes travel on a pipe, never argv, a file or output.
require_splunk_gateway_secrets() {
    [ "${SPLUNK_GATEWAY_ENABLED:-false}" = "true" ] || return 0
    if [ "${SPLUNK_GATEWAY_AUTH_MODE:-oidc}" = "bearer" ]; then
        require_secret_keys "${SPLUNK_GATEWAY_SECRET:-}" splunk-mcp-token bearer-secret
    else
        require_secret_keys "${SPLUNK_GATEWAY_SECRET:-}" splunk-mcp-token
    fi
    # Open WebUI's own LiteLLM key for the team model, never the shared
    # GATEWAY_API_KEY_SECRET_KEY (ADR-0010 TD3).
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

# GitLab gateway team tools (ADR-0014), default OFF, beside the Splunk gateway with
# its own Team model; model_config.team_tools_config validates the rest before
# mutation. GITLAB_GATEWAY_ENABLED=false is the rollback: the release prunes the
# gateway's objects (none holds data).
resolve_gitlab_gateway() {
    GITLAB_GATEWAY_ENABLED=$(bool_flag GITLAB_GATEWAY_ENABLED false)
    export GITLAB_GATEWAY_ENABLED
    [ "$GITLAB_GATEWAY_ENABLED" = "true" ] || return 0
    case "${GITLAB_GATEWAY_AUTH_MODE:-oidc}" in
        oidc|bearer) ;;
        *) die "GITLAB_GATEWAY_AUTH_MODE must be oidc or bearer" ;;
    esac
    check_secret_name "${GITLAB_GATEWAY_SECRET:-}" GITLAB_GATEWAY_SECRET
}

describe_gitlab_gateway() {
    if [ "$GITLAB_GATEWAY_ENABLED" = "true" ]; then
        _gg_idp=""
        [ "${GITLAB_GATEWAY_AUTH_MODE:-oidc}" != "oidc" ] || _gg_idp=" and GITLAB_GATEWAY_IDP_EGRESS_CIDRS"
        printf '%s' "on: Deployment rag-gitlab-gateway (1 replica, agent image), ${GITLAB_GATEWAY_AUTH_MODE:-oidc} mode, Secret ${GITLAB_GATEWAY_SECRET:-?}; reached only from Open WebUI (tool server for TEAM_TOOLS_GROUP_ID ${TEAM_TOOLS_GROUP_ID:-unset: admins only}); egress only to DNS, GITLAB_GATEWAY_EGRESS_CIDRS$_gg_idp"
        unset _gg_idp
    else
        printf '%s' "off (GITLAB_GATEWAY_ENABLED=false)"
    fi
}

# As require_splunk_gateway_secrets: key presence plus the bearer secret's shape,
# its bytes on a pipe only; the team model's own LiteLLM key is shared.
require_gitlab_gateway_secrets() {
    [ "${GITLAB_GATEWAY_ENABLED:-false}" = "true" ] || return 0
    if [ "${GITLAB_GATEWAY_AUTH_MODE:-oidc}" = "bearer" ]; then
        require_secret_keys "${GITLAB_GATEWAY_SECRET:-}" gitlab-token bearer-secret
    else
        require_secret_keys "${GITLAB_GATEWAY_SECRET:-}" gitlab-token
    fi
    # Open WebUI's own LiteLLM key for the team model, never the shared
    # GATEWAY_API_KEY_SECRET_KEY (ADR-0010 TD3).
    if [ "${AIRGAP_DRYRUN:-0}" != "1" ] && [ -n "${GATEWAY_API_KEY_SECRET:-}" ]; then
        _own_key=$($KC -n "$NAMESPACE" get secret "$GATEWAY_API_KEY_SECRET" \
            -o "go-template={{if index .data \"openwebui-llm-api-key\"}}present{{end}}") || die "required Secret cannot be read"
        [ "$_own_key" = present ] || die "E_TEAM_MODEL_KEY: GITLAB_GATEWAY_ENABLED=true needs Open WebUI's own LiteLLM key, data key openwebui-llm-api-key in Secret $GATEWAY_API_KEY_SECRET (ADR-0010 TD3); the shared GATEWAY_API_KEY_SECRET_KEY is never used for the Team model. Add it, or keep GITLAB_GATEWAY_ENABLED=false (docs/deploy.md#gitlab-gateway-deploy, step 4)"
        unset _own_key
    fi
    [ "${GITLAB_GATEWAY_AUTH_MODE:-oidc}" = "bearer" ] || return 0
    [ "${AIRGAP_DRYRUN:-0}" != "1" ] || return 0
    [ -n "${GITLAB_GATEWAY_SECRET:-}" ] || return 0
    if ! $KC -n "$NAMESPACE" get secret "$GITLAB_GATEWAY_SECRET" -o "jsonpath={.data['bearer-secret']}" 2>/dev/null |
        base64 -d 2>/dev/null |
        python3 -I -c 'import re, sys; sys.exit(re.fullmatch(rb"[A-Za-z0-9_-]{32,}", sys.stdin.buffer.read()) is None)'; then
        die "E_GITLAB_GATEWAY_BEARER_SECRET: Secret $GITLAB_GATEWAY_SECRET key bearer-secret must be at least 32 characters, each A-Z, a-z, 0-9, '_' or '-' (no newline); the value is not shown"
    fi
}

# Read-only z/OS dataset reads via the FTP bridge (ADR-0012), default OFF;
# model_config.zos_read_config validates the rest before mutation.
# ZOS_READ_ENABLED=false is the rollback: the release prunes the bridge's objects.
resolve_zos_read() {
    ZOS_READ_ENABLED=$(bool_flag ZOS_READ_ENABLED false)
    export ZOS_READ_ENABLED
    [ "$ZOS_READ_ENABLED" = "true" ] || return 0
    check_secret_name "${ZOS_READ_SECRET:-}" ZOS_READ_SECRET
    check_secret_name "${ZOS_READ_AUDIT_SECRET:-}" ZOS_READ_AUDIT_SECRET
    check_secret_name "${ZOS_BRIDGE_TOKEN_SECRET:-}" ZOS_BRIDGE_TOKEN_SECRET
    check_secret_name "${ZOS_READ_PIPE_SECRET:-}" ZOS_READ_PIPE_SECRET
}

# A misspelt z/OS key (ZOS_READ_DRYRUN) would keep its default and could turn a
# dry run live: any non-operator ZOS_* name in airgap.env, or ZOS_READ_*/ZOS_FTP_*/
# ZOS_BRIDGE_* in the environment, refuses, reads on or off. Names only.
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
        # While z/OS reads are on, the platform scrape of the agent is off (ADR-0012 D3(c)).
        [ "${METRICS_ENABLED:-false}" != "true" ] ||
            printf '%s' ". Notice: the platform (UWM) scrape of the agent is disabled while z/OS reads are on: no ServiceMonitor rag-agent and no monitoring-namespace ingress to the agent port; /metrics stays on for in-namespace scrapes (the bundled collector)"
        unset _zr_dry
    else
        printf '%s' "off (ZOS_READ_ENABLED=false)"
    fi
}

# Tool-directed research (ADR-0017 D10), default off. model_config.tool_research_config
# owns the refusals (validate.sh preflight, map_values.py before any mutation). The
# selection is described only while on, so an unset key changes no script output.
resolve_tool_research() {
    TOOL_RESEARCH_ENABLED=$(bool_flag TOOL_RESEARCH_ENABLED false)
    export TOOL_RESEARCH_ENABLED
    [ "$TOOL_RESEARCH_ENABLED" = "true" ] || return 0
    check_secret_name "${TOOL_RESEARCH_PIPE_SECRET:-}" TOOL_RESEARCH_PIPE_SECRET
    check_secret_name "${TOOL_RESEARCH_AUDIT_SECRET:-}" TOOL_RESEARCH_AUDIT_SECRET
    check_secret_name "${TOOL_RESEARCH_SPLUNK_SECRET:-}" TOOL_RESEARCH_SPLUNK_SECRET
}

# Whether TOOL_RESEARCH_TOOLS lists tool $1 (the mapper's reading: comma or newline
# separated, blanks ignored).
tool_research_lists() {
    case ",$(printf '%s' "${TOOL_RESEARCH_TOOLS:-}" | tr '\n' ',' | tr -d ' \t\r')," in
        *,"$1",*) return 0 ;;
    esac
    return 1
}

describe_tool_research() {
    printf '%s' "on (TOOL_RESEARCH_ENABLED=true), tools ${TOOL_RESEARCH_TOOLS:-none}; the docs Pipe lists its tool-research entry only with a listed tool that its source registers"
}

# Site tunables (scripts/airgap/tunables.py): the set keys as KEY=value and the measured
# ones away from their default, each line after prefix $1. Prints nothing while none is
# set, so an unset key changes no script output; a refused value is printed nowhere.
describe_tunables() {
    export_operator_env
    python3 -I scripts/airgap/tunables.py --describe "$1" || exit 1
}

# Whether Secret $1 key $2 is >=32 of A-Z a-z 0-9 _ - (no newline); its bytes
# go to the check on a pipe, never argv, a file or output.
zos_secret_shape_ok() {
    $KC -n "$NAMESPACE" get secret "$1" -o "jsonpath={.data['$2']}" 2>/dev/null |
        base64 -d 2>/dev/null |
        python3 -I -c 'import re, sys; sys.exit(re.fullmatch(rb"[A-Za-z0-9_-]{32,}", sys.stdin.buffer.read()) is None)'
}

# Bridge, agent and Open WebUI Secrets, before mutation: key presence plus the
# bridge token and Pipe secret shapes (>=32 of A-Z a-z 0-9 _ -), so a short or
# multi-line value never becomes the only caller check.
require_zos_read_secrets() {
    [ "${ZOS_READ_ENABLED:-false}" = "true" ] || return 0
    require_secret_keys "${ZOS_READ_SECRET:-}" ftp-user ftp-password
    require_secret_keys "${ZOS_BRIDGE_TOKEN_SECRET:-}" bridge-token
    # The docs Pipe's secret, whenever reads are on: the agent plans a read
    # only for a request that carries it.
    require_secret_keys "${ZOS_READ_PIPE_SECRET:-}" pipe-secret
    # The docs Pipe's audit-tag key (ADR-0012 D3(d)), in its own Secret, while
    # Open WebUI runs the Pipe: presence only (the Pipe enforces 32 bytes).
    [ "${OPENWEBUI_ENABLED:-true}" != "true" ] ||
        require_secret_keys "${ZOS_READ_AUDIT_SECRET:-}" "${ZOS_READ_AUDIT_SECRET_KEY:-audit-key}"
    [ "${AIRGAP_DRYRUN:-0}" != "1" ] || return 0
    if [ -n "${ZOS_BRIDGE_TOKEN_SECRET:-}" ] && ! zos_secret_shape_ok "$ZOS_BRIDGE_TOKEN_SECRET" bridge-token; then
        die "E_ZOS_BRIDGE_TOKEN: Secret $ZOS_BRIDGE_TOKEN_SECRET key bridge-token must be at least 32 characters, each A-Z, a-z, 0-9, '_' or '-' (no newline); the value is not shown"
    fi
    if [ -n "${ZOS_READ_PIPE_SECRET:-}" ] && ! zos_secret_shape_ok "$ZOS_READ_PIPE_SECRET" pipe-secret; then
        die "E_ZOS_PIPE_SECRET: Secret $ZOS_READ_PIPE_SECRET key pipe-secret must be at least 32 characters, each A-Z, a-z, 0-9, '_' or '-' (no newline); the value is not shown"
    fi
}

# Whether Secret $1 key $2 and Secret $3 key $4 hold the same nonempty value; the
# values go to the comparison on a pipe, never argv, a file or output.
secret_values_equal() {
    {
        $KC -n "$NAMESPACE" get secret "$1" -o "jsonpath={.data['$2']}" 2>/dev/null; echo
        $KC -n "$NAMESPACE" get secret "$3" -o "jsonpath={.data['$4']}" 2>/dev/null; echo
    } | python3 -I -c 'import hmac, sys; a, b = (sys.stdin.buffer.read().split(b"\n") + [b"", b""])[:2]; sys.exit(not (a and hmac.compare_digest(a, b)))'
}

# The tool-research mode's own Secret (ADR-0017 D4), before mutation: key presence,
# the shape the agent and the docs Pipe accept (>=32 of A-Z a-z 0-9 _ -), and a value
# that is not the z/OS read's Pipe secret. Both travel in one header, so one value in
# both would let each request pass as the other; the two are compared whenever both
# Secrets are named, with z/OS reads on or off, so two named Secrets holding one value
# are refused with reads off too. A z/OS Secret that is not named, or is named and does
# not exist yet (reads off), has no value to equal: the first run with both values is
# the one that can refuse.
# No Secret named: nothing to read here (the mapper refuses a listed tool without one).
# With splunk_search listed, the agent's own bearer at the Splunk gateway too (ADR-0017 D4):
# key presence, the same shape, and in bearer mode a value that is not Open WebUI's bearer
# (the gateway could not tell its two callers apart). The agent's own bearer at the GitLab
# gateway the same way, and in either mode a value that is not the gateway's GitLab token:
# only the gateway holds that token (ADR-0014 D3).
require_tool_research_secrets() {
    [ "${TOOL_RESEARCH_ENABLED:-false}" = "true" ] || return 0
    [ -n "${TOOL_RESEARCH_PIPE_SECRET:-}" ] || return 0
    require_secret_keys "$TOOL_RESEARCH_PIPE_SECRET" pipe-secret
    # The entry's own audit-tag key, while z/OS reads are off and Open WebUI runs the
    # Pipe (with reads on the tag key is the read's, checked with the read's Secrets):
    # presence only (the Pipe enforces 32 bytes).
    if [ "${ZOS_READ_ENABLED:-false}" != "true" ] && [ "${OPENWEBUI_ENABLED:-true}" = "true" ]; then
        require_secret_keys "${TOOL_RESEARCH_AUDIT_SECRET:-}" "${TOOL_RESEARCH_AUDIT_SECRET_KEY:-audit-key}"
    fi
    # The agent's gateway Secret is checked whenever it is named: a site prepares it before it
    # lists splunk_search (the mapper refuses the listing until ADR-0017 D6's precondition holds).
    _tr_splunk=false
    [ -z "${TOOL_RESEARCH_SPLUNK_SECRET:-}" ] || _tr_splunk=true
    [ "$_tr_splunk" != true ] || require_secret_keys "${TOOL_RESEARCH_SPLUNK_SECRET:-}" agent-secret
    [ -z "${TOOL_RESEARCH_GITLAB_SECRET:-}" ] || require_secret_keys "$TOOL_RESEARCH_GITLAB_SECRET" agent-secret
    [ "${AIRGAP_DRYRUN:-0}" != "1" ] || return 0
    zos_secret_shape_ok "$TOOL_RESEARCH_PIPE_SECRET" pipe-secret ||
        die "E_TOOL_RESEARCH_PIPE_SECRET: Secret $TOOL_RESEARCH_PIPE_SECRET key pipe-secret must be at least 32 characters, each A-Z, a-z, 0-9, '_' or '-' (no newline); the value is not shown"
    # One Secret named for both is the mapper's refusal, by name; here, two Secrets, one value.
    if [ -n "${ZOS_READ_PIPE_SECRET:-}" ] &&
        [ "$TOOL_RESEARCH_PIPE_SECRET" != "$ZOS_READ_PIPE_SECRET" ] &&
        secret_values_equal "$TOOL_RESEARCH_PIPE_SECRET" pipe-secret "$ZOS_READ_PIPE_SECRET" pipe-secret; then
        die "E_TOOL_RESEARCH_PIPE_SECRET_REUSED: Secret $TOOL_RESEARCH_PIPE_SECRET key pipe-secret holds the value of Secret $ZOS_READ_PIPE_SECRET key pipe-secret: the tool-research entry has a secret of its own, rotated apart from the z/OS read's (ADR-0017 D4); neither value is shown"
    fi
    if [ "$_tr_splunk" = true ] && [ -n "${TOOL_RESEARCH_SPLUNK_SECRET:-}" ]; then
        zos_secret_shape_ok "$TOOL_RESEARCH_SPLUNK_SECRET" agent-secret ||
            die "E_TOOL_RESEARCH_SPLUNK_SECRET: Secret $TOOL_RESEARCH_SPLUNK_SECRET key agent-secret must be at least 32 characters, each A-Z, a-z, 0-9, '_' or '-' (no newline); the value is not shown"
        if [ "${SPLUNK_GATEWAY_AUTH_MODE:-oidc}" = "bearer" ] && [ -n "${SPLUNK_GATEWAY_SECRET:-}" ] &&
            secret_values_equal "$TOOL_RESEARCH_SPLUNK_SECRET" agent-secret "$SPLUNK_GATEWAY_SECRET" bearer-secret; then
            die "E_TOOL_RESEARCH_SPLUNK_SECRET_REUSED: Secret $TOOL_RESEARCH_SPLUNK_SECRET key agent-secret holds the value of Secret $SPLUNK_GATEWAY_SECRET key bearer-secret: the agent's bearer at the Splunk gateway is its own, never Open WebUI's (ADR-0017 D4); neither value is shown"
        fi
    fi
    if [ -n "${TOOL_RESEARCH_GITLAB_SECRET:-}" ]; then
        zos_secret_shape_ok "$TOOL_RESEARCH_GITLAB_SECRET" agent-secret ||
            die "E_TOOL_RESEARCH_GITLAB_SECRET: Secret $TOOL_RESEARCH_GITLAB_SECRET key agent-secret must be at least 32 characters, each A-Z, a-z, 0-9, '_' or '-' (no newline); the value is not shown"
        if [ "${GITLAB_GATEWAY_AUTH_MODE:-oidc}" = "bearer" ] && [ -n "${GITLAB_GATEWAY_SECRET:-}" ] &&
            secret_values_equal "$TOOL_RESEARCH_GITLAB_SECRET" agent-secret "$GITLAB_GATEWAY_SECRET" bearer-secret; then
            die "E_TOOL_RESEARCH_GITLAB_SECRET_REUSED: Secret $TOOL_RESEARCH_GITLAB_SECRET key agent-secret holds the value of Secret $GITLAB_GATEWAY_SECRET key bearer-secret: the agent's bearer at the GitLab gateway is its own, never Open WebUI's (ADR-0017 D4); neither value is shown"
        fi
        if [ -n "${GITLAB_GATEWAY_SECRET:-}" ] &&
            secret_values_equal "$TOOL_RESEARCH_GITLAB_SECRET" agent-secret "$GITLAB_GATEWAY_SECRET" gitlab-token; then
            die "E_TOOL_RESEARCH_GITLAB_SECRET_REUSED: Secret $TOOL_RESEARCH_GITLAB_SECRET key agent-secret holds the value of Secret $GITLAB_GATEWAY_SECRET key gitlab-token: the agent's bearer at the GitLab gateway is never the gateway's GitLab token (ADR-0017 D4; ADR-0014 D3); neither value is shown"
        fi
    fi
}

# Open WebUI pin (ADR-0007): recorded (not sha256:PENDING), equal to the chart's
# images.openwebui repository/tag and, with a packed MANIFEST, to the bundle's.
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
        _packed_ref=$(release_fact fact "$MANIFEST" openwebui) || _packed_ref=""
        [ -n "$_packed_ref" ] || die "OPENWEBUI_ENABLED=true needs an openwebui entry in the packed MANIFEST: the bundle was packed without the Open WebUI image; record the pin and repack"
        [ "$_packed_ref" = "$(pin_from_images_txt qdrant-pdf-rag-openwebui)" ] || die "OPENWEBUI_ENABLED=true needs the packed MANIFEST openwebui pin to equal images.txt: wrong bundle for this checkout"
    fi
    # The pod's allow-list proxy (ADR-0007 E1) is a second image of the same
    # front end: the same three checks.
    pin_recorded nginx-unprivileged || die "OPENWEBUI_ENABLED=true needs the allow-list proxy digest (nginx-unprivileged) recorded in images.txt (ADR-0007 E1); record it on the connected host and repack"
    _proxy_src=$(awk '$1 !~ /^#/ && $1 ~ /nginx-unprivileged/ {print $1; exit}' images.txt)
    _proxy_repo=$(awk '/^[[:space:]]+openwebuiProxy:/{f=1;next} f&&/^[[:space:]]*repository:/{print $2;exit} f&&/^[^[:space:]]/{exit}' "$_chart_values" | tr -d "\"'")
    _proxy_tag=$(awk '/^[[:space:]]+openwebuiProxy:/{f=1;next} f&&/^[[:space:]]*tag:/{print $2;exit} f&&/^[^[:space:]]/{exit}' "$_chart_values" | tr -d "\"'")
    case "$_proxy_src" in
        *"/$_proxy_repo:$_proxy_tag") ;;
        *) die "OPENWEBUI_ENABLED=true needs the images.txt allow-list proxy pin ($_proxy_src) to match the chart's images.openwebuiProxy repository/tag ($_proxy_repo:$_proxy_tag); change both together" ;;
    esac
    if [ -n "${MANIFEST:-}" ]; then
        _packed_proxy=$(release_fact fact "$MANIFEST" openwebui_proxy) || _packed_proxy=""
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

# Pre-mutation Route inventory: refuse any Route that reaches the agent, Qdrant, the
# feedback store or Open WebUI other than the chart-owned rag-openwebui Route. A
# chart-owned rag-agent Route is the retired console Route (ADR-0018): it sets
# OWNED_ROUTE_PRESENT and deploy deletes it before the release; a foreign one refuses.
# Given the service CA in $1, sets OPENWEBUI_ROUTE_INCOMPATIBLE. Routes that cannot
# be listed cannot prove no public path: fail closed.
check_route_exposure() {
    OWNED_ROUTE_PRESENT=0
    OPENWEBUI_ROUTE_INCOMPATIBLE=0
    [ "${AIRGAP_DRYRUN:-0}" != "1" ] || return 0
    _route_apis=$($KC api-resources -o name) || die "cannot discover the Route API"
    if ! printf '%s\n' "$_route_apis" | grep -qx 'routes.route.openshift.io'; then
        [ "${OPENWEBUI_ENABLED:-false}" != "true" ] || die "OPENWEBUI_ENABLED=true but this cluster does not serve routes.route.openshift.io (OpenShift required)"
        return 0
    fi
    _route_json=$($KC -n "$NAMESPACE" get routes.route.openshift.io -o json) || die "cannot list Routes in namespace '$NAMESPACE'; without it the absence of an unauthenticated public path cannot be proven (grant namespace-scoped list on routes, not cluster-admin)"
    if [ "${OPENWEBUI_ENABLED:-false}" = "true" ] && [ -n "${1:-}" ]; then
        _route_owui="--openwebui=enabled:$1:${OPENWEBUI_HOST:-}"
    elif [ "${OPENWEBUI_ENABLED:-false}" = "true" ]; then
        _route_owui="--openwebui=enabled"
    else
        _route_owui="--openwebui=disabled"
    fi
    _route_out=$(printf '%s' "$_route_json" | python3 -I scripts/airgap/check_route_exposure.py "$_route_owui" inventory "$NAMESPACE" "$QDRANT_RELEASE" "${QDRANT_RELEASE}-headless" rag-feedback) || exit 1
    case "$_route_out" in
        *owned-route-present*) OWNED_ROUTE_PRESENT=1 ;;
    esac
    case "$_route_out" in
        *openwebui-route-incompatible*) OPENWEBUI_ROUTE_INCOMPATIBLE=1 ;;
    esac
    unset _route_apis _route_json _route_out _route_owui
}

# ---- Leftovers of the retired console Route (ADR-0018) -----------------------
# Neither reads a Secret value: existence and metadata only.

# Before any change. The operator-created cookie Secret rag-agent-oauth-cookie is never
# deleted by deploy: the running release (and a rollback to it) may still mount it. While
# the live rag-agent Deployment or any pod in the namespace mounts it, sets
# RETIRED_COOKIE_IN_USE=1 (the first upgrade from a console-Route release, or a retry after
# it failed with the previous release's pods still running); once nothing mounts it, its
# presence refuses with the one delete command. An unreadable state refuses too.
check_retired_console_cookie() {
    RETIRED_COOKIE_IN_USE=0
    [ "${AIRGAP_DRYRUN:-0}" != "1" ] || return 0
    _cookie=$($KC -n "$NAMESPACE" get secret rag-agent-oauth-cookie --ignore-not-found -o name 2>/dev/null) ||
        die "cannot check for Secret rag-agent-oauth-cookie (the retired console Route's cookie Secret) in namespace '$NAMESPACE'; grant namespace-scoped get on secrets, not cluster-admin"
    if [ -n "$_cookie" ]; then
        _mounts=$($KC -n "$NAMESPACE" get deployment.apps/rag-agent --ignore-not-found \
            -o 'jsonpath={.spec.template.spec.volumes[*].secret.secretName}' 2>/dev/null) ||
            die "cannot read Deployment rag-agent to tell whether the running release still uses Secret rag-agent-oauth-cookie"
        _pod_mounts=$($KC -n "$NAMESPACE" get pods \
            -o 'jsonpath={.items[*].spec.volumes[*].secret.secretName}' 2>/dev/null) ||
            die "cannot list pods to tell whether a running release still uses Secret rag-agent-oauth-cookie"
        case " $_mounts $_pod_mounts " in
            *" rag-agent-oauth-cookie "*) RETIRED_COOKIE_IN_USE=1 ;;
            *) die "Secret rag-agent-oauth-cookie belongs to the retired console Route and no running release uses it; once this release is accepted, delete it and re-run: $KC -n $NAMESPACE delete secret rag-agent-oauth-cookie" ;;
        esac
    fi
    unset _cookie _mounts _pod_mounts
}

# After a successful rollout. The service CA issued rag-agent-tls for the console Route's
# Service annotation, which the release no longer renders; the Secret outlives it. Delete it
# only when the live Service no longer requests it and the service CA issued it for
# rag-agent; a Secret of that name from anything else stays. A failed delete fails.
retire_console_serving_secret() {
    _requested=$($KC -n "$NAMESPACE" get service/rag-agent \
        -o 'jsonpath={.metadata.annotations.service\.beta\.openshift\.io/serving-cert-secret-name}' 2>/dev/null) ||
        die "cannot read Service rag-agent after the release; the retired serving certificate Secret rag-agent-tls was not checked"
    [ "$_requested" != "rag-agent-tls" ] ||
        die "Service rag-agent still requests serving certificate Secret rag-agent-tls after the release; it was not deleted. Find what re-added the annotation, then re-run airgap:deploy"
    _tls=$($KC -n "$NAMESPACE" get secret rag-agent-tls --ignore-not-found \
        -o 'jsonpath={.metadata.name}/{.metadata.annotations.service\.beta\.openshift\.io/originating-service-name}' 2>/dev/null) ||
        die "cannot read Secret rag-agent-tls metadata after the release; delete it if the service CA issued it for rag-agent: $KC -n $NAMESPACE delete secret rag-agent-tls"
    case "$_tls" in
        "") ;;
        rag-agent-tls/rag-agent)
            $KC -n "$NAMESPACE" delete secret rag-agent-tls --ignore-not-found >/dev/null 2>&1 ||
                die "cannot delete the retired console serving certificate Secret rag-agent-tls; run: $KC -n $NAMESPACE delete secret rag-agent-tls"
            echo "==> Removed Secret rag-agent-tls (the retired console Route's serving certificate)" ;;
        *) echo "==> Notice: Secret rag-agent-tls was not issued by the service CA for Service rag-agent; left in place" ;;
    esac
    unset _requested _tls
}

# After release, rag-openwebui's Route must be its reencrypt contract on
# OPENWEBUI_HOST: a readable mismatch is deleted and fails; unknown state fails.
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

# The Pipe ConfigMap mount does not roll the pod: the kubelet serves the old
# projection until its next sync (~1 min), then swaps it whole. So wait until
# every mounted file the deploy installs from hashes to this release's before
# any installer runs. $1 = repository docs Pipe sha256.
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
        # One capture of both streams: hashes are tagged lines, so a stderr warning
        # cannot spoil a read; a failed exec keeps kubectl's error (no key on the line).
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

# Install the docs Pipe via the hash-checked installer in the pod (ADR-0007 V2);
# the admin key (optional admin-api-key) goes on stdin only. Without it the
# first admin is not set up: say so and leave the front end without its model.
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

# Converge shared prompt templates (chat `/` commands) via the hash-checked
# installer after the Pipe (whose mount wait covers prompts.json and this installer),
# same admin key on stdin. A stale mount is refused and
# an absent one fails the exec; nothing changes and a re-run converges.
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
