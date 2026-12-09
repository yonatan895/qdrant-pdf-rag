#!/bin/sh
# End-to-end air-gap promotion: validate, load, deploy, ingest (when
# CORPUS_PVC is set), smoke. When the live generation was built under other
# extraction rules (deploy refuses: E_RULES_CHANGED, before any cluster change),
# the order is validate, load, ingest, deploy, smoke: the current release keeps
# answering while the new generation is built, and the deploy follows the
# switch at once. That order runs only on the operator's INGEST_REINGEST=true,
# with CORPUS_PVC and an INGEST_TIMEOUT no shorter than the Job's deadline;
# otherwise it refuses, naming them ($REEMBED_RUNBOOK). With
# INGEST_HOLD_BEFORE_SWITCH=true the Job stops before the switch and the pipeline
# ends there, nothing deployed; the same pipeline without the key switches and deploys.
# After going back, when a generation of this release that served is kept,
# deploy's refusal names the forward re-point and records nothing: the
# pipeline stops with it and builds nothing.
#
#   sh scripts/airgap/pipeline.sh [--skip-load] [--skip-ingest] [--dry-run]

. "$(dirname -- "$0")/common.sh"

refuse_retired_keys

SKIP_LOAD=0
SKIP_INGEST=0

for arg in "$@"; do
    case "$arg" in
        --skip-load)   SKIP_LOAD=1 ;;
        --skip-ingest) SKIP_INGEST=1 ;;
        --dry-run)     export AIRGAP_DRYRUN=1 ;;
        --help|-h)
            echo "Usage: $0 [--skip-load] [--skip-ingest] [--dry-run]"
            exit 0
            ;;
        *) die "unknown argument: $arg (see --help)" ;;
    esac
done

GATEWAY_PROBE_MAX_TOKENS=${GATEWAY_PROBE_MAX_TOKENS:-16}
case "$GATEWAY_PROBE_MAX_TOKENS" in
    *[!0-9]*|?????*) die "GATEWAY_PROBE_MAX_TOKENS must be an integer from 1 to 4096" ;;
esac
[ "$GATEWAY_PROBE_MAX_TOKENS" -ge 1 ] && [ "$GATEWAY_PROBE_MAX_TOKENS" -le 4096 ] || \
    die "GATEWAY_PROBE_MAX_TOKENS must be an integer from 1 to 4096"

echo "================================================================================"
echo "          MAINFRAME RAG — AIR-GAP PROMOTION PIPELINE ORCHESTRATOR"
echo "================================================================================"
echo "Mode: $([ "${AIRGAP_DRYRUN:-0}" = "1" ] && echo "DRY-RUN (simulation)" || echo "LIVE PRODUCTION")"
echo ""

echo ">>> STAGE 1/5: PRE-FLIGHT VALIDATION"
sh scripts/airgap/validate.sh

if [ "$SKIP_LOAD" -eq 1 ]; then
    echo ""
    echo ">>> STAGE 2/5: IMAGE LOADING (SKIPPED via --skip-load)"
    echo "    Registry images are read back and verified against the signed MANIFEST by stage 3, before any cluster change."
else
    echo ""
    echo ">>> STAGE 2/5: IMAGE LOADING & INTEGRITY"
    sh scripts/airgap/load.sh
fi

echo ""
echo ">>> STAGE 3/5: STACK DEPLOYMENT"
mkdir -p dist
rm -f dist/stored-rules-changed
DEPLOY_RC=0
sh scripts/airgap/deploy.sh || DEPLOY_RC=$?
INGEST_PERFORMED=0
if [ "$DEPLOY_RC" -ne 0 ]; then
    # Only deploy's rules-change refusal (made before any cluster change) leaves this file.
    [ -s dist/stored-rules-changed ] || exit "$DEPLOY_RC"
    LIVE_BEFORE=$(head -n 1 dist/stored-rules-changed)
    _missing=""
    [ "$(bool_flag INGEST_REINGEST false)" = true ] || _missing="$_missing INGEST_REINGEST=true;"
    [ -n "${CORPUS_PVC:-}" ] || _missing="$_missing CORPUS_PVC;"
    [ "$SKIP_INGEST" -eq 0 ] || _missing="$_missing no --skip-ingest;"
    _timeout=${INGEST_TIMEOUT:-3600}
    case "$_timeout" in
        ""|*[!0-9]*) _missing="$_missing INGEST_TIMEOUT=$INGEST_JOB_DEADLINE_S;" ;;
        *) [ "$_timeout" -ge "$INGEST_JOB_DEADLINE_S" ] || _missing="$_missing INGEST_TIMEOUT=$INGEST_JOB_DEADLINE_S;" ;;
    esac
    [ -z "$_missing" ] ||
        die "E_RULES_CHANGED: the new generation must be built before this release is deployed, and the pipeline does that only on the operator's word. Nothing in the namespace was changed; the current release keeps answering. Missing:$_missing set them in airgap.env (INGEST_TIMEOUT at least the ingest Job's own deadline, so the launcher outlives the Job) and run sh scripts/tools/run-task.sh airgap:pipeline again ($REEMBED_RUNBOOK)."
    unset _missing _timeout
    echo ""
    echo ">>> STAGE 3/5: CORPUS INGESTION FIRST (PVC: $CORPUS_PVC): the live generation was built under other extraction rules"
    echo "    The current release answers until the Job switches the alias; the deploy follows at once."
    echo "    Going back after the switch: sh scripts/airgap/retire_legacy.sh --rollback --confirm $LEGACY_COLLECTION --to $LIVE_BEFORE, then airgap:deploy from the earlier release's workspace ($REEMBED_RUNBOOK)"
    sh scripts/airgap/ingest.sh ||
        die "E_REEMBED_NOT_DEPLOYED: the ingest stage did not end with a completed Job, so the deploy did not run. While job/ingest is not Complete the alias has not moved and the current release keeps answering; if it completes later, run sh scripts/tools/run-task.sh airgap:deploy at once, or, with INGEST_HOLD_BEFORE_SWITCH=true, where it holds instead of switching, the pipeline again without the key ($REEMBED_RUNBOOK)."
    INGEST_PERFORMED=1
    if [ "$(bool_flag INGEST_HOLD_BEFORE_SWITCH false)" = true ]; then
        echo ""
        echo "==> HELD before the switch: the new generation is built, sealed and verified; the alias still names $LIVE_BEFORE and the current release keeps answering. Nothing was deployed."
        echo "    Change nothing under the corpus. To switch, at the console: remove INGEST_HOLD_BEFORE_SWITCH from airgap.env (keep INGEST_REINGEST=true) and run sh scripts/tools/run-task.sh airgap:pipeline again: it embeds nothing, verifies the build again, snapshots the current generation, switches and deploys ($REEMBED_RUNBOOK)."
        exit 0
    fi
    echo ""
    echo ">>> STAGE 3/5: STACK DEPLOYMENT (after the switch to the new generation)"
    sh scripts/airgap/deploy.sh ||
        die "E_DEPLOY_AFTER_SWITCH: the new generation is live but this release's deploy did not complete, so no agent answers until it does. Fix the cause named above and run sh scripts/tools/run-task.sh airgap:pipeline again with the same airgap.env (it deploys, and its ingest finds this re-embed published and embeds nothing), or go back: sh scripts/airgap/retire_legacy.sh --rollback --confirm $LEGACY_COLLECTION --to $LIVE_BEFORE, then airgap:deploy from the earlier release's workspace ($REEMBED_RUNBOOK)."
fi

echo "==> Gateway readiness from the agent pod"
KC=${KC:-$(kc)}
resolve_aliases
run "$KC" -n "$NAMESPACE" exec deploy/rag-agent -- python3 /app/scripts/probe_gateway.py \
    --max-tokens "$GATEWAY_PROBE_MAX_TOKENS"

if [ "$INGEST_PERFORMED" -eq 1 ]; then
    echo ""
    echo ">>> STAGE 4/5: CORPUS INGESTION (DONE before the deploy)"
    echo "    Remove INGEST_REINGEST from airgap.env now: left on, every later ingest re-embeds the whole corpus."
elif [ "$SKIP_INGEST" -eq 1 ]; then
    echo ""
    echo ">>> STAGE 4/5: CORPUS INGESTION (SKIPPED via --skip-ingest)"
elif [ -n "${CORPUS_PVC:-}" ]; then
    echo ""
    echo ">>> STAGE 4/5: CORPUS INGESTION (PVC: $CORPUS_PVC)"
    sh scripts/airgap/ingest.sh
    INGEST_PERFORMED=1
    [ "$(bool_flag INGEST_HOLD_BEFORE_SWITCH false)" = false ] ||
        echo "    INGEST_HOLD_BEFORE_SWITCH=true: the run stopped before the switch; the published generation is unchanged. Remove the key and ingest again to switch ($REEMBED_RUNBOOK)."
else
    echo ""
    echo ">>> STAGE 4/5: CORPUS INGESTION (SKIPPED — CORPUS_PVC not set)"
    echo "    To ingest later: sh scripts/tools/run-task.sh airgap:ingest CORPUS_PVC=<pvc>"
fi

echo ""
echo ">>> STAGE 5/5: SMOKE VERIFICATION"
sh scripts/airgap/smoke.sh

echo ""
echo "================================================================================"
if [ "${AIRGAP_DRYRUN:-0}" = "1" ]; then
    echo "   PIPELINE DRY-RUN COMPLETE: rendering passed; live acceptance NOT RUN"
elif [ "$INGEST_PERFORMED" -eq 1 ]; then
    echo "   PIPELINE STAGES COMPLETE: deployment, ingest and smoke passed"
else
    echo "   PIPELINE STAGES COMPLETE: deployment and smoke passed; ingest NOT RUN"
fi
echo "   Full application/release acceptance remains separate: docs/live-stack.md"
echo "================================================================================"
