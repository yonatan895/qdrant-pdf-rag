#!/bin/sh
# Read-whole site probe: one named document read whole in the agent pod, one fixed
# question, one text-free receipt (docs/deploy.md#read-whole).
#
#   DOCUMENT=<doc id> [MEMBER=<member>] sh scripts/airgap/read_whole_probe.sh
#
# Runs `python3 -m mainframe_rag.eval.read_whole_probe` once in deploy/rag-agent with the
# pod's own environment: its read-only Qdrant key and its model gateway key. It writes
# nothing and calls no serving route; it needs exec on the namespace. It prints the
# receipt: counts, milliseconds, a closed finish word and digests, never the question,
# the answer, a document's text or its name. Exit codes are the probe's: 0 read whole and
# finished, 1 not, 2 a refused name, 3 a probe error.

set -eu

. "$(dirname -- "$0")/common.sh"

refuse_retired_keys
resolve_aliases
require_env NAMESPACE
KC=${KC:-$(kc)}
DOCUMENT=${DOCUMENT:-}
MEMBER=${MEMBER:-}

# The probe checks the names again; here they are refused before any cluster call.
DOCUMENT_REFUSED="DOCUMENT must be a stored document id (at most 128 characters: letters, digits, '-', '_', '.'); nothing was run"
case "$DOCUMENT" in
    ''|*[!A-Za-z0-9._-]*|[._-]*|*[._-]|*[._-][._-]*) die "$DOCUMENT_REFUSED" ;;
esac
[ "${#DOCUMENT}" -le 128 ] || die "$DOCUMENT_REFUSED"
case "$MEMBER" in
    '') ;;
    *[!A-Z0-9@#$]*|[0-9]*|?????????*) die "MEMBER must be a library member name (1 to 8 of A-Z 0-9 @ # \$, not starting with a digit); nothing was run" ;;
esac

set -- --document "$DOCUMENT"
[ -z "$MEMBER" ] || set -- "$@" --member "$MEMBER"

if [ "${AIRGAP_DRYRUN:-0}" = "1" ]; then
    echo "[dryrun] read-only: $KC -n $NAMESPACE exec deploy/rag-agent -- python3 -m mainframe_rag.eval.read_whole_probe $*"
    exit 0
fi

if $KC -n "$NAMESPACE" exec deploy/rag-agent -- python3 -m mainframe_rag.eval.read_whole_probe "$@"; then
    exit 0
else
    exit $?
fi
