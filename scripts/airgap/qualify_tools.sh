#!/bin/sh
# Tool-research qualification (ADR-0017 D8): the one read-only command a person runs at the site
# before a tool of tool-directed research is switched on.
#
#   sh scripts/airgap/qualify_tools.sh [--tools dataset_read[,manuals_search]] [--repeats N]
#
# It runs "python3 -m mainframe_rag.eval.tool_qualification" in one agent pod
# (deploy/rag-agent, container agent) with the pod's own configuration, so the site's reasoning
# model answers. The rows' sources are fixtures that process starts: it contacts no z/OS,
# Splunk, GitLab or Qdrant, records no feedback and exports no span. It creates, changes and
# deletes no cluster object, and writes only a temporary fixture tree in the pod's /tmp, removed
# when it ends. The output is the text-free receipt (one JSON line per check, then the summary):
# counts, closed words and digests, never a question, answer, observation or model text.
# The exit code is the module's: 0 every row met its threshold, 1 a row failed or stayed
# inconclusive, 2 refused, 3 an unexpected error. The thresholds are proposed and pending
# the maintainer (docs/eval.md#tool-research-qualification).
#
# It needs exec on the agent pods of the namespace, and memory for one more agent process in
# the agent container while it runs (it loads the agent app once).

set -eu

. "$(dirname -- "$0")/common.sh"

# First, as in every stage: a retired key, or a tunable named on the Task command line.
refuse_retired_keys

usage="usage: $0 [--tools dataset_read[,manuals_search]] [--repeats N] [--help|-h]"
TOOLS=""
REPEATS=""
while [ "$#" -gt 0 ]; do
    case "$1" in
        --tools|--repeats)
            [ "$#" -ge 2 ] || { echo "FAIL: $1 needs a value; $usage" >&2; exit 2; }
            if [ "$1" = --tools ]; then TOOLS=$2; else REPEATS=$2; fi
            shift 2
            ;;
        --help|-h)
            echo "$usage"
            exit 0
            ;;
        *)
            echo "FAIL: unknown argument (see --help); $usage" >&2
            exit 2
            ;;
    esac
done
case "$TOOLS" in
    ""|dataset_read|manuals_search|dataset_read,manuals_search|manuals_search,dataset_read) ;;
    *) echo "FAIL: --tools lists dataset_read and manuals_search only, each once; $usage" >&2; exit 2 ;;
esac
case "$REPEATS" in
    ""|[1-9]|1[0-9]|20) ;;
    *) echo "FAIL: --repeats is 1 to 20; $usage" >&2; exit 2 ;;
esac

resolve_aliases
require_env NAMESPACE
require_kc
KC=${KC:-$(kc)}

set -- python3 -m mainframe_rag.eval.tool_qualification
[ -z "$TOOLS" ] || set -- "$@" --tools "$TOOLS"
[ -z "$REPEATS" ] || set -- "$@" --repeats "$REPEATS"

if [ "${AIRGAP_DRYRUN:-0}" = "1" ]; then
    echo "[dryrun] $KC -n $NAMESPACE exec deploy/rag-agent -c agent -- $*"
    exit 0
fi

exec $KC -n "$NAMESPACE" exec deploy/rag-agent -c agent -- "$@"
