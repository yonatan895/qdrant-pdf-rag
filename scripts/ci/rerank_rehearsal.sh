#!/bin/sh
# Configured rerank leg through real LiteLLM from the application pod (agent deployed with
# RERANK_ENABLED=true): wiring, refusal, order, fallback, call counts, fail-closed; never quality.
set -eu
[ "$#" -eq 1 ] || { echo "usage: $0 <namespace>" >&2; exit 2; }
NS="$1"
SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
WORK="$(mktemp -d)"
in_agent() { kubectl -n "$NS" exec -i deploy/rag-agent -- python3 - "$@" < "$SCRIPT_DIR/rerank_contracts.py"; }
mock() { kubectl -n "$NS" exec -i deploy/test-gateway -- python3 - "$@" < "$SCRIPT_DIR/rerank_mock.py"; }
check() { python3 "$SCRIPT_DIR/rerank_checks.py" "$@"; }
set_fault() {
    kubectl -n "$NS" set env deploy/vllm-mock "MOCK_RERANK_FAULT=$1"
    kubectl -n "$NS" rollout status deploy/vllm-mock --timeout=180s
    mock wait "$1"
}
restore() { set_fault healthy; rm -rf "$WORK"; }
trap restore EXIT
snapshot() { mock stats > "$WORK/$1.json"; }

# 1. Wiring and refusal: requests the gateway refuses must not reach the stand-in.
in_agent ready
snapshot s0
in_agent gateway-auth
snapshot s1
check delta "$WORK/s0.json" "$WORK/s1.json" score.search=1 rerank.search=1

# 2. Rerank on, score_first (the default): one search is one call, on the score route.
in_agent discover-scope > "$WORK/scope.json"
SCOPE="$(cat "$WORK/scope.json")"
snapshot s2
in_agent search --scope-json "$SCOPE" > "$WORK/on.json"
snapshot s3
check delta "$WORK/s2.json" "$WORK/s3.json" score.search=1 rerank.search=0

# 3. Score route unavailable: the rerank route serves the same scores (both attempts counted).
set_fault score_unavailable
snapshot s4
in_agent search --scope-json "$SCOPE" > "$WORK/fallback.json"
snapshot s5
check delta "$WORK/s4.json" "$WORK/s5.json" score.search=1 rerank.search=1
check same-order "$WORK/on.json" "$WORK/fallback.json"

# 4. Every rerank route unavailable (docs/agent.md#serving-contract): non-identifier search fails
#    closed, identifier lookups bypass rerank, /healthz 503. Then recovery.
set_fault unavailable
in_agent degraded --scope-json "$SCOPE"
set_fault healthy
in_agent recovered --scope-json "$SCOPE"

# 5. Rerank off for the same query: no stand-in call, same candidates and fusion scores; the
#    on/off order difference comes from the stand-in's scores alone.
kubectl -n "$NS" set env deploy/rag-agent RERANK_ENABLED=false
kubectl -n "$NS" rollout status deploy/rag-agent --timeout=300s
in_agent off
snapshot s6
in_agent search --scope-json "$SCOPE" > "$WORK/off.json"
snapshot s7
check delta "$WORK/s6.json" "$WORK/s7.json" score.search=0 rerank.search=0
check compare "$WORK/on.json" "$WORK/off.json"
echo "RERANK REHEARSAL PASSED"
