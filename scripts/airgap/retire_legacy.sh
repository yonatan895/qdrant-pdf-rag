#!/bin/sh
# Go back across an extraction-rules change: one atomic alias call
# mainframe_manuals -> <physical>, a retained generation the alias published
# (the generation it leaves is kept). Through the agent pod, or with
# --qdrant-url through `port-forward svc/<qdrant>` when no agent runs.
#
#   sh scripts/airgap/retire_legacy.sh --rollback --confirm mainframe_manuals --to <physical> [--qdrant-url http://127.0.0.1:<port>]
#
# The stages that migrated release d53595e's plain collection (--stage copy,
# --stage retire, and --rollback without --to, to its kept copy) are retired
# by docs/adr/0021-retire-flat-collection-migration.md: each refuses before any
# cluster call, naming the last release that has them.
# Uses the writer key (`api-key`), sent on stdin, never printed.
# Runbook: $REEMBED_RUNBOOK (common.sh).

. "$(dirname -- "$0")/common.sh"

refuse_retired_keys
# This script's own messages point at the going-back runbook; the refusals
# for the retired stages keep the flat-collection one (FLAT_MIGRATION).
LAYOUT_RUNBOOK=$REEMBED_RUNBOOK

usage="usage: $0 --rollback --confirm $LEGACY_COLLECTION --to <physical> [--qdrant-url http://127.0.0.1:<port>]"
MODE=""
REPOINT_TO=""
CONFIRM=""
QDRANT_LOCAL_URL=""
while [ "$#" -gt 0 ]; do
    case "$1" in
        --stage|--space-verified|--no-keep-ok)
            die "E_LEGACY_RETIRED: --stage, --space-verified and --no-keep-ok migrated the plain collection $LEGACY_COLLECTION of release d53595e; they are retired (ADR-0021). Nothing was changed. $FLAT_MIGRATION" ;;
        --confirm|--qdrant-url|--to)
            [ "$#" -ge 2 ] || die "E_RETIRE_ARGS: $1 needs a value; $usage"
            case "$1" in
                --confirm) CONFIRM=$2 ;;
                --to) REPOINT_TO=$2 ;;
                --qdrant-url) QDRANT_LOCAL_URL=$2 ;;
            esac
            shift 2 ;;
        --rollback) [ -z "$MODE" ] || die "E_RETIRE_ARGS: give --rollback once; $usage"; MODE=rollback; shift ;;
        --help|-h) echo "$usage"; exit 0 ;;
        *) die "unknown argument (see --help): $usage" ;;
    esac
done
[ -n "$MODE" ] || die "E_RETIRE_ARGS: $usage"
[ "$CONFIRM" = "$LEGACY_COLLECTION" ] ||
    die "E_RETIRE_CONFIRM: this step changes stored data; run it with --confirm $LEGACY_COLLECTION ($LAYOUT_RUNBOOK)"
[ -n "$REPOINT_TO" ] ||
    die "E_LEGACY_RETIRED: --rollback without --to pointed the alias at the kept copy of release d53595e's plain collection and is retired (ADR-0021); going back to a generation takes --to <physical>. Nothing was changed. $FLAT_MIGRATION"
printf '%s\n' "$REPOINT_TO" | grep -Eqx '[A-Za-z0-9_][A-Za-z0-9_.-]{0,200}' ||
    die "E_RETIRE_ARGS: --to names a physical collection (letters, digits, '_', '.', '-')"
if [ -n "$QDRANT_LOCAL_URL" ]; then
    # The writer key goes to this URL: loopback only (a port-forward).
    printf '%s\n' "$QDRANT_LOCAL_URL" | grep -Eqx 'http://(127\.0\.0\.1|localhost):[0-9]{1,5}/?' ||
        die "E_RETIRE_ARGS: --qdrant-url must be a loopback port-forward, http://127.0.0.1:<port>"
fi

resolve_aliases
case "$QDRANT_RELEASE" in
    ""|-*|*[!a-z0-9-]*) die "QDRANT_RELEASE must be a DNS-1123 label" ;;
esac
QDRANT_NAME=$(qdrant_fullname)

if [ "${AIRGAP_DRYRUN:-0}" = "1" ]; then
    echo "[dryrun] $MODE $LEGACY_COLLECTION in namespace $NAMESPACE (Qdrant $QDRANT_NAME): no cluster read or change"
    echo "[dryrun] would point alias $LEGACY_COLLECTION at $REPOINT_TO in one atomic call"
    exit 0
fi
# The writer key below changes collections: run only from a verified signed
# release, before any cluster or Qdrant contact (opt-out: check_checkout_sha).
MANIFEST=$(find_manifest)
check_checkout_sha
check_gap_release_stage "$MANIFEST"
require_kc
KC=${KC:-$(kc)}

_sts=$($KC -n "$NAMESPACE" get "statefulset/$QDRANT_NAME" --ignore-not-found -o name 2>/dev/null) ||
    die "E_RETIRE_UNREADABLE: statefulset/$QDRANT_NAME in namespace $NAMESPACE is unreadable; nothing was changed"
[ -n "$_sts" ] ||
    die "E_RETIRE_NO_QDRANT: no Qdrant StatefulSet $QDRANT_NAME in namespace $NAMESPACE: nothing to $MODE"
REPLICAS=$($KC -n "$NAMESPACE" get "statefulset/$QDRANT_NAME" -o 'jsonpath={.spec.replicas}' 2>/dev/null) || REPLICAS=""
case "$REPLICAS" in
    ''|*[!0-9]*|0) die "E_RETIRE_UNREADABLE: cannot read the replica count of statefulset/$QDRANT_NAME; nothing was changed" ;;
esac

_key_b64=$($KC -n "$NAMESPACE" get secret "$QDRANT_NAME-apikey" -o "jsonpath={.data['api-key']}" 2>/dev/null) || _key_b64=""
[ -n "$_key_b64" ] ||
    die "E_RETIRE_NO_WRITER_KEY: cannot read key api-key of Secret $QDRANT_NAME-apikey; nothing was changed"
_rc=0
if [ -n "$QDRANT_LOCAL_URL" ]; then
    echo "==> $MODE: running on this host against $QDRANT_LOCAL_URL with the writer key (sent on stdin, never printed)"
    { printf '%s' "$_key_b64" | base64 -d 2>/dev/null; printf '\n'; } |
        QDRANT_URL=$QDRANT_LOCAL_URL python3 scripts/airgap/legacy_layout.py "$MODE" --collection "$LEGACY_COLLECTION" --to "$REPOINT_TO" || _rc=$?
else
    echo "==> $MODE: running in the agent pod with the writer key (sent on stdin, never printed)"
    { printf '%s' "$_key_b64" | base64 -d 2>/dev/null; printf '\n'; } |
        layout_exec "$MODE" --collection "$LEGACY_COLLECTION" --to "$REPOINT_TO" || _rc=$?
fi
unset _key_b64
case "$_rc" in
    0) next_step "run airgap:deploy from the workspace of the release that built $REPOINT_TO, then verify ($REEMBED_RUNBOOK)" ;;
    4) die "$MODE refused (see the FAIL line above); fix the named condition and re-run ($LAYOUT_RUNBOOK)" ;;
    3) die "$MODE stopped on a Qdrant read or write failure; re-run the same command, it continues where it stopped." ;;
    *) die "rollback did not run: no rag-agent pod could run it. Use the port-forward path: $KC -n $NAMESPACE port-forward svc/$QDRANT_NAME 16333:6333, then re-run with --qdrant-url http://127.0.0.1:16333 ($LAYOUT_RUNBOOK)" ;;
esac
