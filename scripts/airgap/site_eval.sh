#!/bin/sh
# Scheduled site evaluation: the read-only check and the one way to start a run by hand.
#
#   sh scripts/airgap/site_eval.sh status|rehearse
#
# status reads cronjob/rag-site-eval, its claim, the Jobs and pods labelled
# app=rag-site-eval, the Warning events of those Jobs and of the CronJob, and
# the page in the newest pod's log. It creates, changes and deletes nothing and
# needs only view on the namespace. It prints object names, numbers,
# timestamps, closed words, each pod's receipt (its termination message, the
# night's text-free JSON line) and the newest pod's page from the line
# "SITE EVALUATION (text-free; nothing here was applied)" on; nothing else of
# the log. Without the CronJob it prints one line and exits 0.
#
# rehearse creates one Job from the CronJob, named
# rag-site-eval-rehearse-<UTC %Y%m%d%H%M%S>, prints its name and returns
# without waiting. A Job the CronJob creates is named rag-site-eval-<minutes
# since the epoch of its scheduled time>; the night treats any other name as
# started by hand, and such a run only rehearses. It refuses without the
# CronJob, and while an evaluation Job has not finished.
#
# The page, the receipt and these two commands are as built and proposed
# (docs/adr/0020-scheduled-site-evaluation.md), pending the maintainer's decision.

set -eu

. "$(dirname -- "$0")/common.sh"

# First, as in every stage: a retired key, or a tunable named on the Task command line.
refuse_retired_keys

usage="usage: $0 status|rehearse [--help|-h]"
SUBCMD=""
for arg in "$@"; do
    case "$arg" in
        status|rehearse)
            if [ -n "$SUBCMD" ]; then
                echo "FAIL: expected one subcommand (status or rehearse); $usage" >&2
                exit 2
            fi
            SUBCMD=$arg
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
if [ -z "$SUBCMD" ]; then
    echo "FAIL: missing subcommand (status or rehearse); $usage" >&2
    exit 2
fi

resolve_aliases
require_env NAMESPACE
require_kc
KC=${KC:-$(kc)}

SITE_EVAL_APP=rag-site-eval
SITE_EVAL_CONTAINER=site-eval

if [ "${AIRGAP_DRYRUN:-0}" = "1" ]; then
    if [ "$SUBCMD" = status ]; then
        echo "[dryrun] read-only: $KC -n $NAMESPACE get cronjob/$SITE_EVAL_APP, pvc/$SITE_EVAL_APP, jobs and pods -l app=$SITE_EVAL_APP, Warning events; logs of the newest pod (container $SITE_EVAL_CONTAINER)"
    else
        echo "[dryrun] $KC -n $NAMESPACE create job --from=cronjob/$SITE_EVAL_APP $SITE_EVAL_APP-rehearse-<UTC %Y%m%d%H%M%S> (refused without the CronJob or while an evaluation Job has not finished)"
    fi
    exit 0
fi

_cronjob=$($KC -n "$NAMESPACE" get cronjob "$SITE_EVAL_APP" --ignore-not-found --request-timeout=30s -o name 2>/dev/null) ||
    die "cannot read cronjob/$SITE_EVAL_APP in namespace $NAMESPACE (the check needs view on the namespace); nothing was changed"

if [ "$SUBCMD" = rehearse ]; then
    [ -n "$_cronjob" ] ||
        die "no cronjob/$SITE_EVAL_APP in namespace $NAMESPACE: the site evaluation is off (deploy with SITE_EVAL_ENABLED=true first); nothing was created"
    # A Job labelled app=rag-site-eval with neither Complete=True nor Failed=True
    # has not finished: a rehearsal beside it would wait for the claim or find
    # the ledger locked.
    _jobs=$($KC -n "$NAMESPACE" get jobs -l "app=$SITE_EVAL_APP" --request-timeout=30s \
        -o jsonpath='{range .items[*]}{.metadata.name}{"|"}{range .status.conditions[*]}{.type}{"="}{.status}{","}{end}{"\n"}{end}' 2>/dev/null) ||
        die "cannot read the Jobs labelled app=$SITE_EVAL_APP in namespace $NAMESPACE; nothing was created"
    if printf '%s\n' "$_jobs" | grep -v -e '^$' -e 'Complete=True' -e 'Failed=True' | grep -q .; then
        die "an evaluation Job in namespace $NAMESPACE has not finished; rehearse after it ends (sh scripts/airgap/site_eval.sh status shows it); nothing was created"
    fi
    _job="$SITE_EVAL_APP-rehearse-$(date -u +%Y%m%d%H%M%S)"
    $KC -n "$NAMESPACE" create job "--from=cronjob/$SITE_EVAL_APP" "$_job" --request-timeout=30s >/dev/null 2>&1 ||
        die "could not create job/$_job from cronjob/$SITE_EVAL_APP (the request was refused, or a Job of that name exists: rerun in a few seconds)"
    echo "$_job"
    next_step "sh scripts/airgap/site_eval.sh status (a run started by hand only rehearses: ran / rehearsed, or failed with the step's reason)"
    exit 0
fi

if [ -z "$_cronjob" ]; then
    echo "site evaluation: off (no cronjob/$SITE_EVAL_APP in namespace $NAMESPACE)"
    exit 0
fi

_dir=$(mktemp -d)
trap 'rm -rf "$_dir"' 0
trap 'exit 130' INT
trap 'exit 143' TERM

# One read per object kind, each fail-closed with a fixed message.
read_json() {
    _rj_file=$1
    _rj_what=$2
    shift 2
    $KC -n "$NAMESPACE" get "$@" --request-timeout=30s -o json > "$_dir/$_rj_file" 2>/dev/null ||
        die "cannot read $_rj_what in namespace $NAMESPACE (the check needs view on the namespace); nothing was changed"
    unset _rj_file _rj_what
}
read_json cronjob.json "cronjob/$SITE_EVAL_APP" cronjob "$SITE_EVAL_APP"
read_json pvc.json "pvc/$SITE_EVAL_APP" pvc "$SITE_EVAL_APP" --ignore-not-found
read_json jobs.json "the Jobs labelled app=$SITE_EVAL_APP" jobs -l "app=$SITE_EVAL_APP"
read_json pods.json "the pods labelled app=$SITE_EVAL_APP" pods -l "app=$SITE_EVAL_APP"
read_json events.json "the Warning events" events --field-selector type=Warning

# The report. Every printed value is an object name, a number, a timestamp, a
# word from the cluster's closed lists, or the night's own receipt and page; the
# newest pod's log is shown only from the page's first line on.
site_eval_report() {
    python3 -I - "$@" <<'PYEOF'
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

mode, root = sys.argv[1], Path(sys.argv[2])
APP = "rag-site-eval"
CONTAINER = "site-eval"
PAGE_START = "SITE EVALUATION (text-free; nothing here was applied)"
SCHEDULED = re.compile(r"^rag-site-eval-([0-9]+)$")
NAME = re.compile(r"^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$")
WORD = re.compile(r"^[A-Za-z][A-Za-z0-9]*$")
STAMP = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:.]+Z$")


def load(name):
    text = (root / name).read_text(encoding="utf-8").strip()
    return json.loads(text) if text else {}


def name_of(obj):
    value = obj.get("metadata", {}).get("name")
    return value if isinstance(value, str) and NAME.match(value) else "-"


def word(value):
    """A closed word from the cluster (a phase, a reason, a condition type), else '-'."""
    return value if isinstance(value, str) and WORD.match(value) else "-"


def stamp(value):
    return value if isinstance(value, str) and STAMP.match(value) else "-"


def number(value):
    return str(value) if isinstance(value, int) and not isinstance(value, bool) else "-"


def items(name):
    found = [o for o in load(name).get("items", []) or [] if isinstance(o, dict)]
    return sorted(found, key=lambda o: (stamp(o.get("metadata", {}).get("creationTimestamp")), name_of(o)))


pods = items("pods.json")
if mode == "newest":
    if pods:
        print(name_of(pods[-1]))
    sys.exit(0)

cronjob = load("cronjob.json")
spec, status = cronjob.get("spec", {}), cronjob.get("status", {})
schedule = spec.get("schedule")
schedule = schedule if isinstance(schedule, str) and re.match(r"^[0-9*/, -]+$", schedule) else "-"
zone = spec.get("timeZone")
zone = zone if isinstance(zone, str) and re.match(r"^[A-Za-z0-9_+/-]+$", zone) else "the cluster's CronJob clock"
print(f"site evaluation: on (cronjob/{APP})")
print("== schedule")
print(f"schedule: {schedule} ({zone}); suspended: {'true' if spec.get('suspend') is True else 'false'}; "
      f"last scheduled: {stamp(status.get('lastScheduleTime'))}; "
      f"last successful: {stamp(status.get('lastSuccessfulTime'))}")

print("== claim")
pvc = load("pvc.json")
if pvc:
    modes = ",".join(word(m) for m in pvc.get("spec", {}).get("accessModes", []) or []) or "-"
    capacity = pvc.get("status", {}).get("capacity", {}).get("storage")
    capacity = capacity if isinstance(capacity, str) and re.match(r"^[0-9.]+[A-Za-z]*$", capacity) else "-"
    print(f"claim: {name_of(pvc)}; phase: {word(pvc.get('status', {}).get('phase'))}; "
          f"capacity: {capacity}; access: {modes}")
else:
    print(f"claim: absent (no pvc/{APP})")

print("== nights kept by the cluster (oldest first)")
jobs = items("jobs.json")
if not jobs:
    print("none")
for job in jobs:
    name = name_of(job)
    match = SCHEDULED.match(name)
    if match:
        try:
            minute = datetime.fromtimestamp(int(match.group(1)) * 60, tz=timezone.utc)
            origin = "scheduled " + minute.strftime("%Y-%m-%dT%H:%MZ")
        except (OverflowError, OSError, ValueError):
            origin = "scheduled -"
    else:
        origin = "by hand"
    st = job.get("status", {})
    state = "running" if isinstance(st.get("active"), int) and st["active"] > 0 else "no pod running"
    for condition in st.get("conditions", []) or []:
        if condition.get("status") == "True" and condition.get("type") in ("Complete", "Failed", "Suspended"):
            state = word(condition.get("type"))
            if condition.get("reason"):
                state += "/" + word(condition.get("reason"))
    print(f"job: {name}; {origin}; state: {state}; started: {stamp(st.get('startTime'))}; "
          f"ended: {stamp(st.get('completionTime'))}; pods succeeded: {number(st.get('succeeded'))}; "
          f"failed: {number(st.get('failed'))}")

print("== pods (oldest first; exit code and receipt of each)")
if not pods:
    print("none")
for pod in pods:
    st = pod.get("status", {})
    job = pod.get("metadata", {}).get("labels", {}).get("job-name")
    job = job if isinstance(job, str) and NAME.match(job) else "-"
    line = f"pod: {name_of(pod)}; job: {job}; phase: {word(st.get('phase'))}"
    if st.get("reason"):
        line += f"; pod reason: {word(st.get('reason'))}"
    receipt = None
    for container in st.get("containerStatuses", []) or []:
        if container.get("name") != CONTAINER:
            continue
        state = container.get("state", {})
        if "terminated" in state:
            ended = state["terminated"]
            line += f"; exit: {number(ended.get('exitCode'))}; reason: {word(ended.get('reason'))}"
            receipt = ended.get("message")
        elif "waiting" in state:
            line += f"; waiting: {word(state['waiting'].get('reason'))}"
        elif "running" in state:
            line += "; running"
    print(line)
    if isinstance(receipt, str) and receipt.strip():
        try:
            parsed = json.loads(receipt)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict) and len(receipt.encode()) <= 4096:
            print("  receipt: " + json.dumps(parsed, separators=(",", ":")))
        else:
            print("  receipt: not shown (the termination message is not one JSON object of at most 4096 bytes)")

print("== a night with no pod: the cluster's reason (Warning events of the CronJob and its Jobs)")
shown = 0
events = [e for e in load("events.json").get("items", []) or [] if isinstance(e, dict)]
events.sort(key=lambda e: stamp(e.get("lastTimestamp") or e.get("eventTime")))
for event in events:
    involved = event.get("involvedObject", {})
    kind, name = involved.get("kind"), involved.get("name")
    if kind not in ("Job", "CronJob") or not isinstance(name, str) or not NAME.match(name):
        continue
    if name != APP and not name.startswith(APP + "-"):
        continue
    shown += 1
    print(f"{kind.lower()}: {name}; reason: {word(event.get('reason'))}; count: {number(event.get('count'))}; "
          f"last: {stamp(event.get('lastTimestamp') or event.get('eventTime'))}")
if not shown:
    print("none")

if pods:
    print(f"== the page, as the newest pod printed it (pod {name_of(pods[-1])})")
    log = root / "page.log"
    lines = log.read_text(encoding="utf-8", errors="replace").splitlines() if log.exists() else None
    if lines is None:
        print("not readable (the pod's log cannot be read)")
    elif PAGE_START in lines:
        for text in lines[lines.index(PAGE_START):]:
            print(text)
    else:
        print("no page in this pod's log yet")
PYEOF
}

_newest=$(site_eval_report newest "$_dir") || die "cannot read the evaluation pods; nothing was changed"
if [ -n "$_newest" ] && [ "$_newest" != "-" ]; then
    $KC -n "$NAMESPACE" logs "pod/$_newest" -c "$SITE_EVAL_CONTAINER" --request-timeout=30s > "$_dir/page.log" 2>/dev/null ||
        rm -f "$_dir/page.log"
fi
site_eval_report report "$_dir"
